"""Single table of user-defined OS settings: schema, validation, loader and example renderer."""
from __future__ import annotations

import dataclasses, errno, functools, ipaddress, json, os, pathlib, pwd, re, stat, sys, tomllib, zoneinfo
from typing import Any

SETTINGS_PATH = pathlib.Path('/etc/om/settings.toml')
BROWSER_SETTINGS_PATH = pathlib.Path('/etc/om/browser.json')
SECRETS_CATALOG_PATH = pathlib.Path('/etc/om/secrets/catalog.json')
PREVIEW_REG_PATH = pathlib.Path('/var/lib/om-preview-local')
EXAMPLE_PATH = pathlib.Path(__file__).resolve().parents[2] / 'settings.example.toml'
MAX_BYTES = 64 * 1024

INVENTED_VALUES = (
    'forge', 'example.com', 'dev.example.com', '192.0.2.66', '192.0.2.63', '192.0.2.65',
    '198.51.100.53', 'laptop-1', 'laptop-2', 'alex@example.com', '000000000001',
    '000000000002', 'com.example.metaapp', 'j3w1/private-state',
)

_UNSET = object()
_LABEL = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
_FIXED_VAULT_DOMAINS = ('j3w1', 'providers', 'infrastructure-runtime', 'historical-exposure-review')
_RESERVED_VAULT_DOMAINS = ('owner-recovery', 'password-manager')
_FQDN = rf'(?:{_LABEL}\.)+[a-z]{{2,63}}'
_USER = r'[a-z_][a-z0-9_-]{0,31}'
_GH = r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?'
_REPO = r'[A-Za-z0-9][A-Za-z0-9._-]{0,79}'
_P = {
    'owner': r'[A-Za-z0-9._-]{1,32}', 'user': _USER, 'label': _LABEL, 'fqdn': _FQDN,
    'locale': r'[a-z]{2}_[A-Z]{2}\.UTF-8', 'keymap': r'[a-z0-9_-]{1,32}', 'github': _GH,
    'repo': _REPO, 'ws': rf'(?ai:{_LABEL})',
    'tz': r'[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+){0,2}',
    'login': r'[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9.-]+\.[A-Za-z]{2,63}|[A-Za-z0-9][A-Za-z0-9-]{0,62})',
    'ed25519': r'ssh-ed25519 [A-Za-z0-9+/]{68}', 'tg': r'[1-9][0-9]{0,19}',
    'backup_repo': rf'{_GH}/{_REPO}', 'age': r'age1[0-9a-z]{58}',
    'branch': r'[A-Za-z0-9][A-Za-z0-9._/-]{0,127}',
}


class SettingsError(ValueError):
    """Raised when a settings file is missing (when required), unsafe, unreadable or invalid."""

    def __init__(self, message: str, errors: tuple[str, ...] = ()):
        self.errors = errors or (message,)
        super().__init__(message)


@dataclasses.dataclass(frozen=True)
class Setting:
    section: str
    key: str
    kind: str       # text | name | address | path | choice | bool | number | list
    comment: str
    default: Any
    form: str = ''
    pattern: str = ''
    allow_empty: bool = False
    choices: tuple[str, ...] = ()
    minimum: int | None = None
    maximum: int | None = None
    fixed: bool = False
    core: bool = False
    # Temporary step-1 fallback for fields whose current om_core.py value differs from the example; step 2 removes it.
    fallback: Any = _UNSET

    @property
    def full_key(self) -> str:
        return f'{self.section}.{self.key}' if self.section else self.key


_INACTIVE = ' No effect yet. Existing /etc/om/*.json files remain authoritative in this version.'
S = Setting
SETTINGS: tuple[Setting, ...] = (
    S('', 'owner_name', 'name', 'What agents call you. Choose this before the first use. Changing it later does not lose data, but older board steps, waiting notes and open jobs under the old name are no longer recognised as yours.', 'alex', '1-32 letters, digits, ., _, -', _P['owner'], fallback='j3w1'),
    S('', 'linux_user', 'name', 'Your Linux account on this machine (fixed at install).', 'alex', 'POSIX account name', _P['user'], fixed=True, core=True, fallback='j3w1'),
    S('', 'home', 'path', 'Your home folder (fixed at install).', '/home/alex', 'absolute path', fixed=True, core=True, fallback='/home/j3w1'),
    S('', 'machine_name', 'name', 'Hostname of this machine on the network and Tailscale.', 'forge', 'DNS label', _P['label'], core=True),
    S('', 'time_zone', 'text', 'IANA time zone for what people and agents see only. Never changes the system clock or timers.', 'UTC', 'IANA time zone', _P['tz'], fallback='Asia/Shanghai'),
    S('', 'locale', 'text', 'System language locale.', 'en_US.UTF-8', 'UTF-8 locale', _P['locale']),
    S('', 'keyboard', 'name', 'Console keyboard layout.', 'us', 'console keymap', _P['keymap']),
    S('', 'domain', 'address', 'Base domain name for this deployment.', 'example.com', 'domain name', _P['fqdn'], core=True),
    S('', 'web_address', 'address', 'The address where you open OS in your browser (Tailscale only, empty when unused).', 'dev.example.com', 'domain name or empty', _P['fqdn'], allow_empty=True, core=True),
    S('', 'github_user', 'name', 'Your GitHub username for repository ownership and releases. Choose this before the first use. Changing it later does not lose data, but older board steps, waiting notes and open jobs under the old name are no longer recognised as yours; also sign in again and run the admin setup.', 'alex', 'GitHub username', _P['github'], fallback='j3w1'),
    S('', 'projects', 'list', 'Repository names managed on this machine.', (), 'list of repository names', _P['repo']),
    S('', 'workstations', 'list', 'Client computer names for inventory display.', ('laptop-1', 'laptop-2'), 'list of workstation names', _P['ws'], core=True),
    S('', 'dev_vcpu', 'number', 'Virtual CPU count of this machine.', 24, 'integer 1..256', minimum=1, maximum=256, core=True),
    S('', 'dev_lan', 'address', 'Private LAN IPv4 address of this machine.', '192.0.2.66', 'IPv4 address', core=True),
    S('', 'esxi_lan', 'address', 'Optional hypervisor management LAN IPv4 address (empty when unused).', '192.0.2.65', 'IPv4 address or empty', allow_empty=True, core=True),
    S('', 'public_ipv4', 'address', 'Optional public IPv4 address (empty without a gateway).', '198.51.100.53', 'IPv4 address or empty', allow_empty=True, core=True),
    S('tailscale', 'login', 'text', 'Tailscale login for the web UI. Step 2a reads owner_login from /etc/om/browser-ui.json.' + _INACTIVE, 'alex@example.com', 'email, name@provider or empty', _P['login'], allow_empty=True),
    S('preview', 'address', 'address', 'Base domain where public previews appear.', 'dev.example.com', 'domain name', _P['fqdn'], core=True),
    S('gateway', 'enabled', 'bool', 'This version requires the ce-edge gateway for deployment.', False, 'true or false', fallback=True),
    S('gateway', 'host', 'name', 'Hostname of the optional ce-edge gateway machine.', 'ce-edge', 'DNS label or empty', _P['label'], allow_empty=True, core=True),
    S('gateway', 'lan', 'address', 'Private LAN IPv4 address of the ce-edge gateway.', '192.0.2.63', 'IPv4 address or empty', allow_empty=True, core=True),
    S('gateway', 'ssh_user', 'name', 'SSH login name on the ce-edge gateway.', '', 'POSIX account name or empty', _P['user'], allow_empty=True),
    S('gateway', 'ssh_host_key', 'text', 'Pinned ssh-ed25519 host public key of the ce-edge gateway.', '', 'ssh-ed25519 public key or empty', _P['ed25519'], allow_empty=True),
    S('telegram', 'enabled', 'bool', 'Enable Telegram cards and notifications.' + _INACTIVE, False, 'true or false'),
    S('telegram', 'owner_id', 'text', 'Numeric Telegram user ID allowed to interact with the bot.' + _INACTIVE, '', 'positive integer string or empty', _P['tg'], allow_empty=True),
    S('telegram', 'digest_job', 'text', 'Active Hermes digest job ID (12 hex characters; empty disables digest handling).', '', '12 lowercase hex characters or empty', r'[0-9a-f]{12}', allow_empty=True),
    S('telegram', 'previous_digest_job', 'text', 'Previous Hermes digest job ID (12 hex characters; empty when none).', '', '12 lowercase hex characters or empty', r'[0-9a-f]{12}', allow_empty=True),
    S('phone', 'enabled', 'bool', 'Enable the socket-activated Android test phone container.', False, 'true or false'),
    S('om_browser', 'enabled', 'bool', 'Enable the built-in OM Browser service.', True, 'true or false'),
    S('backups', 'enabled', 'bool', 'Enable encrypted state backups.' + _INACTIVE, False, 'true or false'),
    S('backups', 'repo', 'text', 'Private GitHub repository (owner/repo) for encrypted backups.' + _INACTIVE, '', 'owner/repo or empty', _P['backup_repo'], allow_empty=True),
    S('backups', 'branch', 'name', 'Git branch used for encrypted backups.' + _INACTIVE, 'main', 'git branch name', _P['branch']),
    S('backups', 'age_recipient', 'text', 'Public age recipient (age1...) for encrypting backups.' + _INACTIVE, '', 'age1 public key or empty', _P['age'], allow_empty=True),
    S('passwords', 'enabled', 'bool', 'Enable the password manager broker.' + _INACTIVE, False, 'true or false'),
    S('passwords', 'environment', 'choice', 'Password manager environment.' + _INACTIVE, 'prod', 'prod, staging or dev', choices=('prod', 'staging', 'dev')),
    S('secrets', 'main_project', 'name', 'Ordinary vault project name. Must match the existing secrets catalog.',
      'example', 'lowercase label up to 63 characters', _LABEL),
    S('accounts', 'doctl_context', 'name', 'DigitalOcean CLI sign-in context.',
      'example', 'lowercase label up to 63 characters', _LABEL),
    S('disk', 'home_device', 'path', 'Dedicated /home block device path, e.g. /dev/sdb (fixed at install; empty when not separate).', '', 'absolute block device path or empty', allow_empty=True, fixed=True),
    S('disk', 'swap', 'bool', 'Whether swap is enabled (fixed at install; OS requires false).', False, 'false', fixed=True),
)

_SECTIONS: tuple[str, ...] = tuple(dict.fromkeys(s.section for s in SETTINGS if s.section))
_BY_SECTION: dict[str, dict[str, Setting]] = {'': {}}
for _s in SETTINGS:
    _BY_SECTION.setdefault(_s.section, {})[_s.key] = _s


def _is_ipv4(value: str) -> bool:
    try:
        ipaddress.IPv4Address(value)
        return True
    except ValueError:
        return False


def _is_abs_path(value: str) -> bool:
    if not value.startswith('/') or any(ch.isspace() or ch == '\x00' for ch in value):
        return False
    parts = pathlib.PurePosixPath(value).parts
    return '..' not in parts and len(parts) >= 2


def _is_valid_branch(value: str) -> bool:
    if value == 'HEAD' or '..' in value or '//' in value or '@{' in value or value.endswith(('/', '.')):
        return False
    return all(part and not part.startswith('.') and not part.endswith(('.', '.lock')) for part in value.split('/'))


def _check_value(spec: Setting, value: Any) -> str | None:
    key = spec.full_key
    if spec.kind == 'bool':
        if type(value) is not bool:
            return f'{key}: expected boolean (true or false)'
        return f'{key}: OS requires swap to be false' if key == 'disk.swap' and value is not False else None
    if spec.kind == 'number':
        if type(value) is not int:
            return f'{key}: expected integer ({spec.form})'
        if spec.minimum is not None and value < spec.minimum:
            return f'{key}: must be >= {spec.minimum}'
        if spec.maximum is not None and value > spec.maximum:
            return f'{key}: must be <= {spec.maximum}'
        return None
    if spec.kind == 'list':
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            return f'{key}: expected list of strings ({spec.form})'
        if len(set(value)) != len(value):
            return f'{key}: contains duplicate entries, remove repeated names'
        bad = next((item for item in value if not re.fullmatch(spec.pattern, item)), None)
        return f'{key}: invalid entry, use a {spec.form}' if bad is not None else None
    if not isinstance(value, str):
        return f'{key}: expected string ({spec.form})'
    if not value:
        return None if spec.allow_empty else f'{key}: must not be empty, use {spec.form}'
    if spec.kind == 'choice':
        return None if value in spec.choices else f'{key}: must be one of {", ".join(spec.choices)}'
    if spec.kind == 'path':
        if not _is_abs_path(value):
            return f'{key}: must be an absolute path without ".." or whitespace'
        if key == 'home':
            if value == '/root':
                return f'{key}: must not be /root, use the account home directory'
            if ':' in value:
                return f'{key}: must not contain ":", use the account home directory'
        return None
    if spec.kind == 'address' and not spec.pattern:
        return None if _is_ipv4(value) else f'{key}: must be a valid IPv4 address'
    if spec.pattern and not re.fullmatch(spec.pattern, value):
        return f'{key}: invalid form, use {spec.form}'
    if key == 'linux_user' and value == 'root':
        return f'{key}: must not be root, choose a non-root account'
    if spec.pattern == _FQDN and len(value) > 253:
        return f'{key}: domain name exceeds 253 characters, use a shorter name'
    if key == 'preview.address' and len(value) > 189:
        return f'{key}: preview domain must leave room for a 63-character label and dot (max 189 characters)'
    if key == 'time_zone':
        try:
            zoneinfo.ZoneInfo(value)
        except zoneinfo.ZoneInfoNotFoundError:
            return f'{key}: unknown IANA time zone, choose a name from the system zone database'
    if key == 'backups.branch' and not _is_valid_branch(value):
        return f'{key}: invalid git branch name, use a valid branch such as main'
    return None


def vault_domains(data: dict[str, Any]) -> tuple[str, ...]:
    return (data['secrets']['main_project'], *_FIXED_VAULT_DOMAINS)


def _catalog_domains() -> frozenset[str] | None:
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise SettingsError('Duplicate catalog key.')
        return result

    try:
        catalog = protected_json_file(SECRETS_CATALOG_PATH, private=False, refusal=SettingsError, unique=unique)
    except FileNotFoundError:
        return None
    domains = catalog.get('domains') if isinstance(catalog, dict) else None
    return frozenset(domains) if isinstance(domains, dict) else frozenset()


def _open_previews() -> list[str]:
    """Read local preview hostnames fail-closed from PREVIEW_REG_PATH (no symlinks, bounded reads)."""
    def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in pairs:
            if key in out:
                raise ValueError('duplicate preview record key')
            out[key] = value
        return out

    def _reject_constant(token: str) -> Any:
        raise ValueError(f'nonstandard JSON constant: {token}')

    dir_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY | getattr(os, 'O_CLOEXEC', 0)
    try:
        dir_fd = os.open(PREVIEW_REG_PATH, dir_flags)
    except FileNotFoundError:
        return []
    hosts: list[str] = []
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, 'O_CLOEXEC', 0)
    try:
        for entry in sorted(os.listdir(dir_fd)):
            if not entry.endswith('.json'):
                continue
            fd = os.open(entry, file_flags, dir_fd=dir_fd)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
                    raise ValueError('invalid preview record')
                chunks = bytearray()
                while len(chunks) <= MAX_BYTES and (part := os.read(fd, MAX_BYTES + 1 - len(chunks))):
                    chunks.extend(part)
                if len(chunks) > MAX_BYTES:
                    raise ValueError('oversized preview record')
            finally:
                os.close(fd)
            doc = json.loads(
                chunks.decode('utf-8'),
                object_pairs_hook=_unique_object,
                parse_constant=_reject_constant,
            )
            host = doc.get('hostname') if isinstance(doc, dict) else None
            if not isinstance(host, str) or not host or len(host) > 253 or not re.fullmatch(_FQDN, host):
                raise ValueError('invalid preview hostname')
            hosts.append(host)
    finally:
        os.close(dir_fd)
    return sorted(set(hosts))


def _default_machine() -> dict[str, Any]:
    def user_info(user: str) -> tuple[int, str] | None:
        try:
            entry = pwd.getpwnam(user)
            return entry.pw_uid, entry.pw_dir
        except KeyError:
            return None

    def active_swaps() -> list[str] | None:
        try:
            lines = pathlib.Path('/proc/swaps').read_text(encoding='utf-8').splitlines()
        except OSError:
            return None
        return [l.split()[0] for l in lines[1:] if l.strip()]

    def home_stat(path: str) -> os.stat_result | None:
        try:
            return os.lstat(path)
        except OSError:
            return None

    def is_block(path: str) -> bool:
        try:
            return stat.S_ISBLK(os.stat(path).st_mode)
        except OSError:
            return False

    def dev_visible() -> bool:
        try:
            with os.scandir('/dev/block') as entries:
                return any(True for _ in entries)
        except OSError:
            return False

    return {
        'user_info': user_info,
        'home_stat': home_stat,
        'is_dir': lambda p: pathlib.Path(p).is_dir(),
        'is_block': is_block,
        'dev_visible': dev_visible,
        'active_swaps': active_swaps,
        'catalog_domains': _catalog_domains,
        'open_previews': _open_previews,
    }


def _check_step1_compatibility(data: dict[str, Any]) -> list[str]:
    """Keep owner identity and gateway availability fixed until step 2b."""
    built_in = fallback_values()
    errors: list[str] = []
    for key in ('owner_name', 'linux_user', 'home', 'github_user'):
        spec = _BY_SECTION[''][key]
        if data[key] != built_in[key]:
            errors.append(f'{spec.full_key} differs from the built-in value; this version cannot use it yet.')
    if not data['gateway']['enabled']:
        errors.append('gateway.enabled differs from the built-in value; this version cannot use it yet.')
    return errors


def _check_account(data: dict[str, Any], info: tuple[int, str] | None) -> list[str]:
    errors = _check_step1_compatibility(data)
    if info is None:
        errors.append('linux_user: account does not exist on this machine, create the account first')
    else:
        uid, actual_home = info
        if uid == 0:
            errors.append('linux_user: account has UID 0, choose a non-root account')
        if actual_home != data['home']:
            errors.append('home: path does not match the account, set home to the Linux account home directory')
    return errors


def _check_machine(data: dict[str, Any], machine: dict[str, Any]) -> list[str]:
    info = machine['user_info'](data['linux_user'])
    errors = _check_account(data, info)
    user_uid = info[0] if info is not None else None
    home = data['home']
    missing = ('home: directory for linux_user does not exist on this machine, '
               'create it or set home to an existing directory')
    if 'home_stat' in machine:
        st = machine['home_stat'](home)
        if st is None:
            errors.append(missing)
        elif stat.S_ISLNK(st.st_mode):
            errors.append('home: must be a real directory (symlink found), replace the symlink or set home to its target')
        elif not stat.S_ISDIR(st.st_mode):
            errors.append(missing)
        elif user_uid is not None and st.st_uid != user_uid:
            errors.append(f'home: owned by uid {st.st_uid} instead of linux_user (uid {user_uid}), '
                          'fix ownership with chown or set home to a directory owned by linux_user')
    elif not machine['is_dir'](home):
        errors.append(missing)
    device = data['disk']['home_device']
    if device and not machine['is_block'](device):
        errors.append('disk.home_device: path is not a block device on this machine, '
                      'set it to the home device or leave it empty')
    swaps = machine['active_swaps']()
    if swaps is None:
        errors.append('disk.swap: cannot read /proc/swaps on this machine, restore read access')
    elif not data['disk']['swap'] and swaps:
        errors.append('disk.swap: swap is false but active swap exists, disable swap first')
    if read_domains := machine.get('catalog_domains'):
        try:
            domains = read_domains()
        except (OSError, ValueError, RecursionError):
            errors.append('secrets.main_project: catalog domains not checked because the catalog could not be read, '
                          'restore the catalog')
        else:
            if domains is not None and domains != frozenset(vault_domains(data)):
                errors.append('Please use the catalog project for secrets.main_project: '
                              'configured domains do not match the secrets catalog.')
    if read_previews := machine.get('open_previews'):
        try:
            previews = read_previews()
        except (OSError, ValueError, RecursionError):
            errors.append(
                'preview.address: open previews are unknown because a local preview record could not be read; '
                'put the old preview.address back, inspect and close any open previews, then change preview.address'
            )
        else:
            host_re = re.compile(rf'{_LABEL}\.' + re.escape(data['preview']['address']) + r'\Z')
            mismatched = sorted({h for h in previews if not host_re.fullmatch(h)})
            if mismatched:
                errors.append(
                    f"preview.address: open previews still use another address ({', '.join(mismatched)}); "
                    'put the old preview.address back, close them, then change preview.address'
                )
    return errors


def _unknown_key(key: str) -> str:
    # Quoted TOML keys can contain arbitrary text, control characters or newlines.
    return key if re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', key) else '(invalid key name)'


def _validate_section(table: dict[str, Any], specs: dict[str, Setting], label: str, errors: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, spec in specs.items():
        if key not in table:
            errors.append(f'Missing setting: {spec.full_key}, add it using settings.example.toml')
        elif (err := _check_value(spec, table[key])) is not None:
            errors.append(err)
        else:
            out[key] = list(table[key]) if spec.kind == 'list' else table[key]
    return out


def validate(
    raw: Any,
    *,
    check_account: bool = False,
    check_machine: bool = False,
    machine: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate a parsed settings mapping against SETTINGS. Raises SettingsError listing all problems."""
    if not isinstance(raw, dict):
        raise SettingsError('Settings document must be a TOML table.')
    errors: list[str] = []
    for key in sorted(set(raw) - set(_BY_SECTION['']) - set(_SECTIONS)):
        errors.append(f'Unknown settings: {_unknown_key(key)}, remove the unknown key')
    out = _validate_section(raw, _BY_SECTION[''], '', errors)
    for section in _SECTIONS:
        if section not in raw:
            if section in ('secrets', 'accounts'):
                # Step 2a settings files drafted before these names were added retain their built-ins.
                out[section] = {key: spec.default for key, spec in _BY_SECTION[section].items()}
            else:
                errors.append(f'Missing section: [{section}], add it using settings.example.toml')
        elif not isinstance(raw[section], dict):
            errors.append(f'[{section}]: expected a table')
        else:
            for key in sorted(set(raw[section]) - set(_BY_SECTION[section])):
                errors.append(f'Unknown settings in [{section}]: {_unknown_key(key)}, remove the unknown key')
            out[section] = _validate_section(raw[section], _BY_SECTION[section], section, errors)
    if not errors and out['secrets']['main_project'] in (*_FIXED_VAULT_DOMAINS, *_RESERVED_VAULT_DOMAINS):
        errors.append('secrets.main_project: name is reserved for another vault project, choose another name')
    if not errors:
        taken = {'dev', 'edge', 'fold', 'phone', 'machine'}
        names = [('machine_name', out['machine_name']), ('gateway.host', out['gateway']['host'])]
        names.extend(('workstations', name) for name in out['workstations'])
        for key, name in names:
            if name and name.casefold() in taken:
                errors.append(f'{key}: duplicate or reserved name, choose a unique name')
            taken.add(name.casefold())
    # Restore Telegram and backup requirements when those settings take effect.
    if not errors and out['gateway']['enabled']:
        errors.extend(f'gateway.{key}: required when gateway.enabled is true, set gateway.{key}'
                      for key in ('host', 'lan') if not out['gateway'][key])
    if not errors and (check_machine or check_account):
        probe = _default_machine() if machine is None else machine
        if check_machine:
            errors.extend(_check_machine(out, probe))
        else:
            errors.extend(_check_account(out, probe['user_info'](out['linux_user'])))
            device = out['disk']['home_device']
            can_see_dev = probe.get('dev_visible')
            if device and callable(can_see_dev) and can_see_dev() and not probe['is_block'](device):
                errors.append('disk.home_device: path is not a block device on this machine, '
                              'set it to the home device or leave it empty')
    if errors:
        raise SettingsError('Invalid settings:\n- ' + '\n- '.join(errors), tuple(errors))
    return out


def fallback_values() -> dict[str, Any]:
    """Temporary step-1 fallback matching pre-settings om_core.py values when /etc/om/settings.toml is absent."""
    out: dict[str, Any] = {}
    for spec in SETTINGS:
        val = spec.fallback if spec.fallback is not _UNSET else spec.default
        val = list(val) if spec.kind == 'list' else val
        (out.setdefault(spec.section, {}) if spec.section else out)[spec.key] = val
    return out


def _read_file(path: pathlib.Path, *, allow_missing: bool, owner_uid: int | None, check_mode: bool) -> str | None:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        if allow_missing:
            return None
        raise SettingsError(f'{path}: file not found, create it from settings.example.toml') from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SettingsError(f'{path}: must not be a symlink, replace it with a regular file') from None
        raise SettingsError(f'{path}: cannot be read, restore read access') from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise SettingsError(f'{path}: must be a regular file, replace it with a settings file')
        if info.st_size > MAX_BYTES:
            raise SettingsError(f'{path}: exceeds maximum size of {MAX_BYTES} bytes, remove excess text')
        if owner_uid is not None and info.st_uid != owner_uid:
            raise SettingsError(f'{path}: must be owned by root, use chown root')
        if check_mode and (info.st_mode & 0o022):
            raise SettingsError(f'{path}: must not be writable by group or others, use chmod 0644')
        if check_mode and (info.st_mode & 0o444) != 0o444:
            raise SettingsError(f'{path}: must be readable by owner, group and others, use chmod 0644')
        chunks = bytearray()
        while len(chunks) <= MAX_BYTES and (part := os.read(fd, MAX_BYTES + 1 - len(chunks))):
            chunks.extend(part)
        if len(chunks) > MAX_BYTES:
            raise SettingsError(f'{path}: exceeds maximum size of {MAX_BYTES} bytes, remove excess text')
    except OSError:
        raise SettingsError(f'{path}: read failed, restore a readable file') from None
    finally:
        os.close(fd)
    try:
        return chunks.decode('utf-8')
    except UnicodeDecodeError:
        raise SettingsError(f'{path}: invalid UTF-8, use UTF-8 encoding') from None


def load(
    path: pathlib.Path | str = SETTINGS_PATH,
    *,
    allow_missing: bool = False,
    owner_uid: int | None = 0,
    check_mode: bool = True,
    check_account: bool = False,
    check_machine: bool = False,
    machine: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read and validate a settings TOML file. Only a missing file falls back when allow_missing is True."""
    text = _read_file(pathlib.Path(path), allow_missing=allow_missing, owner_uid=owner_uid, check_mode=check_mode)
    if text is None:
        return fallback_values()
    try:
        parsed = tomllib.loads(text)
    except (ValueError, RecursionError):
        raise SettingsError(f'{path}: invalid TOML, fix the syntax using settings.example.toml') from None
    try:
        return validate(parsed, check_account=check_account, check_machine=check_machine, machine=machine)
    except SettingsError as exc:
        # Report the first correction at the command line, retaining every issue for callers.
        first = exc.errors[0]
        if 'differs from the built-in value' in first:
            first = 'Please restore the built-in setting because ' + first
        raise SettingsError(f'{path}: {first}', exc.errors) from None


def check_not_invented(data: dict[str, Any]) -> None:
    """Reject public example values in deployment settings, including list entries."""
    errors = []

    def visit(table, prefix=''):
        for key, value in table.items():
            name = prefix + key
            if isinstance(value, dict):
                visit(value, name + '.')
            elif any(item in INVENTED_VALUES for item in (value if isinstance(value, list) else [value])):
                errors.append(f'{name}: replace the invented example value before deployment.')

    visit(data)
    if errors:
        raise SettingsError(errors[0], tuple(errors))


def _is_installed() -> bool:
    source = pathlib.Path(__file__).resolve()
    # A retained kit is also installed. It must not treat a deleted settings file as a checkout.
    return (source.is_relative_to('/usr/local/lib/om') or
            source.match('/var/lib/om/rollback/kit-*/lib/om_settings.py'))


def load_core() -> dict[str, Any]:
    """Load /etc/om/settings.toml for om_core.py, allowing a missing file only in a checkout.

    Verifies root ownership, permissions, schema, and passwd account/UID (safe in confined services with
    ProtectHome/PrivateDevices/ProcSubset=pid). When host block devices are visible (/dev/block), also
    verifies disk.home_device; full host filesystem, preview, and swap checks run via --machine.
    """
    global _REAL_SETTINGS_READ
    _REAL_SETTINGS_READ = True
    return load(SETTINGS_PATH, allow_missing=not _is_installed(), owner_uid=0, check_mode=True, check_account=True)


_PUBLIC_DEFAULTS_PINNED = False
_REAL_SETTINGS_READ = False


def public_example_values() -> dict[str, Any]:
    """Return the published public example defaults (matching render_example() / settings.example.toml)."""
    out: dict[str, Any] = {}
    for spec in SETTINGS:
        val = list(spec.default) if spec.kind == 'list' else spec.default
        (out.setdefault(spec.section, {}) if spec.section else out)[spec.key] = val
    return out


def pin_public_defaults() -> None:
    """Pin core_snapshot() to public example defaults for checkout-only documentation generators.

    Refuses when running from an installed tree and refuses if settings were already read in this process.
    """
    global _PUBLIC_DEFAULTS_PINNED
    if _is_installed():
        raise RuntimeError('pin_public_defaults() is forbidden on an installed OS tree.')
    if _PUBLIC_DEFAULTS_PINNED:
        return
    if _REAL_SETTINGS_READ or _snapshot.cache_info().currsize > 0:
        raise RuntimeError('pin_public_defaults() must be called before settings are read in this process.')
    _PUBLIC_DEFAULTS_PINNED = True


@functools.lru_cache(maxsize=1)
def _snapshot(loader, path, installed) -> dict[str, Any]:
    # A different loader, settings path or installation context starts a fresh snapshot.
    return loader()


def core_snapshot() -> dict[str, Any]:
    global _REAL_SETTINGS_READ
    if _PUBLIC_DEFAULTS_PINNED:
        if _is_installed():
            raise RuntimeError('pin_public_defaults() is forbidden on an installed OS tree.')
        return public_example_values()
    _REAL_SETTINGS_READ = True
    return _snapshot(load_core, SETTINGS_PATH, _is_installed())


def viewer_name() -> str:
    return core_snapshot()['web_address']


def display_time_zone() -> str:
    return core_snapshot()['time_zone']


def validated_home(home: Any) -> pathlib.Path:
    """Return a validated absolute non-root home path, or raise ValueError."""
    home_str = str(home) if home is not None else ''
    err = _check_value(_BY_SECTION['']['home'], home_str)
    if err:
        raise ValueError(err)
    if home_str.startswith('//'):
        raise ValueError('home: must not start with //')
    normalized = os.path.normpath(home_str)
    if normalized.startswith('//'):
        raise ValueError('home: must not start with //')
    err = _check_value(_BY_SECTION['']['home'], normalized)
    if err:
        raise ValueError(err)
    return pathlib.Path(normalized)


TEMPLATE_MARKS = ('@LINUX_USER@', '@HOME@', '@OWNER_NAME@')
_TEMPLATE_MARK_RE = re.compile(r'@[A-Z][A-Z0-9_]*@')
_UNIT_UNSAFE_RE = re.compile(r'[\s%\x00-\x1f\x7f:"\'\\]')
_SHELL_UNSAFE_RE = re.compile(r'[\s%$`"\';&|<>()\\{}\[\]*?~!\x00-\x1f\x7f:]')


def _template_values(settings: dict[str, Any] | None, *, unsafe_re: re.Pattern[str]) -> dict[str, str]:
    snap = core_snapshot() if settings is None else settings
    linux_user = snap.get('linux_user', '')
    home = snap.get('home', '')
    owner_name = snap.get('owner_name', '')
    for key, val in (('linux_user', linux_user), ('home', home), ('owner_name', owner_name)):
        if not isinstance(val, str) or not val:
            raise ValueError(f'{key}: missing template value')
        err = _check_value(_BY_SECTION[''][key], val)
        if err:
            raise ValueError(err)
    home_path = str(validated_home(home))
    if unsafe_re.search(linux_user):
        raise ValueError('linux_user: unsafe character for template')
    if unsafe_re.search(home_path):
        raise ValueError('home: unsafe character for template')
    if re.search(r'[%\x00-\x1f\x7f]', owner_name):
        raise ValueError('owner_name: unsafe character for template')
    return {
        '@LINUX_USER@': linux_user,
        '@HOME@': home_path,
        '@OWNER_NAME@': owner_name,
    }


def _substitute_marks(text: str, values: dict[str, str], allow_remaining: frozenset[str]) -> str:
    leftover: list[str] = []

    def _replace(match: re.Match[str]) -> str:
        mark = match.group(0)
        if mark in values:
            return values[mark]
        if mark in allow_remaining:
            return mark
        leftover.append(mark)
        return mark

    out = _TEMPLATE_MARK_RE.sub(_replace, text)
    if leftover:
        raise ValueError('Unreplaced template mark(s): ' + ', '.join(sorted(set(leftover))))
    return out


def render_unit_template(
    text: str,
    *,
    settings: dict[str, Any] | None = None,
    allow_remaining: frozenset[str] = frozenset(),
) -> str:
    """Render deployment identity marks in a systemd unit or tmpfiles template.

    Refuses missing/invalid settings, unsafe systemd characters (whitespace, %, quotes,
    backslashes, control characters), or any unreplaced @MARK@ not explicitly allowed.
    """
    return _substitute_marks(text, _template_values(settings, unsafe_re=_UNIT_UNSAFE_RE), allow_remaining)


def render_shell_template(
    text: str,
    *,
    settings: dict[str, Any] | None = None,
    allow_remaining: frozenset[str] = frozenset(),
) -> str:
    """Render deployment identity marks in a shell template (e.g. zshrc), refusing shell metachars and @OWNER_NAME@."""
    values = {k: v for k, v in _template_values(settings, unsafe_re=_SHELL_UNSAFE_RE).items() if k != '@OWNER_NAME@'}
    return _substitute_marks(text, values, allow_remaining)


def render_json_template(
    text: str,
    *,
    settings: dict[str, Any] | None = None,
    allow_remaining: frozenset[str] = frozenset(),
) -> str:
    """Render deployment identity marks in a JSON template using the json module."""
    values = _template_values(settings, unsafe_re=_UNIT_UNSAFE_RE)
    data = json.loads(text)

    def _walk(node: Any) -> Any:
        if isinstance(node, str):
            return _substitute_marks(node, values, allow_remaining)
        if isinstance(node, list):
            return [_walk(item) for item in node]
        if isinstance(node, dict):
            return {_substitute_marks(k, values, allow_remaining) if isinstance(k, str) else k: _walk(v)
                    for k, v in node.items()}
        return node

    return json.dumps(_walk(data), indent=2) + '\n'


def protected_json_file(path, *, private, refusal, unique):
    """Pin each directory and read a bounded, root-owned regular file without following links."""
    path = pathlib.Path(path)
    if not path.is_absolute() or '..' in path.parts:
        raise refusal('Unsafe configuration path.')
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for name in path.parts[1:-1]:
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
            s = os.fstat(fd)
            if s.st_uid != 0 or s.st_mode & 0o022:
                raise refusal('Configuration directory is not protected.')
        child = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(child, 'rb') as f:
            s = os.fstat(f.fileno())
            if not stat.S_ISREG(s.st_mode) or s.st_uid != 0 or s.st_mode & 0o022 or s.st_nlink != 1:
                raise refusal('Configuration file is not protected.')
            if private and (stat.S_IMODE(s.st_mode) != 0o600 or s.st_gid != 0):
                raise refusal('Bootstrap permissions are unsafe.')
            raw = f.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise refusal('Configuration exceeds size bound.')
            return json.loads(raw, object_pairs_hook=unique)
    finally:
        os.close(fd)


def _toml_value(value: Any) -> str:
    if type(value) is bool:
        return 'true' if value else 'false'
    if type(value) is int:
        return str(value)
    if isinstance(value, (list, tuple)):
        return '[' + ', '.join(_toml_value(v) for v in value) + ']'
    return '"' + str(value).replace('\\', '\\\\').replace('"', '\\"') + '"'


def render_example() -> str:
    """Render settings.example.toml from SETTINGS with a comment above every line."""
    lines = [
        '# OS settings schema sample (invented names: alex, forge, example.com).',
        '# Generated from kit/lib/om_settings.py. Edit that table, not this file.',
        '# Only owner_name, linux_user, home and github_user must match the built-in core values until step 2b.',
        '# Validate a staged file with `python3 kit/lib/om_settings.py check PATH --machine --strict-perms`',
        '# before installing it at /etc/om/settings.toml (owned by root, mode 0644).',
        '# No password, token or private key ever goes in this file.', '',
    ]
    current_section = ''
    for spec in SETTINGS:
        if spec.section != current_section:
            lines.extend(['', f'[{spec.section}]'] if lines[-1] else [f'[{spec.section}]'])
            current_section = spec.section
        lines.extend([f'# {spec.comment} [{spec.kind}: {spec.form}]', f'{spec.key} = {_toml_value(spec.default)}'])
    return '\n'.join(lines) + '\n'


def render_policy_identity(text: str) -> str:
    """Resolve default owner and home references in a shipped policy or tool guide.

    Preserves upstream product repository references (j3w1/os, j3w1/pod, j3w1/theme)
    and theme names while rendering owner prose, waiting-on-<owner> tokens, and home paths.
    """
    settings = core_snapshot()
    defaults = fallback_values()
    source_home = re.escape(defaults['home'])
    source_owner = re.escape(defaults['owner_name'])
    identity = (
        rf'(?P<upstream>(?:https://github\.com/)?{source_owner}/(?:os|pod|theme)\b)'
        rf'|(?P<home>{source_home}(?=/))'
        rf'|(?P<waiting_on>waiting-on-{source_owner}(?![\w-]))'
        rf'|(?P<owner_name>(?<![\w-]){source_owner}(?![\w-]| [Tt]heme\b))'
    )

    def _sub(match: re.Match) -> str:
        if match.lastgroup == 'upstream':
            return match.group(0)
        if match.lastgroup == 'waiting_on':
            return 'waiting-on-' + settings['owner_name'].lower()
        return settings[match.lastgroup]

    return re.sub(identity, _sub, text)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] not in ('check', 'render'):
        print('Usage: python3 kit/lib/om_settings.py check PATH [--machine] [--strict-perms]', file=sys.stderr)
        print('       python3 kit/lib/om_settings.py render [--write | --check] [PATH]', file=sys.stderr)
        return 2
    cmd, rest = args[0], args[1:]
    if cmd == 'render':
        write, check = '--write' in rest, '--check' in rest
        paths = [a for a in rest if a not in ('--write', '--check')]
        if (write and check) or len(paths) > 1:
            return 2
        target, rendered = pathlib.Path(paths[0]) if paths else EXAMPLE_PATH, render_example()
        if write:
            target.write_text(rendered, encoding='utf-8')
            print(f'Wrote {target}')
            return 0
        if check:
            ok = target.is_file() and target.read_text(encoding='utf-8') == rendered
            print(('PASS' if ok else 'FAIL') + f' settings example: {target}', file=sys.stdout if ok else sys.stderr)
            return 0 if ok else 1
        sys.stdout.write(rendered)
        return 0
    check_machine, strict = '--machine' in rest, '--strict-perms' in rest
    paths = [a for a in rest if a not in ('--machine', '--strict-perms')]
    if len(paths) != 1:
        return 2
    target = pathlib.Path(paths[0])
    enforce_perms = strict or os.path.normpath(os.path.abspath(str(target))) == str(SETTINGS_PATH)
    try:
        load(target, allow_missing=False, owner_uid=0 if enforce_perms else None,
             check_mode=enforce_perms, check_machine=check_machine)
    except SettingsError as exc:
        print(f'FAIL settings: {exc}', file=sys.stderr)
        return 1
    print(f'PASS settings: {target}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
