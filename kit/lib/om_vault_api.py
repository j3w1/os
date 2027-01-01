"""The ordinary domains' broker interface (PES #148): who may call what, the request shapes, the target grammar,
the refusal codes and the limits every side shares.

The ordinary domains are the five approved Infisical projects of the catalog's `domains` registry (the configured main project,
j3w1, providers, infrastructure-runtime, historical-exposure-review). The root secrets broker is the only process that
authenticates to them; its vault.* operations (om_vault) list them live and create, set and delete exact keys in the
domains whose Member grant the owner made and recorded in the catalog (schema 5 `domain_access`). The Password
Manager's own interface is om_pm_api; the two share the broker, its write lock, the kernel caller classification
(om_pm_api.principal) and the exact-value contract, and never each other's names.

Callers are classified from the kernel only (om_context.classify, om_pm_api.principal). No field of a request grants
authority: `label` is a client's note for the journal (a Hermes operation id, a terminal), never authority. A
request never names a project id: the broker maps the domain to its project from the catalog.

Domain names come from the validated deployment settings. Requests use call(), the broker client.
"""
from __future__ import annotations

import base64
import binascii
import json
import re

import om_pm_api as pm
import om_settings

# ---------- principals: the ordinary domains' caller matrix (R4) ----------

#: Live tree, plans, create, set and delete in a granted domain. The OM Browser controller (owner_ui and
#: controller), the relay, the om-hermes account, the browser and its children, typed executor steps and ambiguous
#: contexts are served nothing (om_pm_api.principal gives them no principal, or one outside these sets).
READERS = frozenset({pm.OWNER, pm.ADMIN_AGENT, pm.HERMES, pm.ORCA_AGENT, pm.CODING_WORKER})
WRITERS = READERS
#: Any ordinary writer restores a deleted or overwritten value under the same write contract (#289).
RESTORERS = WRITERS
#: Purging recovery items before their window ends: the owner's login shell only.
PURGERS = frozenset({pm.OWNER})
#: Private exact-target reads, including notes and tags; protected credentials remain excluded.
RAW_READERS = READERS

# ---------- operations ----------
# Each operation: exactly these fields (required, optional) and the principals it serves. A target is named by
# exactly one of TARGET_FORMS. The broker refuses any other field before it reads the catalog.

COMMON_OPTIONAL = frozenset({'label'})
#: `target` is the canonical DOMAIN:ENVIRONMENT:/PATH/KEY, `target_ref` the opaque form a tree answer carries,
#: `alias` + `name` a catalog alias's exact binding. Exactly one form per request; two are `ambiguous`.
TARGET_FORMS = (frozenset({'target'}), frozenset({'target_ref'}), frozenset({'alias', 'name'}))
TARGET_FIELDS = frozenset().union(*TARGET_FORMS)
WRITE_OPS = ('create', 'set', 'delete')
PLAN_OPS = WRITE_OPS + ('restore',)
OPERATIONS = {
    'vault.get': (set(), TARGET_FIELDS | {'field'}, RAW_READERS),
    # The live tree of the approved domains, or of one domain (and one environment); never a value, a comment or
    # secret metadata. Lists unresolved journal entries and counts recovery items.
    'vault.tree': (set(), {'domain', 'environment'}, READERS),
    # What a write would do, read live, without a value and without writing: the target's existence, version,
    # missing folders, the journal's blocking entries, and whether this caller may do it.
    'vault.plan': ({'op'}, TARGET_FIELDS | {'item', 'expected_version', 'create_folders'}, READERS),
    # create refuses an existing key (expected_version, when given, must be 0); set changes the value of an
    # existing key and nothing else; delete removes exactly one key. value_b64: base64 of the exact UTF-8 bytes.
    'vault.create': ({'value_b64'}, TARGET_FIELDS | {'expected_version', 'create_folders', 'acknowledge_unknown'}, WRITERS),
    'vault.set': ({'value_b64'}, TARGET_FIELDS | {'expected_version', 'acknowledge_unknown'}, WRITERS),
    'vault.delete': (set(), TARGET_FIELDS | {'expected_version', 'acknowledge_unknown'}, WRITERS),
    # Recovery (R6): the items a set or delete kept (metadata only), and the restore of one, which writes the kept
    # value back to its own target (a create when the key is gone, a set when it exists) under the write contract.
    'vault.recovery': (set(), {'domain'}, READERS),
    'vault.restore': ({'item'}, {'expected_version', 'acknowledge_unknown'}, RESTORERS),
    # The owner frees recovery room now: exactly the items named, all or nothing.
    'vault.purge': ({'items'}, set(), PURGERS),
}
#: Requests that hold a value get a larger bound; everything else MAX_REQUEST.
MAX_REQUEST = 4096
MAX_VALUE = 64 * 1024                       # UTF-8 bytes of one ordinary value
MAX_REQUEST_BY_OP = {'vault.create': 4 * ((MAX_VALUE + 2) // 3) + 4096,
                     'vault.set': 4 * ((MAX_VALUE + 2) // 3) + 4096,
                     'vault.purge': 32 * 1024}
MAX_RESPONSE = pm.MAX_RESPONSE              # a tree of every domain and environment
MAX_PURGE_ITEMS = 1000

# ---------- the target grammar (R2) ----------

#: The approved ordinary domains; `owner-recovery` is never one (it is refused as `excluded` wherever it is named).
DOMAINS = om_settings.vault_domains(om_settings.core_snapshot())
MAIN_PROJECT = DOMAINS[0]
OWNER_RECOVERY = 'owner-recovery'
ENVIRONMENT = re.compile(r'[a-z0-9][a-z0-9-]{0,31}\Z')
#: Infisical folder names: letters, digits, dash and underscore. A folder listed with another name is shown in the
#: tree as not addressable, never renamed or guessed.
FOLDER = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z')
KEY = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,254}\Z')
MAX_DEPTH = 20                              # folders below the root; Infisical lists 20 levels deep
#: Keys that are, or look like, CE's or a vault's authentication material (the same names the catalog refuses for
#: aliases and runtime variables, om_secrets.FORBIDDEN_ENV, plus the bootstrap's own field names). They are never
#: listed (the tree counts them as `reserved_hidden`), targeted, written, deleted or recovered.
RESERVED_KEY = re.compile(r'(?:INFISICAL|CE_SECRETS|OM_SECRETS|VAULT)_', re.I)
RESERVED_NAMES = frozenset({'clientid', 'clientsecret'})
REF_PREFIX = 'ce1.'


class TargetError(ValueError):
    """A target that is not well formed or not addressable here; `.code` is unknown_target or excluded."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def reserved(key) -> bool:
    return isinstance(key, str) and (bool(RESERVED_KEY.match(key)) or key.casefold() in RESERVED_NAMES)


def checked_path(path) -> str:
    """'/' or '/A/B/…', each segment a FOLDER, at most MAX_DEPTH deep, no trailing or doubled slash."""
    if not isinstance(path, str) or not path.startswith('/'):
        raise TargetError('unknown_target', 'A path starts with /.')
    if path == '/':
        return path
    parts = path[1:].split('/')
    if len(parts) > MAX_DEPTH or not all(FOLDER.fullmatch(p) for p in parts):
        raise TargetError('unknown_target', 'A path is /FOLDER/… with letters, digits, - and _, 20 levels at most.')
    return path


def checked_key(key) -> str:
    if not isinstance(key, str) or not KEY.fullmatch(key):
        raise TargetError('unknown_target', 'A key is letters, digits, _, . and - (starting with a letter, digit or '
                                            '_), at most 255 characters.')
    if reserved(key):
        raise TargetError('excluded', 'Authentication material (INFISICAL_*, OM_SECRETS_*, VAULT_* and the '
                                      'bootstrap\'s fields) is never a target.')
    return key


def canonical(domain, environment, path, key) -> str:
    """DOMAIN:ENVIRONMENT:/PATH/KEY (the key alone after the root: DOMAIN:ENVIRONMENT:/KEY)."""
    return domain + ':' + environment + ':' + (path.rstrip('/') + '/' + key)


def parse_target(text) -> dict:
    """{domain, environment, path, key} of a canonical target, checked against the grammar (not the catalog: the
    broker also checks the domain's registry entry, its grant and its recorded environments)."""
    if not isinstance(text, str) or len(text) > 1024:
        raise TargetError('unknown_target', 'A target is DOMAIN:ENVIRONMENT:/PATH/KEY.')
    parts = text.split(':', 2)
    if len(parts) != 3:
        raise TargetError('unknown_target', 'A target is DOMAIN:ENVIRONMENT:/PATH/KEY.')
    domain, environment, rest = parts
    if domain == OWNER_RECOVERY:
        raise TargetError('excluded', 'owner-recovery is never a machine domain.')
    if domain not in DOMAINS:
        raise TargetError('unknown_target', 'Unknown domain; the approved domains are ' + ', '.join(DOMAINS) + '.')
    if not ENVIRONMENT.fullmatch(environment):
        raise TargetError('unknown_target', 'An environment is a lowercase slug, for example prod.')
    if not rest.startswith('/') or rest.endswith('/'):
        raise TargetError('unknown_target', 'A target is DOMAIN:ENVIRONMENT:/PATH/KEY.')
    path, key = rest.rsplit('/', 1)
    path = checked_path(path or '/')
    key = checked_key(key)
    if canonical(domain, environment, path, key) != text:
        raise TargetError('unknown_target', 'A target is DOMAIN:ENVIRONMENT:/PATH/KEY.')
    return {'domain': domain, 'environment': environment, 'path': path, 'key': key}


def target_ref(text) -> str:
    """The opaque reference a tree answer carries for a canonical target."""
    parse_target(text)
    return REF_PREFIX + base64.urlsafe_b64encode(text.encode('utf-8')).decode('ascii').rstrip('=')


def from_ref(ref) -> dict:
    """The parsed target of a reference; refused unless it is exactly what target_ref makes."""
    text = None
    if isinstance(ref, str) and ref.startswith(REF_PREFIX) and len(ref) <= 1400:
        body = ref[len(REF_PREFIX):]
        try:
            text = base64.urlsafe_b64decode(body + '=' * (-len(body) % 4)).decode('utf-8')
        except (binascii.Error, UnicodeError, ValueError):
            text = None
    if text is None:
        raise TargetError('unknown_target', 'Not a target reference from omctl secrets tree --json.')
    found = parse_target(text)
    if target_ref(text) != ref:
        raise TargetError('unknown_target', 'Not a target reference from omctl secrets tree --json.')
    return found


def target_form(request) -> frozenset:
    """Which TARGET_FORMS the request uses: exactly one, or `ambiguous` (two) / `unknown_target` (none)."""
    present = [form for form in TARGET_FORMS if form & set(request)]
    if len(present) > 1:
        raise TargetError('ambiguous', 'Name the target one way: target, target_ref, or alias and name.')
    if not present or not present[0] <= set(request):
        raise TargetError('unknown_target', 'Name the target: target, target_ref, or alias and name.')
    return present[0]


# ---------- values (R7): the Password Manager's exact-value contract ----------

def value_from_b64(text) -> str:
    """The exact UTF-8 text of canonical base64 (nonempty, no NUL, at most MAX_VALUE bytes); ValueError otherwise.
    The broker stores it in Infisical through om_password_manager.encode (verbatim, or ce-enc:b64: where the vault
    would trim or expand it) and every CE read decodes it exactly (om_password_manager.decode)."""
    return pm.from_b64(text, MAX_VALUE)


def to_b64(value) -> str:
    return pm.to_b64(value)


# ---------- answers, journal and recovery ----------

TREE_SCHEMA = 'ce-vault-tree/v1'
#: Why a domain or environment is partial. A partial tree is never shown as complete; the CLI exits 1.
PARTIAL_REASONS = ('rate_limited', 'denied', 'missing_environment', 'paginated', 'depth_limit', 'unavailable',
                   'environments_unrecorded')
#: get is a private exact-target read; reveal is Hermes's owner-directed alias reveal.
KEY_OPS = ('get', 'reveal', 'set', 'delete')
FOLDER_OPS = ('create',)
JOURNAL_STATUSES = ('pending', 'applied', 'failed', 'unknown', 'interrupted')
OPEN = ('pending', 'unknown', 'interrupted')    # an open entry blocks its target until a write acknowledges it
#: What a journal entry holds: never a value, a fingerprint or anything derived from one, a comment or a tag.
JOURNAL_FIELDS = ('id', 'time', 'principal', 'mode', 'unit', 'label', 'op', 'target', 'item', 'version_before',
                  'version_after', 'status', 'code', 'concurrent_change', 'metadata_preserved', 'acknowledged',
                  'settled_at')
#: A recovery item (R6): the exact stored form a set or delete replaced, root-only in the broker's state, with its
#: metadata. Only `vault.restore` uses the value; answers carry the metadata only.
RECOVERY_DAYS = pm.RECOVERY_DAYS
RECOVERY_ITEM = re.compile(r'v[0-9a-f]{16}\Z')
RECOVERY_FIELDS = ('id', 'target', 'op', 'version', 'saved_at', 'purge_after', 'by', 'outcome', 'restored')
MAX_RECOVERY_ITEMS = 5000
MAX_RECOVERY_BYTES = 32 * 1024 * 1024       # the recovery file; a write that would need more is `recovery_full`
MAX_JOURNAL_SETTLED = 1000                  # settled journal entries kept (open ones are always kept)

# ---------- refusal codes ----------

#: The vault.* answers' codes ({"ok":false,"code":...}): om_pm_api's shared words plus these.
NEW_CODES = frozenset({'not_granted', 'excluded', 'unknown_target', 'folder_missing', 'recovery_full'})
CODES = frozenset({'refused', 'unavailable', 'busy', 'conflict', 'exists', 'absent', 'ambiguous', 'rate_limited',
                   'malformed', 'unknown_outcome', 'unresolved_unknown', 'readback_mismatch', 'too_large',
                   'not_found'}) | NEW_CODES
#: What the CLI says for each code on a vault command; fixed text, never a value or a server diagnostic.
MESSAGES = {
    'refused': 'Refused: this context or request may not do that here; nothing was read or written.',
    'unavailable': 'The vault or the broker is unavailable; nothing was changed.',
    'busy': 'Another secrets write is in progress; nothing was written. Try again.',
    'conflict': 'The key\'s version is not the one expected; nothing was written. Look again (omctl secrets '
                'tree) and repeat with the current --expect-version.',
    'exists': 'That key already exists; nothing was written. To change its value use omctl secrets set.',
    'absent': 'That key does not exist; nothing was written. To add it use omctl secrets create.',
    'ambiguous': 'Name the target one way only: DOMAIN:ENVIRONMENT:/PATH/KEY, --target REF, or ALIAS NAME.',
    'rate_limited': 'The vault rate-limited this request; nothing was changed. Try again in a minute.',
    'malformed': 'The stored value is malformed (a broken ce-enc: form); OS does not pass it on or replace it.',
    'unknown_outcome': ('The write may have been made, but its outcome is unknown. OS never repeats it automatically. '
                        'Check the key (omctl secrets tree), then write again with --acknowledge-unknown.'),
    'unresolved_unknown': ('An earlier write to this key has an unknown outcome. Check it (omctl secrets tree), '
                           'then repeat with --acknowledge-unknown. OS never replays a write by itself.'),
    'readback_mismatch': ('The write could not be verified by readback; its outcome is unknown. '
                          'Check the key (omctl secrets tree) before an acknowledged new write.'),
    'too_large': 'The value or request exceeds its documented limit; nothing was written.',
    'not_found': 'No such recovery item; see omctl secrets recover.',
    'not_granted': ('That domain has no recorded write grant, so OS does not write there; nothing was sent. The owner '
                    'grants Member in Infisical and records it with sudo omctl secrets domain.'),
    'excluded': ('owner-recovery and authentication material (INFISICAL_*, OM_SECRETS_*, VAULT_* keys and the '
                 'bootstrap) are never listed, targeted or written.'),
    'unknown_target': ('Unknown target: name an approved domain, a recorded environment, a path and a key, as '
                       'omctl secrets tree shows them. Nothing falls back to the root or to prod.'),
    'folder_missing': ('The folder does not exist; nothing was written. Repeat with --create-folders to create it '
                       'inside this domain and environment.'),
    'recovery_full': ('OS keeps every overwritten or deleted value for 30 days and has no room left for this one; '
                      'nothing was written. The owner frees room with omctl secrets recover purge.'),
}


def valid_write_result(result, op):
    """A success envelope without the write receipt is still a missing answer."""
    required = {'target', 'op', 'version_before', 'version_after', 'concurrent_change', 'journal_id'}
    if (not required <= set(result) or result['op'] != op or type(result['version_before']) is not int
            or result['version_before'] < 0 or type(result['concurrent_change']) is not bool
            or not isinstance(result['journal_id'], str) or not result['journal_id']):
        return False
    if op == 'delete':
        if result['version_after'] is not None:
            return False
    elif type(result['version_after']) is not int or result['version_after'] < 1:
        return False
    try:
        parse_target(result['target'])
    except TargetError:
        return False
    return True


def call(request, *, exchange=None):
    """One broker request. Only a valid answer settles a dispatched write's outcome."""
    import om_secrets as s
    writing = request.get('operation') in {'vault.create', 'vault.set', 'vault.delete', 'vault.restore'}
    dispatched = False

    def dispatch():
        nonlocal dispatched
        dispatched = True

    payload = json.dumps(request, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    code = None
    try:
        if exchange is None:
            raw = s.exchange(payload, on_dispatch=dispatch)
        else:
            # An injected transport has no dispatch callback, so invoking it may send the request.
            dispatch()
            raw = exchange(payload)
        response = s.broker_answer(raw)
    except Exception:
        code = 'unknown_outcome' if writing and dispatched else 'unavailable'
    finally:
        payload = None
    if code is None:
        if (isinstance(response, dict) and response.get('ok') is True and set(response) == {'ok', 'result'}
                and isinstance(response['result'], dict)):
            result = response['result']
            if not writing or valid_write_result(result, request['operation'].removeprefix('vault.')):
                return result
            raise s.Coded('unknown_outcome')
        if (isinstance(response, dict) and response.get('ok') is False and set(response) == {'ok', 'code'}
                and isinstance(response['code'], str) and response['code'] in CODES):
            code = response['code']
        else:
            code = 'unknown_outcome' if writing else 'unavailable'
    # Raise outside handlers: a malformed answer or transport exception may retain private bytes.
    raise s.Coded(code)
