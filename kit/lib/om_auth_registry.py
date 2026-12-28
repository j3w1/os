"""The one provider-authentication registry.

``auth check``, ``auth heal``, ``host check --auth``, the console's Accounts section and rebuild
readiness all read ``PROVIDERS``. None of them keeps its own provider list.

Each provider is declared once: what it is, whether this host needs it, how its state is
probed without side effects, and how it is repaired from a headless SSH terminal. A credential
file being present is secondary metadata. Codex and Claude native status report local state;
the other verifiable adapters ask the provider, without starting a model session.

Only stdlib and om_core at module scope. Credential values never enter argv, results, reports or
logs.
"""
from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import re
import subprocess

from om_core import GITHUB_USER, HOME, OWNER, _DEPLOY, as_owner

# ---------- states: one finite vocabulary for JSON, CLI and the console ----------
AUTHENTICATED = 'AUTHENTICATED'      # the provider answered and the identity is the expected one
REAUTH_REQUIRED = 'REAUTH_REQUIRED'  # a session exists but the provider says it must be renewed
MISSING = 'MISSING'                  # no credential at all
WRONG_IDENTITY = 'WRONG_IDENTITY'    # authenticated, but as someone other than expected
TOKEN_INVALID = 'TOKEN_INVALID'      # a credential exists and the provider rejects it
POLICY_DENIED = 'POLICY_DENIED'      # authenticated, but lacks a required entitlement or scope
UNREACHABLE = 'UNREACHABLE'          # network or provider outage: not a credential fault
NOT_TESTED = 'NOT_TESTED'            # no side-effect-free interface, or not inspectable here
BLOCKED = 'BLOCKED'                  # tool missing, or no safe headless repair exists
NA = 'N/A'                           # not applicable on this host

STATES = (AUTHENTICATED, REAUTH_REQUIRED, MISSING, WRONG_IDENTITY, TOKEN_INVALID,
          POLICY_DENIED, UNREACHABLE, NOT_TESTED, BLOCKED, NA)
#: States a repair can fix. UNREACHABLE, NOT_TESTED, BLOCKED and N/A are never "repaired":
#: re-logging in cannot fix an outage, an unknown, a missing tool or an absent provider.
REPAIRABLE = (REAUTH_REQUIRED, MISSING, WRONG_IDENTITY, TOKEN_INVALID)

# ---------- applicability ----------
REQUIRED, OPTIONAL, CONDITIONAL = 'required', 'optional', 'conditional'

# ---------- repair classes ----------
DEVICE_OAUTH = 'device_oauth'        # provider prints a URL and code; the owner approves on your workstation
OOB_OAUTH = 'oob_oauth'              # provider prints a URL; the owner pastes the code back
TOKEN_PROMPT = 'token_prompt'        # the provider CLI's own hidden token prompt
API_KEY_PROMPT = 'api_key_prompt'    # CE's hidden prompt, written owner-only
OWNER_PROCEDURE = 'owner_procedure'  # no safe automatic repair; the exact steps are reported
NONE = 'none'
GIT_CREDENTIAL_SETUP = 'git_credential_setup'  # non-interactive; preserves the existing login
REPAIR_KINDS = (DEVICE_OAUTH, OOB_OAUTH, TOKEN_PROMPT, API_KEY_PROMPT, OWNER_PROCEDURE, NONE,
                GIT_CREDENTIAL_SETUP)

GITHUB_OWNER = GITHUB_USER
DOCTL_CONTEXT = _DEPLOY['accounts']['doctl_context']

CHECK_SCHEMA = 'ce-auth-check/v1'
HEAL_SCHEMA = 'ce-auth-heal/v1'


@dataclasses.dataclass(frozen=True)
class Repair:
    """How one provider is repaired from a headless owner terminal. argv never holds a secret."""
    kind: str
    argv: tuple = ()
    post: tuple = ()                 # follow-up argv tuples run only after a successful repair
    needs_tty: bool = True
    needs_secret: bool = False       # the owner types or pastes secret material
    device_flow: bool = False        # a provider-supported device/OOB flow; no local browser
    may_use_om_secret: bool = False  # an existing CE secret may be injected instead
    note: str = ''


@dataclasses.dataclass(frozen=True)
class Provider:
    id: str
    title: str
    applicability: str               # REQUIRED, OPTIONAL or CONDITIONAL
    method: str                      # short human label of the native credential mode
    credential_mode: str             # oauth_session | api_token | api_key | account | unknown
    repair: Repair
    login: str | None = None         # `omctl auth login PROVIDER` name, when one exists
    setup_id: str | None = None      # om_inventory.SETUP id used by rebuild readiness
    expected_identity: str = ''
    credential_paths: tuple = ()     # secondary metadata only: presence never means healthy
    billing_note: str = ''
    credential_env: tuple = ()       # precedence-ordered variable names; never their values


PROVIDERS = (
    Provider('github', 'GitHub', REQUIRED, 'device OAuth', 'oauth_session',
             Repair(DEVICE_OAUTH, ('gh', 'auth', 'login', '--web', '--git-protocol', 'https',
                                   '--hostname', 'github.com'),
                    post=(('gh', 'auth', 'setup-git', '--hostname', 'github.com'),), device_flow=True,
                    note='Enter the one-time code at github.com/login/device on your workstation.'),
             login='github', setup_id='github-auth', expected_identity=GITHUB_OWNER,
             credential_paths=('.config/gh/hosts.yml',), credential_env=('GH_TOKEN', 'GITHUB_TOKEN')),
    Provider('codex', 'Codex', REQUIRED, 'device OAuth', 'oauth_session',
             Repair(DEVICE_OAUTH, ('codex', 'login', '--device-auth'), device_flow=True,
                    note='Approve the device code on your workstation. No API-key fallback.'),
             login='codex', setup_id='codex-auth', credential_paths=('.local/state/codex/auth.json',),
             billing_note='ChatGPT subscription login; an API key would change billing.'),
    Provider('vercel', 'Vercel', REQUIRED, 'device OAuth', 'oauth_session',
             Repair(DEVICE_OAUTH, ('vercel', 'login'), device_flow=True,
                    note='Approve the device code on your workstation. Never a token on the command line.'),
             login='vercel', setup_id='vercel-auth',
             credential_paths=('.local/share/com.vercel.cli/auth.json',), credential_env=('VERCEL_TOKEN',)),
    Provider('doctl', 'DigitalOcean', REQUIRED, 'API token', 'api_token',
             Repair(TOKEN_PROMPT, ('doctl', 'auth', 'init', '--context', DOCTL_CONTEXT),
                    post=(('doctl', 'auth', 'switch', '--context', DOCTL_CONTEXT),), needs_secret=True,
                    note='Paste the DigitalOcean token at doctl\'s hidden prompt.'),
             login='doctl', setup_id='doctl-auth', expected_identity=DOCTL_CONTEXT,
             credential_paths=('.config/doctl/config.yaml',), credential_env=('DIGITALOCEAN_ACCESS_TOKEN',)),
    Provider('neon-account', 'Neon account', REQUIRED, 'API key', 'api_key',
             Repair(API_KEY_PROMPT, ('omctl', 'auth', 'login', 'neon-account', '--replace', 'apply'),
                    needs_secret=True, note='Account-wide key from the Neon Console; never `neon auth`.'),
             login='neon-account', setup_id='neon-keys', credential_paths=('.config/neon/account.env',)),
    Provider('neon-org', 'Neon org', OPTIONAL, 'API key', 'api_key',
             Repair(API_KEY_PROMPT, ('omctl', 'auth', 'login', 'neon-org', '--replace', 'apply'),
                    needs_secret=True, note='Organization key; tested with an org-scoped read, never `me`.'),
             login='neon-org', credential_paths=('.config/neon/org-main.env',)),
    Provider('claude', 'Claude', OPTIONAL, 'account OAuth', 'oauth_session',
             Repair(OOB_OAUTH, ('claude', 'auth', 'login', '--claudeai'), device_flow=True,
                    note='Open the printed URL on your workstation and paste the code back. Never ANTHROPIC_API_KEY.'),
             credential_paths=('.local/state/claude/.credentials.json',),
             billing_note='Subscription login; an API key would switch to usage billing.',
             credential_env=('CLAUDE_CODE_OAUTH_TOKEN', 'ANTHROPIC_AUTH_TOKEN')),
    Provider('junie', 'Junie', OPTIONAL, 'selected mode', 'account',
             Repair(OWNER_PROCEDURE, needs_tty=True,
                    note='JetBrains account login has no headless flow; a token mode must be selected explicitly.'),
             credential_paths=('.junie/secure_credentials.json',),
             billing_note='JUNIE_API_KEY or BYOK is usage-billed; never substituted silently.'),
    Provider('agy', 'Antigravity', OPTIONAL, 'Google account', 'oauth_session',
             Repair(OWNER_PROCEDURE, needs_tty=True,
                    note='Sign in interactively by running agy in an owner SSH or Orca terminal.'),
             credential_paths=('.gemini/antigravity-cli/antigravity-oauth-token',),
             billing_note='Google account login; GEMINI_API_KEY is usage-billed and never substituted silently.'),
    Provider('hermes-codex', 'Hermes Codex', CONDITIONAL, 'device OAuth', 'oauth_session',
             Repair(OWNER_PROCEDURE, ('omctl', 'host', 'hermes', 'chat', '--', 'auth', 'add', 'openai-codex'),
                    device_flow=True,
                    note='OM Hermes\'s own Codex account; pauses the Hermes gateway while it runs.'),
             setup_id='hermes-codex', credential_paths=('/home/om-hermes/.hermes/auth.json',)),
)

IDS = tuple(p.id for p in PROVIDERS)


def by_id(provider_id: str) -> Provider:
    for provider in PROVIDERS:
        if provider.id == provider_id:
            return provider
    raise KeyError(provider_id)


@dataclasses.dataclass
class Status:
    """One provider's normalized live answer. Every field is safe to print and to store."""
    id: str
    state: str
    applicable: bool = True
    required: bool = False
    identity: str = ''               # account login, context name or org id; never a secret
    source: str = ''                 # which credential won (file, env override, gh fallback, ...)
    detail: str = ''                 # one sanitized sentence
    next: str = ''                   # the exact next owner action, or ''
    facts: dict = dataclasses.field(default_factory=dict)

    def healthy(self) -> bool:
        return self.state == AUTHENTICATED


def applicable(provider: Provider) -> bool:
    """Whether this host needs the provider. CONDITIONAL providers decide live."""
    if provider.applicability != CONDITIONAL:
        return True
    if provider.id == 'hermes-codex':
        return pathlib.Path('/opt/om-hermes/current').exists()
    return False


def probe(provider: Provider) -> Status:
    """The provider's live, side-effect-free answer. Never raises."""
    required = provider.applicability == REQUIRED
    try:
        if not applicable(provider):
            return Status(provider.id, NA, applicable=False, required=False,
                          detail='Not applicable on this host.')
        adapter = _ADAPTERS.get(provider.id)
        if adapter is None:
            return Status(provider.id, NOT_TESTED, required=required, detail='No live probe adapter.')
        status = adapter(provider)
        status.required = required
        # Only selected facts leave the adapter. Never relay provider stdout/stderr.
        status.identity = safe_text(status.identity)
        status.source = safe_text(status.source)
        status.detail = safe_text(status.detail)
        status.facts = safe_facts(status.facts)
        return status
    except Exception as exc:  # one failing provider never hides the others
        return Status(provider.id, NOT_TESTED, required=required,
                      detail='Probe error: ' + type(exc).__name__, facts={'exception_type': type(exc).__name__})


#: provider id -> adapter(provider) -> Status. Filled by the adapters below.
_ADAPTERS: dict = {}


def row(provider: Provider, status: Status) -> dict:
    """The JSON row for one provider: the schema every consumer reads."""
    result = {
        'id': provider.id,
        'title': provider.title,
        'applicability': provider.applicability,
        'applicable': status.applicable,
        'required': status.required,
        'state': status.state,
        'healthy': status.healthy(),
        'verifiable': verifiable(provider),
        'identity': status.identity,
        'expected_identity': provider.expected_identity,
        'method': provider.method,
        'source': status.source,
        'detail': status.detail,
        'next': status.next,
        'repair': {
            'kind': provider.repair.kind,
            'needs_tty': provider.repair.needs_tty,
            'needs_secret': provider.repair.needs_secret,
            'device_flow': provider.repair.device_flow,
            'note': provider.repair.note,
        },
        'billing_note': provider.billing_note,
        'facts': status.facts,
    }
    result['next'] = plan_step(result)['next']
    return result


def verifiable(provider: Provider) -> bool:
    """Whether this adapter can verify authentication in the calling context."""
    if provider.id in ('junie', 'agy', 'hermes-codex'):
        return False
    return True


def plan_step(r: dict) -> dict:
    """One source for planned actions and check-row next guidance; no probing or mutation."""
    provider = by_id(r['id'])
    repair = provider.repair
    step = {'id': r['id'], 'title': r['title'], 'state': r['state'], 'action': 'skip',
            'repair_kind': repair.kind, 'repair_action': 'login', 'owner_interaction': False,
            'needs_tty': repair.needs_tty, 'needs_secret': repair.needs_secret,
            'device_flow': repair.device_flow, 'command': '', 'reason': '', 'next': ''}
    if not r['applicable'] or r['healthy']:
        step['reason'] = 'healthy' if r['healthy'] else 'not applicable'
        return step
    if (provider.id == 'github' and r['state'] == POLICY_DENIED
            and r.get('identity') == provider.expected_identity
            and r.get('facts', {}).get('git_credential_helper_gh') is False):
        step.update(action='repair', repair_action=GIT_CREDENTIAL_SETUP, repair_kind=GIT_CREDENTIAL_SETUP,
                    needs_tty=False, needs_secret=False, device_flow=False,
                    command='gh auth setup-git --hostname github.com',
                    reason='Configure the Git credential helper using the existing GitHub login.',
                    next='omctl auth heal apply')
        return step
    if r['state'] == NOT_TESTED:
        step.update(action='hold', reason='State could not be verified here; diagnose before changing credentials.',
                    next='Re-run omctl auth check; review the diagnostic detail in the owner shell.')
        if provider.id == 'hermes-codex':
            step['next'] = ('Read-only: sudo omctl host hermes status shows whether the Hermes Codex credential '
                            'is present; signing in pauses the Hermes gateway.')
        elif r.get('verifiable') is False:
            step['next'] = ('Not verifiable without a model session; nothing to do unless the tool itself '
                            'reports an authentication error.')
        return step
    if 'env override' in r.get('source', ''):
        variable = r['source'].split(' env override', 1)[0]
        step.update(action='hold', reason='An environment credential overrides stored login; review it in the owner shell before repairing.',
                    next='Review ' + variable + ' in the owner shell; it overrides stored login.')
        return step
    if r['state'] in REPAIRABLE and repair.kind not in (OWNER_PROCEDURE, NONE):
        step.update(action='repair', owner_interaction=True, command=' '.join(repair.argv),
                    reason=repair.note, next='omctl auth heal apply')
        return step
    step['action'] = 'hold'
    step['reason'] = {
        UNREACHABLE: 'Provider or network unreachable; a new login cannot fix an outage. Re-check later.',
        BLOCKED: r['detail'] or 'No safe headless repair.',
        POLICY_DENIED: 'Review the provider scope, entitlement or credential mode in the owner shell.',
    }.get(r['state'], repair.note or 'Owner procedure required.')
    if provider.id == 'hermes-codex' and r['state'] in REPAIRABLE:
        step['reason'] = repair.note
        step['next'] = ' '.join(repair.argv)
    elif repair.kind == OWNER_PROCEDURE:
        step['reason'] = r.get('detail') or repair.note
        step['next'] = step['reason'] + ' ' + repair.note
    else:
        step['next'] = step['reason']
    return step


def summary(rows: list) -> dict:
    live = [r for r in rows if r['applicable']]
    return {
        'applicable': len(live),
        'healthy': sum(1 for r in live if r['healthy']),
        'unhealthy': [r['id'] for r in live if not r['healthy']],
        'required_unhealthy': [r['id'] for r in live if r['required'] and not r['healthy']],
        'repairable': [r['id'] for r in live if r['state'] in REPAIRABLE],
    }


def check(providers=None) -> dict:
    """Probe every provider, one at a time, and return the ``auth check`` payload."""
    rows = [row(p, probe(p)) for p in (PROVIDERS if providers is None else providers)]
    return {'schema': CHECK_SCHEMA, 'providers': rows, 'summary': summary(rows)}


def status_of(payload: dict) -> str:
    """omctl.model status: ok only when every applicable required provider is healthy."""
    return 'ok' if not payload['summary']['required_unhealthy'] else 'warn'


def env_for_probe() -> dict:
    """A probe environment that cannot prompt, colour or open a browser."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(('ORCA_', 'CODEX_HOME'))}
    env.update({'NO_COLOR': '1', 'CI': '1', 'BROWSER': '/usr/bin/true', 'HOME': str(HOME),
                'CODEX_HOME': str(HOME / '.local/state/codex'), 'GH_PROMPT_DISABLED': '1',
                'CLAUDE_CONFIG_DIR': str(HOME / '.local/state/claude'),
                'XDG_CONFIG_HOME': str(HOME / '.config'), 'XDG_CACHE_HOME': str(HOME / '.cache'),
                'XDG_DATA_HOME': str(HOME / '.local/share'), 'XDG_STATE_HOME': str(HOME / '.local/state'),
                'PATH': '/usr/local/bin:/usr/bin', 'GIT_TERMINAL_PROMPT': '0',
                'NO_UPDATE_NOTIFIER': '1', 'VERCEL_TELEMETRY_DISABLED': '1',
                'DISABLE_AUTOUPDATER': '1', 'JUNIE_SKIP_UPDATE_CHECK': '1',
                'AGY_CLI_DISABLE_AUTO_UPDATE': 'true'})
    return env


def safe_text(value, secrets=()) -> str:
    """Sanitize selected public fields, also removing arbitrary env credential values."""
    from om_redact import sanitize
    text = str(value or '')
    sensitive = tuple(v for k, v in os.environ.items() if len(v) >= 8 and re.search(r'TOKEN|API_KEY|SECRET|PASSWORD', k))
    for secret in (*secrets, *sensitive):
        if secret:
            text = text.replace(secret, '[REDACTED]')
    return sanitize(text)[0].strip()[:240]


def safe_facts(value):
    if isinstance(value, dict):
        return {k: safe_facts(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [safe_facts(v) for v in value]
    return safe_text(value) if isinstance(value, str) else value


def executable(provider_id):
    """Owner tool paths; Codex bypasses the CE clipboard wrapper."""
    from om_toolchain import LAUNCHERS
    if provider_id == 'github':
        return '/usr/bin/gh'
    if provider_id == 'doctl':
        return '/usr/bin/doctl'
    if provider_id.startswith('neon-'):
        return str(HOME / '.npm-global/bin/neon')
    return str(LAUNCHERS[provider_id])


def _run(provider_id, args, env=None):
    argv = [executable(provider_id), *args]
    if not pathlib.Path(argv[0]).is_file():
        return 127, '', ''
    if os.geteuid() == 0:
        # Values (especially NEON_API_KEY) stay in the child environment, never argv.
        # as_owner supplies the protected drop; pin PATH again inside it for tool children.
        argv = as_owner(['/usr/bin/env', 'PATH=/usr/local/bin:/usr/bin', *argv])
    try:
        result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, timeout=20,
                                cwd=HOME, env=env if env is not None else env_for_probe())
        return result.returncode, result.stdout, result.stderr
    except FileNotFoundError:
        return 127, '', ''
    except subprocess.TimeoutExpired:
        return 124, '', ''  # Timeout exceptions may themselves contain credential-bearing output.
    except PermissionError:
        return 126, '', ''


# A credential rejection names the credential: "invalid API token", "the specified token is not
# valid". A bare "invalid" or "not valid" is not enough: an outage or proxy page parsed as JSON
# reads "invalid json response body" or "... is not valid JSON" on Node 24, and is not a login fault.
_NOUN = r'(?:tokens?|api[ _-]?keys?|credentials?|sessions?)'
_QUALIFIER = r'(?:(?:access|oauth|api|auth|authentication|bearer|personal|refresh|specified|provided) ){0,2}'
_REJECTED = re.compile(
    r'\b401\b'
    r'|\binvalid ' + _QUALIFIER + _NOUN + r'\b'
    r'|\b' + _NOUN + r'\b(?: (?:in|from) \S+)? (?:is |are |was |were )?invalid\b'
    r'|(?<!unexpected )\b' + _NOUN + r'\b[^.\n]{0,80}?\b(?:is|are|was|were) (?:not valid|invalid)\b(?!\s*json)')


def _state(rc, text):
    """Classify a native failure in memory; none of its raw text is retained."""
    text = text.lower()
    if rc == 127:
        return BLOCKED
    if rc == 126:
        return NOT_TESTED
    # Explicit credential failures win over outage words and unrelated trace identifiers.
    if any(w in text for w in ('expired', 'reauth', 're-auth', 'session is no longer')):
        return REAUTH_REQUIRED
    if _REJECTED.search(text) or any(w in text for w in (
            'bad credentials', 'unauthorized', 'not authorized', 'authentication failed')):
        return TOKEN_INVALID
    if re.search(r'\b403\b', text) or any(w in text for w in (
            'forbidden', 'permission denied', 'insufficient scope', 'entitlement')):
        return POLICY_DENIED
    if rc == 124 or re.search(r'\b50[234]\b', text) or any(w in text for w in ('timed out', 'timeout', 'econn', 'enotfound',
            'connection refused', 'connection reset', 'network', 'no such host', 'dns',
            'service unavailable', 'bad gateway', 'fetch failed',
            'error connecting', 'unable to connect', 'failed to connect', 'could not resolve')):
        return UNREACHABLE
    if any(w in text for w in ('not logged', 'not signed', 'no token', 'no credentials', 'login required',
                             'not authenticated', 'authenticate with', 'run gh auth login')):
        return MISSING
    return NOT_TESTED


_DETAIL = {
    BLOCKED: 'Provider CLI is missing; install the reviewed developer tools.',
    NOT_TESTED: 'Provider did not return a verifiable authentication answer.',
    UNREACHABLE: 'Provider or network unreachable; re-check later.',
    REAUTH_REQUIRED: 'Provider session has expired; renew the login.',
    TOKEN_INVALID: 'Provider rejected the credential.',
    POLICY_DENIED: 'Provider denied access; review scope or entitlement.',
    MISSING: 'No provider login configured.',
}


def _answer(p, state, detail='', **kw):
    return Status(p.id, state, detail=detail or _DETAIL.get(state, ''), **kw)


def _json(stdout):
    try:
        return json.loads(stdout)
    except (ValueError, TypeError):
        return None


def _error_text(out, err):
    """Classify only error messages, never structured identities or request/trace ids."""
    doc = _json(out)
    def message(value):
        if isinstance(value, str):
            return value
        if isinstance(value, dict):
            return ' '.join(message(value.get(k)) for k in ('message', 'error', 'errors', 'detail'))
        if isinstance(value, list):
            return ' '.join(message(item) for item in value)
        return ''
    text = err + ' ' + (message(doc) if doc is not None else out)
    return re.sub(r'(?i)\b(?:request|trace)[ _-]?id\s*[:=]\s*\S+', '', text)


def env_source(provider):
    """A credential's winning environment source, without returning its value."""
    return next((key + ' env override' for key in provider.credential_env if os.environ.get(key)), '')


def _github(p):
    rc, out, err = _run(p.id, ['auth', 'status', '--json', 'hosts'])
    doc = _json(out)
    hosts = doc.get('hosts', {}) if isinstance(doc, dict) else {}
    accounts = hosts.get('github.com', []) if isinstance(hosts, dict) else []
    account = next((a for a in accounts if isinstance(a, dict) and a.get('active')), None)
    source = env_source(p) or '~/.config/gh/hosts.yml'
    if account is None:
        return _answer(p, _state(rc, _error_text(out, err)) if rc or err else MISSING, source=source)
    # gh --json exits zero even if its own state says the active token is invalid.
    if account.get('state') != 'success':
        state = _state(rc, _error_text(json.dumps({'error': account.get('error')}), err))
        if state == NOT_TESTED and account.get('state') == 'timeout':
            state = UNREACHABLE
        return _answer(p, TOKEN_INVALID if state == NOT_TESTED else state, source=source)
    login = str(account.get('login') or '')
    state = AUTHENTICATED if login == p.expected_identity else WRONG_IDENTITY
    env = env_for_probe()
    argv = ['/usr/bin/git', 'config', '--global', '--get-all', 'credential.https://github.com.helper']
    if os.geteuid() == 0:
        argv = as_owner(['/usr/bin/env', 'PATH=/usr/local/bin:/usr/bin', *argv])
    try:
        git = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             env=env, cwd=HOME, text=True, timeout=20)
        helpers = [s.strip() for s in git.stdout.splitlines() if s.strip()]
        if git.returncode == 0:
            helper = bool(helpers) and bool(re.search(r'(?:^|[/ ])gh auth git-credential(?: |$)', helpers[-1]))
        elif git.returncode == 1 and not git.stdout.strip() and not git.stderr.strip():
            helper = False  # git config --get-all found no matching key
        else:
            helper = None  # a failed read does not establish a missing helper
    except (OSError, subprocess.TimeoutExpired):
        helper = None
    detail = ('Logged in to github.com.' if state == AUTHENTICATED else 'GitHub account differs from the expected owner.')
    if helper is None:
        detail += ' Git credential helper could not be inspected; re-check later.'
        if state == AUTHENTICATED:
            state = NOT_TESTED
    else:
        detail += ' Git credential helper ' + ('configured.' if helper else 'needs gh auth setup-git --hostname github.com.')
        if state == AUTHENTICATED and not helper:
            state = POLICY_DENIED
    return _answer(p, state, detail, identity=login, source=source,
                   facts={'git_credential_helper_gh': helper, 'host': 'github.com', 'active': True,
                          'token_source': str(account.get('tokenSource', '')),
                          'git_protocol': str(account.get('gitProtocol', '')),
                          'scopes': account.get('scopes', [])})


def _codex(p):
    rc, out, err = _run(p.id, ['login', 'status'])
    text = (out + err).lower()
    if rc == 0 and 'logged in using chatgpt' in text:
        return _answer(p, AUTHENTICATED, 'Logged in using ChatGPT.', source='~/.local/state/codex/auth.json')
    if rc == 0 and ('api key' in text or 'api-key' in text):
        return _answer(p, POLICY_DENIED, 'API-key mode is not the subscription route; select ChatGPT login.',
                       source='API-key mode')
    return _answer(p, _state(rc, text))


def _vercel(p):
    rc, out, err = _run(p.id, ['whoami', '--json', '--non-interactive'])
    doc = _json(out)
    source = env_source(p) or '~/.local/share/com.vercel.cli/auth.json'
    if isinstance(doc, dict) and doc.get('loggedIn') is False:
        return _answer(p, MISSING, source=source)
    if rc == 0 and isinstance(doc, dict):
        user = doc.get('user', doc)
        login = user.get('username') if isinstance(user, dict) else None
        if login:
            return _answer(p, AUTHENTICATED, 'Vercel login accepted.', identity=str(login),
                           source=source)
    return _answer(p, _state(rc, _error_text(out, err)), source=source)


def _doctl(p):
    source = env_source(p) or 'context ' + DOCTL_CONTEXT
    rc, out, err = _run(p.id, ['auth', 'list'])
    if rc:
        return _answer(p, _state(rc, _error_text(out, err)), source=source)
    if not re.search(r'(?m)^\s*' + re.escape(DOCTL_CONTEXT) + r'(?:\s|$)', out):
        return _answer(p, MISSING, f'DigitalOcean context {DOCTL_CONTEXT} is missing.', source=source)
    rc, out, err = _run(p.id, ['account', 'get', '--context', DOCTL_CONTEXT, '-o', 'json'])
    doc = _json(out)
    account = doc[0] if isinstance(doc, list) and doc else doc
    if rc == 0 and isinstance(account, dict):
        status = account.get('status')
        if status == 'active':
            return _answer(p, AUTHENTICATED, 'Account active.', identity=DOCTL_CONTEXT,
                           source=source, facts={'account_status': 'active'})
        if status:
            return _answer(p, POLICY_DENIED, 'DigitalOcean account is not active.', source=source)
    return _answer(p, _state(rc, _error_text(out, err)), source=source)


def _file_owner_uid():
    if os.geteuid() == 0:
        import pwd
        return pwd.getpwnam(OWNER).pw_uid
    return os.getuid()


def _neon(p):
    from om_auth import load_neon, read_owned_text
    if not pathlib.Path(executable(p.id)).is_file():
        return _answer(p, BLOCKED)
    path = HOME / p.credential_paths[0]
    source = '~/' + p.credential_paths[0]
    try:
        owner_uid = _file_owner_uid()
        key = load_neon(path, owner_uid=owner_uid)
    except FileNotFoundError:
        return _answer(p, MISSING, 'Neon key file is missing.', source=source)
    except PermissionError:
        return _answer(p, NOT_TESTED, 'Neon key file is not readable here.', source=source)
    except ValueError:
        return _answer(p, BLOCKED, 'Neon key file must contain one owner-only key assignment.', source=source)
    env = env_for_probe()
    env['NEON_API_KEY'] = key
    if p.id == 'neon-account':
        args = ['me', '-o', 'json', '--no-analytics']
        identity = ''
    else:
        try:
            identity = read_owned_text(HOME / '.config/neon/default-org', owner_uid=owner_uid,
                                       max_bytes=1024).strip()
        except (OSError, ValueError):
            identity = ''
        if not re.fullmatch(r'org-[a-z0-9-]+', identity):
            return _answer(p, BLOCKED, 'Select an organization with omctl auth login neon-context --org-id ID apply.', source=source)
        args = ['projects', 'list', '--org-id', identity, '-o', 'json', '--no-analytics']
    rc, out, err = _run(p.id, args, env)
    del key, env
    if rc == 0 and isinstance(_json(out), (dict, list)):
        return _answer(p, AUTHENTICATED, 'Account key accepted.' if p.id == 'neon-account' else 'Organization key accepted.',
                       identity=identity, source=source)
    return _answer(p, _state(rc, _error_text(out, err)), source=source)


def _claude(p):
    env = env_for_probe()
    override = bool(env.pop('ANTHROPIC_API_KEY', None))
    rc, out, err = _run(p.id, ['auth', 'status', '--json'], env)
    doc = _json(out)
    source = env_source(p) or '~/.local/state/claude/.credentials.json'
    facts = {'anthropic_api_key_override': override}
    if rc == 0 and isinstance(doc, dict) and doc.get('loggedIn'):
        method = str(doc.get('authMethod', ''))
        state = AUTHENTICATED if method in ('claude.ai', 'oauth', 'subscription', 'oauth_token') else POLICY_DENIED
        detail = 'Subscription login.' if state == AUTHENTICATED else 'Claude login is not the subscription route.'
        if override:
            detail += ' ANTHROPIC_API_KEY override would change billing; ignored by this probe.'
        return _answer(p, state, detail, source=source, facts=facts)
    state = _state(rc, _error_text(out, err))
    if isinstance(doc, dict) and doc.get('loggedIn') is False and state == NOT_TESTED:
        state = MISSING
    detail = _DETAIL.get(state, '') + (' ANTHROPIC_API_KEY override would change billing; ignored by this probe.' if override else '')
    return _answer(p, state, detail, source=source, facts=facts)


def junie_mode():
    """Explicit owner choice; absent settings mean account, never a billing fallback."""
    from om_auth import read_owned_text
    path = HOME / '.config/om/auth.json'
    try:
        mode = json.loads(read_owned_text(path, owner_uid=_file_owner_uid())).get('junie_mode', 'account')
        if mode not in ('account', 'token'):
            raise ValueError('invalid Junie mode')
        return mode
    except FileNotFoundError:
        return 'account'


def _junie(p):
    if not pathlib.Path(executable(p.id)).is_file():
        return _answer(p, BLOCKED)
    try:
        mode = junie_mode()
    except (OSError, ValueError, AttributeError):
        return _answer(p, BLOCKED, 'Junie mode configuration must be owner-only JSON selecting account or token.')
    detail = 'Junie has no status command without a model session; repair requires an owner procedure.'
    if mode == 'token':
        detail += ' Token mode selected; use reviewed OS secrets delivery, never a token in argv.'
    return _answer(p, NOT_TESTED, detail, source=mode + ' mode', facts={'mode': mode, 'repair_state': BLOCKED})


def _agy(p):
    if not pathlib.Path(executable(p.id)).is_file():
        return _answer(p, BLOCKED)
    present = (HOME / p.credential_paths[0]).is_file()
    detail = ('Antigravity CLI has no status command without a model session; '
              + ('credential present.' if present else 'sign in interactively by running agy in an owner SSH or Orca terminal.'))
    return _answer(p, NOT_TESTED, detail,
                   source='~/.gemini/antigravity-cli/antigravity-oauth-token' if present else '',
                   facts={'credential_present': present, 'repair_state': BLOCKED})


def _hermes_codex(p):
    import om_hermes_paths as hp
    # Reuse status_model's access guard and auth.codex_login_present semantics only. Calling
    # the entire status_model would inspect unrelated state and launch storage/service probes.
    if not os.access(hp.HOME, os.X_OK):
        return _answer(p, NOT_TESTED, 'Needs sudo to inspect Hermes state; live authentication needs a gateway pause.')
    present = (hp.HERMES_HOME / 'auth.json').is_file()
    return _answer(p, NOT_TESTED if present else MISSING,
                   'Credential present; live authentication needs a gateway pause.' if present else 'Hermes Codex login is missing.',
                   facts={'codex_login_present': present})


_ADAPTERS.update({'github': _github, 'codex': _codex, 'vercel': _vercel, 'doctl': _doctl,
                  'neon-account': _neon, 'neon-org': _neon, 'claude': _claude,
                  'junie': _junie, 'agy': _agy, 'hermes-codex': _hermes_codex})
