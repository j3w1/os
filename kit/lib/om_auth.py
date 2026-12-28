"""Interactive provider setup; credential bytes never enter argv or reports."""
import argparse,errno,getpass,os,pathlib,re,shlex,stat,sys
from om_core import DEV_HOST, HOME,INSTALLED,atomic,run,require_host,require_owner

MAX_AUTH_FILE = 64 * 1024


def read_owned_text(path, owner_uid=None, *, max_bytes=MAX_AUTH_FILE):
    """Read bounded owner-only data from one fd, without following any path component."""
    path = pathlib.Path(path)
    if '..' in path.parts:
        raise ValueError('Auth file path must not contain parent traversal.')
    parts = path.absolute().parts
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        try:
            for name in parts[1:-1]:
                next_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                  dir_fd=fd)
                os.close(fd)
                fd = next_fd
            file_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                              dir_fd=fd)
        finally:
            os.close(fd)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError('Auth file must have no links or non-directory parents.') from None
        raise
    try:
        info = os.fstat(file_fd)
        uid = os.getuid() if owner_uid is None else owner_uid
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != uid or info.st_mode & 0o077:
            raise ValueError('Auth file must be an owner-only regular file (mode 600), with one link.')
        if info.st_size > max_bytes:
            raise ValueError('Auth file is too large.')
        data = bytearray()
        while len(data) <= max_bytes:
            chunk = os.read(file_fd, max_bytes + 1 - len(data))
            if not chunk:
                break
            data.extend(chunk)
        if len(data) > max_bytes:
            raise ValueError('Auth file is too large.')
        try:
            return data.decode('utf-8')
        except UnicodeDecodeError:
            raise ValueError('Auth file must be UTF-8.') from None
    finally:
        os.close(file_fd)


def load_neon(path, owner_uid=None):
    text = read_owned_text(path, owner_uid=owner_uid)
    rows=[x.strip() for x in text.splitlines() if x.strip() and not x.lstrip().startswith('#')]
    if len(rows)!=1:raise ValueError('Expected exactly one NEON_API_KEY assignment.')
    row=rows[0].removeprefix('export ');k,sep,v=row.partition('=')
    if k!='NEON_API_KEY' or not sep:raise ValueError('Expected NEON_API_KEY assignment.')
    vals=shlex.split(v)
    if len(vals)!=1 or not re.fullmatch(r'[A-Za-z0-9_.-]{20,}',vals[0]):raise ValueError('Unexpected key format; store only the token, not shell commands.')
    return vals[0]


def neon_exec(scope,args):
    require_owner('Neon commands')
    key=load_neon(HOME/'.config/neon'/('org-main.env' if scope=='org' else 'account.env'))
    env=os.environ.copy();env['NEON_API_KEY']=key
    cli=HOME/'.npm-global/bin/neon'
    if not cli.is_file():raise ValueError('Neon npm CLI missing; install the developer tools with sudo omctl host update apply --system.')
    # Don't let the interactive CLI create ~/.neon as a cross-project context.
    context=HOME/'.config/neon/default-org'
    if args[:2]==['projects','list'] and not any(a=='--org-id' or a.startswith('--org-id=') for a in args):
        if context.is_file():args=args+['--org-id',context.read_text().strip()]
        else:raise ValueError('Provide --org-id explicitly, or use omctl auth login neon-context --org-id ID apply. No global ~/.neon will be created.')
    os.execve(cli,[str(cli)]+args,env)


def install_wrappers():
    for label,scope in [('neon','account'),('neon-account','account'),('neon-org','org')]:
        p=HOME/'.local/bin'/label
        text='''#!/usr/bin/env python3
# Managed by omctl. API key is loaded for this process only.
import sys
sys.path.insert(0,'LIB')
from om_auth import neon_exec
try: neon_exec(SCOPE,sys.argv[1:])
except Exception as e: print('ERROR: '+str(e),file=sys.stderr);sys.exit(2)
'''.replace('SCOPE',repr(scope)).replace('LIB',str(INSTALLED/'lib'))
        if p.exists():
            cur = p.read_text()
            if cur != text and not any(m in cur for m in ('# Managed by omctl', '# Managed by ce-devbox', '# Managed by ce-devctl')):
                raise ValueError('Existing non-kit wrapper '+str(p)+'; inspect before replacing.')
        atomic(p,text,0o700)


def main(argv=None):
    ap=argparse.ArgumentParser(prog='omctl auth',description=__doc__)
    from omctl.registry import PROVIDERS
    ap.add_argument('provider',choices=['status', *PROVIDERS])
    ap.add_argument('--org-id');ap.add_argument('--replace',action='store_true')
    a=ap.parse_args(argv);require_host(DEV_HOST,root=False)
    from omctl.model import Refused
    try:require_owner('omctl auth')
    except ValueError as e:raise Refused(str(e)) from None
    if a.provider!='status':
        from om_context import inspect
        if inspect(os.getpid()).get('no_new_privileges')!=0:raise Refused('Credential configuration requires the owner shell. Exit the coding sandbox first.')
    if a.provider=='status':
        for rel in ('.config/neon/account.env','.config/neon/org-main.env','.config/doctl/config.yaml'):
            p=HOME/rel
            if p.exists():s=p.stat();print(f'{rel}: present; mode={s.st_mode&0o777:04o}; uid={s.st_uid}')
            else:print(rel+': not configured')
        print('Presence is not live authentication; use omctl auth check. No credential values were read.');return 0
    if a.provider.startswith('neon'):
        d=HOME/'.config/neon';d.mkdir(mode=0o700,parents=True,exist_ok=True);os.chmod(d,0o700)
        if a.provider=='neon-context':
            if not a.org_id or not re.fullmatch(r'org-[a-z0-9-]+',a.org_id):raise ValueError('Provide a real organization ID with --org-id; do not paste angle-bracket placeholders.')
            atomic(d/'default-org',a.org_id+'\n',0o600);return 0
        if a.provider=='neon-wrappers':install_wrappers();return 0
        p=d/('account.env' if a.provider=='neon-account' else 'org-main.env')
        if p.exists() and not a.replace:
            load_neon(p);install_wrappers();print('Existing credential preserved. Use --replace for deliberate rotation.');return 0
        if not sys.stdin.isatty():raise ValueError('Token entry requires an interactive terminal.')
        key=getpass.getpass('Paste '+a.provider+' API key (hidden): ')
        if not re.fullmatch(r'[A-Za-z0-9_.-]{20,}',key):raise ValueError('Empty/unexpected token format; no file changed.')
        atomic(p,'export NEON_API_KEY='+shlex.quote(key)+'\n',0o600);del key
        install_wrappers();print('Key stored; no browser/OAuth callback used. Run neon me or neon-org projects list --org-id YOUR_REAL_ID.');return 0
    from om_auth_registry import DOCTL_CONTEXT

    cmd={'doctl':['doctl','auth','init','--context',DOCTL_CONTEXT],
         'github':['gh','auth','login','--web','--git-protocol','https'],
         'codex':['codex','login','--device-auth'],'vercel':['vercel','login']}[a.provider]
    old=os.umask(0o077)
    try:
        run(cmd,timeout=None)
        if a.provider=='doctl':
            run(['doctl','auth','switch','--context',DOCTL_CONTEXT])
            d=HOME/'.config/doctl';os.chmod(d,0o700);os.chmod(d/'config.yaml',0o600)
        elif a.provider=='github':run(['gh','auth','setup-git'])
    finally:os.umask(old)
    return 0
