"""`sudo omctl host admin setup [apply]`: everything the administrator needs, read from this machine.

- The owner, as GitHub knows them: login and numeric account id, from the owner's own gh login.
  GitHub sources are verified against that id.
- The restricted gateway account in /etc/ce-edge/client.conf, with a verified host key.
- Native placements for GitHub and the dedicated forced-command gateway key.
- The bring-up (om_admin_activate): relay custody of the bot token, Hermes in relay mode, the
  executor sockets, the boundary probe and monitoring, once.

Setup fills what the policy lacks and never changes a value already accepted: a different value is
shown and kept. Placements follow the key on disk.
Root reads the owner's files without following links and prints no secret: the secrets bootstrap is
handed back unchanged to the catalog transaction, which compares it and writes only the catalog.

`migrate()` turns a 3.x installation into this one in place, idempotently; the release runs it.
"""
from __future__ import annotations

import base64
import copy
import datetime
import hashlib
import hmac
import json
import os
import pathlib
import stat

import om_admin as adm
import om_core as c

HOME = c.HOME
SSH_CONFIG = pathlib.Path('/etc/ce-edge/client.conf')
KNOWN_HOSTS = HOME / '.ssh/known_hosts'
GH_HOSTS = HOME / '.config/gh/hosts.yml'
EDGE_ALIAS = 'gateway'
POLICY_OWNER = 0
OWNER_FILE_LIMIT = 256 * 1024
#: What makes two placements the same; purpose and the observation time are descriptions.
PLACEMENT_KEYS = ('kind', 'path', 'owner', 'class', 'consumers', 'fingerprint')
DESCRIPTIONS = {
    'github-native': ('github-j3w1-gh-login', 'The owner\'s existing gh login, read at effect time by the GitHub, '
                      'git.push and dev rows.'),
    'gateway-key': ('gateway-restricted-ssh-key', 'The restricted gateway key, for the edge rows.'),
}


class Skip(Exception):
    """This item cannot be derived here; the message says what to do first."""


# ---------- the owner's files, read as data ----------

def owner_text(path: pathlib.Path) -> str:
    """A small file of the owner's, not writable by anyone else, opened with no link on the way."""
    parts = pathlib.Path(path).parts
    if parts[:len(HOME.parts)] != HOME.parts or '..' in parts:
        raise Skip(str(path) + ' is outside the owner home.')
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for name in parts[1:-1]:
            nfd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = nfd
        ffd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        raise Skip(str(path) + ' does not exist.') from None
    except OSError as e:
        raise Skip(str(path) + ' cannot be opened without following a link (' + type(e).__name__ + ').') from None
    finally:
        os.close(fd)
    try:
        info = os.fstat(ffd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != c.uidgid()[0] or info.st_mode & 0o022
                or info.st_size > OWNER_FILE_LIMIT):
            raise Skip(str(path) + ' must be a small plain file only the owner can change.')
        data = os.read(ffd, OWNER_FILE_LIMIT + 1)
    finally:
        os.close(ffd)
    try:
        return data.decode('utf-8')
    except UnicodeDecodeError:
        raise Skip(str(path) + ' is not UTF-8.') from None


def ssh_host(text, alias=EDGE_ALIAS) -> dict:
    """HostName, User and IdentityFile of the `Host` block naming alias, first value winning as in ssh."""
    found, inside = {}, False
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        key, _, value = line.replace('=', ' ', 1).partition(' ')
        key, value = key.lower(), value.strip().strip('"')
        if key in ('host', 'match'):
            inside = key == 'host' and alias in value.split()
        elif inside and key in ('hostname', 'user', 'identityfile'):
            found.setdefault(key, value)
    if 'hostname' not in found:
        raise Skip('Gateway configuration has no Host ' + alias + ' block with a HostName (docs/run/SSH.md).')
    return found


def _names(field, address) -> bool:
    for name in field.split(','):
        if name.startswith('|1|'):
            try:
                _, _, salt, digest = name.split('|')
                if hmac.compare_digest(hmac.new(base64.b64decode(salt), address.encode(), 'sha1').digest(),
                                       base64.b64decode(digest)):
                    return True
            except ValueError:
                continue
        elif name in (address, '[' + address + ']:22'):
            return True
    return False


def known_host_key(text, address) -> str:
    """The one ed25519 key known_hosts holds for address, as "ssh-ed25519 BASE64"."""
    keys = set()
    for raw in text.splitlines():
        fields = raw.split()
        if len(fields) < 3 or fields[0].startswith(('#', '@')):
            continue
        if fields[1] == 'ssh-ed25519' and _names(fields[0], address):
            keys.add('ssh-ed25519 ' + fields[2])
    if len(keys) != 1:
        raise Skip('~/.ssh/known_hosts holds ' + ('no' if not keys else str(len(keys))) + ' ed25519 key(s) for '
                   + address + '; pin the verified key for ' + EDGE_ALIAS + ' (docs/run/SSH.md).')
    key = keys.pop()
    if not adm.ed25519_host_key(key):
        raise Skip('~/.ssh/known_hosts holds a malformed ed25519 key for ' + address + '.')
    return key


def home_path(value) -> pathlib.Path:
    return HOME / value[2:] if value.startswith('~/') else pathlib.Path(value)


def key_fingerprint(public_text, what='The edge key\'s .pub file') -> str:
    fields = public_text.split()
    try:
        blob = base64.b64decode(fields[1], validate=True) if len(fields) >= 2 and fields[0] == 'ssh-ed25519' else b''
    except ValueError:
        blob = b''
    if len(blob) != 51:
        raise Skip(what + ' does not hold one ed25519 public key.')
    return 'SHA256:' + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip('=')


# ---------- what this machine says ----------

def derive_edge() -> tuple[dict, pathlib.Path]:
    """Only an explicitly enrolled, restricted identity can back the new credential."""
    from om_admin_exec import StepError
    import ipaddress
    try:
        block = ssh_host(_policy_text(SSH_CONFIG)[0])
        address = str(ipaddress.ip_address(block['hostname']))
        user = block['user']
        identity = home_path(block['identityfile'])
    except (StepError, KeyError, ValueError):
        raise Skip('Set the gateway IP, restricted account and dedicated IdentityFile in /etc/ce-edge/client.conf.') from None
    if not user or user in ('root', c.OWNER) or identity.parent != HOME / '.ssh':
        raise Skip('Enroll a dedicated gateway account and identity.')
    return dict(address=address, user=user, host_key=known_host_key(owner_text(KNOWN_HOSTS), address)), identity


def _policy_text(path) -> tuple[str, os.stat_result]:
    from om_admin_exec import StepError
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError:
        raise StepError('policy', str(path) + ' could not be opened; nothing was changed.')
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != POLICY_OWNER or info.st_mode & 0o022 or info.st_size > 1024 * 1024:
            raise StepError('policy', str(path) + ' is not root\'s alone; nothing was changed.')
        data = os.read(fd, 1024 * 1024 + 1)
    finally:
        os.close(fd)
    try:
        return data.decode('utf-8'), info
    except UnicodeDecodeError:
        raise StepError('policy', str(path) + ' is not UTF-8; nothing was changed.')


def _policy_json(text) -> dict:
    from om_admin_exec import StepError
    try:
        value = json.loads(text)
    except ValueError:
        value = None
    if not isinstance(value, dict):
        raise StepError('policy', 'The policy is not a JSON object; nothing was changed.')
    return value


def _gh_hosts_case_mismatch(data: bytes) -> str | None:
    """When hosts.yml holds a single valid github.com login differing only in case from GITHUB_USER,
    return that exact login for diagnostic display; never return or expose credentials."""
    import om_admin_credential as cred
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        return None
    tokens, user, hosts, users = [], None, set(), set()
    section = None
    users_indent = None
    account_indent = None
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        indent = len(line) - len(line.lstrip(' '))
        key, sep, value = line.strip().partition(':')
        if not sep:
            return None
        value = value.strip().strip('"').strip("'")
        if indent == 0:
            hosts.add(key)
            section = key
            users_indent = account_indent = None
        elif section == 'github.com':
            if users_indent is not None and indent <= users_indent:
                users_indent = account_indent = None
            if users_indent is None:
                if key == 'oauth_token':
                    tokens.append(value)
                elif key == 'user':
                    if user is not None and user != value:
                        return None
                    user = value
                elif key == 'users':
                    if value:
                        return None
                    users_indent = indent
                elif key == 'git_protocol':
                    pass
                else:
                    return None
            else:
                if account_indent is None:
                    account_indent = indent
                if indent == account_indent:
                    users.add(key)
                    if value:
                        return None
                elif indent > account_indent:
                    if key == 'oauth_token':
                        tokens.append(value)
                    else:
                        return None
                else:
                    return None
    valid_token = bool(tokens) and len(set(tokens)) == 1 and bool(cred.GH_TOKEN.fullmatch(tokens[0]))
    tokens.clear()
    if (hosts != {'github.com'} or not isinstance(user, str) or not user
            or (users - {user}) or not valid_token):
        return None
    if user != c.GITHUB_USER and user.isascii() and user.casefold() == c.GITHUB_USER.casefold():
        return user
    return None


def derive_owner() -> dict:
    """{login, github_id} from GitHub's own answer for the owner's gh login. The login must be the kit's
    owner: setup never binds another account."""
    import om_admin_credential as cred
    from om_admin_exec import gh
    try:
        raw = cred.open_owned(GH_HOSTS, c.uidgid()[0])
    except (cred.Refused, OSError) as e:
        raise Skip('The owner\'s gh login could not be read (' + str(e)[:120] + '): gh auth login first.') from None
    try:
        token = cred.gh_token(raw)
    except cred.Refused as e:
        stored_login = _gh_hosts_case_mismatch(raw)
        raw = None
        if stored_login is not None:
            raise Skip(
                f'The gh login in hosts.yml is {stored_login}, not {c.GITHUB_USER} '
                f'(exact case required; update github_user in settings to {stored_login}).'
            ) from None
        raise Skip('The owner\'s gh login could not be read (' + str(e)[:120] + '): gh auth login first.') from None
    raw = None
    from om_admin_exec import opener
    try:
        # The executor's own opener: no proxy, and a redirect is refused, never followed with the token.
        status, _, value = gh(token, 'GET', '/user', open_=opener().open)
    except Exception as e:
        raise Skip('GitHub did not answer who the gh login is (' + type(e).__name__ + ').') from None
    token = None
    if status != 200 or not isinstance(value, dict) or type(value.get('id')) is not int:
        raise Skip('GitHub did not answer who the gh login is (HTTP ' + str(status) + ').')
    login = value.get('login')
    if login != c.GITHUB_USER:
        if isinstance(login, str) and login.casefold() == c.GITHUB_USER.casefold():
            raise Skip(
                f'The gh login is {login}, not {c.GITHUB_USER} '
                f'(exact case required; update github_user in settings to {login}).'
            )
        raise Skip(
            'The gh login is ' + str(login) + ', not ' + c.GITHUB_USER
            + '; setup binds only the configured GitHub account.'
        )
    return {'login': value['login'], 'github_id': value['id']}


def placement(credential, kind, path, fingerprint=None) -> dict:
    logical_id, purpose = DESCRIPTIONS[credential]
    entry = {'kind': kind, 'path': str(path), 'owner': c.OWNER, 'class': 'NATIVE_NONEXPORTABLE', 'purpose': purpose,
             'logical_id': logical_id, 'consumers': ['admin-executor']}
    if fingerprint:
        entry['fingerprint'] = fingerprint
    return entry


def same_placement(a, b) -> bool:
    return isinstance(a, dict) and all(a.get(k) == b.get(k) for k in PLACEMENT_KEYS)


# ---------- the plan ----------

def current_policy(registered) -> dict | None:
    """The policy file as written, or None when there is none. Setup is how a policy the release left
    unmigrated is finished, so here (alone) retired keys read as absent and setup's write removes them."""
    from om_admin_exec import StepError
    if not os.path.lexists(adm.POLICY):
        return None
    try:
        text, _ = _policy_text(adm.POLICY)
        data = _policy_json(text)
        if isinstance(data, dict):
            data = {k: v for k, v in data.items() if k not in adm.RETIRED_POLICY_KEYS}
        adm.validate_policy(data, registered)
    except (StepError, adm.Refusal) as e:
        raise ValueError(str(e) + ' Fix ' + str(adm.POLICY) + ' first; setup changes nothing.') from None
    return data


def current_catalog():
    import om_secrets as s
    try:
        return s.checked_catalog(s.protected_json(s.CONFIG))
    except FileNotFoundError:
        return None


def policy_item(name, have, derive) -> dict:
    try:
        want = derive()
    except Skip as e:
        return {'area': 'policy', 'item': name, 'state': 'set' if have else 'skipped', 'have': have, 'detail': str(e)}
    return {'area': 'policy', 'item': name, 'state': 'set' if have == want else 'kept' if have else 'would-set',
            'have': have, 'want': want}


def _verify_existing_gateway_key(have) -> None:
    """Verify an already-recorded gateway-key placement on disk (file, owner, mode 0600/0400, .pub fingerprint).

    Never reads or returns private key content; raises Skip with the reason on any missing or invalid part.
    """
    if not isinstance(have, dict) or have.get('kind') != 'ssh-key' or not isinstance(have.get('path'), str) or not have['path']:
        raise Skip('Enroll a dedicated gateway account and identity.')
    path = pathlib.Path(have['path'])
    parts = path.parts
    if parts[:len(HOME.parts)] != HOME.parts or '..' in parts or path.parent != HOME / '.ssh':
        raise Skip(str(path) + ' must be a dedicated key inside ~/.ssh.')
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for name in parts[1:-1]:
            nfd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = nfd
        ffd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        raise Skip(str(path) + ' does not exist.') from None
    except OSError as e:
        raise Skip(str(path) + ' cannot be opened without following a link (' + type(e).__name__ + ').') from None
    finally:
        os.close(fd)
    try:
        info = os.fstat(ffd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != c.uidgid()[0]
                or stat.S_IMODE(info.st_mode) not in (0o600, 0o400)
                or info.st_size == 0 or info.st_size > 65536):
            raise Skip(str(path) + ' must be a non-empty plain file owned by the owner with mode 0600 or 0400.')
    finally:
        os.close(ffd)
    fp = key_fingerprint(owner_text(pathlib.Path(str(path) + '.pub')))
    recorded_fp = have.get('fingerprint')
    if not isinstance(recorded_fp, str) or recorded_fp != fp:
        raise Skip(str(path) + '.pub fingerprint does not match the recorded gateway-key placement.')


def placement_item(credential, have, derive, *, verify_existing=None) -> dict:
    try:
        want = derive()
    except Skip as e:
        if verify_existing is not None and have:
            try:
                verify_existing(have)
            except Skip as verify_err:
                return {'area': 'placement', 'item': credential, 'state': 'skipped', 'have': have,
                        'detail': str(verify_err)}
            return {'area': 'placement', 'item': credential, 'state': 'set', 'have': have}
        return {'area': 'placement', 'item': credential, 'state': 'skipped', 'have': have, 'detail': str(e)}
    return {'area': 'placement', 'item': credential, 'state': 'set' if same_placement(have, want) else 'would-set',
            'have': have, 'want': want}


def plan(registered) -> dict:
    """Every item with its state: set, would-set, kept (the accepted value differs) or skipped (and why)."""
    policy = current_policy(registered) or {}
    try:
        edge, key_path = derive_edge()
        edge_error = None
    except Skip as e:
        edge, key_path, edge_error = None, None, e

    def derived_edge():
        if edge_error:
            raise edge_error
        return edge

    def catalog_placement(credential, kind, path, fingerprint=None):
        if credential == 'gateway-key' and edge_error:
            raise edge_error
        if catalog is None:
            raise Skip('There is no secrets catalog yet: sudo omctl secrets configure FILE apply (docs/secure/SECRETS.md).')
        return placement(credential, kind, path, fingerprint() if fingerprint else None)

    catalog = current_catalog()
    have = (catalog or {}).get('native_placements') or {}
    items = [policy_item('owner', policy.get('owner'), derive_owner),
             policy_item('edge', policy.get('edge'), derived_edge),
             placement_item('github-native', have.get('github-native'),
                            lambda: catalog_placement('github-native', 'gh-hosts', GH_HOSTS)),
             placement_item('gateway-key', have.get('gateway-key'), lambda: catalog_placement(
                 'gateway-key', 'ssh-key', key_path,
                 lambda: key_fingerprint(owner_text(pathlib.Path(str(key_path) + '.pub')))),
                 verify_existing=_verify_existing_gateway_key)]
    return {'items': items, 'policy_exists': os.path.lexists(adm.POLICY), 'gh_login': os.path.lexists(GH_HOSTS)}


# ---------- apply ----------

def write_policy(items, registered) -> bool:
    """Fill the absent keys under the policy lock, re-read inside it; True when the file changed."""
    import om_admin_store as st
    fill = {i['item']: i['want'] for i in items if i['area'] == 'policy' and i['state'] == 'would-set'}
    with adm.policy_lock():
        data = current_policy(registered)
        created = data is None
        data = dict(data or {'schema_version': 1})
        fill = {k: v for k, v in fill.items() if not data.get(k)}
        if not fill and not created:
            return False
        data.update(fill)
        adm.validate_policy(data, registered)
        mode = stat.S_IMODE(os.lstat(adm.POLICY).st_mode) if not created else 0o644
        st.write_atomic(adm.POLICY, (json.dumps(data, indent=2) + '\n').encode(), mode=mode)
        if current_policy(registered) != data:
            raise ValueError(str(adm.POLICY) + ' did not read back as written.')
    return True


def write_placements(items) -> bool:
    import om_secrets as s
    import om_secrets_setup as setup
    wanted = {i['item']: i['want'] for i in items if i['area'] == 'placement' and i['state'] == 'would-set'}
    if not wanted:
        return False
    catalog = copy.deepcopy(current_catalog())
    # Placements need schema 3 or later; a schema 4 catalog (a Password Manager binding) stays 4.
    catalog['schema_version'] = max(catalog.get('schema_version', 3), 3)
    now = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    placements = catalog.setdefault('native_placements', {})
    for credential, entry in wanted.items():
        placements[credential] = dict(entry, source_observed_utc=now)
    try:
        bootstrap = s.protected_json(s.BOOTSTRAP, private=True)
    except FileNotFoundError:
        raise ValueError('The secrets catalog has no bootstrap beside it; finish sudo omctl secrets configure '
                         'first.') from None
    setup.transact({'catalog': catalog, 'bootstrap': bootstrap}, apply=True)
    return True


# ---------- the command ----------

LABEL = {'set': 'already set', 'would-set': 'would set', 'written': 'written', 'kept': 'kept', 'skipped': 'skipped'}
#: How to take the value this machine gives instead of the accepted one.
TAKE = {'owner': 'remove owner from the policy and run setup again (a different account is a trust change)',
        'edge': 'remove edge from the policy and run setup again'}


def describe(item, value) -> str:
    if not value:
        return '-'
    if item == 'edge':
        return (value['user'] + '@' + value['address'] + ', host key '
                + key_fingerprint(value['host_key'], 'The policy\'s edge host_key'))
    if item == 'owner':
        return value['login'] + ' (GitHub id ' + str(value['github_id']) + ')'
    where = value['path'].replace(str(HOME), '~', 1)
    return where + (' (' + value['fingerprint'] + ')' if value.get('fingerprint') else '')


def line(i, applied) -> str:
    state = 'written' if applied and i['state'] == 'would-set' else i['state']
    if state == 'skipped':
        text = i['detail']
    elif state == 'kept':
        text = describe(i['item'], i['have']) + '; this machine says ' + describe(i['item'], i['want']) + '. To take it, ' \
            + TAKE[i['item']] + '.'
    else:
        text = describe(i['item'], i.get('want') or i.get('have'))
    return '  ' + i['item'].ljust(14) + LABEL[state].ljust(13) + text


def render(model, applied=False) -> str:
    lines = ['OS ADMINISTRATOR SETUP' + ('' if applied else ' PLAN'), '']
    for area, title in (('policy', 'Policy  ' + str(adm.POLICY)), ('placement', 'Native placements  (secrets catalog)')):
        lines += [title] + [line(i, applied) for i in model['items'] if i['area'] == area] + ['']
    if not model['gh_login']:
        lines.append('Note: the owner has no gh login yet (gh auth login); GitHub rows fail until there is one.')
    return '\n'.join(lines).rstrip()


def store():
    import om_admin_store as st
    return st.Store()


def bring_up(by) -> dict:
    """The phased bring-up, once: nothing when the store already records setup."""
    import om_admin_activate as act
    activation = act.Activation(store())
    try:
        return activation.activate(by=by)
    except act.ActivationError as e:
        raise ValueError(str(e)) from None



def run(do_apply, registered=None, *, by='owner-ssh') -> int:
    from omctl.style import echo
    registered = c.config()['repos'] if registered is None else registered
    s = store()
    repair = s.control_repair()
    if repair and repair.get('fresh'):
        if not do_apply:
            echo('Incomplete fresh store. Finish it with ' + adm.OWNER_HINT + ' setup apply.')
            return 0
        s.init()
    elif repair:
        if not do_apply:
            echo(f"Control state repair ({repair['reason']}). Would write mode=stopped, epoch {repair['epoch']}."
                 + (f" The bad file will be kept at {repair['diagnostic']}." if repair.get('diagnostic') else
                    ' Broken bytes will be preserved.' if repair['preserve'] else '')
                 + '\nTo repair and write it, run ' + adm.OWNER_HINT + ' setup apply.')
            return 0
        repaired = s.control_repair(by=by)
        if repaired and not repaired.get('fresh'):
            echo(f"Control state repaired (mode: stopped, epoch {repaired['epoch']})."
                 + (f" Kept the bad file at {repaired['diagnostic']}." if repaired.get('diagnostic') else '')
                 + '\nInspect with ' + adm.OWNER_HINT + ' status and resume explicitly with ' + adm.OWNER_HINT + ' resume apply.')
        else:
            echo('Control state changed. Inspect with ' + adm.OWNER_HINT + ' setup.')
        return 0
    if do_apply:
        # Always first, so a release's unfinished migration (a 3.x machine, a unit that did not enable)
        # is retried even when nothing else is left to set.
        for line in migrate(registered):
            if line.startswith('warning: '):
                echo('  ' + line)
    model = plan(registered)
    pending = [i for i in model['items'] if i['state'] == 'would-set']
    owner = next(i for i in model['items'] if i['item'] == 'owner')
    ready = bool(s.state().get('setup')) and owner['state'] in ('set', 'kept')
    if not pending and model['policy_exists'] and ready:
        echo(render(model) + '\n\nNothing to change.')
        return 0
    if not do_apply:
        echo(render(model) + ('' if ready else '\n\nThen the bring-up: relay custody of the bot token, Hermes in relay '
                              'mode, the executor sockets, the boundary probe and monitoring.')
             + '\n\nTo write it: ' + adm.OWNER_HINT + ' setup apply')
        return 0
    write_policy(model['items'], registered)
    write_placements(model['items'])
    if owner['state'] == 'skipped':
        # Without the owner's GitHub identity no instruction can be verified: never report this as set up.
        echo(render(model, applied=True) + '\n\nNot set up: the owner\'s GitHub account could not be bound ('
             + str(owner.get('detail', ''))[:200] + '). Fix that, then run ' + adm.OWNER_HINT + ' setup apply again.')
        return 3
    state = s.state()
    if not state.get('setup'):
        if state['mode'] == 'stopped' and any(
                isinstance(row, dict) and row.get('from') == 'repaired' and row.get('to') == 'stopped'
                for row in state.get('history', [])):
            echo('Control state was repaired and administration remains stopped. Run '
                 + adm.OWNER_HINT + ' resume apply before bringing it up.')
            return 3
        bring_up(by)
    echo(render(model, applied=True) + '\n\n✓ Set up. Ask OM Hermes for what you need; /os_stop stops administration.')
    return 0


# ---------- the 4.0.0 migration (the release runs it; idempotent) ----------

def migrate(registered=None) -> list[str]:
    """Turn a 3.x administrator into the owner-agent one, in place: the store's activation recorded as
    setup and observe-only as stopped (3.x operations still waiting end), Hermes's per-project lists and
    the relay's card record gone, per-capability credential lists out of the catalog, retired policy
    keys out and the owner bound; since 5.0.1 also activation's own units enabled again. Nothing is reinstalled; the bot, chat, memory, logins and operation
    history stay.

    Each step stands alone, local ones first, and is idempotent: one that fails is reported as a
    'warning: …' entry and the rest still run; running it again (the next release, or host admin setup
    apply) finishes the job; a release refuses to install while a retired key remains (retired_keys).
    Returns what changed."""
    registered = c.config()['repos'] if registered is None else registered
    changed = []
    for name, step in (('store', migrate_store), ('hermes settings', migrate_hermes_settings),
                       ('relay cards', migrate_relay_cards), ('catalog', migrate_catalog),
                       ('policy', lambda: migrate_policy(registered)),
                       ('administration units', migrate_admin_units)):
        try:
            changed += step()
        except Exception as e:       # one step's problem never stops the others or the release
            from om_redact import sanitize
            changed.append('warning: ' + name + ': ' + type(e).__name__ + ': ' + sanitize(str(e))[0][:200])
    return changed


ADMIN_UNIT_DIR = pathlib.Path('/etc/systemd/system')
# What om_admin_activate's phases enable: started now, except reconcile, which runs at boot, and the monitor
# timer while monitoring is active. Only deactivation disables these; /os_stop is a store mode. The secrets
# sockets belong to vault configure; this never enables them (om_release.migrate_password_manager re-enables
# the relay socket only while the broker socket is enabled).
ADMIN_UNITS_NOW = ('om-telegram-relay.service', 'om-gov-admission.socket', 'om-gov-credential.socket',
                   'om-owner-requests.socket', 'om-hermes-env.path')
ADMIN_UNITS_AT_BOOT = ('om-gov-reconcile.service',)
MONITOR_TIMER = 'om-monitor.timer'
# The Hermes broker socket follows Hermes: host hermes stop disables both, so it is enabled only while
# om-hermes.service is.
HERMES_SERVICE = 'om-hermes.service'
HERMES_BROKER_SOCKET = 'om-hermes-broker.socket'


def admin_systemctl(*args):
    return c.capture(['systemctl', *args])


def migrate_admin_units(*, unit_dir=None, systemctl=None, state_store=None):
    """Re-enable a set-up administration's units after installed units and daemon-reload.

    The 5.0.0 cutover disabled every om-* unit and nothing turned these back on: typed operations then
    failed at systemd's CREDENTIALS step and the relay sockets were gone after a reboot. A set-up store
    means activation's own units belong enabled (the monitor timer only while monitoring is active, the
    Hermes broker socket only while om-hermes.service is enabled). Units another lifecycle turned off stay
    off: a stopped Hermes keeps its broker socket disabled, and the secrets sockets are vault configure's.
    Stopped administration remains stopped: the mode lives in the store, and this grants no effect
    authority. Returns the units it enabled."""
    s = state_store or store()
    if not s.state_path.exists() or not s.state().get('setup'):
        return []
    state = s.state()
    directory = ADMIN_UNIT_DIR if unit_dir is None else pathlib.Path(unit_dir)
    wanted = [(unit, True) for unit in ADMIN_UNITS_NOW] + [(unit, False) for unit in ADMIN_UNITS_AT_BOOT]
    if (state.get('monitoring') or {}).get('state') == 'active':
        wanted.append((MONITOR_TIMER, True))
    run = systemctl or admin_systemctl

    def check_installed():
        missing = [unit for unit, _ in wanted if not (directory / unit).is_file()]
        if missing:
            raise ValueError('Install and daemon-reload ' + ', '.join(missing)
                             + ' before enabling the administration units.')
    check_installed()
    if run('is-enabled', '--quiet', HERMES_SERVICE)[0] == 0:
        wanted.append((HERMES_BROKER_SOCKET, True))
        check_installed()
    changed = []
    for unit, now in wanted:
        enabled, _ = run('is-enabled', '--quiet', unit)
        active = run('is-active', '--quiet', unit)[0] if now else 0
        if enabled == 0 and active == 0:
            continue
        rc, _ = run('enable', '--now', unit) if now else run('enable', unit)
        if rc:
            raise ValueError('Could not enable ' + unit + '; retry with sudo omctl host admin setup apply, '
                             'or sudo systemctl ' + ('enable --now ' if now else 'enable ') + unit + '.')
        changed.append(unit)
    return changed


def retired_keys() -> list[str]:
    """Which root-owned files still hold a 3.x key the migration removes; readers no longer accept them."""
    import om_hermes_paths as hp
    import om_secrets
    found = []
    for path, test in ((adm.POLICY, lambda d: [k for k in adm.RETIRED_POLICY_KEYS if k in d]),
                       (hp.SETTINGS, lambda d: [k for k in ('edit_projects', 'handoff_projects') if k in d]),
                       (om_secrets.CONFIG, lambda d: [g + '.' + k for g, k in (('native_placements', 'admitted_capabilities'),
                                                                                ('aliases', 'capabilities'))
                                                      if isinstance(d.get(g), dict) and any(
                                                          isinstance(e, dict) and k in e for e in d[g].values())])):
        try:
            # The catalog through its own protected reader (owner and mode checked), as migrate_catalog reads it.
            data = om_secrets.protected_json(path) if path == om_secrets.CONFIG else json.loads(pathlib.Path(path).read_text())
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as e:
            found.append(str(path) + ' (unreadable: ' + type(e).__name__ + ')')
            continue
        keys = test(data) if isinstance(data, dict) else []
        if keys:
            found.append(str(path) + ': ' + ', '.join(keys))
    return found


def migrate_store() -> list[str]:
    import om_admin_store as st
    changed = []
    s = store()
    if not s.state_path.exists():
        return changed

    def mutate(state):
        if state.get('activation') and not state.get('setup'):
            state['setup'] = {k: v for k, v in state['activation'].items() if k != 'gate_review'}
            changed.append('store setup')
        if 'activation' in state:
            state.pop('activation')
            changed.append('store activation key removed')
        if state.get('mode') not in st.MODES:
            # Recorded like any stop, so a resume must come from the owner after this moment.
            state.setdefault('history', []).append({'at': c.iso_now().isoformat(), 'field': 'mode',
                                                    'from': state.get('mode'), 'to': 'stopped',
                                                    'by': '4.0.0 migration', 'reason': '3.x ' + str(state.get('mode')),
                                                    'epoch': state.get('epoch', 0) + 1})
            state['mode'] = 'stopped'
            state['epoch'] = state.get('epoch', 0) + 1
            changed.append('store mode')
    if s.update_state_if_changed(mutate) and not changed:
        changed.append('store rewritten')
    ended = {'awaiting-approval': ('expired', 'its approval card was retired in 4.0.0'),
             'approved': ('interrupted', 'approved under 3.x but never started; ask again')}
    for op in s.list(states=set(ended)):
        state, why = ended[op['state']]
        try:
            s.update(op['id'], lambda o, state=state, why=why: o.update(state=state, verdict=why)
                     if o['state'] in ended else None)
            changed.append('ended ' + op['id'])
        except st.StoreError:
            continue
    return changed


ADMISSION_SOCKET = pathlib.Path('/run/om-admin/admission.sock')


def migrate_relay_cards() -> list[str]:
    import om_telegram_relay as relay
    cards = relay.STATE / 'cards.json'
    if cards.exists():
        cards.unlink()
        return ['relay cards']
    return []


def migrate_policy(registered) -> list[str]:
    """Retired keys out; the owner bound from GitHub's answer for the owner's gh login. When GitHub cannot
    say now, the rest is still written and a warning names the owner's step."""
    import om_admin_store as st
    if not os.path.lexists(adm.POLICY):
        return []
    changed, why = [], None
    with adm.policy_lock():
        data = json.loads(adm.POLICY.read_text())
        if not isinstance(data, dict):
            raise ValueError(str(adm.POLICY) + ' does not hold a JSON object')
        fixed = {k: v for k, v in data.items() if k not in adm.RETIRED_POLICY_KEYS}
        if not fixed.get('owner'):
            try:
                fixed['owner'] = derive_owner()
            except Skip as e:
                fixed.pop('owner', None)
                why = str(e)
        if fixed != data:
            adm.validate_policy(fixed, registered)
            st.write_atomic(adm.POLICY, (json.dumps(fixed, indent=2) + '\n').encode(),
                            mode=stat.S_IMODE(os.lstat(adm.POLICY).st_mode))
            changed.append('policy')
    if why is not None:
        changed.append('warning: policy: the owner\'s GitHub id is not bound yet (' + why[:160] + '); '
                       + adm.OWNER_HINT + ' setup apply binds it')
    return changed


def migrate_catalog() -> list[str]:
    import om_secrets as s
    import om_secrets_setup as setup
    try:
        raw = s.protected_json(s.CONFIG)
    except FileNotFoundError:
        return []
    if not isinstance(raw, dict):
        return []
    fixed = copy.deepcopy(raw)
    for entry in (fixed.get('native_placements') or {}).values():
        if isinstance(entry, dict):
            entry.pop('admitted_capabilities', None)
    for profile in (fixed.get('aliases') or {}).values():
        if isinstance(profile, dict):
            profile.pop('capabilities', None)
    if fixed == raw:
        return []
    try:
        bootstrap = s.protected_json(s.BOOTSTRAP, private=True)
    except FileNotFoundError:
        return []
    setup.transact({'catalog': fixed, 'bootstrap': bootstrap}, apply=True)
    return ['catalog']


def migrate_hermes_settings() -> list[str]:
    import om_hermes_paths as hp
    try:
        data = json.loads(hp.SETTINGS.read_text())
    except (OSError, ValueError):
        return []
    retired = [k for k in ('edit_projects', 'handoff_projects') if k in data]
    if not retired:
        return []
    for k in retired:
        data.pop(k)
    import om_admin_store as st
    st.write_atomic(hp.SETTINGS, (json.dumps(data, indent=2) + '\n').encode(),
                    mode=stat.S_IMODE(os.lstat(hp.SETTINGS).st_mode))
    return ['hermes settings']


# A release runner can already have imported either generation.

