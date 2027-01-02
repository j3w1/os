"""Root-only plan/apply of protected catalog and bootstrap, never printing values."""
import argparse
import copy
import fcntl
import json
import os
import pathlib
import stat
import sys
import uuid

import om_secrets as s
import om_settings
from om_core import DEV_HOST, require_host, run

#: The sockets vault configure enables: the broker's, and the Telegram relay's confirmation socket (PES #149).
SOCKETS = ('om-secrets-broker.socket', 'om-secrets-relay.socket')
#: The Password Manager adoption oneshot (PES #149 R1), started after a new binding.
ADOPTION = 'om-pm-adopt.service'


def bundle(path):
    data = s.protected_json(path, private=True)
    if not isinstance(data, dict) or set(data) != {'catalog','bootstrap'}:
        raise s.Refusal('Invalid setup bundle.')
    s.checked_catalog(data['catalog'])
    auth = data['bootstrap']
    if (not isinstance(auth,dict) or set(auth) != {'clientId','clientSecret'}
            or any(not isinstance(v,str) or not v or '\x00' in v for v in auth.values())):
        raise s.Refusal('Invalid authentication bundle.')
    return data


def directory(create):
    fd = os.open('/',os.O_RDONLY|os.O_DIRECTORY)
    try:
        for name in s.CONFIG.parent.parts[1:]:
            created=False
            if create:
                try:os.mkdir(name,0o755,dir_fd=fd);created=True
                except FileExistsError:pass
            child=os.open(name,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd)
            os.close(fd);fd=child
            if created:os.fchmod(fd,0o755)
            st=os.fstat(fd)
            if st.st_uid != 0 or st.st_mode & 0o022 or not st.st_mode & 0o001:
                raise s.Refusal('Unprotected setup directory.')
        return fd
    except BaseException:
        os.close(fd)
        raise


def write_new(fd,name,data,mode):
    handle=os.open(name,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,mode,dir_fd=fd)
    with os.fdopen(handle,'wb') as stream:
        os.fchmod(stream.fileno(),mode)
        stream.write(json.dumps(data).encode('utf-8'));stream.flush();os.fsync(stream.fileno())


def configure(path,apply=False):
    summary=transact(bundle(path),apply)
    print(json.dumps({'mode':'applied' if apply else 'plan',**summary}))
    return 0


def transact(data,apply=False):
    """Plan or apply one {catalog, bootstrap}, held in memory; returns what changes, never a value."""
    s.checked_catalog(data['catalog'])
    existing={}
    for name,p,private in [('catalog',s.CONFIG,False),('bootstrap',s.BOOTSTRAP,True)]:
        try:existing[name]=s.protected_json(p,private=private)
        except FileNotFoundError:existing[name]=None
    # Authentication changes are a separate credential lifecycle, never an incidental setup update.
    if existing['bootstrap'] is not None and existing['bootstrap'] != data['bootstrap']:
        raise s.Refusal('Authentication replacement is not a configuration operation.')
    summary={'catalog_changes':existing['catalog']!=data['catalog'],
             'bootstrap_created':existing['bootstrap'] is None,
             'aliases':sorted(data['catalog']['aliases']), 'values_emitted':False}
    if not apply:
        return summary
    fd=directory(True)
    lock=-1
    try:
        lock=os.open('.configure.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600,dir_fd=fd)
        st=os.fstat(lock)
        if st.st_uid!=0 or not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or stat.S_IMODE(st.st_mode)!=0o600:
            raise s.Refusal('Unsafe setup lock.')
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        # A durable pending marker blocks blind retries after any interrupted apply.
        write_new(fd,'.configure.pending',{'operation':'catalog-and-bootstrap','status':'RECONCILE_BEFORE_RETRY'},0o600)
        os.fsync(fd)
        for name,p,private in [('catalog',s.CONFIG,False),('bootstrap',s.BOOTSTRAP,True)]:
            try:current=s.protected_json(p,private=private)
            except FileNotFoundError:current=None
            if current != existing[name]:
                raise s.Refusal('Configuration changed since inspection.')
        if existing['bootstrap'] is None:
            write_new(fd,'bootstrap.json',data['bootstrap'],0o600)
        if summary['catalog_changes']:
            if existing['catalog'] is not None:
                write_new(fd,'.catalog.previous.'+uuid.uuid4().hex+'.json',existing['catalog'],0o600)
            write_new(fd,'.catalog.next.json',data['catalog'],0o644)
            os.rename('.catalog.next.json','catalog.json',src_dir_fd=fd,dst_dir_fd=fd)
        os.fsync(fd)
        if s.checked_catalog(s.protected_json(s.CONFIG)) != data['catalog'] or s.protected_json(s.BOOTSTRAP,private=True)!=data['bootstrap']:
            raise s.Refusal('Configuration readback failed.')
        st=os.stat('catalog.json',dir_fd=fd,follow_symlinks=False)
        if stat.S_IMODE(st.st_mode)!=0o644:
            raise s.Refusal('Catalog must be owner-readable metadata with mode 0644.')
        # Keep the durable marker and lock until activation is confirmed. Any failure
        # leaves evidence that configuration may already have been committed.
        for unit in SOCKETS:
            run(['systemctl','enable','--now',unit])
            run(['systemctl','is-active','--quiet',unit])
        # Only our transient transaction marker is removed; credentials are never deleted here.
        os.unlink('.configure.pending',dir_fd=fd);os.fsync(fd)
    finally:
        if lock>=0:os.close(lock)
        os.close(fd)
    return summary


def _pm_binding_environments(with_dev=False):
    """Read passwords.environment from settings.toml for a new Password Manager binding, or refuse."""
    try:
        primary = om_settings.core_snapshot()['passwords']['environment']
    except (om_settings.SettingsError, KeyError, TypeError):
        raise s.Refusal('Cannot read passwords.environment from settings.') from None
    if primary == 'dev':
        raise s.Refusal('Password Manager primary environment cannot be dev because dev is reserved for the development binding.')
    environments = [primary, 'dev'] if with_dev else [primary]
    if not isinstance(primary, str) or environments not in s.PM_ENVIRONMENTS:
        raise s.Refusal('Password Manager environment in settings must be prod or staging.')
    return environments


def bind_password_manager(project_id,with_dev=False,apply=False):
    """Set or change the schema 4 Password Manager binding through the configure transaction, bootstrap unchanged."""
    if not isinstance(project_id,str) or not s.UUID.fullmatch(project_id):
        raise s.Refusal('PROJECT_ID is the Infisical project id, a lowercase UUID.')
    environments=_pm_binding_environments(with_dev=with_dev)
    try:
        catalog=s.checked_catalog(s.protected_json(s.CONFIG))
        bootstrap=s.protected_json(s.BOOTSTRAP,private=True)
    except FileNotFoundError:
        raise s.Refusal('Configure the vault first: sudo omctl secrets configure BUNDLE apply.') from None
    before=catalog.get('password_manager')
    updated=copy.deepcopy(catalog)
    updated['schema_version']=max(4,catalog['schema_version'])
    updated['password_manager']={'project_id':project_id,'environments':environments}
    s.checked_catalog(updated)
    summary=transact({'catalog':updated,'bootstrap':bootstrap},apply)
    # A new binding is adopted into the local store at once; adoption is idempotent, so a binding that did not change
    # starts nothing, and a failed start leaves the binding in place (sudo omctl secrets adopt apply retries).
    adoption=start_adoption() if apply and before!=updated['password_manager'] else None
    print(json.dumps({'mode':'applied' if apply else 'plan',
                      'schema_version':{'before':catalog['schema_version'],'after':updated['schema_version']},
                      'password_manager':{'before':before,'after':updated['password_manager']},
                      'catalog_changes':summary['catalog_changes'],'bootstrap_changed':False,
                      'adoption':adoption,'values_emitted':False}))
    return 0


def bind_domain(domain, environments, writable, reference=None, apply=False):
    """Record an ordinary domain's grant through the configure transaction; authentication stays unchanged."""
    import om_vault_api as api
    if domain == api.OWNER_RECOVERY or domain not in api.DOMAINS:
        raise s.Refusal('Only an approved ordinary domain may have a grant.')
    try:
        catalog=s.checked_catalog(s.protected_json(s.CONFIG))
        bootstrap=s.protected_json(s.BOOTSTRAP,private=True)
    except FileNotFoundError:
        raise s.Refusal('Configure the vault first.') from None
    grant={'environments':environments,'writable':writable}
    if reference is not None:
        grant['reference']=reference
    updated=copy.deepcopy(catalog)
    updated['schema_version']=5
    updated.setdefault('domain_access',{})[domain]=grant
    s.checked_catalog(updated)
    summary=transact({'catalog':updated,'bootstrap':bootstrap},apply)
    print(json.dumps({'mode':'applied' if apply else 'plan', 'domain':domain,
                      'schema_version':{'before':catalog['schema_version'],'after':5},
                      'domain_access':{'before':catalog.get('domain_access',{}).get(domain),'after':grant},
                      'catalog_changes':summary['catalog_changes'],'bootstrap_changed':False,'values_emitted':False}))
    return 0


def start_adoption():
    """Run the adoption oneshot once and wait for it (systemctl start returns when it finished): {'unit', 'ok',
    'detail'?}. ok means it ran; what it adopted is recorded in the store (pm.status, pm.tree), never a value.
    omctl secrets adopt apply starts it the same way."""
    import subprocess
    try:
        run(['systemctl','start',ADOPTION],timeout=1000)
    except subprocess.CalledProcessError as e:
        return {'unit':ADOPTION,'ok':False,'detail':'exit '+str(e.returncode)}
    except (OSError,subprocess.SubprocessError) as e:
        return {'unit':ADOPTION,'ok':False,'detail':type(e).__name__}
    return {'unit':ADOPTION,'ok':True}


def main(argv=None):
    argv=list(sys.argv[1:] if argv is None else argv)
    if argv[:1]==['domain']:
        from om_pm_cli import Parser
        ap=Parser(prog='omctl secrets domain',allow_abbrev=False)
        ap.add_argument('domain');ap.add_argument('--environments',required=True)
        ap.add_argument('--writable',choices=['yes','no'],required=True);ap.add_argument('--reference')
        apply=argv[-1:]==['apply']
        a=ap.parse_args(argv[1:-1] if apply else argv[1:])
        try:
            require_host(DEV_HOST,root=True)
            if os.getuid()!=0 or os.geteuid()!=0:
                raise s.Refusal('Root required.')
            return bind_domain(a.domain,a.environments.split(','),a.writable=='yes',a.reference,apply)
        except (OSError,ValueError,KeyError,TypeError):
            print('Domain grant refused or incomplete; values withheld. Reconcile pending state before retry.')
            return 3
    if argv[:1]==['password-manager']:
        ap=argparse.ArgumentParser(prog='omctl secrets password-manager',description=bind_password_manager.__doc__)
        ap.add_argument('project_id');ap.add_argument('--with-dev',action='store_true')
        apply=argv[-1:]==['apply']
        a=ap.parse_args(argv[1:-1] if apply else argv[1:])
        try:
            require_host(DEV_HOST,root=True)
            if os.getuid()!=0 or os.geteuid()!=0:
                raise s.Refusal('Root required.')
            return bind_password_manager(a.project_id,a.with_dev,apply)
        except (OSError,ValueError,KeyError,TypeError):
            print('Password Manager binding refused or incomplete; values withheld. Reconcile pending state before retry.')
            return 3
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('bundle');ap.add_argument('action',nargs='?',choices=['apply'])
    a=ap.parse_args(argv)
    try:
        require_host(DEV_HOST,root=True)
        if os.getuid()!=0 or os.geteuid()!=0:
            raise s.Refusal('Root required.')
        return configure(pathlib.Path(a.bundle),a.action=='apply')
    except (OSError,ValueError,KeyError,TypeError):
        print('Secrets configuration refused or incomplete; values withheld. Reconcile pending state before retry.')
        return 3
