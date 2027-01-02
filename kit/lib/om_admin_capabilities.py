"""The CE administrator's typed operations: what OM Hermes can ask CE to do natively (4.0.0).

Each row is one operation the executor knows how to perform reliably, with typed inputs, the
targets it touches, the profile it runs under, the credential it uses (by id, never by value), the
locks it takes, its native effect and how that effect is read back, and representative positive and
negative cases the test suite runs.

The table is a catalogue of reliable native operations, not a permission ceiling: work it does not
describe runs through owner.exec, the owner-level executor. The class letter says what kind of work
a row is, never who must approve it (nothing is approved per operation in 4.0.0):

  O  observe          answered at once, read only
  R  routine repair   the monitor's standing upkeep (bounded, model-free)
  M  change           runs at once on a verified owner instruction
  D  disruptive       runs at once; CE first sends the owner the row's one-line notice

Ephemeral values (4.5.0, PES #149 PoD#18). Hermes may read and give Password Manager values (OD4), but the
operation record never holds one. A row says so in two fields:

- `ephemeral_in`: inputs that never enter `args`. The request carries them beside its args
  (`{"ephemeral": {name: text}}`); admission checks them here, puts them in one sealed memory file and hands
  that to the root step on its stdin. They are in no record, digest, plan, result or log, so a row that takes
  one is never deduplicated by instruction (the record cannot tell two values apart): its client_ref names the
  action.
- `ephemeral_out`: what the step returns once to the caller waiting on it (the row runs --wait). The executor
  prints it on the pipe systemd-run --pipe gives it, admission hands it to that one reply, and nothing writes
  it to the operation, its result, a notice or a log. A lost reply loses it; nothing keeps it for later.

CE's redaction (om_redact) still scrubs every stored result, as a second line behind these rules.

The catalogue uses deployment settings and performs no operations on its targets.
"""
from __future__ import annotations

from functools import lru_cache
import re
from om_core import GITHUB_USER
from dataclasses import dataclass
from ipaddress import IPv4Network
from types import MappingProxyType

import om_agents
import om_pm_api as pmapi
import om_vault_api as vaultapi
from om_core import DEV_HOST, EDGE_HOST, _DEPLOY
from omctl.registry import PINS_UNAVAILABLE

TEST_NET_1 = IPv4Network((bytes((192, 0, 2, 0)), 24))  # RFC 5737

CLASSES = ('O', 'R', 'M', 'D')
CLASS_NAMES = {'O': 'observe', 'R': 'routine repair', 'M': 'change', 'D': 'disruptive'}
#: Family codes of the table, named for people (the CLI and docs/run/ADMIN.md).
FAMILIES = {
    'O': 'Observations',
    'G': 'GitHub, through the owner\'s existing login',
    'git': 'Git pushes',
    'T': 'Task worktrees',
    'P': 'Pod objectives',
    'D': 'This machine',
    'E': 'Gateway',
    'A': 'The administrator\'s own controls',
    'X': 'Owner-level execution',
    'R': 'Fixed OS roles',
    'W': 'Work overview and decisions',
}
PROFILES = {
    'broker-read': 'the Hermes broker itself, reading root-owned OS records; no unit, no credential',
    'owner-confined': 'a transient unit as j3w1 under the worker invariant (NoNewPrivileges, no ~/.ssh, no bus)',
    'govx': 'a transient om-govx unit: a dynamic uid of its own, credentials only via LoadCredential',
    'root': 'a transient root unit running root-owned OS code over protected bytes',
    'internal': 'the admission service itself: records only',
    'owner': 'a transient om-admin unit as the owner, with sudo: owner-level authority, not a sandbox',
}
PEERS = ('hermes', 'monitor', 'owner', 'relay')
RELAY_WORK_CAPABILITIES = frozenset({'work.handover', 'work.how_decided'})
STATUSES = ('required', 'optional', 'deferred')
FRONT_RUNTIME_SECONDS = 1800
SWITCH_FRONT_MARGIN_SECONDS = 120
SWITCH_BATCH_MAX = 8

ID = re.compile(r'[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*){1,3}\Z')
@lru_cache(maxsize=4)
def _repo_pattern(github_user: str) -> re.Pattern[str]:
    return re.compile(re.escape(github_user) + r'/[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z')


REPO_FULL = _repo_pattern(GITHUB_USER)
PROJECT = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z')
SLUG = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?\Z')
SHA = re.compile(r'[0-9a-f]{40}\Z')
#: A tool `--system --only` can update on its own (om_machine_update.ONLY_TOOLS).
ONLY_TOOL = re.compile(r'(claude|junie|agy|pnpm|codex|vercel|neonctl|oh-my-zsh|hermes)\Z')
#: Shared by protected push and PR admission and execution.
PROTECTED_BRANCH_PREFIXES = ('om/', 'hermes/', 'orca/', 'agent/')
BRANCH = re.compile(
    r'(?!(?:main|orca/ce-lead|orca/ce-director)\Z|os/)'
    r'(?:' + '|'.join(map(re.escape, PROTECTED_BRANCH_PREFIXES)) + r')'
    r'(?!.*\.\.)(?!.*\.lock\Z)[a-z0-9](?:[a-z0-9._-]{0,78}[a-z0-9])?\Z'
)
OP = re.compile(r'op-[0-9a-f]{12}\Z')
CLIENT_REF = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}\Z')
PREVIEW = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?\Z')
REL_PATH = re.compile(r'(?!/)(?!.*(?:^|/)\.\.(?:/|$))[A-Za-z0-9._/@+-]{1,400}\Z')
#: A path inside a task worktree: as REL_PATH, and no component may start with .git (the broker's rule).
TASK_PATH = re.compile(r'(?!/)(?!.*(?:^|/)\.\.(?:/|$))(?!(?:.*/)?\.git)[A-Za-z0-9._/@+-]{1,400}\Z')
#: Units whose journal Hermes may read (O12) and units it may start as routine repair (D6).
JOURNAL_UNITS = ('om-hermes.service', 'om-telegram-relay.service', 'orca-serve.service',
                 'om-project-audit.service', 'om-preview-local-expire.service', 'om-monitor.service',
                 'tailscaled.service', 'sshd.service', 'nginx.service')
START_UNITS = ('om-project-audit.service', 'om-preview-local-expire.service')


class Invalid(ValueError):
    """An input the table refuses; `code` names the rule for tests and receipts."""

    def __init__(self, code, message, *, field=None, journal_message=None):
        super().__init__(message)
        self.code = code
        self.journal_field = field
        self.journal_message = journal_message


def _missing_input(name):
    message = 'Missing input: ' + name + '.'
    return Invalid('missing', message, field='args.' + name, journal_message=message)


# ---------- typed inputs ----------

@dataclass(frozen=True)
class Field:
    kind: str                         # text | line | command | int | bool | choice | regex | repo | project | list | object | objects | preview_hostname
    #                                   | value (an exact value: ephemeral inputs only)
    required: bool = True
    max: int = 0                      # characters for text, value for int, items for list
    min: int = 0
    choices: tuple = ()
    pattern: re.Pattern | None = None
    help: str = ''


def _control_free(value: str, *, newlines: bool) -> bool:
    for ch in value:
        o = ord(ch)
        if ch in '\n\t' and newlines:
            continue
        if o < 32 or o == 127 or 0x200b <= o <= 0x200f or 0x202a <= o <= 0x202e or 0x2066 <= o <= 0x2069:
            return False
    return True


def hp_configurable() -> tuple:
    import om_hermes_paths
    return om_hermes_paths.CONFIGURABLE


def _credential(value: str) -> list[str]:
    """The kinds of credential written literally in an input (om_redact.credential_literals): a token, a key
    block, a JWT, a URL with a password, a secret-named setting or header given a literal value. A value
    read inside a command (`$(omctl secrets get …)`, `$VAR`) is the way to do it and never refused."""
    try:
        from om_redact import credential_literals
    except ImportError:          # pragma: no cover - om_redact ships with the kit
        return []
    return credential_literals(value)


def check_field(name: str, spec: Field, value, ctx: dict):
    k = spec.kind
    if k == 'command':
        if not isinstance(value, str) or not value.strip():
            raise Invalid('type', name + ' must be non-empty text.')
        if len(value) > spec.max:
            raise Invalid('too_long', name + ' exceeds ' + str(spec.max) + ' characters.')
        if not _control_free(value, newlines=True):
            raise Invalid('control_characters', name + ' contains control or bidirectional characters.')
        found = _credential(value)
        if found:
            raise Invalid('secret_shaped', name + ' holds ' + found[0] + ' written literally; read the value inside '
                          'the command with omctl secrets get instead.')
        return value
    if k in ('text', 'line'):
        if not isinstance(value, str) or not value.strip():
            raise Invalid('type', name + ' must be non-empty text.')
        if len(value) > spec.max:
            raise Invalid('too_long', name + ' exceeds ' + str(spec.max) + ' characters.')
        if not _control_free(value, newlines=(k == 'text')):
            raise Invalid('control_characters', name + ' contains control or bidirectional characters.')
        found = _credential(value)
        if found:
            raise Invalid('secret_shaped', name + ' contains ' + found[0] + '; OS never stores or publishes one.')
        return value
    if k == 'int':
        if type(value) is not int or not spec.min <= value <= spec.max:
            raise Invalid('range', name + ' must be an integer in ' + str(spec.min) + '..' + str(spec.max) + '.')
        return value
    if k == 'preview_hostname':
        from om_core import preview_hostname
        if isinstance(value, str):
            try:
                return preview_hostname(value)
            except ValueError:
                pass
        raise Invalid('format', name + ' must be a full preview hostname.')
    if k == 'bool':
        if type(value) is not bool:
            raise Invalid('type', name + ' must be true or false.')
        return value
    if k == 'choice':
        if value not in spec.choices:
            raise Invalid('choice', name + ' must be one of ' + ', '.join(map(str, spec.choices)) + '.')
        return value
    if k == 'regex':
        if not isinstance(value, str) or not spec.pattern.fullmatch(value):
            raise Invalid('format', name + ' has an invalid format.')
        return value
    if k == 'repo':
        if not isinstance(value, str) or not _repo_pattern(GITHUB_USER).fullmatch(value):
            raise Invalid('repo', f'{name} must be {GITHUB_USER}/<name>.')
        return value
    if k == 'project':
        if not isinstance(value, str) or not PROJECT.fullmatch(value) or value not in ctx.get('projects', ()):
            raise Invalid('project', name + ' must name a registered OS project.')
        return value
    if k == 'object':
        if not isinstance(value, dict):
            raise Invalid('type', name + ' must be an object.')
        return value
    if k == 'objects':
        if isinstance(value, list) and spec.max > 0 and len(value) > spec.max:
            count = (len(value) + spec.max - 1) // spec.max
            raise Invalid('list', f'{name} has {len(value)} entries. Please split into {count} batches '
                          f'of at most {spec.max} targets.',
                          journal_message=f'{name} permits at most {spec.max} targets.')
        if (not isinstance(value, list) or not spec.min <= len(value) <= spec.max
                or any(not isinstance(item, dict) for item in value)):
            raise Invalid('list', name + ' must be a bounded list of objects.')
        return value
    if k == 'list':
        if not isinstance(value, list) or not spec.min <= len(value) <= spec.max:
            raise Invalid('list', name + ' must be a list of ' + str(spec.min) + '..' + str(spec.max) + ' items.')
        if len(set(map(str, value))) != len(value):
            raise Invalid('list', name + ' must not repeat items.')
        for item in value:
            if spec.pattern is ONLY_TOOL and item == 'copilot':
                from om_retired import retirement_message
                raise Invalid('retired_tool', retirement_message())
            if not isinstance(item, str) or (spec.pattern and not spec.pattern.fullmatch(item)) or \
                    (spec.choices and item not in spec.choices):
                raise Invalid('format', name + ' holds an invalid item.')
        return value
    if k == 'value':
        # Exact bytes (R13): nothing trimmed or normalized, credential-shaped text expected. The refusal is fixed
        # words and the field's name, never the value.
        try:
            return pmapi.checked_text(value, spec.max)
        except ValueError:
            raise Invalid('value', name + ' must be nonempty UTF-8 text without NUL, at most ' + str(spec.max)
                          + ' bytes.') from None
    raise Invalid('kind', 'Unknown field kind ' + k)


# ---------- the row ----------

@dataclass(frozen=True)
class Capability:
    id: str
    family: str
    summary: str
    cls: str
    status: str
    inputs: dict
    targets: str
    profile: str
    effect: str
    readback: str
    peers: tuple = ('hermes', 'owner')
    audience: tuple = ()              # credential ids each step receives (native placements, admin aliases)
    dependencies: tuple = ()          # trusted code and endpoints the row relies on
    locks: tuple = ()                 # resource lock templates, {name} from inputs
    idempotency: str = 'none'
    cancel: str = 'none'              # none | between-steps | native
    positive: tuple = ()              # input dicts that must validate
    negative: tuple = ()              # (input dict, refusal code) pairs that must be refused
    implemented: str = ''             # the milestone it shipped in; '' = in the table, refused at runtime
    planned: str = ''                 # the milestone it is planned for, while not implemented
    note: str = ''
    notice: str = ''                  # D rows: the one line CE sends the owner before it starts
    repeatable: bool = False          # done again on purpose under one instruction (tests, CI, commands)
    ephemeral_in: dict | None = None  # {name: Field}: values beside args, never recorded (module docstring)
    ephemeral_out: str = ''           # what the step returns once to its waiting caller, never recorded

    def validate(self, args, ctx=None) -> dict:
        """Normalized inputs, or Invalid. Unknown keys are refused, never ignored."""
        ctx = ctx or {}
        if not isinstance(args, dict):
            raise Invalid('type', 'Arguments must be an object.', field='args',
                          journal_message='Arguments must be an object.')
        unknown = set(args) - set(self.inputs)
        for name in sorted(unknown):
            if (self.id, name) in MOVED:
                raise Invalid('moved', MOVED[(self.id, name)])
        if unknown & set(self.ephemeral_in or ()):
            # Refused before anything is recorded; the message names the field, never its text.
            raise Invalid('ephemeral', ', '.join(sorted(unknown & set(self.ephemeral_in))) + ' never goes in args: '
                          'send it in the request\'s `ephemeral` object, which OS keeps out of every record.')
        if unknown:
            raise Invalid('unknown_key', 'Unknown input: ' + ', '.join(sorted(unknown)) + '.', field='args',
                          journal_message='Arguments contain unknown fields.')
        out = {}
        for name, spec in self.inputs.items():
            if name not in args:
                if spec.required:
                    raise _missing_input(name)
                continue
            try:
                out[name] = check_field(name, spec, args[name], ctx)
            except Invalid as error:
                # check_field's templates use schema names and limits only.
                error.journal_field = 'args.' + name
                error.journal_message = error.journal_message or str(error)
                raise
        extra = FAMILY_CHECKS.get(self.family)
        if extra:
            extra(self, out, ctx)
        return out

    def ephemeral_values(self, given, args) -> dict:
        """The request's ephemeral inputs, checked like args ({} when it carries none), or Invalid. Every
        refusal names a field at most, never what it holds."""
        if given is None:
            given = {}
        if not isinstance(given, dict):
            raise Invalid('ephemeral', '`ephemeral` must be an object of named texts.', field='ephemeral',
                          journal_message='Ephemeral input must be an object of named texts.')
        spec = self.ephemeral_in or {}
        if given and not spec:
            raise Invalid('ephemeral', self.id + ' takes no ephemeral input.')
        if set(given) - set(spec):
            raise Invalid('ephemeral', 'Unknown ephemeral input; ' + self.id + ' takes '
                          + ', '.join(sorted(spec)) + '.', field='ephemeral',
                          journal_message='Ephemeral input contains unknown fields.')
        out = {}
        for name, field in spec.items():
            if name in given:
                try:
                    out[name] = check_field(name, field, given[name], {})
                except Invalid as error:
                    error.journal_field = 'ephemeral.' + name
                    error.journal_message = error.journal_message or str(error)
                    raise
            elif field.required:
                raise Invalid('missing', 'Missing ephemeral input: ' + name + '.', field='ephemeral.' + name,
                              journal_message='Required ephemeral input is missing.')
        extra = EPHEMERAL_CHECKS.get(self.id)
        if extra:
            extra(self, args, set(out))
        return out

    def locks_for(self, args) -> tuple:
        extra = ('orca',) if self.id == 'dev.system.maintain' and isinstance(args, dict) and args.get('reboot') is True else ()
        return tuple(sorted({*(t.format(**args) for t in self.locks), *extra}))

    def describe(self) -> dict:
        # Ephemeral inputs are listed with the inputs (that is what Hermes reads), marked as such.
        inputs = {k: _field_doc(v) for k, v in self.inputs.items()}
        inputs.update({k: dict(_field_doc(v), ephemeral=True) for k, v in (self.ephemeral_in or {}).items()})
        return {'id': self.id, 'family': self.family, 'summary': self.summary, 'class': self.cls,
                'class_name': CLASS_NAMES[self.cls], 'status': self.status,
                'implemented': bool(self.implemented), 'planned': self.planned,
                'inputs': inputs, 'ephemeral_output': self.ephemeral_out,
                'targets': self.targets, 'profile': self.profile,
                'audience': list(self.audience), 'dependencies': list(self.dependencies), 'locks': list(self.locks),
                'effect': self.effect, 'readback': self.readback, 'idempotency': self.idempotency,
                'cancel': self.cancel, 'peers': list(self.peers), 'notice': self.notice, 'note': self.note}


def _field_doc(spec: Field) -> dict:
    doc = {'kind': spec.kind, 'required': spec.required}
    if spec.max:
        doc['max'] = spec.max
    if spec.min:
        doc['min'] = spec.min
    if spec.choices:
        doc['choices'] = list(spec.choices)
    if spec.pattern is not None:
        doc['pattern'] = spec.pattern.pattern
    if spec.help:
        doc['help'] = spec.help
    return doc


# ---------- family checks beyond single fields ----------

def _github_checks(cap, args, ctx):
    # CE appends its own operation marker; text that already carries one could pass for another operation.
    if any(isinstance(args.get(k), str) and re.search(r'<!--\s*ce-op:', args[k]) for k in ('body', 'title')):
        raise Invalid('marker', 'the text holds an OS operation marker; OS adds its own.')
    if cap.id == 'github.read':
        kind = args['kind']
        needs = {'issue': {'number'}, 'pull': {'number'}, 'comments': {'number'}, 'reviews': {'number'},
                 'review_comments': {'number'}, 'file': {'path', 'ref'}, 'checks': {'ref'}, 'runs': set(),
                 'run_jobs': {'run_id'}, 'repo': set()}[kind]
        given = {k for k in ('number', 'path', 'ref', 'run_id') if k in args}
        if given != needs:
            raise Invalid('shape', 'github.read ' + kind + ' takes exactly: ' + (', '.join(sorted(needs)) or 'no extra inputs') + '.')
        if 'page' in args and kind not in ('comments', 'reviews', 'review_comments'):
            raise Invalid('shape', 'page is for comments, reviews and review comments, 100 to a page.')
    if cap.id == 'github.issue.edit' and not ({'title', 'body', 'state'} & set(args)):
        raise Invalid('shape', 'github.issue.edit needs at least one of title, body, state.')
    if cap.id == 'github.pr.create' and args.get('base') == args.get('head'):
        raise Invalid('shape', 'head and base must differ.')
    if cap.id == 'github.attribution':
        if args.get('body_editors') and args['object'] != 'issue':
            raise Invalid('shape', 'Body editor history is an issue observation only.')
        if args.get('scope_source') and args['object'] != 'issue_comment':
            raise Invalid('shape', 'Amendment scope observation is an issue comment only.')
        needs = {'issue': {'number'}, 'pull': {'number'}, 'issue_comment': {'id'}, 'review_comment': {'id'},
                 'review': {'id', 'number'}}[args['object']]
        if {k for k in ('id', 'number') if k in args} != needs:
            raise Invalid('shape', 'A ' + args['object'] + ' is cited by exactly its ' + ' and '.join(sorted(needs)) + '.')
    if cap.id == 'github.pr.merge' and args.get('override_failed_checks') and not args.get('consequence'):
        raise Invalid('consequence', 'Merging past failed checks needs the consequence OS tells the owner first.')
    if cap.id == 'github.labels.delete':
        from om_core import OWNER
        from om_start_ready import HOLD_LABEL, READY_LABEL

        is_os_repo = str(args.get('repo', '')).casefold() == f'{OWNER}/os'.casefold()
        prefixes = ('priority:', 'release:', 'wait:', 'on-hold:') if is_os_repo else ('priority:', 'release:')
        for name in args['names']:
            if name in ('.', '..') or _credential(name) or not _control_free(name, newlines=False):
                raise Invalid('format', 'names holds an invalid label name.')
            folded = name.casefold()
            if folded in (READY_LABEL, HOLD_LABEL) or folded.startswith(prefixes):
                raise Invalid('protected_label', 'OS workflow labels are protected.')


#: Inputs a row stopped taking, and where they went (a documented change, PES #149 R16): refused by name.
MOVED = {('secrets.pm.account.add', 'note'): 'Notes are values (4.5.0, R5) and never enter an operation record: set '
                                             'it with secrets.pm.note, the note in `ephemeral`.',
         ('secrets.pm.account.edit', 'note'): 'Notes are values (4.5.0, R5) and never enter an operation record: set '
                                              'it with secrets.pm.note, the note in `ephemeral`.'}


def _owner_checks(cap, args, ctx):
    if cap.id in VAULT_ROWS:
        _vault_checks(cap, args)
    if cap.id == 'secrets.pm.account.edit' and 'note' in (args.get('clear') or ()):
        raise Invalid('moved', 'A note is cleared with secrets.pm.note {"clear": true} (4.5.0: notes are values).')
    if cap.id == 'secrets.pm.account.edit':
        changes = set(args) - {'alias', 'account', 'clear'}
        if not changes and not args.get('clear'):
            raise Invalid('shape', 'secrets.pm.account.edit changes at least one field or clears one.')
        if changes & set(args.get('clear') or ()):
            raise Invalid('shape', 'A field is either set or cleared, not both.')
    if 'origins' in args and cap.id.startswith('secrets.pm.'):
        # R12: https, or plain http for a private host (localhost only for fixtures); the broker checks again.
        partition = 'dev' if args.get('alias') == 'password-manager-dev' else 'prod'
        for origin in args['origins']:
            try:
                pmapi.checked_origin(origin, partition)
            except ValueError as e:
                raise Invalid('format', 'origins: ' + str(e)) from None
    if cap.id == 'secrets.reveal' and 'entry' in args and args['alias'] not in _PM_ALIAS.choices:
        raise Invalid('shape', 'entry names a Password Manager history entry: only with alias password-manager or '
                      'password-manager-dev.')
    if cap.id == 'secrets.pm.default.propose':
        kind = args['kind']
        allowed = {'switch': {'entry'}, 'add_default': set(), 'remove_default': {'successor'},
                   'confirm_provisional': {'entry'}}[kind]
        extra = {k for k in ('entry', 'successor') if k in args} - allowed
        if extra:
            raise Invalid('shape', kind + ' takes no ' + ', '.join(sorted(extra)) + '.')
        if kind == 'switch' and 'entry' not in args:
            raise Invalid('shape', 'switch names the history entry to make the Default (entry).')
    if cap.id == 'owner.exec':
        if ('argv' in args) == ('script' in args):
            raise Invalid('shape', 'owner.exec takes exactly one of argv or script.')
        if 'argv' in args and any(not isinstance(a, str) or '\x00' in a for a in args['argv']):
            raise Invalid('format', 'argv holds strings without NUL characters.')
        if 'argv' in args and any(_credential(a) for a in args['argv']):
            # The record keeps the command: a value goes inside it (omctl secrets get), never in it.
            raise Invalid('secret_shaped', 'argv holds credential-shaped text; read the value inside the command '
                          'with omctl secrets get instead.')



VAULT_ROWS = ('secrets.tree', 'secrets.plan', 'secrets.input', 'secrets.delete', 'secrets.recovery',
              'secrets.restore')


def _vault_checks(cap, args):
    """The shared target grammar and operation-specific shapes, before an operation is recorded."""
    op = args.get('op') if cap.id in ('secrets.input', 'secrets.plan') else cap.id.removeprefix('secrets.')
    try:
        if op == 'restore':
            if set(args) & vaultapi.TARGET_FIELDS or 'create_folders' in args:
                raise Invalid('shape', 'restore names only a recovery item and version or acknowledgement.')
            if 'item' not in args:
                raise Invalid('missing', 'restore needs a recovery item.')
        elif cap.id not in ('secrets.tree', 'secrets.recovery'):
            if 'item' in args:
                raise Invalid('shape', 'Only restore names a recovery item.')
            vaultapi.target_form(args)
            if 'target' in args:
                vaultapi.parse_target(args['target'])
            elif 'target_ref' in args:
                vaultapi.from_ref(args['target_ref'])
            elif args['alias'] in _PM_ALIAS.choices:
                raise Invalid('excluded', 'Password Manager aliases use secrets.pm rows.')
            if op != 'create' and 'create_folders' in args:
                raise Invalid('shape', 'Only create takes create_folders.')
            if op == 'create' and args.get('expected_version', 0) != 0:
                raise Invalid('shape', 'create expects version 0 (absent).')
    except vaultapi.TargetError as e:
        raise Invalid(e.code, vaultapi.MESSAGES[e.code]) from None

def _note_ephemeral(cap, args, given):
    if bool(args.get('clear')) == ('note' in given):
        raise Invalid('shape', 'secrets.pm.note takes the new note in ephemeral.note, or clear: true, not both.')


def _propose_ephemeral(cap, args, given):
    if (args['kind'] == 'add_default') != ('value' in given):
        raise Invalid('shape', 'add_default takes the new password in ephemeral.value; the other kinds take none.')


def _import_ephemeral(cap, args, given):
    if (args['mode'] == 'apply') != ('preview_sha256' in given):
        raise Invalid('shape', 'apply takes the preview\'s csv_sha256 in ephemeral.preview_sha256; preview takes '
                      'none.')


#: Checks across a row's args and the names of its ephemeral inputs (never their values).
EPHEMERAL_CHECKS = {'secrets.pm.note': _note_ephemeral, 'secrets.pm.default.propose': _propose_ephemeral,
                    'secrets.pm.import': _import_ephemeral}


def _dev_checks(cap, args, ctx):
    if cap.id == 'dev.release.install' and args.get('override_failed_checks') and not args.get('consequence'):
        raise Invalid('consequence', 'Installing past failed checks needs the consequence OS tells the owner first.')
    if cap.id == 'dev.orca.maintain' and args.get('drain') is True and args.get('action') not in ('restart', 'update'):
        raise Invalid('drain', 'drain:true applies only to dev.orca.maintain restart or update.')
    if cap.id == 'dev.system.maintain' and args.get('reboot') is True and args.get('only'):
        raise Invalid('reboot', 'reboot:true applies only to a full system update, not --only.')


def _role_checks(cap, args, ctx):
    from om_roles_thin import check_args
    check_args(cap, args, ctx)


FAMILY_CHECKS = {'G': _github_checks, 'X': _owner_checks, 'D': _dev_checks, 'R': _role_checks}


# ---------- the table ----------

F = Field
_TEXT = F('text', max=60000, help='Markdown body; no credential-shaped text.')
#: The Password Manager (#137): its two reserved aliases and an account folder as secrets.pm.tree lists it.
_PM_ALIAS = F('choice', choices=('password-manager', 'password-manager-dev'),
              help='password-manager (prod) or password-manager-dev.')
_PM_SEGMENT = r'[a-z0-9][a-z0-9_-]{0,62}'
_PM_ACCOUNT = F('regex', pattern=re.compile('/' + _PM_SEGMENT + '/' + _PM_SEGMENT + '/' + _PM_SEGMENT + r'/?\Z'),
                help='The account folder from secrets.pm.tree: /CATEGORY/SERVICE/ACCOUNT/.')
_PM_UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z')
#: An origin's shape; _owner_checks checks each with om_pm_api.checked_origin (R12), and the broker again.
_PM_ORIGIN = re.compile(r'https?://[^\s/?#@\\]{1,300}\Z')
#: ACCOUNT metadata a row may set (the broker checks every value again); never a secret value. Notes are values
#: (R5): secrets.pm.note sets them, never these rows.
_PM_RECORD = {'service': F('line', required=False, max=120), 'username': F('line', required=False, max=320),
              'site': F('line', required=False, max=2048, help='The site as the owner knows it (any text).'),
              'origins': F('list', required=False, min=0, max=16, pattern=_PM_ORIGIN,
                           help='Canonical origins: https://HOST[:PORT], lowercase; http:// only for a private '
                                'host (a private address, or a .lan, .local or .home.arpa name).'),
              'login_url': F('line', required=False, max=2048, help='A URL on one of the origins.'),
              'auth': F('choice', required=False, choices=pmapi.AUTH),
              'idp_account': F('regex', required=False, pattern=_PM_UUID, help='Another account\'s id (SSO).'),
              'totp_auto': F('bool', required=False)}
_PM_FIELD = F('choice', choices=('PASSWORD', 'TOTP_SEED'))
#: Ordinary-domain rows share the broker's grammar; values enter only through the owner reply.
_VAULT_TARGET = {
    'target': F('regex', required=False, pattern=re.compile(r'.{1,1024}\Z'),
                help='Canonical DOMAIN:ENVIRONMENT:/PATH/KEY from secrets.tree; om_vault_api.parse_target grammar.'),
    'target_ref': F('regex', required=False, pattern=re.compile(r'ce1\.[A-Za-z0-9_-]{1,1396}\Z'),
                    help='Opaque target_ref from secrets.tree.'),
    'alias': F('regex', required=False, pattern=re.compile(r'[a-z0-9][a-z0-9-]{0,63}\Z'),
               help='A static catalog alias, together with name; never a Password Manager alias.'),
    'name': F('regex', required=False, pattern=vaultapi.KEY, help='The exact alias binding name.')}
_VAULT_VERSION = {'expected_version': F('int', required=False, min=0, max=2**63-1,
                                       help='Recheck this version immediately before writing; 0 means absent.')}
_VAULT_ACK = {'acknowledge_unknown': F('bool', required=False,
              help='Acknowledge a previous unknown write only after inspecting the live tree and recovery items.')}
_VAULT_FOLDERS = {'create_folders': F('bool', required=False, help='create only: create missing target folders.')}
_VAULT_DOMAIN = {'domain': F('choice', required=False, choices=vaultapi.DOMAINS,
                            help='One ordinary domain; omitted means all five. owner-recovery is excluded.')}
_VAULT_ITEM = F('regex', pattern=vaultapi.RECOVERY_ITEM, help='Recovery item id (v + 16 hex) from secrets.recovery.')
_VAULT_DEMO = {'target': vaultapi.MAIN_PROJECT + ':dev:/om-fixtures/EXAMPLE'}
_VAULT_NOTE = ('No values in args or ephemeral. For an owner-typed value use secrets.input; in owner.exec pipe '
               'an approved source with ... | omctl secrets set TARGET --stdin apply. Creating a key adds no '
               'alias or runtime admission to run. An unknown outcome is never retried: inspect secrets.tree and '
               'secrets.recovery, settle admin_resolve, then explicitly acknowledge_unknown on a new write.')

#: 4.5.0 rows: an account by its path or its id (both as secrets.pm.tree lists them), and the store's own ids.
_PM_REF = F('regex', pattern=re.compile('(?:/' + _PM_SEGMENT + '/' + _PM_SEGMENT + '/' + _PM_SEGMENT + '/?|'
                                        + _PM_UUID.pattern[:-2] + r')\Z'),
            help='The account: its path (/CATEGORY/SERVICE/ACCOUNT/) or its id, from secrets.pm.tree or search.')
_PM_ALIAS_READ = F('choice', required=False, choices=_PM_ALIAS.choices,
                   help='password-manager (prod, the default) or password-manager-dev.')
_PM_ENTRY = re.compile(r'e[0-9a-f]{16}\Z')
_PM_ENTRY_FIELD = F('regex', pattern=_PM_ENTRY, help='A history entry id (e + 16 hex), from secrets.pm.show.')
_PM_ENTRY_OPT = F('regex', required=False, pattern=_PM_ENTRY,
                  help='A history entry id (e + 16 hex), from secrets.pm.show; without it, the Default.')
_PM_VALUE = F('value', max=pmapi.MAX_PASSWORD, help='The exact password, sent in `ephemeral` (never in args).')
_PM_DEMO = {'alias': 'password-manager-dev', 'account': '/personal/example/demo/'}
#: A certificate exception's host: a name, an IPv4 address or an IPv6 literal (bracketed or not), never a port.
_PM_CERT_HOST = re.compile(r'(?:\[[0-9a-fA-F:.]{2,45}\]|[0-9a-fA-F]{0,4}:[0-9a-fA-F:.]{1,43}|[A-Za-z0-9.-]{1,253})\Z')
_PM_ENTRY_ID = 'e0123456789abcdef'
_TITLE = F('line', max=256)
_NUMBER = F('int', min=1, max=10_000_000)
_REPO = F('repo', help='j3w1/<name>: any of the owner\'s repositories.')
_PROJECT = F('project')
_TASK = F('regex', pattern=SLUG)
_SHA = F('regex', pattern=SHA)
_OPID = F('regex', pattern=OP)
_OBSERVE = ('hermes', 'monitor', 'owner')
_GH_DEPS = ('https://api.github.com (TLS, no proxy, no redirects)', 'GET /user readback == j3w1')
_EDGE_DEPS = ('Restricted gateway SSH credential with pinned host key', 'ce-edge/v1')
_EDGE_RELEASE_DEPS = (
    'Owner gateway SSH credential (gateway-owner-key) with pinned host key and non-interactive sudo',
    'Restricted gateway SSH credential (gateway-key) for edge.health readback',
    'j3w1/ce-edge signed GitHub release (cut-release.yml on refs/heads/main)',
)
_EDGE_RELEASE_TAG = re.compile(r'v(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\Z')
_EDGE_RELEASE_VER = re.compile(r'(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\Z')
_EDGE_SHA256 = re.compile(r'[0-9a-f]{64}\Z')
_EDGE_TEST_TARGET = re.compile(r'(?:[0-9]{1,3}\.){3}[0-9]{1,3}:[1-9][0-9]{0,4}\Z')


def _observe(cid, summary, argv_note, inputs=None, *, positive=({},), negative=(({'extra': 1}, 'unknown_key'),),
             note='', profile='owner-confined', implemented='M1'):
    return Capability(cid, 'O', summary, 'O', 'required', inputs or {}, f'this machine ({DEV_HOST}) only',
                      profile, 'read only: ' + argv_note, 'the command\'s own JSON or text, with its exit status',
                      peers=_OBSERVE, dependencies=('root-owned /usr/local/bin/omctl',), idempotency='read',
                      positive=positive, negative=negative, implemented=implemented, note=note)


CAPABILITIES = (
    # ---- O: observations (the nine retained #48 observations, with D1 and D2 fixed) ----
    _observe('ce.update_status', 'OS release, configuration, policy and tool-pin status.', 'omctl host update status --json'),
    _observe('ce.projects', 'Registered projects and their on-disk state.', 'omctl projects list --json'),
    _observe('ce.tasks', 'Task worktrees of one project.', 'omctl tasks list PROJECT',
             {'project': _PROJECT}, positive=({'project': 'os'},),
             negative=(({'project': 'not-registered'}, 'project'), ({}, 'missing'))),
    _observe('ce.previews', 'Local preview records; an empty inventory is a valid answer.',
             'the root-owned 0644 records in /var/lib/om-preview-local, read directly (no sudo: D2)',
             profile='broker-read', note='D2: no sudo under NoNewPrivileges; the edge half is edge.preview.list.'),
    _observe('ce.evidence', 'Recorded evidence and OS reports (redacted listing).', 'omctl evidence list --json'),
    _observe('ce.orca', 'Orca service, policy and runtime status as OS sees it.', 'omctl host orca status --json',
             note='Sees the system bus behind the polkit refusal check.'),
    _observe('ce.host_check', 'Machine health as the confined observer sees it; dev.host.check is the full check. Slow.',
             'omctl host check --json'),
    _observe('ce.net', 'Network overview across dev and edge. Slow.', 'omctl net status --json'),
    Capability('admin.ops', 'O', 'Hermes\'s operations: status, progress and, for one, its result (redacted).', 'O',
               'required',
               {'op': F('regex', required=False, pattern=OP),
                'open': F('bool', required=False, help='Only operations still queued, running, waiting or unknown.'),
                'wait_seconds': F('int', required=False, min=0, max=120,
                                  help='With op: wait up to this long for its status or progress to change.')},
               'the OS administrator\'s own records',
               'broker-read', 'read only', 'the root-owned operation record', peers=_OBSERVE,
               idempotency='read', positive=({}, {'op': 'op-0123456789ab'}, {'open': True},
                                             {'op': 'op-0123456789ab', 'wait_seconds': 60}),
               negative=(({'op': '1'}, 'format'), ({'wait_seconds': 600}, 'range')),
               implemented='M1'),
    Capability('admin.capabilities', 'O', 'This table with live readiness: setup, mode and implementation.',
               'O', 'required', {}, 'the OS administrator\'s own records', 'broker-read', 'read only',
               'the table and pub/status.json', peers=_OBSERVE, idempotency='read', positive=({},),
               negative=(({'all': True}, 'unknown_key'),), implemented='M1'),
    Capability('dev.journal', 'O', 'Recent journal lines of one allowlisted unit, redacted.', 'O', 'required',
               {'unit': F('choice', choices=JOURNAL_UNITS), 'lines': F('int', min=1, max=500),
                'since_hours': F('int', required=False, min=1, max=168)},
               'the allowlisted units only', 'govx', 'read only: journalctl -u UNIT -n LINES',
               'journal text through om_redact', peers=_OBSERVE, idempotency='read',
               dependencies=('/usr/bin/journalctl', 'the systemd-journal group of the dynamic executor'),
               positive=({'unit': 'om-hermes.service', 'lines': 50},),
               negative=(({'unit': 'ssh-agent.service', 'lines': 5}, 'choice'), ({'unit': 'sshd.service', 'lines': 9999}, 'range')),
               implemented='M2'),

    # ---- G: GitHub through the owner's existing login, by REST only ----
    Capability('github.identity', 'G', 'Which GitHub account the executor acts as, and its token scopes (names only).',
               'O', 'required', {}, 'api.github.com', 'govx', 'read only: GET /user',
               'login must equal j3w1; X-OAuth-Scopes names recorded', audience=('github-native',),
               dependencies=_GH_DEPS, idempotency='read', positive=({},), negative=(({'token': 'x'}, 'unknown_key'),),
               implemented='M1', note='Every GitHub row performs this readback first and refuses another login.'),
    Capability('github.main', 'G', 'Read the exact current GitHub main commit for a registered work programme.',
               'O', 'required', {'repo': _REPO}, 'the owner\'s repositories', 'govx',
               'read only: GET /repos/REPO/git/ref/heads/main', 'the exact commit object id and repository',
               audience=('github-native',), dependencies=_GH_DEPS, peers=_OBSERVE, idempotency='read',
               positive=({'repo': 'j3w1/os'},),
               negative=(({'repo': 'someone/else'}, 'repo'), ({'repo': 'j3w1/pod', 'ref': '../x'}, 'unknown_key')),
               implemented='PES163'),
    Capability('github.read', 'G', 'Read a repository, issue, pull request, comments, reviews, review comments, a file at '
               'a ref, checks or Actions runs.',
               'O', 'required',
               {'repo': _REPO, 'kind': F('choice', choices=('repo', 'issue', 'pull', 'comments', 'reviews', 'review_comments',
                                                            'file', 'checks', 'runs', 'run_jobs')),
                'page': F('int', required=False, min=1, max=100),
                'number': F('int', required=False, min=1, max=10_000_000), 'path': F('regex', required=False, pattern=REL_PATH),
                'ref': F('regex', required=False, pattern=re.compile(r'[A-Za-z0-9._/-]{1,200}\Z')),
                'run_id': F('int', required=False, min=1, max=2**53)},
               'the owner\'s repositories', 'govx', 'read only: fixed GET endpoint templates',
               'the API response, bounded and paginated', audience=('github-native',), dependencies=_GH_DEPS,
               idempotency='read',
               positive=({'repo': 'j3w1/os', 'kind': 'issue', 'number': 62},
                         {'repo': 'j3w1/os', 'kind': 'file', 'path': 'README.md', 'ref': 'main'}),
               negative=(({'repo': 'someone/else', 'kind': 'repo'}, 'repo'),
                         ({'repo': 'j3w1/os', 'kind': 'issue'}, 'shape'),
                         ({'repo': 'j3w1/os', 'kind': 'file', 'path': '../../etc/passwd', 'ref': 'main'}, 'format'),
                         ({'repo': 'j3w1/os', 'kind': 'repo', 'route': '/repos/j3w1/x/hooks'}, 'unknown_key')),
               implemented='M1'),
    Capability('github.issue.comment', 'G', 'Comment on an issue or pull request.', 'M', 'required',
               {'repo': _REPO, 'number': _NUMBER, 'body': _TEXT}, 'the owner\'s repositories', 'govx',
               'POST /repos/{repo}/issues/{number}/comments with a <!-- ce-op:ID --> marker',
               'comment id and html_url; reconciliation finds the marker', audience=('github-native',),
               dependencies=_GH_DEPS, locks=('repo:{repo}',), idempotency='marker',
               positive=({'repo': 'j3w1/os', 'number': 62, 'body': 'Status: done.'},),
               negative=(({'repo': 'j3w1/os', 'number': 62, 'body': 'token ghp_' + 'a' * 36}, 'secret_shaped'),
                         ({'repo': 'j3w1/os', 'number': 62, 'body': 'x', 'labels': ['area:x']}, 'unknown_key'),
                         ({'repo': 'j3w1/os', 'number': 0, 'body': 'x'}, 'range')),
               implemented='M1'),
    Capability('github.issue.create', 'G', 'Open an issue (no labels, assignees, milestones or Project fields).', 'M',
               'required', {'repo': _REPO, 'title': _TITLE, 'body': _TEXT}, 'the owner\'s repositories', 'govx',
               'POST /repos/{repo}/issues with a marker', 'issue number; the marker reconciles',
               audience=('github-native',), dependencies=_GH_DEPS, locks=('repo:{repo}',), idempotency='marker',
               positive=({'repo': 'j3w1/os', 'title': 'Test', 'body': 'Body.'},),
               negative=(({'repo': 'j3w1/os', 'title': 'a\nb', 'body': 'x'}, 'control_characters'),
                         ({'repo': 'j3w1/os', 'title': 'x', 'body': 'x', 'assignees': ['j3w1']}, 'unknown_key')),
               implemented='M2', note='Typed GitHub commands never set metadata. Use gh through owner.exec for '
               'workflow labels (docs/run/MAINTAIN.md#priority-queue).'),
    Capability('github.issue.edit', 'G', 'Edit an issue\'s title, body or open/closed state.', 'M', 'required',
               {'repo': _REPO, 'number': _NUMBER, 'title': F('line', required=False, max=256),
                'body': F('text', required=False, max=60000), 'state': F('choice', required=False, choices=('open', 'closed'))},
               'the owner\'s repositories', 'govx', 'PATCH /repos/{repo}/issues/{number}',
               'updated_at and the fields read back', audience=('github-native',), dependencies=_GH_DEPS,
               locks=('repo:{repo}',), idempotency='compare-before-write',
               positive=({'repo': 'j3w1/os', 'number': 62, 'state': 'open'},),
               negative=(({'repo': 'j3w1/os', 'number': 62}, 'shape'),
                         ({'repo': 'j3w1/os', 'number': 62, 'state': 'locked'}, 'choice')),
               implemented='M2'),
    Capability('git.push', 'git', 'Push one exact commit to a protected task branch, fast-forward only.', 'M',
               'required', {'project': _PROJECT, 'branch': F('regex', pattern=BRANCH), 'sha': _SHA,
                            'consequence': F('line', required=False, max=300)},
               'registered projects\' GitHub repositories; never main, never a force push', 'govx', 'a thin bundle made in an owner-confined unit is verified (commit and tree against the plan digest, '
               'fsck) in a private repository with Git configuration, hooks and filters off, then pushed as sha:refs/heads/branch',
               'the remote ref equals sha', audience=('github-native',),
               dependencies=('/usr/bin/git with GIT_CONFIG_NOSYSTEM=1 and GIT_CONFIG_GLOBAL=/dev/null', 'api.github.com'),
               locks=('ref:{project}:{branch}',), idempotency='ref-readback',
               positive=({'project': 'os', 'branch': 'hermes/fix-footer', 'sha': 'a' * 40},),
               negative=(({'project': 'os', 'branch': 'main', 'sha': 'a' * 40}, 'format'),
                         ({'project': 'os', 'branch': 'hermes/x', 'sha': 'a' * 40, 'force': True}, 'unknown_key'),
                         ({'project': 'os', 'branch': 'hermes/../main', 'sha': 'a' * 40}, 'format')),
               implemented='M2'),
    Capability('github.pr.create', 'G', 'Open a pull request from a pushed branch.', 'M', 'required',
               {'repo': _REPO, 'head': F('regex', pattern=BRANCH), 'base': F('regex', pattern=re.compile(r'main\Z')),
                'title': _TITLE, 'body': _TEXT, 'draft': F('bool', required=False)},
               'the owner\'s repositories', 'govx', 'POST /repos/{repo}/pulls with a marker',
               'PR number and head sha', audience=('github-native',), dependencies=_GH_DEPS, locks=('repo:{repo}',),
               idempotency='marker',
               positive=({'repo': 'j3w1/os', 'head': 'hermes/x', 'base': 'main', 'title': 't', 'body': 'b'},),
               negative=(({'repo': 'j3w1/os', 'head': 'main', 'base': 'main', 'title': 't', 'body': 'b'}, 'format'),),
               implemented='M2'),
    Capability('github.pr.merge', 'G', 'Merge a pull request at the head OS planned, when its checks pass.', 'M', 'required',
               {'repo': _REPO, 'number': _NUMBER, 'expected_head_sha': _SHA,
                'method': F('choice', choices=('merge', 'squash', 'rebase')),
                'override_failed_checks': F('bool', required=False), 'consequence': F('line', required=False, max=300)},
               'the owner\'s repositories; checks must pass', 'govx', 'PUT /repos/{repo}/pulls/{number}/merge with sha=expected_head_sha (GitHub rejects a moved head)',
               'merged=true and the merge commit', audience=('github-native',), dependencies=_GH_DEPS,
               locks=('repo:{repo}',), idempotency='merge-state',
               positive=({'repo': 'j3w1/os', 'number': 1, 'expected_head_sha': 'b' * 40, 'method': 'merge'},),
               negative=(({'repo': 'j3w1/os', 'number': 1, 'method': 'merge'}, 'missing'),),
               implemented='M2',
               note='Refuses a pull request whose required checks are not green unless override_failed_checks is set '
                    'and a consequence is given; OS then tells the owner before it merges.'),
    Capability('github.labels.delete', 'G', 'Archive and delete exact repository labels.', 'M', 'required',
               {'repo': _REPO, 'names': F('list', min=1, max=100, pattern=re.compile(r'(?=.*\S).{1,50}\Z')),
                'reason': F('line', max=300, help='Reason or reference for the deletion.')},
               'one repository per operation', 'govx', 'archive label rows and affected issues and pull requests, then '
               'DELETE /repos/{repo}/labels/{name} for exact matches',
               'requested names absent and retained label rows unchanged', audience=('github-native',),
               dependencies=_GH_DEPS, peers=(), locks=('repo:{repo}',), idempotency='native readback',
               cancel='between-steps',
               positive=({'repo': 'j3w1/os', 'names': ['area:legacy'], 'reason': '#991'},),
               negative=(({'repo': 'j3w1/os', 'names': ['ready'], 'reason': '#991'}, 'protected_label'),),
               implemented='M2'),
    Capability('github.actions.rerun_failed', 'G', 'Re-run the failed jobs of one Actions run.', 'M', 'optional',
               {'repo': _REPO, 'run_id': F('int', min=1, max=2**53)}, 'the owner\'s repositories', 'govx',
               'POST /repos/{repo}/actions/runs/{run_id}/rerun-failed-jobs', 'the run attempt number',
               audience=('github-native',), dependencies=_GH_DEPS, locks=('repo:{repo}',), idempotency='run-attempt',
               positive=({'repo': 'j3w1/os', 'run_id': 5},),
               negative=(({'repo': 'j3w1/os', 'run_id': 0}, 'range'),), implemented='M2', repeatable=True),
    Capability('github.attribution', 'G', 'Who GitHub says wrote one issue, pull request, comment or review.', 'O',
               'required', {'repo': _REPO, 'object': F('choice', choices=('issue', 'pull', 'issue_comment', 'review',
                                                                           'review_comment')),
                            'id': F('int', required=False, min=1, max=2**53),
                            'number': F('int', required=False, min=1, max=10_000_000),
                            'body_editors': F('bool', required=False),
                            'scope_source': F('bool', required=False)},
               'the owner\'s repositories', 'govx', 'read only: GET of the one object',
               'author login and numeric id, updated_at, content digest, whether it is the owner and whether it is a '
               'OS receipt', audience=('github-native',), dependencies=_GH_DEPS, idempotency='read',
               positive=({'repo': 'j3w1/os', 'object': 'issue_comment', 'id': 5},
                         {'repo': 'j3w1/os', 'object': 'issue', 'number': 62},
                         {'repo': 'j3w1/os', 'object': 'review', 'id': 9, 'number': 3}),
               negative=(({'repo': 'j3w1/os', 'object': 'commit', 'id': 5}, 'choice'),
                         ({'repo': 'j3w1/os', 'object': 'issue', 'id': 5}, 'shape'),
                         ({'repo': 'j3w1/os', 'object': 'review', 'id': 9}, 'shape')), implemented='4.0.0',
               note='Admission runs it to verify a GitHub source: the numeric account id decides, never the text.'),

    # ---- D: this machine ----
    Capability('dev.release.plan', 'D', 'Plan an OS release install for one exact commit.', 'O', 'required',
               {'sha': F('regex', required=False, pattern=SHA), 'only': F('list', required=False, min=1, max=8, pattern=ONLY_TOOL)}, 'this machine', 'root', 'read only: the data plan from verified objects (no candidate code runs), with the maintenance plan digest', 'plan JSON with its digest',
               peers=_OBSERVE, idempotency='read', positive=({}, {'sha': 'a' * 40}), negative=(({'sha': 'HEAD'}, 'format'),),
               implemented='M2'),
    Capability('dev.release.auto_install_on', 'D',
               'Turn automatic OS release installs on after j3w1 taps its confirmation card (refused before Jan 11 China time).',
               'M', 'required', {}, 'this machine', 'root',
               'sets installs=on in the administrator store (by=owner-card); refused before Jan 11 China time, while stopped, or on a foreign store',
               'administrator store installs state',
               locks=('release:dev',), idempotency='idempotent', cancel='none',
               positive=({},), negative=(({'extra': 1}, 'unknown_key'),), implemented='M2',
               note='Only j3w1\'s own confirmation card (kind=decision, decision_origin=owner-card) can admit this; '
                    'away mode cannot pick it. Turning off always works at once via sudo omctl host admin installs off apply.'),
    Capability('dev.release.install', 'D', 'Install a reviewed OS release on dev once in an OS root unit: '
               'propose an explicit candidate SHA for j3w1\'s Ship it card, then after merge request the exact '
               'checked merged SHA on main (no check overrides or implicit latest for the Director); global '
               'release/transaction records alone do not settle a lost ship result.', 'M', 'required',
               {'sha': F('regex', required=False, pattern=SHA),
                'plan_digest': F('regex', required=False, pattern=re.compile(r'sha256:[0-9a-f]{64}\Z')),
                'override_failed_checks': F('bool', required=False), 'consequence': F('line', required=False, max=300)},
               'this machine', 'root', 'single omctl host update apply in an OS root unit (om-govr-…) from a '
               'protected root-owned tree of the exact commit (OM_KIT_SOURCE, no pull); INSTALL pre-answered for the '
               'planned component list; a hand-edited generated file (REPLACE) stops it',
               'release.json source_commit and the release transaction record (for ship-card installs, global '
               'release/transaction records alone do not settle a lost ship result)',
               dependencies=('the protected tree', 'F-1 closure'),
               locks=('release:dev',), idempotency='release-record', cancel='none',
               positive=({}, {'sha': 'a' * 40}, {'sha': 'a' * 40, 'plan_digest': 'sha256:' + 'b' * 64},
                         {'override_failed_checks': True, 'consequence': 'The flaky e2e check failed; installing anyway.'}),
               negative=(({'sha': 'HEAD'}, 'format'), ({'override_failed_checks': True}, 'consequence')), implemented='M2',
               note='Director flow: propose one explicit 40-hex candidate sha (authority.card) to open a root-sealed '
                    'Ship it / Decline card (oq-…); after j3w1 taps Ship it and the PR merges onto checked GitHub '
                    'main, submit one post-merge request with the exact merged 40-hex sha and authority.request '
                    'naming that answered card. Runs once in an OS root unit (om-govr-…) from a protected copy; '
                    'check overrides (override_failed_checks) and implicit latest main (omitted sha) are refused for '
                    'the Director. Global release/transaction records alone do not settle a lost ship result; an '
                    'uncertain ship install stays unknown and spent. Underlying planner schema retains optional '
                    'fields for compatibility.'),
    Capability('dev.system.maintain', 'D', 'Install the planned package and tool updates.', 'D', 'required',
               {'plan_digest': F('regex', pattern=re.compile(r'sha256:[0-9a-f]{64}\Z')),
                'only': F('list', required=False, min=1, max=8, pattern=ONLY_TOOL),
                'reboot': F('bool', required=False,
                            help='One-tap window: after packages, reboot if needed under j3w1\'s DRAINED card.')},
               'this machine', 'root', 'omctl host update apply --system [--only TOOLS] against the same synced database the plan read',
               'installed versions read back', dependencies=('the protected tree', 'F-1 closure'),
               locks=('pkg:dev', 'release:dev'), idempotency='package-db', cancel='none',
               positive=({'plan_digest': 'sha256:' + 'c' * 64},), negative=(({}, 'missing'),), implemented='M2',
               note='Orca keeps running.',
               notice='dev updates its packages and tools; Orca keeps running. '
                      'An update that moves OM Hermes (a full one, or only hermes) restarts Hermes once its new '
                      'release is built.'),
    Capability('dev.pins.publish', 'D', PINS_UNAVAILABLE, 'M',
               'deferred', {}, 'j3w1/os tool versions', 'root', 'omctl host update pins', 'Publication unavailable',
               locks=('release:dev',), idempotency='landed-record',
               positive=({},), negative=(({'force': True}, 'unknown_key'),),
               note=PINS_UNAVAILABLE),
    Capability('dev.hermes.restart', 'D', 'Restart OM Hermes (activates a staged release; never Orca).', 'M', 'required', {},
               'om-hermes.service', 'root', 'omctl host hermes restart apply, outside the Hermes cgroup',
               'the activation journal and a new InvocationID', locks=('hermes',), idempotency='invocation-id',
               positive=({},), negative=(({'unit': 'orca-serve.service'}, 'unknown_key'),), implemented='M2',
               note='Refused while an owner chat is open.'),
    Capability('dev.hermes.configure', 'D', 'Change one of the owner\'s Hermes preferences and restart Hermes with it.',
               'D', 'required',
               {'setting': F('choice', choices=hp_configurable(),
                             help='busy_messages, memory_notifications, scheduling, loop_max_ticks, '
                                  'loop_min_interval_seconds, goal_max_turns, kanban_dispatch or model_catalog.'),
                'value': F('line', max=40, help='ask/queue/steer/interrupt, verbose/on/off, on/off, or a number.')},
               '/etc/om/hermes.json and om-hermes.service', 'root',
               'the preference written to the root-owned hermes.json, then omctl host hermes restart apply (the '
               'relay restarts too for busy_messages)', 'the setting and a new, accepted Hermes invocation',
               locks=('hermes',), idempotency='invocation-id',
               positive=({'setting': 'busy_messages', 'value': 'queue'}, {'setting': 'loop_max_ticks', 'value': '24'}),
               negative=(({'setting': 'telegram_user_id', 'value': '1'}, 'choice'), ({'setting': 'busy_messages'}, 'missing')),
               implemented='4.1.0', notice='OM Hermes restarts if the setting changes; that ends this turn, and OS '
                                          'reports the result.',
               note='Preferences only: boundaries and safeguards are not settings (docs/agents/HERMES.md, "Controls").'),
    Capability('dev.unit.start', 'D', 'Start one allowlisted oneshot unit (routine repair).', 'R', 'required',
               {'unit': F('choice', choices=START_UNITS)}, 'the allowlisted oneshot units', 'root', 'systemctl start UNIT', 'the unit\'s result', peers=('monitor', 'hermes', 'owner'),
               idempotency='idempotent', positive=({'unit': 'om-project-audit.service'},),
               negative=(({'unit': 'orca-serve.service'}, 'choice'),), implemented='M2', repeatable=True),
    Capability('dev.preview.down', 'D', 'Stop one local preview.', 'M', 'required', {'id': F('regex', pattern=PREVIEW)},
               'one local preview', 'root', 'the local half of a preview down: its unit stopped and its local record removed (the edge route is edge.preview.remove, or expires)', 'the record removed',
               locks=('preview:{id}',), idempotency='record', positive=({'id': 'ce-preview-smoke'},),
               negative=(({'id': '../x'}, 'format'),), implemented='M2'),
    Capability('dev.host.check', 'D', 'The full host check as root, with every row\'s meaning and next step (redacted).',
               'O', 'required', {}, 'this machine', 'root',
               'read only: omctl host check --json --full --auth as root (owner probes as the owner)',
               'the summary and every row that needs attention', peers=_OBSERVE, idempotency='read', positive=({},),
               negative=(({'full': True}, 'unknown_key'),), implemented='4.1.0'),
    Capability('dev.orca.status', 'D', 'Orca now: live and busy work, OS\'s hold, policy, installed, reviewed and '
               'latest stable versions.', 'O', 'required', {}, 'orca-serve.service and its automations', 'root',
               'read only: Orca\'s terminals, runs, workers and automations through its own CLI as the owner',
               'state JSON', peers=_OBSERVE, idempotency='read', positive=({},),
               negative=(({'force': True}, 'unknown_key'),), implemented='4.1.0'),
    Capability('dev.config.replace', 'D', 'Replace or retire hand-edited managed configuration files under j3w1\'s '
               'verified REPLACE confirmation card and exact attached diff.', 'M', 'required',
               {}, f'hand-edited managed configuration files on {DEV_HOST}', 'root',
               're-verify the exact reviewed unified diff and owner card, save rollback copies, and apply each '
               'listed managed-file write or retirement through the real guarded writers',
               'exact diff SHA-256 applied, rollback paths recorded, and ledger updated',
               locks=('release:dev',), idempotency='config-ledger', cancel='none',
               positive=({},), negative=(({'force': True}, 'unknown_key'), ({'diff': 'x'}, 'unknown_key')),
               implemented='5.0.113',
               note='Requires j3w1\'s verified REPLACE confirmation card (never standing delegation). Root computes '
                    'the exact unified diff and attaches it via owner.file.send; any file change before final '
                    'write refuses and requires a new card.'),
    Capability('dev.orca.maintain', 'D', 'Orca maintenance as one operation: drain, resume, restart or update.', 'D',
               'required',
               {'action': F('choice', choices=('drain', 'resume', 'restart', 'update'),
                            help='drain: pause Orca\'s scheduled automations, hold Pod coordinator dispatch and wait '
                                 'until nothing is busy; resume: give them back; restart and update also restart '
                                 'Orca and reopen.'),
                'target': F('choice', required=False, choices=('latest', 'reviewed'),
                            help='update: GitHub\'s latest stable release (default) or the reviewed pin.'),
                'wait_minutes': F('int', required=False, min=1, max=240,
                                  help='How long to wait for busy work (default 30); then nothing restarts.'),
                'hold_minutes': F('int', required=False, min=5, max=240,
                                  help='drain: recorded hold time (default 60) for automations and Pod coordinator '
                                       'soft-drain TTL; Pod\'s native TTL expires the Pod hold on its own, while '
                                       'paused automations never reopen automatically and the monitor only reports leftovers.'),
                'drain': F('bool', required=False,
                           help='restart/update only: true requires j3w1\'s verified DRAINED confirmation card listing '
                                'every live session that ends, re-checked at the actual stop.')},
               'orca-serve.service, its scheduled automations, and Pod coordinator drain holds', 'root',
               'pause enabled Orca automations (and hold Pod coordinator dispatch on drain), wait until no terminal is '
               'busy (or re-verify the exact drain-card session census when drain is true), then (restart/update) '
               'restart Orca or install the release through the protected updater with a drain gate re-checked at the '
               'stop, verify, and reopen what was paused',
               'version, invocation, readiness, IPC, listener and policy CURRENT read back; automations and Pod drain holds restored',
               locks=('orca',), idempotency='invocation-id', cancel='between-steps',
               positive=({'action': 'drain'}, {'action': 'update', 'target': 'reviewed', 'wait_minutes': 60},
                         {'action': 'resume'}, {'action': 'restart'},
                         {'action': 'restart', 'drain': True}, {'action': 'update', 'drain': True}),
               negative=(({}, 'missing'), ({'action': 'reboot'}, 'choice'), ({'action': 'update', 'force': True}, 'unknown_key'),
                         ({'action': 'drain', 'wait_minutes': 0}, 'range'), ({'action': 'drain', 'drain': True}, 'drain'),
                         ({'action': 'resume', 'drain': True}, 'drain')),
               implemented='4.1.0', notice='Orca maintenance:',
               note='Orca has no admission switch: OS pauses its enabled automations and reads every terminal again '
                    'at the moment Orca stops. With drain:true on restart or update, j3w1\'s verified drain card lists '
                    'every live session by plain name and count and binds the exact session census digest; any change '
                    'at the stop refuses. A drain ends panes only by stopping Orca and never parks, retires or edits '
                    'role records or receipts.'),
    Capability('dev.reboot', 'D', 'Reboot this machine.', 'D', 'required',
               {'consequence': F('line', required=False, max=300)}, DEV_HOST, 'root',
               'systemctl reboot after the planner checked no package transaction or release runs; a running CI job '
               'or OS operation needs the consequence stated',
               'a new boot id after return', locks=('release:dev', 'pkg:dev', 'orca'), idempotency='boot-id',
               positive=({}, {'consequence': 'The running CI job restarts later.'}),
               negative=(({'now': True}, 'unknown_key'),), implemented='4.0.0',
               notice='Orca, Hermes and the relay start at boot. See [Orca restart and reboot recovery]'
                      '(../agents/ROLES.md#orca-restart-and-reboot-recovery).'),

    # ---- E: restricted gateway operations ----
    Capability('edge.health', 'E', 'Edge reachability, nginx, TLS renewal, certificate expiry and a pending reboot.', 'O', 'required', {},
               EDGE_HOST, 'govx', 'read only: gateway summary', 'native.version and native.checks (null means unknown)', peers=_OBSERVE,
               audience=('gateway-key',), dependencies=_EDGE_DEPS, idempotency='read', positive=({},),
               negative=(({'script': 'x'}, 'unknown_key'),), implemented='M2'),
    Capability('edge.preview.list', 'E', 'Edge preview routes.', 'O', 'required', {}, EDGE_HOST, 'govx', 'read only: route.list', 'gateway previews by full hostname', peers=_OBSERVE, audience=('gateway-key',),
               dependencies=_EDGE_DEPS, idempotency='read', positive=({},), negative=(({'all': 1}, 'unknown_key'),),
               implemented='M2'),
    Capability('edge.preview.remove', 'E', 'Remove one edge preview route.', 'M', 'required',
               {'id': F('preview_hostname', help='Full preview hostname including the domain.')}, 'one gateway preview', 'govx', 'route.preview.close', 'absence verified by route.list',
               audience=('gateway-key',), dependencies=_EDGE_DEPS, locks=('edge:nginx',), idempotency='record',
               positive=({'id': 'ce-preview-smoke.' + _DEPLOY['preview']['address']},), negative=(({'id': 'ce-preview-smoke'}, 'format'),), implemented='M2'),
    Capability('edge.release.install', 'E', 'Verify a j3w1/ce-edge GitHub release locally and install it on the gateway with automatic self-undo on step failure.', 'M', 'required',
               {'tag': F('regex', pattern=_EDGE_RELEASE_TAG, help='Full j3w1/ce-edge release tag (e.g. v0.1.4; >= 0.1.2).'),
                'commit': _SHA,
                'archive_sha256': F('regex', pattern=_EDGE_SHA256, help='Expected SHA-256 hex digest of the release archive.'),
                'test_hostname': F('preview_hostname', help='Reserved unused preview hostname for switch-on.py.'),
                'test_target': F('regex', pattern=_EDGE_TEST_TARGET, help='Reachable IPv4:port HTTP target on this machine for switch-on.py.')},
               EDGE_HOST, 'govx',
               'step 1 uncredentialed verify unit (SHA-256 + gh attestation verify --bundle + archive check); step 2 gateway-only om-govx copy and detached install.py -> check.py -> switch-on.py with self-undo on step failure',
               'edge.health version readback matching the installed release (or confirmed self-rollback to the prior version)',
               audience=('gateway-owner-key', 'gateway-key'), dependencies=_EDGE_RELEASE_DEPS,
               locks=('edge:nginx',), idempotency='record', cancel='none',
               positive=({'tag': 'v0.1.4', 'commit': 'a' * 40, 'archive_sha256': 'b' * 64,
                          'test_hostname': 'ce-preview-smoke.' + _DEPLOY['preview']['address'],
                          'test_target': '192.0.2.2:20001'},),
               negative=(({'tag': '0.1.4', 'commit': 'a' * 40, 'archive_sha256': 'b' * 64,
                           'test_hostname': 'ce-preview-smoke.' + _DEPLOY['preview']['address'],
                           'test_target': '192.0.2.2:20001'}, 'format'),),
               implemented='M2',
               note='Requires owner confirmation per update, optional edge_release policy user and gateway-owner-key placement. '
                    'Step 2 closes all network destinations except the pinned gateway IP (IPAddressDeny=any + IPAddressAllow=<edge.address>).'),

    Capability('edge.release.undo', 'E', 'Roll back a j3w1/ce-edge release on the gateway to the directly preceding version.', 'M', 'required',
               {'tag': F('regex', pattern=_EDGE_RELEASE_TAG, help='Release tag currently live on the gateway (e.g. v0.1.4).'),
                'commit': _SHA,
                'expected_previous': F('regex', pattern=_EDGE_RELEASE_VER, help='Directly preceding version to roll back to (e.g. 0.1.3).')},
               EDGE_HOST, 'govx',
               'gateway-only om-govx scripts/undo.py from the verified release directory after verifying live version and unit quiescence',
               'edge.health version readback matching expected_previous',
               audience=('gateway-owner-key', 'gateway-key'), dependencies=_EDGE_RELEASE_DEPS,
               locks=('edge:nginx',), idempotency='record', cancel='none',
               positive=({'tag': 'v0.1.4', 'commit': 'a' * 40, 'expected_previous': '0.1.3'},),
               negative=(({'tag': 'v0.1.4', 'commit': 'bad', 'expected_previous': '0.1.3'}, 'format'),),
               implemented='M2',
               note='Requires owner confirmation per undo binding both live version and target rollback version. Refuses with no change if live version differs.'),

    # ---- A: the administrator's own controls ----
    Capability('admin.op.cancel', 'A', 'Stop one operation: a run ends at its next safe boundary, an owner.exec unit '
               'is stopped.', 'O', 'required', {'op': _OPID}, 'one operation', 'internal',
               'cancel-requested; the executor stops at a declared safe boundary', 'the operation state',
               peers=('hermes', 'owner'), positive=({'op': 'op-0123456789ab'},), negative=(({'op': 'x'}, 'format'),),
               implemented='M1'),
    Capability('admin.stop', 'A', 'Stop all administration: nothing new starts, running work ends at safe points.', 'O',
               'required', {'reason': F('line', max=200)}, 'the administrator mode', 'internal',
               'mode stopped and a new epoch', 'state.json', peers=('hermes', 'monitor', 'owner'),
               positive=({'reason': 'owner said stop'},), negative=(({'mode': 'x', 'reason': 'x'}, 'unknown_key'),),
               implemented='4.0.0'),
    Capability('admin.resume', 'A', 'Resume administration after a stop.', 'O', 'required', {'reason': F('line', max=200)},
               'the administrator mode', 'internal', 'mode normal', 'state.json', peers=('hermes', 'owner'),
               positive=({'reason': 'owner said resume'},), negative=(({}, 'missing'),), implemented='4.0.0'),
    Capability('admin.resolve', 'A', 'Settle an operation whose outcome is unknown, from what was checked natively.', 'O',
               'required', {'op': _OPID, 'outcome': F('choice', choices=('succeeded', 'failed')),
                            'evidence': F('text', max=2000)}, 'one unknown operation', 'internal',
               'the operation settles; its locks free', 'the operation record', peers=('hermes', 'owner'),
               positive=({'op': 'op-0123456789ab', 'outcome': 'failed', 'evidence': 'the comment is absent'},),
               negative=(({'op': 'op-0123456789ab', 'outcome': 'maybe', 'evidence': 'x'}, 'choice'),),
               implemented='4.0.0', note='Inspect first; never resolve by guessing.'),

    # ---- X: owner-level execution ----
    Capability('owner.exec', 'X', 'Run a command or script as the owner, with sudo, the owner\'s logins and the vault '
               'secrets: anything the typed rows do not cover.', 'M', 'required',
               {'argv': F('list', required=False, min=1, max=256), 'script': F('command', required=False, max=60000),
                'as': F('choice', required=False, choices=('owner', 'root')), 'cwd': F('regex', required=False,
                pattern=re.compile(r'/(?!.*(?:^|/)\.\.(?:/|$))[A-Za-z0-9._/@+-]{0,400}\Z')),
                'timeout_minutes': F('int', required=False, min=1, max=360),
                'consequence': F('line', required=False, max=300)},
               'whatever the command touches', 'owner',
               'a transient om-admin unit as the owner (as root through sudo -n), output to a root-only log that is '
               'redacted and deleted at settle', 'exit status and the redacted output tail',
               idempotency='source', cancel='native',
               positive=({'argv': ['gh', 'issue', 'list']}, {'script': 'echo hi', 'as': 'root'}),
               negative=(({}, 'shape'), ({'argv': ['x'], 'script': 'y'}, 'shape'), ({'argv': ['x'], 'as': 'admin'}, 'choice')),
               implemented='4.0.0',
               note='Owner-level authority: not a sandbox. A command that matches a destructive pattern needs a '
                    'consequence, which OS sends the owner before it runs; the patterns are not exhaustive.', repeatable=True),
    Capability('secrets.reveal', 'X', 'Send one vault secret straight to the owner\'s Telegram DM, exact and copyable.',
               'M', 'required',
               {'alias': F('regex', pattern=re.compile(r'[a-z0-9][a-z0-9-]{0,63}\Z'),
                           help='A catalog alias, or password-manager / password-manager-dev.'),
                'name': F('regex', pattern=re.compile(r'[A-Za-z0-9_][A-Za-z0-9_]{0,255}\Z'),
                          help='The binding name, or a Password Manager name such as GITHUB_J3W1_PASSWORD.'),
                'entry': F('regex', required=False, pattern=_PM_ENTRY,
                           help='Password Manager names only: a history entry (e + 16 hex, from secrets.pm.show) '
                                'instead of the Default.')},
               'the owner\'s private Telegram chat', 'root',
               'the value read as root (a catalog binding, or a Password Manager name through the secrets broker\'s '
               'pm.get: the Default unless entry names a history entry) and sent by the relay to the owner DM as '
               'plain text with one code entity, not protected so it can be copied, checked against Telegram\'s copy; '
               'it is not returned to Hermes and never enters the operation record',
               'the relay\'s message id and its exactness check', idempotency='source',
               positive=({'alias': 'neon-api', 'name': 'NEON_API_KEY'},
                         {'alias': 'password-manager', 'name': 'GITHUB_J3W1_PASSWORD'},
                         {'alias': 'password-manager-dev', 'name': 'PERSONAL_EXAMPLE_DEMO_TOTP_SEED'},
                         {'alias': 'password-manager', 'name': 'GITHUB_J3W1_PASSWORD', 'entry': _PM_ENTRY_ID}),
               negative=(({'alias': 'x'}, 'missing'), ({'alias': 'password-manager', 'name': 'a b'}, 'format'),
                         ({'alias': 'Password-Manager', 'name': 'X'}, 'format'),
                         ({'alias': 'neon-api', 'name': 'NEON_API_KEY', 'entry': _PM_ENTRY_ID}, 'shape'),
                         ({'alias': 'password-manager', 'name': 'X', 'entry': 'e1'}, 'format')),
               implemented='4.0.0'),
    # ---- ordinary domains (PES #148): root steps, broker principal hermes ----
    Capability('secrets.tree', 'X', 'List ordinary domains live, including empty folders and unmapped keys, without values.',
               'O', 'required', {**_VAULT_DOMAIN, 'environment': F('regex', required=False,
                   pattern=vaultapi.ENVIRONMENT, help='One exact recorded environment; never defaults to prod.')},
               'the five ordinary domains', 'root', 'vault.tree through the secrets broker',
               'the broker tree, including completeness, partial reasons and unresolved writes', idempotency='read',
               positive=({}, {'domain': vaultapi.MAIN_PROJECT, 'environment': 'dev'}),
               negative=(({'domain': 'owner-recovery'}, 'choice'), ({'environment': '../prod'}, 'format')),
               implemented='4.6.0', note=_VAULT_NOTE),
    Capability('secrets.plan', 'X', 'Plan a create, set, delete or restore against the live vault without a value or write.',
               'O', 'required', {**_VAULT_TARGET, **_VAULT_VERSION, **_VAULT_FOLDERS,
                   'op': F('choice', choices=vaultapi.PLAN_OPS, help='create, set, delete or restore.'),
                   'item': F('regex', required=False, pattern=vaultapi.RECOVERY_ITEM, help=_VAULT_ITEM.help)},
               'one exact target or recovery item', 'root', 'vault.plan through the secrets broker',
               'the broker plan or its refusal code', idempotency='read',
               positive=(dict(_VAULT_DEMO, op='create'), {'op': 'restore', 'item': 'v1111111111111111'}),
               negative=((dict(_VAULT_DEMO, op='get'), 'choice'), ({'op': 'set'}, 'unknown_target')),
               implemented='4.6.0', note=_VAULT_NOTE),
    Capability('secrets.input', 'X', 'Create or set one ordinary value the owner types to OS in Telegram; Hermes never sees it.',
               'M', 'required', {**_VAULT_TARGET, **_VAULT_VERSION, **_VAULT_FOLDERS, **_VAULT_ACK,
                   'op': F('choice', choices=('create', 'set'), help='Create an absent key or set an existing key.')},
               'one exact ordinary target', 'root',
               'OS asks for this canonical target and operation; the reply goes in a sealed memory file to the root '
               'step on stdin, then to vault.create or vault.set as value_b64',
               'the broker write receipt, versions and recovery item, never the value', idempotency='source',
               positive=(dict(_VAULT_DEMO, op='create', create_folders=True), dict(_VAULT_DEMO, op='set', expected_version=1)),
               negative=((dict(_VAULT_DEMO, op='set', value='x'), 'unknown_key'),
                         (dict(_VAULT_DEMO, op='set', create_folders=True), 'shape')),
               implemented='4.6.0', note=_VAULT_NOTE),
    Capability('secrets.delete', 'X', 'Delete exactly one ordinary key, keeping its value recoverable for 30 days.',
               'D', 'required', {**_VAULT_TARGET, **_VAULT_VERSION, **_VAULT_ACK},
               'one exact ordinary target', 'root', 'vault.delete through the secrets broker, after OS sends its notice',
               'the broker deletion receipt and recovery item', idempotency='source', positive=(_VAULT_DEMO,),
               negative=(({}, 'unknown_target'), (dict(_VAULT_DEMO, item='v1111111111111111'), 'unknown_key')),
               implemented='4.6.0', note=_VAULT_NOTE,
               notice='OS deletes this vault key; it stays recoverable for 30 days. This does not revoke it at the '
                      'provider or remove copies elsewhere.'),
    Capability('secrets.recovery', 'X', 'List ordinary recovery items and their purge dates, without values.',
               'O', 'required', _VAULT_DOMAIN, 'ordinary recovery metadata', 'root',
               'vault.recovery through the secrets broker', 'the broker recovery list', idempotency='read',
               positive=({}, {'domain': 'providers'}), negative=(({'domain': 'owner-recovery'}, 'choice'),),
               implemented='4.6.0', note=_VAULT_NOTE),
    Capability('secrets.restore', 'X', 'Restore one ordinary recovery item to its original exact target.',
               'M', 'required', {'item': _VAULT_ITEM, **_VAULT_VERSION, **_VAULT_ACK},
               'one recovery item and its original target', 'root', 'vault.restore through the secrets broker',
               'the broker write receipt, versions and any new recovery item', idempotency='source',
               positive=({'item': 'v1111111111111111'},), negative=(({'item': 'r1111111111111111'}, 'format'),),
               implemented='4.6.0', note=_VAULT_NOTE),
    # ---- the Password Manager (PES #137, #149): every row is a client of the secrets broker, principal hermes ----
    Capability('secrets.pm.tree', 'X', 'The Password Manager\'s accounts and which fields they hold, without values.',
               'O', 'required', {'alias': _PM_ALIAS_READ},
               'the Password Manager (the secrets broker\'s local store)', 'root',
               'read only, through the secrets broker (pm.tree): every account with its history entries\' ids, sources '
               'and dates, its Default, sync state and last use, and the pending Default proposals; never a value or a '
               'note',
               'the account list, with adoption, backup and completeness', idempotency='read',
               positive=({}, {'alias': 'password-manager-dev'}),
               negative=(({'alias': 'ops-admin'}, 'choice'), ({'alias': 'password-manager', 'value': 'x'}, 'unknown_key')),
               implemented='4.4.0'),
    Capability('secrets.pm.search', 'X', 'Find Password Manager accounts by label, site, origin, username, path or '
               'note text; never a note, only has_note.', 'O', 'required',
               {'alias': _PM_ALIAS_READ, 'query': F('line', max=200, help='Case-insensitive substring, 1 to 200 '
                                                                      'characters.')},
               'the Password Manager', 'root', 'read only, through the secrets broker (pm.search)',
               'the matching accounts and which of their fields matched', idempotency='read',
               positive=({'query': 'github'}, {'alias': 'password-manager-dev', 'query': 'example.test'}),
               negative=(({}, 'missing'), ({'query': 'x' * 201}, 'too_long')), implemented='4.5.0'),
    Capability('secrets.pm.show', 'X', 'One Password Manager account in full, without values: its history entries and '
               'which is the Default, sync state, its pending proposal and its recent audit.', 'O', 'required',
               {'alias': _PM_ALIAS_READ, 'account': _PM_REF},
               'one account', 'root', 'read only, through the secrets broker (pm.tree and pm.audit)',
               'the account, its pending proposal and its last 20 audit entries', idempotency='read',
               positive=({'account': '/personal/github/j3w1/'}, {'account': '00000000-0000-4000-8000-000000000003'}),
               negative=(({}, 'missing'), ({'account': 'github'}, 'format')), implemented='4.5.0'),
    Capability('secrets.pm.value', 'X', 'Read one Password Manager value into your own context (the Default unless '
               'entry names a history entry); returned once in `ephemeral`, never kept.', 'O', 'required',
               {'alias': _PM_ALIAS_READ, 'account': _PM_REF,
                'field': F('choice', choices=pmapi.FIELDS, help='PASSWORD, TOTP_SEED, NOTE, USERNAME or ACCOUNT.'),
                'entry': _PM_ENTRY_OPT},
               'one account\'s value', 'root',
               'read only, through the secrets broker (pm.get, audited as Hermes); the value goes back once in the '
               'reply\'s `ephemeral` and never into the operation record, its result or a log (OD4, PoD#18)',
               'the account, field and entry it read, and whether that is the Default', idempotency='read',
               ephemeral_out='{"value": the exact text}',
               positive=({'account': '/personal/github/j3w1/', 'field': 'PASSWORD'},
                         dict(_PM_DEMO, field='PASSWORD', entry=_PM_ENTRY_ID)),
               negative=(({'account': '/personal/github/j3w1/'}, 'missing'),
                         ({'account': '/personal/github/j3w1/', 'field': 'SECRET'}, 'choice'),
                         ({'account': '/personal/github/j3w1/', 'field': 'PASSWORD', 'value': 'x'}, 'unknown_key')),
               implemented='4.5.0',
               note='Read a value when a task needs it. To show the owner one, use secrets.reveal: exact and copyable.'),
    Capability('secrets.pm.password', 'X', 'Save a password or TOTP seed the owner types in reply to OS\'s Telegram '
               'request: an account\'s first password becomes its Default, a later one a history entry.', 'M',
               'required',
               {'alias': _PM_ALIAS, 'account': _PM_ACCOUNT,
                'field': F('choice', required=False, choices=('PASSWORD', 'TOTP_SEED'), help='PASSWORD (default) or '
                           'TOTP_SEED.'),
                'acknowledge_unknown': F('bool', required=False, help='Only when the owner, told of an earlier unknown '
                                         'write to this field, re-enters the value.')},
               'one account\'s field in the Password Manager', 'root',
               'an OS prompt in the owner\'s DM; the reply goes from the relay to admission in a sealed memory file and '
               'to a root step on its stdin, which hands it to the secrets broker (pm.write set; for an account that '
               'already has a Default, add_entry: never a Default change)',
               'the account\'s revision and the entry; never the value', idempotency='source',
               positive=({'alias': 'password-manager', 'account': '/personal/github/j3w1/'},
                         {'alias': 'password-manager-dev', 'account': '/personal/example/demo', 'field': 'TOTP_SEED'}),
               negative=(({'alias': 'password-manager', 'account': '/github/j3w1/'}, 'format'),
                         ({'alias': 'password-manager', 'account': '/personal/github/j3w1/', 'value': 'x'}, 'unknown_key'),
                         ({'alias': 'password-manager', 'account': '/personal/github/j3w1/', 'field': 'ACCOUNT'}, 'choice')),
               implemented='4.4.0',
               note='For a value the owner types to OS, not to you. A password the owner gave you goes in with '
                    'secrets.pm.entry.add; making one the Default is secrets.pm.default.propose.'),
    Capability('secrets.pm.entry.add', 'X', 'Add a password the owner gave you to an account (sent in `ephemeral`): '
               'its first password becomes the Default, a later one a history entry.', 'M', 'required',
               {'alias': _PM_ALIAS, 'account': _PM_REF},
               'one account\'s password history', 'root',
               'the value travels in a sealed memory file to a root step, which hands it to the secrets broker '
               '(pm.write set when the account holds no password, else add_entry: never a Default change)',
               'the account\'s revision and the new entry; never the value', idempotency='client_ref',
               ephemeral_in={'value': _PM_VALUE},
               positive=(_PM_DEMO, {'alias': 'password-manager', 'account': '00000000-0000-4000-8000-000000000003'}),
               negative=((dict(_PM_DEMO, value='x'), 'ephemeral'), ({'alias': 'password-manager'}, 'missing')),
               implemented='4.5.0'),
    Capability('secrets.pm.entry.remove', 'X', 'Remove a history entry (not the Default) from an account; it stays '
               'restorable for 30 days.', 'D', 'required',
               {'alias': _PM_ALIAS, 'account': _PM_REF, 'entry': _PM_ENTRY_FIELD},
               'one account\'s password history', 'root',
               'pm.write remove_entry through the secrets broker: the entry moves to the removed items',
               'the account\'s revision', idempotency='source',
               positive=(dict(_PM_DEMO, entry=_PM_ENTRY_ID),),
               negative=((_PM_DEMO, 'missing'), (dict(_PM_DEMO, entry='0123'), 'format')),
               implemented='4.5.0',
               notice='OS removes this saved password from the account\'s history; it stays restorable for 30 days.',
               note='The Default entry is refused (confirmation_required): removing it is a Default change, proposed '
                    'with secrets.pm.default.propose kind remove_default.'),
    Capability('secrets.pm.restore', 'X', 'Restore a removed account (with its own Default) or history entry (as a '
               'history entry, never the Default).', 'M', 'required',
               {'alias': _PM_ALIAS, 'item': F('regex', pattern=re.compile(r'r[0-9a-f]{16}\Z'),
                                              help='The removed item (r + 16 hex) from secrets.pm.removed.')},
               'one removed item', 'root', 'pm.write restore through the secrets broker', 'the account\'s revision',
               idempotency='source', positive=({'alias': 'password-manager', 'item': 'r0123456789abcdef'},),
               negative=(({'alias': 'password-manager'}, 'missing'),
                         ({'alias': 'password-manager', 'item': _PM_ENTRY_ID}, 'format')),
               implemented='4.5.0'),
    Capability('secrets.pm.account.move', 'X', 'Move an account to another path; a synced account\'s Infisical copy '
               'follows.', 'M', 'required',
               {'alias': _PM_ALIAS, 'account': _PM_REF,
                'to': F('regex', pattern=_PM_ACCOUNT.pattern, help='The new path: /CATEGORY/SERVICE/ACCOUNT/.')},
               'one account', 'root',
               'pm.write move_account through the secrets broker, then the sync of a marked account',
               'the account\'s new path and revision, and its sync result', idempotency='source',
               positive=(dict(_PM_DEMO, to='/work/example/demo/'),),
               negative=((_PM_DEMO, 'missing'), (dict(_PM_DEMO, to='/work/demo/'), 'format')),
               implemented='4.5.0'),
    Capability('secrets.pm.note', 'X', 'Set an account\'s note (the whole note, sent in `ephemeral`) or clear it.',
               'M', 'required',
               {'alias': _PM_ALIAS, 'account': _PM_REF, 'clear': F('bool', required=False, help='true clears the note.')},
               'one account\'s note', 'root',
               'pm.write note through the secrets broker; the note travels in a sealed memory file, never in the record',
               'the account\'s revision', idempotency='client_ref',
               ephemeral_in={'note': F('value', required=False, max=pmapi.MAX_NOTE,
                                       help='The whole new note, sent in `ephemeral` (never in args).')},
               positive=(_PM_DEMO, dict(_PM_DEMO, clear=True)),
               negative=((dict(_PM_DEMO, note='x'), 'ephemeral'), (dict(_PM_DEMO, clear='yes'), 'type')),
               implemented='4.5.0'),
    Capability('secrets.pm.default.propose', 'X', 'Propose a Default change: OS shows the owner the old and new '
               'passwords on the private UI\'s Passwords page and, when delivered, in its own Telegram message. Only '
               'the owner\'s confirmation applies it. Returns both passwords once in `ephemeral`. Keep both '
               'passwords out of agent chat. Report the account, proposal ID and actual confirmation channels.',
               'M', 'required',
               {'alias': _PM_ALIAS, 'account': _PM_REF,
                'kind': F('choice', choices=tuple(pmapi.PROPOSE_FIELDS),
                          help='switch (entry), add_default (the new password in ephemeral.value), remove_default '
                               '(successor while other entries remain), confirm_provisional (entry replaces it).'),
                'entry': F('regex', required=False, pattern=_PM_ENTRY,
                           help='switch: the entry to make the Default; confirm_provisional: one to use instead.'),
                'successor': F('regex', required=False, pattern=_PM_ENTRY,
                               help='remove_default: the entry that becomes the Default.')},
               'one account\'s Default', 'root',
               'pm.propose through the secrets broker: one proposal bound to the account, the old and new entries and '
               'an expiry (15 minutes); its channels name where the owner can answer: the Passwords page and Telegram '
               'when delivered, or the Passwords page only when the relay is unavailable or the values exceed one '
               'message. A relay rate limit refuses it with no UI fallback; only the owner\'s confirmation applies it',
               'the pending proposal, its actual channels and the entries it binds; the values only in `ephemeral`',
               idempotency='source',
               ephemeral_in={'value': F('value', required=False, max=pmapi.MAX_PASSWORD,
                                        help='add_default only: the new password, sent in `ephemeral`.')},
               ephemeral_out='{"old": {"label": "old (current Default)", "value"}, "new": {"label": "new (proposed '
                             'Default)", "value"}}',
               positive=(dict(_PM_DEMO, kind='switch', entry=_PM_ENTRY_ID), dict(_PM_DEMO, kind='add_default'),
                         dict(_PM_DEMO, kind='remove_default', successor=_PM_ENTRY_ID),
                         dict(_PM_DEMO, kind='confirm_provisional')),
               negative=((dict(_PM_DEMO, kind='switch'), 'shape'),
                         (dict(_PM_DEMO, kind='add_default', entry=_PM_ENTRY_ID), 'shape'),
                         (dict(_PM_DEMO, kind='set'), 'choice')),
               implemented='4.5.0',
               note='Keep both passwords out of agent chat. Report the account, proposal ID and actual confirmation '
                    'channels, then follow the proposal with secrets.pm.proposal. OS shows the passwords on the '
                    'private UI\'s Passwords page and in its own Telegram message when delivered. Direct a UI-only '
                    'proposal to the Passwords page. Only the owner can confirm.'),
    Capability('secrets.pm.proposal', 'X', 'A Default proposal\'s state (pending, applied, declined, expired, stale, '
               'undelivered), waiting up to wait_seconds while it is pending. Undelivered is a legacy delivery '
               'failure; new relay rate-limit refusals retain no proposal.', 'O', 'required',
               {'alias': _PM_ALIAS_READ,
                'proposal': F('regex', pattern=re.compile(r'p[0-9a-f]{16}\Z'),
                              help='The proposal id (p + 16 hex) secrets.pm.default.propose returned.'),
                'wait_seconds': F('int', required=False, min=0, max=120,
                                  help='Wait up to this long while it is pending (default 0: answer at once).')},
               'one proposal', 'root', 'read only, through the secrets broker (pm.proposal), every 3 seconds while pending',
               'the proposal without values: its state, the decision and its channel, and the sync result',
               idempotency='read',
               positive=({'proposal': 'p0123456789abcdef'}, {'proposal': 'p0123456789abcdef', 'wait_seconds': 120}),
               negative=(({}, 'missing'), ({'proposal': 'p0123456789abcdef', 'wait_seconds': 600}, 'range')),
               implemented='4.5.0'),
    Capability('secrets.pm.sync', 'X', 'Turn sync to Infisical on or off, or sync now, for named sites or accounts: one '
               'result per account (bulk sync, R7). seed-on and seed-off switch the TOTP seed of a synced account.', 'M', 'required',
               {'alias': _PM_ALIAS, 'action': F('choice', choices=pmapi.SYNC_ACTIONS),
                'names': F('list', min=1, max=20, pattern=re.compile(r'[^\x00-\x1f\x7f]{1,200}\Z'),
                           help='Sites, labels or paths (github.com, vercel, /personal/github/j3w1/).'),
                'all': F('bool', required=False, help='A name that matches several accounts takes them all.')},
               'the named accounts\' copies in Infisical', 'root',
               'pm.resolve, then one pm.sync per account through the secrets broker; one failure neither stops nor '
               'undoes the others',
               'the resolution (ok, ambiguous with candidates, not_found) and one result per account: unchanged, '
               'added, updated, removed, or a failure that leaves the account marked and pending', idempotency='compare-before-write',
               positive=({'alias': 'password-manager', 'action': 'now', 'names': ['github.com', 'vercel']},
                         {'alias': 'password-manager', 'action': 'on', 'names': ['google'], 'all': True}),
               negative=(({'alias': 'password-manager', 'action': 'push', 'names': ['x']}, 'choice'),
                         ({'alias': 'password-manager', 'action': 'now', 'names': []}, 'list')),
               implemented='4.5.0', repeatable=True,
               note='No confirmation step: sync compares before it writes and never changes a Default.'),
    Capability('secrets.pm.import', 'X', 'Import an Edge-style CSV file the owner names: preview it, then apply exactly '
               'that file.', 'M', 'required',
               {'alias': _PM_ALIAS,
                'path': F('line', max=1024, help='The owner\'s file, where owner.file.send reads (~/archive, ~/dev, '
                                                 '~/worktrees or task scratch).'),
                'mode': F('choice', choices=pmapi.IMPORT_MODES)},
               'the Password Manager', 'root',
               'the file read as the owner (as owner.file.send reads it), then pm.import through the secrets broker: '
               'preview counts only; apply all or nothing in one store write. The file\'s digest travels only in '
               '`ephemeral` (preview returns it, apply takes it back), so no record holds anything derived from it',
               'counts only: rows, accounts new and updated, entries, duplicates, notes, provisional Defaults, sites',
               idempotency='client_ref',
               ephemeral_in={'preview_sha256': F('regex', required=False, pattern=re.compile(r'[0-9a-f]{64}\Z'),
                                                 help='apply only: the csv_sha256 the preview returned, in '
                                                      '`ephemeral`.')},
               ephemeral_out='{"csv_sha256": the file\'s digest, which apply takes back}',
               positive=({'alias': 'password-manager', 'path': '~/.cache/om/tasks/x/import/edge.csv',
                          'mode': 'preview'},
                         {'alias': 'password-manager', 'path': '~/archive/x/edge.csv', 'mode': 'apply'}),
               negative=(({'alias': 'password-manager', 'path': '~/x.csv', 'mode': 'merge'}, 'choice'),
                         ({'alias': 'password-manager', 'mode': 'preview'}, 'missing')),
               implemented='4.5.0'),
    Capability('secrets.pm.audit', 'X', 'The Password Manager\'s audit trail, newest first: who read, filled, wrote, '
               'proposed or confirmed what, without values.', 'O', 'required',
               {'alias': _PM_ALIAS_READ,
                'account': F('regex', required=False, pattern=_PM_REF.pattern, help='One account (path or id).'),
                'limit': F('int', required=False, min=1, max=1000, help='Entries to return (default 100).')},
               'the Password Manager\'s audit', 'root', 'read only, through the secrets broker (pm.audit)',
               'the entries', idempotency='read', positive=({}, {'account': '/personal/github/j3w1/', 'limit': 20}),
               negative=(({'limit': 0}, 'range'), ({'account': 'x'}, 'format')), implemented='4.5.0'),
    Capability('secrets.pm.removed', 'X', 'Removed accounts and history entries that can still be restored, and when '
               'each is purged.', 'O', 'required', {'alias': _PM_ALIAS_READ},
               'the Password Manager\'s removed items', 'root', 'read only, through the secrets broker (pm.removed)',
               'the items (r + 16 hex) secrets.pm.restore takes', idempotency='read',
               positive=({},), negative=(({'item': 'x'}, 'unknown_key'),), implemented='4.5.0'),
    Capability('secrets.pm.cert.list', 'X', 'Private-host certificate exceptions, per account: the host, the SHA-256 of '
               'the leaf certificate that was accepted, by whom and when.', 'O', 'required',
               {'alias': _PM_ALIAS_READ,
                'account': F('regex', required=False, pattern=_PM_REF.pattern, help='One account (path or id).')},
               'the Password Manager\'s certificate exceptions', 'root', 'read only, through the secrets broker (pm.tree)',
               'the exceptions: account, host, sha256, Chromium\'s error, accepted_by and accepted_at',
               idempotency='read', positive=({}, {'account': '/lan/nas/admin/'}),
               negative=(({'account': 'x'}, 'format'),), implemented='4.5.1',
               note='Accepting one is browser_cert_accept on the OM Browser tab that shows the warning, so the exception '
                    'names exactly the certificate the browser saw.'),
    Capability('secrets.pm.cert.revoke', 'X', 'Revoke every certificate exception of one private host on one account; '
               'an OM Browser tab still on that host closes at its next load.', 'D', 'required',
               {'alias': _PM_ALIAS, 'account': _PM_REF,
                'host': F('regex', pattern=_PM_CERT_HOST,
                          help='The host alone, as secrets.pm.cert.list shows it (an exception covers every port).')},
               'one account\'s certificate exceptions', 'root', 'pm.cert revoke through the secrets broker',
               'the exceptions removed and left', idempotency='source',
               positive=(dict(_PM_DEMO, host=str(TEST_NET_1[60])), dict(_PM_DEMO, host='[fd00::5]')),
               negative=((_PM_DEMO, 'missing'), (dict(_PM_DEMO, host='nas lan'), 'format')), implemented='4.5.1',
               notice='OS revokes this certificate exception: OM Browser warns about that host again until one is '
                      'accepted.'),
    Capability('secrets.pm.account.add', 'X', 'Add an account to the Password Manager: its path and metadata, no secret.',
               'M', 'required',
               {'alias': _PM_ALIAS, 'account': _PM_ACCOUNT, 'label': F('line', max=120), **_PM_RECORD},
               'one account in the Password Manager', 'root',
               'pm.write add_account through the secrets broker', 'the account\'s id and revision',
               idempotency='source',
               positive=({'alias': 'password-manager', 'account': '/personal/github/j3w1/', 'label': 'GitHub j3w1',
                          'username': 'j3w1', 'origins': ['https://github.com'], 'login_url': 'https://github.com/login'},
                         {'alias': 'password-manager', 'account': '/home/router/admin/', 'label': 'Router',
                          'origins': ['http://10.0.0.57']}),
               negative=(({'alias': 'password-manager', 'account': '/personal/github/j3w1/'}, 'missing'),
                         ({'alias': 'password-manager', 'account': '/personal/github/j3w1/', 'label': 'x',
                           'password': 'y'}, 'unknown_key'),
                         ({'alias': 'password-manager', 'account': '/personal/github/j3w1/', 'label': 'x',
                           'origins': ['HTTPS://GitHub.com/']}, 'format'),
                         ({'alias': 'password-manager', 'account': '/personal/x/y/', 'label': 'x',
                           'origins': ['http://example.test']}, 'format'),
                         ({'alias': 'password-manager', 'account': '/personal/x/y/', 'label': 'x', 'note': 'n'},
                          'moved')),
               implemented='4.4.0', note='A note is set with secrets.pm.note (notes are values: R5).'),
    Capability('secrets.pm.account.edit', 'X', 'Change an account\'s metadata (label, site, username, origins, login '
               'URL, sign-in method, TOTP setting); not to replace a login\'s Default (replaces_account).', 'M',
               'required',
               {'alias': _PM_ALIAS, 'account': _PM_ACCOUNT, 'label': F('line', required=False, max=120), **_PM_RECORD,
                'clear': F('list', required=False, min=1, max=4,
                           choices=('username', 'site', 'login_url', 'idp_account', 'note'),
                           help='Fields to remove; a note is cleared with secrets.pm.note.')},
               'one account\'s metadata', 'root', 'pm.write meta through the secrets broker',
               'the account\'s revision', idempotency='source',
               positive=({'alias': 'password-manager', 'account': '/personal/github/j3w1/', 'username': 'j3w1-new'},
                         {'alias': 'password-manager', 'account': '/personal/github/j3w1/', 'clear': ['login_url']}),
               negative=(({'alias': 'password-manager', 'account': '/personal/github/j3w1/'}, 'shape'),
                         ({'alias': 'password-manager', 'account': '/personal/github/j3w1/', 'username': 'a',
                           'clear': ['username']}, 'shape'),
                         ({'alias': 'password-manager', 'account': '/personal/github/j3w1/', 'clear': ['label']}, 'format'),
                         ({'alias': 'password-manager', 'account': '/personal/github/j3w1/', 'clear': ['note']}, 'moved'),
                         ({'alias': 'password-manager', 'account': '/personal/github/j3w1/', 'note': 'n'}, 'moved')),
               implemented='4.4.0', note='A note is set or cleared with secrets.pm.note (notes are values: R5).'),
    Capability('secrets.pm.account.remove', 'X', 'Remove an account from the Password Manager; it stays restorable for '
               '30 days.', 'D', 'required', {'alias': _PM_ALIAS, 'account': _PM_ACCOUNT},
               'one account in the Password Manager', 'root',
               'pm.write remove_account through the secrets broker: a synced account is unsynced first (refused, and '
               'kept, when that fails), then the account moves to the removed items',
               'the account gone from the tree and listed in secrets.pm.removed', idempotency='source',
               positive=({'alias': 'password-manager', 'account': '/personal/example/demo/'},),
               negative=(({'alias': 'password-manager'}, 'missing'),
                         ({'alias': 'password-manager', 'account': '/personal/example/'}, 'format')),
               implemented='4.4.0', notice='OS removes this account from the Password Manager (restorable for 30 days); '
                                          'a synced account\'s Infisical copy is removed first.'),
    Capability('secrets.pm.field.remove', 'X', 'Remove an account\'s TOTP seed; its Default password is never removed '
               'here (propose remove_default).', 'D', 'required', {'alias': _PM_ALIAS, 'account': _PM_ACCOUNT, 'field': _PM_FIELD},
               'one account\'s field in the Password Manager', 'root',
               'pm.write remove_field through the secrets broker: TOTP_SEED clears the seed; PASSWORD is the Default, '
               'which Hermes never removes directly (refused: confirmation_required)',
               'the field gone', idempotency='source',
               positive=({'alias': 'password-manager', 'account': '/personal/example/demo/', 'field': 'TOTP_SEED'},),
               negative=(({'alias': 'password-manager', 'account': '/personal/example/demo/', 'field': 'ACCOUNT'},
                          'choice'),),
               implemented='4.4.0', notice='OS deletes this saved secret from the Password Manager.',
               note='Removing the Default password is a Default change: secrets.pm.default.propose kind remove_default.'),
    Capability('owner.file.send', 'X', 'Send one of the owner\'s files to the owner\'s Telegram DM.', 'M', 'required',
               {'path': F('line', max=1024, help='~/archive/…, ~/evidence/…, ~/dev/…, ~/worktrees/… or task scratch.'),
                'caption': F('line', required=False, max=200)},
               'the owner\'s private Telegram chat', 'root',
               'the file read as the owner (no links, one hard link, at most 50 MB, no credential names or values), '
               'sealed in memory and uploaded by the relay; Hermes never sees its bytes',
               'Telegram\'s message id and file id', idempotency='source',
               positive=({'path': '~/archive/os/report.txt'},
                         {'path': '/home/j3w1/evidence/x/SUMMARY.md', 'caption': 'the summary'}),
               negative=(({}, 'missing'), ({'path': '~/a', 'extra': 1}, 'unknown_key')),
               implemented='4.1.0'),
)

def front_runtime_seconds(cap: Capability) -> int:
    if cap.id != 'dev.roles.switch':
        return FRONT_RUNTIME_SECONDS

    from om_hermes_broker import OWNER_UNIT_COLLECTION_SECONDS
    from om_roles_thin import ROLE_NATIVE_TIMEOUT_SECONDS, SWITCH_TARGET_SECONDS

    # A write that starts just before its target deadline can spend its native
    # timeout and collection grace. Reserve those per target and leave time for
    # front startup and final bookkeeping.
    target_seconds = SWITCH_TARGET_SECONDS + ROLE_NATIVE_TIMEOUT_SECONDS + OWNER_UNIT_COLLECTION_SECONDS
    return SWITCH_FRONT_MARGIN_SECONDS + SWITCH_BATCH_MAX * target_seconds


def _role_capabilities():
    rows = []
    for action in ('start', 'status', 'park', 'resume', 'retire', 'reconcile', 'reestablish'):
        cls = 'O' if action == 'status' else 'M'
        rows.append(Capability('dev.roles.' + action, 'R', action.capitalize() + ' the Director or one repository lead.',
            cls, 'required', {'role': F('choice', choices=('director', 'lead')),
                              'project': F('project', required=False),
                              **({'model': F('regex', required=False, pattern=re.compile(r'[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,99}\Z')),
                                  'effort': F('choice', required=False, choices=('low', 'medium', 'high', 'xhigh', 'max'))}
                                 if action in ('start', 'resume', 'reestablish') else {}),
                              **({'agent': F('choice', required=False, choices=om_agents.AGENTS,
                                             help="Lead only: Claude, with model and effort.")}
                                 if action in ('resume', 'reestablish') else {}),
                              **({'handoff': F('regex', required=False, pattern=re.compile(r'HANDOFF-\d{8}-\d{4}\.md\Z'),
                                               help='Director start only: one bare file name in ~/evidence/os/director/.')}
                                 if action == 'start' else {})},
            'one OS role and its reserved task worktree; leads retain their verified current choice',
            'broker-read' if cls == 'O' else 'owner-confined',
            'Read or update one root-owned role record through the public Orca runtime',
            'Exact worktree, terminal, Run and effective route; Director fixed, lead default or current choice; unknown is never substituted',
            peers=('hermes', 'owner'), implemented='PES163', idempotency='role identity and native receipts',
            positive=({'role': 'director'}, {'role': 'lead', 'project': 'os'}),
            negative=(({'role': 'lead'}, 'role'), ({'role': 'director', 'project': 'os'}, 'role'),
                      ({'role': 'supervisor'}, 'choice'))))
    rows.append(Capability('dev.roles.switch', 'R', 'Switch or bring back the Director or repository leads.',
        'M', 'required', {'targets': F('objects', min=1, max=SWITCH_BATCH_MAX,
                                      help='Each target names role and exact project for a lead. Use action "bring-back" '
                                           'to resume a stopped seat\'s retained session, action "restart" to restart one '
                                           'idle live seat keeping its exact model, effort, settings and conversation, '
                                           'or omit action to switch with optional agent, model and effort. A lead can only choose Claude.')},
        'one or more existing role bindings', 'owner-confined',
        'Prove old exit and replace roles on the chosen or retained routes',
        'Read back the exact terminal, holder generation, session and route. Retain ambiguous effects.',
        peers=('owner',), implemented='472', idempotency='one admitted batch per client reference',
        positive=({'targets': [{'role': 'lead', 'project': 'os', 'effort': 'high'}]},),
        negative=(({'targets': [{'role': 'supervisor'}]}, 'role'), ({'targets': []}, 'list'))))
    rows.append(Capability('dev.roles.park_idle', 'R', 'Park one idle lead whose repository has no open work.',
        'R', 'required', {'project': F('project')}, 'one existing lead; reserved worktree and process retained',
        'owner-confined', 'Prove current lead idle and complete no-open-work inventory, then park its routing record',
        'Fresh exact native idle and all-open-task readback; unknown retains the lead',
        peers=('hermes', 'owner', 'monitor'), implemented='PES163', idempotency='current role identity and idle proof',
        positive=({'project': 'os'},), negative=(({}, 'missing'), ({'project': 'pod', 'role': 'director'}, 'unknown_key'))))
    return tuple(rows)


def _work_capabilities():
    from om_shared_fmt import WORK_NAME
    project = Field('project', required=False)
    task = Field('regex', required=False, pattern=WORK_NAME)
    note = {
        'owner_words': Field('text', required=False, max=16000),
        'kind': Field('choice', required=False, choices=('new-task', 'change', 'question', 'maintenance', 'project-less')),
        'references': Field('list', required=False, min=0, max=8,
            pattern=re.compile(r'(?:[A-Za-z0-9][A-Za-z0-9._-]{0,99}|T[1-9][0-9]*(?:\.[1-9][0-9]*)?'
                               r'|https://github\.com/' + re.escape(GITHUB_USER) + r'/[A-Za-z0-9._-]+/(?:issues|pull)/[1-9][0-9]*)\Z')),
        'condition': Field('line', required=False, max=700),
        'urgency': Field('choice', required=False, choices=('normal', 'urgent')),
    }
    rows = {}
    for ident, summary, cls, inputs in (
        ('work.overview', 'Read the cross-project work and delivery overview', 'O',
         {'project': project, 'details': Field('bool', required=False),
          'generated': Field('bool', required=False, help='Read the cached OS status digest without fleet probes.')}),
        ('work.decisions', 'Read requirement-bound decisions, including stale decisions', 'O', {'project': project, 'task': task}),
        ('work.handover', 'Record and hand over one verified owner request', 'M',
         {'summary': Field('line', max=700), 'project': project, 'task': task, **note,
          'yolo': Field('bool', required=False,
                        help='The owner requested yolo in this handover; binds only its commissioned objective.'),
          'delivery': Field('list', required=False, min=0, max=3,
                            pattern=re.compile(r'(?:merge|install|live-check)\Z'),
                            help='Explicit owner-requested delivery steps. An empty list explicitly requests none '
                                 'of these OS steps; omission is unknown and never permits automatic completion.')}),
        ('work.how_decided', 'Answer current decisions or ask the exact project lead', 'M',
         {'summary': Field('line', max=700), 'project': Field('project'), 'task': task, **note}),
    ):
        example = {'summary': 'Please handle this work', 'project': 'os'} if cls == 'M' else {}
        rows[ident] = Capability(ident, 'W', summary, cls, 'required', inputs, 'OS work records',
            'owner-confined' if cls != 'O' else 'broker-read', 'Record summary; reuse Path B for a handover',
            'Atomic OS record and exact native mailbox receipt', implemented='PES163',
            peers=('hermes', 'owner', 'relay') if ident in ('work.handover', 'work.how_decided') else ('hermes', 'owner'),
            idempotency='source and client_ref', positive=(example,),
            negative=((dict(example, unexpected=True), 'unknown_key'),))
    return rows


CAPABILITIES += _role_capabilities() + tuple(_work_capabilities().values())
BY_ID = {cap.id: cap for cap in CAPABILITIES}

# OM Hermes surfaces are record reads, handover and explanation. Shared by
# admission, the broker and MCP; an observation is not necessarily a record read.
HERMES_CAPABILITIES = frozenset({'work.handover', 'work.how_decided', 'work.overview',
                                'work.decisions', 'admin.capabilities', 'admin.ops'})


#: Capabilities a release removed, as id -> (class, family, profile). Their stored operations stay readable and
#: the owner can still settle one; nothing else knows them. The map is outside CAPABILITIES, BY_ID and table(),
#: so get() refuses a retired id and it can never be admitted, planned or listed again.
RETIRED = MappingProxyType({
    'work.yolo': ('M', 'W', 'owner-confined'),
    'task.ensure': ('M', 'T', 'owner-confined'),
    'task.run': ('M', 'T', 'owner-confined'),
    'task.read_file': ('O', 'T', 'owner-confined'),
    'task.write_file': ('M', 'T', 'owner-confined'),
    'task.git_commit': ('M', 'T', 'owner-confined'),
    # The cleanup engine and the finished-task scratch sweep: cleanup is each repository lead's hand step.
    'dev.projects.cleanup': ('D', 'D', 'owner'),
    'dev.projects.cleanup.plan_read': ('O', 'D', 'root'),
    'dev.scratch.sweep': ('R', 'D', 'root'),
    # #403: the Codex quota guard's park and resume of the retired Hermes Director.
    'dev.roles.park_account': ('R', 'R', 'owner-confined'),
    'dev.roles.resume_account': ('R', 'R', 'owner-confined'),
    # #403: the broker's Pod 0.21 status read (`pod status --run`, `pod doctor`).
    'pod.status': ('O', 'O', 'owner-confined'),
    # #403: the objectives OS started, observed, messaged and retired under Pod 0.21. Pod 0.22's coordinators
    # run `pod open` themselves.
    'pod.objective.start': ('M', 'P', 'owner-confined'),
    'pod.objective.continue': ('M', 'P', 'owner-confined'),
    'pod.objective.observe': ('O', 'P', 'owner-confined'),
    'pod.objective.reconcile': ('O', 'P', 'owner-confined'),
    'pod.objective.message': ('M', 'P', 'owner-confined'),
    'pod.objective.redeliver': ('R', 'P', 'owner-confined'),
    'pod.objective.retire': ('M', 'P', 'owner-confined'),
    'pod.objective.followup': ('R', 'P', 'owner-confined'),
    'pod.objective.recovery': ('O', 'P', 'owner-confined'),
    # #403: conditional maintenance ("do it once it is ready") and its lead safe-point request, built on the retired
    # Hermes Director. The Director asks the leads by mail and runs the step at a safe point.
    'dev.maintenance.conditional': ('M', 'D', 'owner-confined'),
    'work.safe_point': ('M', 'W', 'owner-confined'),
    # #403: the lead quota fallback (a Claude lead moved to its Codex route and back). A lead's route is j3w1's choice
    # (`tasks roles lead PROJECT resume --agent ...` or a card).
    'dev.quota.continue': ('R', 'R', 'owner-confined'),
    'work.one_off': ('M', 'W', 'owner-confined'),
    # #1375: retired self-hosted runner management (Family S).
    'ret.status': ('O', 'S', 'root'),
    'ret.check_stopped': ('O', 'S', 'root'),
    'ret.drain': ('D', 'S', 'root'),
    'ret.resume': ('D', 'S', 'root'),
    'ret.lifecycle_pin': ('M', 'S', 'root'),
})


def get(capability_id) -> Capability:
    cap = BY_ID.get(capability_id)
    if cap is None:
        raise Invalid('unknown_capability', 'Unknown capability: ' + str(capability_id)[:80] + '.',
                      field='capability', journal_message='Unknown capability.')
    return cap


def recorded(capability_id) -> Capability:
    """The live or retired capability row for a stored operation.

    The read-only rows have no inputs, peers, locks, planner, front, launcher or
    readback. Admission uses get(), which accepts only the live catalog."""
    if capability_id in BY_ID:
        return BY_ID[capability_id]
    if capability_id not in RETIRED:
        return get(capability_id)
    cls, family, profile = RETIRED[capability_id]
    return Capability(capability_id, family, 'Removed from OS; its stored operations are records only.',
                      cls, 'deferred', {}, 'none', profile, 'none', 'none', peers=())


def table(ready=None) -> list[dict]:
    """The table as data, for --json, the docs and Hermes's capability report."""
    rows = []
    for cap in CAPABILITIES:
        row = cap.describe()
        if ready is not None:
            row['ready'] = ready(cap)
        rows.append(row)
    return rows


def contract() -> dict:
    """The release, guide and catalogue behind one result, read fresh even in a long chat."""
    import hashlib
    import json
    import om_hermes_paths as hp
    from omctl.model import kit_version
    catalog = hashlib.sha256(json.dumps([(c.id, bool(c.implemented), c.status) for c in CAPABILITIES]).encode())
    return {'release': kit_version(), 'guide': hp.guide_line(), 'catalog': catalog.hexdigest()[:12]}


def problems() -> list[str]:
    """Structural defects in the table; the test suite requires none."""
    out, seen = [], set()
    for cap in CAPABILITIES:
        where = cap.id + ': '
        if not ID.fullmatch(cap.id) or cap.id in seen:
            out.append(where + 'invalid or duplicate id')
        seen.add(cap.id)
        if cap.cls not in CLASSES:
            out.append(where + 'unknown class')
        if cap.status not in STATUSES:
            out.append(where + 'unknown status')
        if cap.profile not in PROFILES:
            out.append(where + 'unknown profile')
        if any(p not in PEERS for p in cap.peers):
            out.append(where + 'unknown peer')
        if 'relay' in cap.peers and cap.id not in RELAY_WORK_CAPABILITIES:
            out.append(where + 'the relay only hands over verified owner work')
        for name in ('summary', 'targets', 'effect', 'readback'):
            if not getattr(cap, name).strip():
                out.append(where + 'empty ' + name)
        if not cap.positive or not cap.negative:
            out.append(where + 'needs positive and negative cases')
        if cap.cls in ('M', 'D') and 'monitor' in cap.peers:
            out.append(where + 'the monitor only observes and runs routine repair')
        if cap.cls == 'D' and cap.status != 'deferred' and not cap.notice:
            out.append(where + 'a disruptive row says its consequence in a notice')
        if cap.status == 'deferred' and (cap.implemented or cap.planned):
            out.append(where + 'deferred rows are neither implemented nor planned')
        if cap.implemented and cap.planned:
            out.append(where + 'an implemented row is no longer planned')
        if cap.family not in FAMILIES:
            out.append(where + 'family ' + cap.family + ' has no name in FAMILIES')
        if cap.status == 'required' and not (cap.implemented or cap.planned):
            out.append(where + 'a required row needs a milestone')
        for template in cap.locks:
            names = set(re.findall(r'{(\w+)}', template))
            if not names <= set(cap.inputs):
                out.append(where + 'lock ' + template + ' names unknown inputs')
        if any(spec.kind == 'value' for spec in cap.inputs.values()):
            out.append(where + 'a value is never an input: it is an ephemeral input')
        if cap.ephemeral_in or cap.ephemeral_out:
            # A root step admission starts and waits on: never a detached start after a lock wait (the ephemeral
            # input exists only in that one request), never another executor.
            if cap.profile != 'root' or cap.locks:
                out.append(where + 'an ephemeral row is a root step without locks')
            if set(cap.ephemeral_in or ()) & set(cap.inputs):
                out.append(where + 'an ephemeral input is not also an input')
            if any(spec.kind not in ('value', 'regex') for spec in (cap.ephemeral_in or {}).values()):
                out.append(where + 'an ephemeral input is a value or a fixed-format text')
    return out
