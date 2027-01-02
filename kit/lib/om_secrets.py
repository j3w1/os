"""Explicit Infisical catalog retrieval; no syncs or native login copying.

The broker serves ordinary-domain writes (om_vault) and the Password Manager (om_password_manager). Their CLIs
are broker clients; main() routes the ordinary forms and the Password Manager's reserved aliases separately."""
from __future__ import annotations

import argparse
import base64
import contextlib
import copy
import json
import os
import pathlib
import pwd
import re
import resource
import ssl
import socket
import struct
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import om_pm_api
import om_vault_api
from om_context import inspect
import om_settings
from om_settings import SECRETS_CATALOG_PATH, fallback_values
from om_core import DEV_HOST, WORKSTATIONS, require_host

CONFIG = SECRETS_CATALOG_PATH
BOOTSTRAP = pathlib.Path('/etc/om/secrets/bootstrap.json')
BROKER = '/run/om-secrets/broker.sock'
NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*\Z')
ALIAS = re.compile(r'[a-z0-9][a-z0-9-]*\Z')
UUID = re.compile(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}\Z')
FORBIDDEN_ENV = re.compile(r'(?:INFISICAL|CE_SECRETS|OM_SECRETS|VAULT)_', re.I)
UNSAFE_ENV = {'LD_PRELOAD', 'LD_LIBRARY_PATH', 'PYTHONPATH', 'PYTHONHOME', 'BASH_ENV', 'ENV', 'NODE_OPTIONS'}
SERVABLE = {'VAULTABLE_STATIC', 'SYNTHETIC_FIXTURE'}

# Schema 3: audiences, admin capabilities and native placements. Schema 2 is unchanged.
OWNER = 'j3w1'
CODING, ADMIN = 'coding', 'admin'
ADMIN_CONSUMER = 'admin-executor'
NATIVE = 'native'  # reserved in schema 3: `list native` / `info native ID` show placements
NATIVE_CLASS = 'NATIVE_NONEXPORTABLE'
CAPABILITY = re.compile(r'[a-z][a-z0-9_.-]{0,63}\Z')
PLACEMENT_ID = re.compile(r'[a-z][a-z0-9-]{0,47}\Z')
FINGERPRINT = re.compile(r'SHA256:[A-Za-z0-9+/]{43}\Z')
PATH_PART = re.compile(r'[A-Za-z0-9._-]+\Z')
PLACEMENT_PATHS = {'gh-hosts': re.compile(r'/home/j3w1/\.config/gh/hosts\.yml\Z'),
                   'ssh-key': re.compile(r'/home/j3w1/\.ssh/id_[A-Za-z0-9_-]+\Z')}
PLACEMENT_REQUIRED = {'kind', 'path', 'owner', 'class', 'purpose', 'logical_id', 'consumers'}
#: Owner contexts: the owner's own login shell, and OM Hermes's owner-level executor (owner.exec).
OWNER_MODES = ('ORDINARY LOGIN SESSION — PRIVILEGES NOT TESTED', 'CE ADMIN AGENT — FULL OWNER PRIVILEGE')
PLACEMENT_OPTIONAL = {'fingerprint', 'source_reference', 'source_observed_utc'}
# CE's own credentials and Orca's state are never anyone's native placement.
OM_MANAGED_FILES = {'/etc/om/secrets/bootstrap.json', '/etc/om/hermes/deploy_key',
                    '/etc/om/hermes/telegram.env'}
OM_MANAGED_TREES = ('/etc/om/secrets', '/etc/om/telegram')
ORCA_TREE = '/home/j3w1/.orca'
AGE_WORD = re.compile(r'(?:^|[._-])age(?:$|[._-])')
# Schema 4: the Password Manager's project binding. These alias names are reserved in every schema: they
# resolve accounts in that project (om_password_manager), and no static alias may take them.
PM_ALIASES = {'password-manager': 'prod', 'password-manager-dev': 'dev'}
PM_ENVIRONMENTS = (['prod'], ['prod', 'dev'])
PM_PRIMARY_CHOICES = ('prod', 'staging', 'dev')
#: The one nonsecret code a refusal may carry (the broker's {"ok":false,"code":...} and the CLI's message).
#: The Password Manager's codes (4.4's and 4.5's) live in its interface module, om_pm_api.
CODES = frozenset(om_pm_api.CODES) | om_vault_api.CODES
RESPONSE_LIMIT = 1024 * 1024


class Refusal(ValueError):
    """Safe fixed diagnostic; never include source values or server error bodies."""


class Explained(Refusal):
    """A refusal whose fixed text, written in CE's code, is printed as it is: what to do instead. Never a value, a
    path's contents or a server's words."""


class Coded(Refusal):
    """A refusal with one code from CODES: what the caller needs to know, never what was stored."""

    def __init__(self, code, message=''):
        if code not in CODES:
            code = 'refused'
        super().__init__(message or code)
        self.code = code


class LoginFailedBefore(Coded):
    """The selected entry's public identifier and recorded failure time."""

    def __init__(self, entry, at):
        super().__init__('login_failed_before')
        self.entry, self.at = entry, at


class VaultStatus(Coded):
    """The vault answered with an HTTP error status: the request was not applied (a 5xx write excepted)."""

    def __init__(self, status):
        self.status = status
        super().__init__({404: 'absent', 429: 'rate_limited'}.get(status, 'unavailable' if status >= 500 else 'refused'),
                         'Vault answered HTTP ' + str(status) + '.')


class VaultLost(Coded):
    """A request was sent and no valid answer came back: a write's outcome is unknown."""

    def __init__(self):
        super().__init__('unavailable', 'Vault request sent without a valid answer; no response body retained.')


class SignInFailed(Refusal):
    """The vault sign-in failed. `status` is the bare HTTP status, or None when no valid answer came: never a body."""

    def __init__(self, status=None):
        self.status = status
        super().__init__('Vault sign-in failed (' + self.reason + ').')

    @property
    def reason(self):
        return 'no answer' if self.status is None else str(self.status)


def owner_shell(*, coding=False):
    """Kernel evidence for a raw alias read; ordinary coding reads opt in explicitly (#289)."""
    d = inspect(os.getpid())
    modes = (*OWNER_MODES, om_pm_api.MODE_ORCA, om_pm_api.MODE_ORCA_CONFINED, om_pm_api.MODE_CODING) if coding else OWNER_MODES
    expected_nnp = 0 if d.get('mode') in (*OWNER_MODES, om_pm_api.MODE_ORCA) else 1
    if (pwd.getpwuid(os.getuid()).pw_name != 'j3w1' or os.getuid() != os.geteuid()
            or d.get('euid') != os.geteuid() or d.get('no_new_privileges') != expected_nnp
            or d.get('mode') not in modes or 'error' in d):
        raise Refusal('Raw get requires a recognized owner or coding context; unknown or mismatched context refused.')


def protected_ordinary(catalog, target):
    """New ordinary reads never bypass credential custody through a second name for the same target."""
    from om_auth_registry import PROVIDERS
    parts = (target['path'] + '/' + target['key']).upper()
    credential_names = {name for provider in PROVIDERS for name in provider.credential_env} | {'PAT'}
    key = re.sub(r'[.-]', '_', target['key'].upper())
    provider_prefixes = {p.id.split('-')[0].upper() + '_' for p in PROVIDERS}
    registry_words = {word for p in PROVIDERS for word in re.findall(
        r'[A-Z0-9]+', ' '.join((p.title, *p.credential_env, *p.repair.argv)).upper())}
    provider_prefixes |= {name + '_' for name in ('DIGITALOCEAN', 'ANTHROPIC', 'OPENAI') if name in registry_words}
    provider_key = any(key.startswith(prefix) and re.search(r'(?:^|_)(?:KEY|TOKEN|SECRET|PAT)(?:_|$)', key[len(prefix):])
                       for prefix in provider_prefixes)
    if (target['domain'] in ('providers', 'historical-exposure-review') or om_vault_api.reserved(target['key'])
            or key in credential_names or provider_key
            or re.search(r'(?:^|[/_.-])(?:SSH|PRIVATE[_-]?KEY|PRIVKEY|DEPLOY[_-]?KEY|ID_(?:RSA|DSA|ECDSA|ED25519)'
                         r'|AGE[_-]?IDENTITY)(?:$|[/_.-])', parts)):
        return True
    return any((audience(profile) == ADMIN or item['admitted'] is not True or item['class'] not in SERVABLE)
               for profile in catalog['aliases'].values() for item in profile['secrets'].values()
               if all(item[k] == target[k] for k in ('domain', 'environment', 'path', 'key')))


def private_key_value(value):
    """Refuse markers anywhere in raw text or up to three base64/hex layers; harmless matches may be refused."""
    def recognized(text):
        text = text.casefold()
        return any(marker in text for marker in
                   ('age-secret-key-', 'private key', 'openssh-key-v1', 'putty-user-key-file-'))
    if recognized(value):
        return True
    fringe = r'''^[\s'"\ufeff]+|[\s'"\ufeff]+$'''
    pending = {value}
    # Each pass shrinks its input; three passes also bound branching (at most four decodes per text).
    for _ in range(3):
        following = set()
        for text in pending:
            text = re.sub(fringe, '', text)
            # Keep the unlabelled form too: base64 padding '=' must not be mistaken for KEY=.
            for candidate in {text, re.sub(r'^[A-Za-z_][A-Za-z0-9_. -]*\s*[:=]\s*', '', text, count=1)}:
                encoded = ''.join(re.sub(fringe, '', candidate).split())
                if not encoded:
                    continue
                decoded = []
                try:
                    decoded.append(base64.b64decode(encoded + '=' * (-len(encoded) % 4), altchars=b'-_', validate=True))
                except (ValueError, UnicodeError):
                    pass
                hex_text = re.sub(r'^0x', '', encoded, flags=re.I)
                if len(hex_text) % 2 == 0 and re.fullmatch(r'[0-9a-fA-F]+', hex_text):
                    decoded.append(bytes.fromhex(hex_text))
                for raw in decoded:
                    text_value = raw.decode('utf-8', errors='ignore')
                    if recognized(text_value):
                        return True
                    following.add(text_value)
        pending = following
    return False


def no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise Refusal('Duplicate configuration key.')
        result[key] = value
    return result


def protected_json(path, private=False):
    """Pin every component with directory fds; all authority is root-managed.

    Only the root broker may read bootstrap; it must be root:root 0600.
    """
    from om_browser_instances import protected_json_file
    return protected_json_file(path, private=private, refusal=Refusal, unique=no_duplicates)


def checked_catalog(raw):
    """Validate and return the catalog object; schemas 2-4 keep their rules; schema 5 adds recorded ordinary-domain grants."""
    required_top = {'schema_version', 'endpoint', 'aliases', 'domains', 'owner_recovery_project_id'}
    optional_top = {'organization_id', 'machine_identity_id'}
    version = raw.get('schema_version') if isinstance(raw, dict) else None
    v3 = type(version) is int and version in (3, 4, 5)
    v4 = type(version) is int and version in (4, 5)
    extra = ({'native_placements'} if v3 else set()) | ({'password_manager'} if v4 else set()) | ({'domain_access'} if version == 5 else set())
    if (not isinstance(raw, dict) or not required_top <= set(raw)
            or set(raw) - required_top - optional_top - extra
            or (raw['schema_version'] != 2 and not v3)):
        raise Refusal('Unsupported catalog schema.')
    for field in optional_top & set(raw):
        if not isinstance(raw[field], str) or not UUID.fullmatch(raw[field]):
            raise Refusal('Invalid catalog identity metadata.')
    if raw['endpoint'] not in ('https://app.infisical.com', 'https://us.infisical.com', 'https://eu.infisical.com'):
        raise Refusal('Unreviewed vault endpoint.')
    if (not isinstance(raw['domains'], dict) or set(raw['domains']) != set(om_vault_api.DOMAINS)
            or not isinstance(raw['owner_recovery_project_id'], str)
            or not UUID.fullmatch(raw['owner_recovery_project_id'])
            or any(not isinstance(v, str) or not UUID.fullmatch(v) for v in raw['domains'].values())
            or len(set(raw['domains'].values())) != len(om_vault_api.DOMAINS)
            or raw['owner_recovery_project_id'] in raw['domains'].values()):
        raise Refusal('Invalid domain identity boundary.')
    if not isinstance(raw['aliases'], dict):
        raise Refusal('Invalid alias catalog.')
    for alias, profile in raw['aliases'].items():
        if alias in PM_ALIASES:
            raise Refusal('The alias names password-manager and password-manager-dev are reserved for the '
                          'Password Manager.')
        if (not ALIAS.fullmatch(alias) or not isinstance(profile, dict) or not {'secrets', 'runtime'} <= set(profile)
                or set(profile) - {'secrets', 'runtime'} - ({'audience'} if v3 else set())):
            raise Refusal('Invalid alias binding.')
        secrets, runtime = profile['secrets'], profile['runtime']
        if not isinstance(secrets, dict) or not isinstance(runtime, dict):
            raise Refusal('Invalid runtime allowlist.')
        for name, item in secrets.items():
            required = {'domain', 'project_id', 'environment', 'path', 'key', 'class', 'admitted', 'purpose', 'owner', 'logical_id', 'recovery'}
            optional = {'consumers', 'placements', 'source_reference', 'source_observed_utc'}
            if (not NAME.fullmatch(name) or not isinstance(item, dict)
                    or not required <= set(item) or set(item) - required - optional):
                raise Refusal('Invalid secret binding.')
            for field in ('consumers', 'placements'):
                if field in item and (not isinstance(item[field], list)
                        or any(not isinstance(v, str) or '\x00' in v for v in item[field])):
                    raise Refusal('Invalid consumer metadata.')
            for field in ('source_reference', 'source_observed_utc'):
                if field in item and (not isinstance(item[field], str) or '\x00' in item[field]):
                    raise Refusal('Invalid source metadata.')
            if item['domain'] not in om_vault_api.DOMAINS or item['owner'] != 'j3w1':
                raise Refusal('Owner-recovery or unreviewed domain/owner is not machine accessible.')
            if item['project_id'] != raw['domains'][item['domain']]:
                raise Refusal('Project does not match the approved domain.')
            if not UUID.fullmatch(item['project_id']) or not ALIAS.fullmatch(item['environment']) or not NAME.fullmatch(item['key']):
                raise Refusal('Invalid target identifier.')
            path = item['path']
            if not isinstance(path, str) or not re.fullmatch(r'/(?:[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*)?', path):
                raise Refusal('Invalid vault folder.')
            if item['class'] not in {'VAULTABLE_STATIC', 'SYNTHETIC_FIXTURE', 'NATIVE_NONEXPORTABLE', 'HISTORICAL_EXPOSURE', 'RETIRED'} or type(item['admitted']) is not bool:
                raise Refusal('Invalid admission.')
            if any(not isinstance(item[k], str) or '\x00' in item[k] for k in ['purpose', 'logical_id', 'recovery']):
                raise Refusal('Invalid catalog metadata.')
            if FORBIDDEN_ENV.match(name) or FORBIDDEN_ENV.match(item['key']):
                raise Refusal('Vault authentication material is not an application binding.')
        for variable, name in runtime.items():
            if (not NAME.fullmatch(variable) or variable in UNSAFE_ENV or FORBIDDEN_ENV.match(variable)
                    or name not in secrets):
                raise Refusal('Invalid runtime allowlist entry.')
    if v3:
        checked_audiences(raw)
        checked_placements(raw)
    if v4 and 'password_manager' in raw:
        checked_password_manager(raw)
    if version == 5 and 'domain_access' in raw:
        checked_domain_access(raw)
    return raw


def checked_domain_access(raw):
    """Schema 5: only recorded, bounded environment grants for the ordinary domains."""
    access = raw['domain_access']
    if not isinstance(access, dict) or set(access) - set(raw['domains']):
        raise Refusal('Invalid domain access registry.')
    for grant in access.values():
        if (not isinstance(grant, dict) or not {'environments', 'writable'} <= set(grant)
                or set(grant) - {'environments', 'writable', 'reference'}
                or type(grant['writable']) is not bool):
            raise Refusal('Invalid domain grant.')
        environments = grant['environments']
        if (not isinstance(environments, list) or not 1 <= len(environments) <= 8
                or any(not isinstance(e, str) or not om_vault_api.ENVIRONMENT.fullmatch(e) for e in environments)
                or len(set(environments)) != len(environments)):
            raise Refusal('Invalid recorded environments.')
        if 'reference' in grant and (not isinstance(grant['reference'], str) or len(grant['reference']) > 256
                                     or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in grant['reference'])):
            raise Refusal('Invalid domain grant reference.')


def pm_primary_environment():
    """Configured primary Password Manager environment from settings.toml, or Refusal."""
    try:
        env = om_settings.core_snapshot()['passwords']['environment']
    except (om_settings.SettingsError, KeyError, TypeError):
        raise Refusal('Cannot read passwords.environment from settings.') from None
    if not isinstance(env, str) or env not in PM_PRIMARY_CHOICES:
        raise Refusal('Password Manager environment in settings must be one of prod, staging or dev.')
    return env


def pm_binding_environments(with_dev=False, *, primary=None):
    """Password Manager environments to bind for the configured primary environment, or Refusal."""
    env = pm_primary_environment() if primary is None else primary
    if not isinstance(env, str) or env not in PM_PRIMARY_CHOICES:
        raise Refusal('Password Manager environment in settings must be one of prod, staging or dev.')
    if with_dev:
        if env == 'dev':
            raise Refusal('Cannot add --with-dev when passwords.environment is already dev.')
        return [env, 'dev']
    return [env]


def pm_aliases(primary=None):
    """Reserved Password Manager aliases mapped to their configured environment names."""
    env = pm_primary_environment() if primary is None else primary
    if not isinstance(env, str) or env not in PM_PRIMARY_CHOICES:
        raise Refusal('Password Manager environment in settings must be one of prod, staging or dev.')
    return {'password-manager': 'dev'} if env == 'dev' else {'password-manager': env, 'password-manager-dev': 'dev'}


def checked_password_manager(raw):
    """Schema 4: {project_id, environments}. A separate project from every domain and from owner recovery, so no
    static binding can reach it; its accounts are addressed only through the reserved aliases."""
    binding = raw['password_manager']
    primary = pm_primary_environment()
    allowed = (*PM_ENVIRONMENTS, [primary]) if primary == 'dev' else (*PM_ENVIRONMENTS, [primary], [primary, 'dev'])
    if (not isinstance(binding, dict) or set(binding) != {'project_id', 'environments'}
            or not isinstance(binding['project_id'], str) or not UUID.fullmatch(binding['project_id'])
            or not isinstance(binding['environments'], list) or binding['environments'] not in allowed):
        raise Refusal('Invalid Password Manager binding.')
    if binding['project_id'] in raw['domains'].values() or binding['project_id'] == raw['owner_recovery_project_id']:
        raise Refusal('The Password Manager project must differ from every domain and from owner recovery.')


def pm_binding(catalog, alias):
    """(project_id, environment) a reserved alias resolves to, or Coded not_bound."""
    binding = catalog.get('password_manager') if catalog.get('schema_version') in (4, 5) else None
    environment = pm_aliases().get(alias)
    if binding is None or environment is None or environment not in binding['environments']:
        raise Coded('not_bound', 'The Password Manager is not bound for this alias.')
    return binding['project_id'], environment


def audience(profile):
    """An alias without `audience` (every schema 2 alias) serves coding contexts."""
    return profile.get('audience', CODING)


def mentions(value, needles):
    """True when any key or string anywhere in value contains one of needles (lowercase)."""
    if isinstance(value, str):
        return any(n in value.lower() for n in needles)
    if isinstance(value, dict):
        return any(mentions(k, needles) or mentions(v, needles) for k, v in value.items())
    if isinstance(value, list):
        return any(mentions(v, needles) for v in value)
    return False


def recovery_ids(raw):
    owner_id = raw['owner_recovery_project_id'].lower()
    return (owner_id, owner_id.replace('-', ''))


def checked_audiences(raw):
    """Schema 3 aliases: coding (the default) or admin. Admin aliases reach the owner's contexts and the
    admin executor (admit()), never a coding context."""
    targets = {CODING: set(), ADMIN: set()}
    for alias, profile in raw['aliases'].items():
        if alias == NATIVE:
            raise Refusal('The alias name native is reserved for native placement metadata.')
        kind = audience(profile)
        if kind not in (CODING, ADMIN):
            raise Refusal('Unknown alias audience.')
        if kind == CODING:
            if any(ADMIN_CONSUMER in item.get('consumers', ()) for item in profile['secrets'].values()):
                raise Refusal('The admin executor consumes only admin-audience credentials.')
        else:
            # Executors receive credentials by admission only, never through an environment map.
            if profile['runtime']:
                raise Refusal('An admin alias has no runtime allowlist.')
            if any(ADMIN_CONSUMER not in item.get('consumers', ()) for item in profile['secrets'].values()):
                raise Refusal('An admin binding must name the admin-executor consumer.')
            if mentions(alias, recovery_ids(raw)) or mentions(profile, recovery_ids(raw)):
                raise Refusal('Owner-recovery identity cannot appear in an admin binding.')
        for item in profile['secrets'].values():
            targets[kind].add((item['project_id'], item['environment'], item['path'], item['key']))
    if targets[CODING] & targets[ADMIN]:
        raise Refusal('An admin credential cannot also be bound to a coding alias.')


def checked_placement_path(kind, path):
    """A static check; the credential service still opens every component without following links."""
    if not isinstance(path, str) or len(path) > 4096 or not path.startswith('/'):
        raise Refusal('A native placement path must be absolute.')
    parts = path.split('/')[1:]
    if any(not PATH_PART.fullmatch(p) or p in ('.', '..') for p in parts):
        raise Refusal('Unsafe native placement path component.')
    lowered = [p.lower() for p in parts]
    # Retiring a workstation must not make its legacy owner key paths eligible.
    legacy = fallback_values()['workstations']
    owner_key_name = lowered[-1].removeprefix('id_') if kind == 'ssh-key' else ''
    if (any(name.lower() in part for name in legacy for part in lowered)
            or any(name.lower() in owner_key_name for name in WORKSTATIONS)):
        raise Refusal('Workstation key material (' + ', '.join(WORKSTATIONS) + ') is owner-recovery material, never a native placement.')
    # `*.age`, anything in an age folder (such as age/keys.txt) and named age identities.
    if any(AGE_WORD.search(p) or 'age-identity' in p or 'age_identity' in p for p in lowered):
        raise Refusal('Age identities are owner-recovery material, never a native placement.')
    if path in OM_MANAGED_FILES or any(path == t or path.startswith(t + '/') for t in OM_MANAGED_TREES):
        raise Refusal('OS-managed credentials are never native placements.')
    if path == ORCA_TREE or path.startswith(ORCA_TREE + '/'):
        raise Refusal('Orca state is never a native placement.')
    if not path.startswith('/home/' + OWNER + '/'):
        raise Refusal('A native placement lives in the owner home.')
    if not PLACEMENT_PATHS[kind].fullmatch(path):
        raise Refusal('Path is not a reviewed location for this placement kind.')


def checked_placements(raw):
    """Schema 3 native placements: j3w1-owned files the admin executor may use, never export."""
    placements = raw.get('native_placements', {})
    if not isinstance(placements, dict):
        raise Refusal('Invalid native placement catalog.')
    paths, fingerprints = set(), set()
    for pid, entry in placements.items():
        if (not PLACEMENT_ID.fullmatch(pid) or not isinstance(entry, dict)
                or not PLACEMENT_REQUIRED <= set(entry) or set(entry) - PLACEMENT_REQUIRED - PLACEMENT_OPTIONAL):
            raise Refusal('Invalid native placement.')
        if pid in raw['aliases']:
            raise Refusal('A native placement id cannot reuse an alias name.')
        if entry['kind'] not in PLACEMENT_PATHS:
            raise Refusal('Unknown native placement kind.')
        if entry['owner'] != OWNER or entry['class'] != NATIVE_CLASS:
            raise Refusal('A native placement is j3w1-owned and NATIVE_NONEXPORTABLE.')
        for field in ('purpose', 'logical_id', 'source_reference', 'source_observed_utc'):
            if field in entry and (not isinstance(entry[field], str) or '\x00' in entry[field]):
                raise Refusal('Invalid native placement metadata.')
        consumers = entry['consumers']
        if (not isinstance(consumers, list) or any(not isinstance(v, str) or not v or '\x00' in v for v in consumers)
                or len(set(consumers)) != len(consumers)):
            raise Refusal('Invalid native placement consumers.')
        if ADMIN_CONSUMER not in consumers:
            raise Refusal('A native placement must name the admin-executor consumer.')
        checked_placement_path(entry['kind'], entry['path'])
        if entry['kind'] == 'ssh-key':
            if not isinstance(entry.get('fingerprint'), str) or not FINGERPRINT.fullmatch(entry['fingerprint']):
                raise Refusal('An ssh-key placement requires its SHA256 fingerprint.')
            if entry['fingerprint'] in fingerprints:
                raise Refusal('Two native placements name the same key.')
            fingerprints.add(entry['fingerprint'])
        elif 'fingerprint' in entry:
            raise Refusal('Only an ssh-key placement carries a fingerprint.')
        if entry['path'] in paths:
            raise Refusal('Two native placements name the same file.')
        paths.add(entry['path'])
        if mentions(entry, recovery_ids(raw)):
            raise Refusal('Owner-recovery identity cannot appear in a native placement.')


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise Refusal('Vault redirect refused.')


def record_sign_in(reason):
    """Remember the last vault sign-in in the broker's state, for the monitor's one notice: worked (None), or its bare
    status or 'no answer'. Written only when that changed; never a value. A failure to record changes nothing."""
    with contextlib.suppress(Exception):
        import om_password_manager as pm
        last = None
        with contextlib.suppress(Exception):     # an unreadable record is replaced
            last = pm.read_private(pm.SIGN_IN, 1024)
        if not isinstance(last, dict) or last.get('failed') != reason:
            pm.write_private(pm.SIGN_IN, {'failed': reason, 'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())})


#: The client's own name. The vault's front (Cloudflare) refuses Python's default one with 403, error 1010.
USER_AGENT = 'vault-client/1.0'


class Client:
    def __init__(self, endpoint):
        self.endpoint = endpoint
        self.token = None
        self.sign_in_failure = None
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect(),
                                                  urllib.request.HTTPSHandler(context=ssl.create_default_context()))

    def request(self, path, body=None):
        headers = {'Content-Type': 'application/json', 'User-Agent': USER_AGENT}
        if self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        req = urllib.request.Request(self.endpoint + path, data=None if body is None else json.dumps(body).encode(), headers=headers)
        result, failed, oversize = None, False, False
        try:
            with self.opener.open(req, timeout=15) as response:
                data = response.read(1024 * 1024 + 1)
            oversize = len(data) > 1024 * 1024
            if not oversize:
                result = json.loads(data, object_pairs_hook=no_duplicates)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            failed = True
        data = None
        # Raised here, outside the except: the caught exception (a JSONDecodeError keeps the response as .doc)
        # never travels with the refusal as its __context__.
        if failed:
            raise Refusal('Vault request failed; no response body retained.')
        if oversize:
            raise Refusal('Vault response exceeds size bound.')
        if not isinstance(result, dict):
            raise Refusal('Invalid vault response shape.')
        return result

    def send(self, method, path, body=None):
        """One call that says what happened, for the Password Manager's reads and writes.

        Same transport as request(). Raises VaultStatus for an HTTP error status, VaultLost when the request
        may have reached the vault and no valid JSON object came back, and a plain Refusal when it cannot have
        been sent (no connection, failed TLS verification) or was redirected. Never keeps a response body.
        """
        headers = {'Content-Type': 'application/json', 'User-Agent': USER_AGENT}
        if self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        req = urllib.request.Request(self.endpoint + path, data=None if body is None else json.dumps(body).encode(),
                                     headers=headers, method=method)
        # Each failure becomes a nonsecret fact inside its except and is raised after it, so the caught exception
        # (an HTTPError holds the error body, a JSONDecodeError the response as .doc) is never attached to the
        # public one as __context__.
        response = failure = None
        try:
            response = self.opener.open(req, timeout=15)
        except urllib.error.HTTPError as e:
            failure = e.code if type(e.code) is int else 'lost'
            e.close()
        except urllib.error.URLError as e:
            definite = isinstance(e.reason, (ConnectionRefusedError, socket.gaierror, ssl.SSLCertVerificationError))
            failure = 'unsent' if definite else 'lost'
        except Refusal:
            failure = 'redirect'
        except (TimeoutError, OSError, ValueError):
            failure = 'lost'
        if type(failure) is int:
            raise VaultStatus(failure)
        if failure == 'unsent':
            raise Refusal('Vault unreachable; nothing was sent.')
        if failure == 'redirect':
            raise Refusal('Vault redirect refused.')
        if failure == 'lost':
            raise VaultLost()
        result = None
        try:
            with response:
                data = response.read(RESPONSE_LIMIT + 1)
            if len(data) <= RESPONSE_LIMIT:
                result = json.loads(data, object_pairs_hook=no_duplicates)
        except (TimeoutError, OSError, ValueError):
            result = None
        data = None
        if not isinstance(result, dict):
            raise VaultLost()
        return result

    def authenticate(self):
        """One Universal Auth login per process, also when it fails: a failure is raised again, never tried again.
        The token is kept in memory only."""
        if self.sign_in_failure is not None:
            raise SignInFailed(*self.sign_in_failure)
        if self.token is None:
            auth = protected_json(BOOTSTRAP, private=True)
            if not isinstance(auth, dict) or set(auth) != {'clientId', 'clientSecret'} or not all(isinstance(v,str) and v for v in auth.values()):
                raise Refusal('Invalid bootstrap configuration.')
            result = {}
            try:
                result = self.send('POST', '/api/v1/auth/universal-auth/login', auth)
            except VaultStatus as e:
                self.sign_in_failure = (e.status,)
            except Refusal:
                self.sign_in_failure = (None,)
            token = result.get('accessToken')
            if self.sign_in_failure is None and (not isinstance(token, str) or not token):
                self.sign_in_failure = (None,)
            if self.sign_in_failure is not None:
                failed = SignInFailed(*self.sign_in_failure)
                record_sign_in(failed.reason)
                raise failed
            self.token = token
            record_sign_in(None)

    def fetch(self, item):
        self.authenticate()
        query = urllib.parse.urlencode({'projectId': item['project_id'], 'environment': item['environment'],
            'secretPath': item['path'], 'type': 'shared', 'expandSecretReferences': 'false', 'includeImports': 'false', 'viewSecretValue': 'true'})
        result = self.request('/api/v4/secrets/' + urllib.parse.quote(item['key'], safe='') + '?' + query)
        secret = result.get('secret', {})
        if (not isinstance(secret, dict) or secret.get('secretKey') != item['key'] or secret.get('environment') != item['environment']
                or secret.get('secretValueHidden') is True or secret.get('type') != 'shared'):
            raise Refusal('Vault response does not match the approved binding.')
        value = secret.get('secretValue')
        if not isinstance(value, str) or not value or '\x00' in value:
            raise Refusal('Missing, empty or nonrepresentable secret value.')
        from om_password_manager import decode
        return decode(value)


def eligible(item):
    # A native placement (class NATIVE_NONEXPORTABLE, no `admitted`) is never eligible.
    if not isinstance(item, dict) or item.get('admitted') is not True or item.get('class') not in SERVABLE:
        raise Refusal('Credential is held; no value retrieval is admitted.')


def admit(catalog, capability_id, credential_id):
    """Pure admission for the admin executor's credential service: no IO, no values.

    credential_id is a native placement id, or ALIAS/NAME for a binding of an admin alias.
    Returns a copy of that placement or binding when it is the owner's, of an admissible class,
    and names the admin-executor consumer; raises Refusal otherwise. Which capability uses which
    credential is the capability table's `audience`, not a list kept here. The caller still opens
    a placement without following links and checks its owner, mode and shape at effect time.
    """
    try:
        checked_catalog(catalog)
    except Refusal:
        raise
    except (TypeError, ValueError, KeyError, AttributeError):
        raise Refusal('Invalid catalog shape.') from None
    if not isinstance(capability_id, str) or not CAPABILITY.fullmatch(capability_id):
        raise Refusal('Invalid capability id.')
    if not isinstance(credential_id, str):
        raise Refusal('Unknown credential; no fallback.')
    placement = catalog.get('native_placements', {}).get(credential_id)
    if placement is not None:
        if placement['class'] != NATIVE_CLASS or placement['owner'] != OWNER:
            raise Refusal('Native placement class or owner is not admissible.')
        if ADMIN_CONSUMER not in placement['consumers']:
            raise Refusal('Native placement is not for the admin executor.')
        return copy.deepcopy(placement)
    alias, separator, name = credential_id.partition('/')
    profile = catalog['aliases'].get(alias) if separator else None
    if profile is None or name not in profile['secrets']:
        raise Refusal('Unknown credential; no fallback.')
    if audience(profile) != ADMIN:
        raise Refusal('Coding credentials are never admitted to the admin executor.')
    item = profile['secrets'][name]
    eligible(item)
    if ADMIN_CONSUMER not in item.get('consumers', ()):
        raise Refusal('Admin credential is not for the admin executor.')
    return copy.deepcopy(item)


def response_limit(payload):
    """How much of an answer the client reads: om_pm_api.MAX_RESPONSE for a pm.* request (a tree or an audit of a
    full store), RESPONSE_LIMIT for everything else. The payload is the client's own request; nothing is raised
    from it."""
    request = None
    try:
        request = json.loads(payload)
    except ValueError:
        request = None
    operation = request.get('operation') if isinstance(request, dict) else None
    request = None
    return (om_vault_api.MAX_RESPONSE if isinstance(operation, str) and operation.startswith('vault.') else
            om_pm_api.MAX_RESPONSE if isinstance(operation, str) and operation.startswith('pm.') else RESPONSE_LIMIT)


def exchange(payload, *, on_dispatch=None):
    """One request to the root broker and its whole answer, bounded; the broker must be root."""
    limit = response_limit(payload)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(90)
        conn.connect(BROKER)
        if struct.unpack('3i',conn.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))[1] != 0:
            raise Refusal('Broker is not root-owned.')
        if on_dispatch is not None:
            on_dispatch()
        conn.sendall(payload)
        conn.shutdown(socket.SHUT_WR)
        chunks = []
        count = 0
        while True:
            part = conn.recv(min(65536, limit + 1 - count))
            if not part:
                break
            count += len(part)
            if count > limit:
                raise Refusal('Broker response exceeds limit.')
            chunks.append(part)
    return b''.join(chunks)


def broker_answer(data):
    """The broker's answer as JSON. It may hold values, so a malformed one is refused outside the except: the
    JSONDecodeError (its .doc is the answer) is never this refusal's __context__."""
    try:
        return json.loads(data, object_pairs_hook=no_duplicates)
    except ValueError:
        pass
    data = None
    raise Refusal('Broker returned an invalid response.')


def broker_values(operation, alias, expected, name=None):
    request = {'operation':operation, 'alias':alias}
    if name is not None:
        request['name'] = name
    response = broker_answer(exchange(json.dumps(request).encode('utf-8')))
    if (not isinstance(response, dict) or set(response) != {'ok','values'}
            or response['ok'] is not True or not isinstance(response['values'], dict)
            or set(response['values']) != set(expected)
            or any(not isinstance(v,str) or not v or '\x00' in v for v in response['values'].values())):
        raise Refusal('Broker refused or returned an invalid binding.')
    return response['values']


def execute(verb, alias=None, name=None, command=None):
    # This guard is in the module itself, so direct module invocation cannot skip it. A Password Manager value is
    # the broker's to refuse: it classifies the caller from the kernel and serves agents too (OD4).
    if verb == 'get' and alias not in PM_ALIASES:
        owner_shell(coding=True)
    try:
        catalog = checked_catalog(protected_json(CONFIG))
    except FileNotFoundError:
        if verb == 'status':
            print(json.dumps({'configured': False, 'connection': 'NOT_TESTED'}))
            return 0
        raise Refusal('Secrets catalog is not configured.') from None
    placements = catalog.get('native_placements', {})
    if verb == 'status':
        result = {'configured': True, 'schema_version': catalog['schema_version'],
                  'endpoint': catalog['endpoint'],
                  'organization_id': catalog.get('organization_id'),
                  'machine_identity_id': catalog.get('machine_identity_id'),
                  'aliases': sorted(catalog['aliases']),
                  'domain_access': copy.deepcopy(catalog.get('domain_access', {})),
                  'admin_aliases': sorted(a for a, p in catalog['aliases'].items() if audience(p) == ADMIN),
                  'native_placements': len(placements),
                  'native_placement_kinds': {k: sum(1 for e in placements.values() if e['kind'] == k)
                                             for k in sorted({e['kind'] for e in placements.values()})},
                  'connection': 'NOT_TESTED', 'authentication': 'NOT_TESTED', 'token_expiry': None}
        if catalog['schema_version'] in (4, 5):
            binding = catalog.get('password_manager')
            result['password_manager'] = None if binding is None else {
                'project_id': binding['project_id'], 'environments': list(binding['environments']),
                'aliases': [a for a, e in pm_aliases().items() if e in binding['environments']]}
        print(json.dumps(result))
        return 0
    if alias in PM_ALIASES:
        # Reserved in every schema; never a static alias, so never a run or runtime target.
        import om_pm_cli
        return om_pm_cli.execute(verb, catalog, alias, name, command)
    if alias == NATIVE and alias not in catalog['aliases']:
        # Native placements are metadata here; nothing in this module ever reads or serves them.
        if verb == 'list':
            print(json.dumps([{'name': n, 'kind': e['kind'], 'class': e['class'], 'audience': ADMIN,
                               'consumers': e['consumers']} for n, e in sorted(placements.items())]))
            return 0
        if verb == 'info':
            if name not in placements:
                raise Refusal('Unknown native placement.')
            print(json.dumps({**placements[name], 'audience': ADMIN}))
            return 0
        raise Refusal('Native placements are never exported, injected or served.')
    profile = catalog['aliases'].get(alias)
    if profile is None:
        raise Refusal('Unknown alias; no fallback.')
    admin = audience(profile) == ADMIN
    if verb == 'list':
        rows = [{'name': n, 'class': i['class'], 'admitted': i['admitted']} for n,i in sorted(profile['secrets'].items())]
        if admin:
            for row in rows:
                row.update(audience=ADMIN, consumers=profile['secrets'][row['name']]['consumers'])
        print(json.dumps(rows))
        return 0
    if verb in ('info', 'get'):
        item = profile['secrets'].get(name)
        if item is None:
            raise Refusal('Unknown secret binding.')
        if verb == 'info':
            target = om_vault_api.canonical(item['domain'], item['environment'], item['path'], item['key'])
            metadata = {**item, **({'audience': ADMIN} if admin else {}), 'target': target, 'target_ref': None}
            try:
                metadata.update(target=target, target_ref=om_vault_api.target_ref(target))
            except om_vault_api.TargetError:
                pass  # Older static bindings may not be addressable by the new grammar.
            print(json.dumps(metadata))
            return 0
        eligible(item)
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        value = broker_values('get', alias, {'value'}, name)['value']
        sys.stdout.buffer.write(value.encode('utf-8'))
        sys.stdout.buffer.flush()
        return 0
    if verb != 'run' or not command or admin or not profile['runtime']:
        raise Refusal('Run requires a command and a nonempty reviewed coding runtime allowlist.')
    # Build a deliberately small inherited environment; credentials in arbitrary
    # inherited names cannot leak through a blacklist.
    env = {k:v for k,v in os.environ.items() if k in {'HOME','USER','LOGNAME','LANG','LC_ALL','TERM','TZ','TMPDIR'}}
    env['PATH'] = '/usr/local/bin:/usr/bin'
    for variable, secret_name in profile['runtime'].items():
        eligible(profile['secrets'][secret_name])
        if variable in os.environ:
            raise Refusal('Runtime variable collides with inherited environment.')
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    env.update(broker_values('runtime', alias, profile['runtime']))
    # exec preserves child exit/signal behavior; no shell, extra process or .env file.
    os.execvpe(command[0], command, env)


#: What the CLI says for each refusal code; fixed text, never a value or a server diagnostic.
MESSAGES = {
    **{k: om_vault_api.MESSAGES[k] for k in om_vault_api.NEW_CODES},
    'refused': 'Refused: this context, request or account does not allow it; nothing was read or written.',
    'unavailable': 'The vault or the broker is unavailable; nothing was changed.',
    'busy': 'Another Password Manager write is in progress; nothing was written. Try again.',
    'not_bound': 'The Password Manager is not bound for this alias; see omctl help secrets password-manager.',
    'conflict': ('Conflict: the stored version is not the one expected; that write was not made. A move that '
                 'stopped here kept the changed key and recorded the move as interrupted: check both paths '
                 'with omctl secrets tree password-manager, then repeat with --acknowledge-unknown.'),
    'exists': 'That account folder already exists; nothing was written.',
    'absent': 'No such account, history entry, field or removed item; nothing was read or written.',
    'ambiguous': 'That name matches more than one account; use the qualified CATEGORY_SERVICE_ACCOUNT_FIELD form.',
    'rate_limited': 'The vault rate-limited this request; nothing was changed. Try again in a minute.',
    'foreign_keys': 'The account folder holds keys or folders OS does not manage; deal with them in Infisical first.',
    'malformed': 'A stored value or ACCOUNT record is malformed; OS does not pass it on.',
    'unknown_outcome': ('The write was sent but no valid answer came back: its outcome is unknown and was recorded. '
                        'Check it (omctl secrets tree password-manager), then write again with --acknowledge-unknown.'),
    'unresolved_unknown': ('An earlier write to this account has an unknown or interrupted outcome. Check it '
                           '(omctl secrets tree password-manager), then repeat with --acknowledge-unknown.'),
    'readback_mismatch': 'The write was answered, but the value read back differs; recorded. Check before writing again.',
    'clock_unsynchronized': 'The system clock is not synchronized, so OS gives no TOTP code; nothing was read.',
    **om_pm_api.MESSAGES,
}
#: The Password Manager's own verbs (om_pm_cli); get, list and info reach it on a reserved alias.
PM_VERBS = ('tree', 'set', 'remove', 'account', 'search', 'show', 'password', 'default', 'proposal', 'note',
            'import', 'sync', 'audit', 'removed', 'restore', 'purge', 'adopt', 'cert')
PM_READS = ('get', 'list', 'info')


def pm_target(args):
    """Route the first positional target, skipping known options and their values without reading input."""
    values = {'--label', '--expect-version', '--wait', '--target', '--entry', '--field'}
    flags = {'--stdin', '--json', '--acknowledge-unknown'}
    words = iter(args)
    for word in words:
        if word == '--':
            return next(words, None) in PM_ALIASES
        option = word.split('=', 1)[0]
        if option in values:
            if option == '--target':
                return False  # An opaque ordinary target never selects the Password Manager.
            if '=' not in word:
                next(words, None)
        elif word in flags:
            continue
        elif word.startswith('-'):
            return False  # Let the selected parser refuse an unknown option, without guessing its arity.
        else:
            return word in PM_ALIASES
    return False


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('verb', choices=['status','list','info','get','run','create','delete','recover','domain',*PM_VERBS])
    parser.add_argument('args', nargs=argparse.REMAINDER)
    a = parser.parse_args(argv)
    try:
        require_host(DEV_HOST, root=False)
        if a.verb == 'domain':
            import om_secrets_setup
            return om_secrets_setup.main(['domain', *a.args])
        if a.verb == 'get' and not pm_target(a.args) and (len(a.args) != 2 or ':' in a.args[0]
                                                       or any(word.startswith('--') for word in a.args)):
            import om_vault_cli
            return om_vault_cli.main('get', a.args)
        if a.verb in ('create', 'delete', 'recover') or (a.verb in ('tree', 'set')
                and not pm_target(a.args)):
            import om_vault_cli
            return om_vault_cli.main(a.verb, a.args)
        if a.verb in PM_VERBS or (a.verb in PM_READS and any(word in PM_ALIASES for word in a.args)):
            import om_pm_cli
            return om_pm_cli.main(a.verb, a.args)
        expected = {'status':0,'list':1,'info':2,'get':2}
        if a.verb == 'run':
            if len(a.args)<3 or a.args[1]!='--':
                raise Refusal('Use: omctl secrets run PROJECT -- COMMAND...')
            return execute('run', a.args[0], command=a.args[2:])
        if len(a.args)!=expected[a.verb]:
            raise Refusal('Incorrect arguments; see omctl help secrets.')
        return execute(a.verb, *a.args)
    except Coded as e:
        print(MESSAGES[e.code], file=sys.stderr)
        return 3
    except Explained as e:
        print(str(e), file=sys.stderr)
        return 3
    except (Refusal, OSError, ValueError, KeyError, TypeError):
        print('Secrets operation refused or unavailable; no values or server diagnostics emitted.', file=sys.stderr)
        return 3


if __name__ == '__main__':
    raise SystemExit(main())
