"""The Password Manager's CLI: every `omctl secrets` verb on the reserved aliases password-manager and
password-manager-dev, as a client of the root broker's pm.* operations (om_pm_api.call). It never opens the store
or reaches Infisical, and it grants nothing: the broker classifies every request from the kernel and checks it
again.

- Values never come from arguments: a hidden prompt entered twice, or --stdin with the exact bytes; notes too.
  get prints a value, and an agent's Default proposal prints the plaintext old and new passwords to that agent
  (OD4, OD14). Plans, errors, listings and every other JSON hold none.
- Every change prints a plan unless the command ends with apply.
- Default changes (R4): the owner's login shell writes them directly (pm.write). Any other context submits the same
  command as pm.propose, prints the account with the labelled old and new values, and waits, bounded, for the
  owner's answer by reading pm.proposal. CE applies a confirmed change itself; the CLI never retries a change.

docs/secure/SECRETS.md is the prose contract and om_pm_api the machine-readable one.
"""
from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import hmac
import json
import os
import pathlib
import pwd
import re
import resource
import shlex
import socket
import ssl
import stat
import subprocess
import sys
import time
import unicodedata

import om_pm_api as api
import om_secrets as s
from om_context import inspect

#: How long an agent waits for the owner's answer unless --wait says otherwise; a proposal expires after 900 s.
DEFAULT_WAIT = 300
#: Seconds between two reads of a pending proposal.
POLL_SECONDS = 5
#: The exit status of each proposal state, after a Default proposal, proposal wait or proposal show. Distinct, so an
#: agent can act on it; 1 (partial), 2 (usage) and 3 (refused) keep their meaning everywhere.
EXIT = {'applied': 0, 'pending': 4, 'declined': 5, 'expired': 6, 'stale': 7, 'undelivered': 8}
REFUSED = 3
ENTRY = re.compile(r'e[0-9a-f]{16}\Z')
ITEM = re.compile(r'r[0-9a-f]{16}\Z')
PROPOSAL = re.compile(r'p[0-9a-f]{16}\Z')
NAME = re.compile(r'[A-Z0-9][A-Z0-9_]{0,255}\Z')
SHA256 = re.compile(r'[0-9a-f]{64}\Z')
#: What set and remove change, as in 4.4. A note has its own verb (it is a value); ACCOUNT is secrets account.
SET_FIELDS = ('PASSWORD', 'TOTP_SEED', 'USERNAME')
#: What account edit --clear removes; a note is cleared with secrets note --clear-note.
CLEARABLE = ('username', 'site', 'login_url', 'idp_account')
SYNC_SUCCESS = frozenset(api.SYNC_OUTCOMES) - api.SYNC_FAILURES
#: The CSV preview and import counts, in the order they are printed (contract section 4).
COUNTS = ('records', 'rows_valid', 'rows_refused', 'accounts_new', 'accounts_updated', 'entries_new',
          'duplicates_skipped', 'notes_added', 'provisional_defaults')
SITE_KINDS = ('https', 'private_http', 'public_http', 'non_web', 'invalid')
ADOPT_UNIT = 'om-pm-adopt.service'
STORE = pathlib.Path('/var/lib/om-secrets-broker/pm')
CHANNELS = {'telegram': 'Telegram', 'ui': 'the private UI'}
OUTCOMES = {
    'declined': 'The owner declined; nothing changed.',
    'expired': 'The proposal expired before the owner answered; nothing changed.',
    'stale': 'The Default or an entry changed meanwhile, so the proposal no longer applies; nothing changed. '
             'Propose again if it is still wanted.',
    'undelivered': 'OS could not show the proposal to the owner; nothing changed.',
}
OWNER_CONFIRMATION = ('In this context a Default change is a proposal. With apply, an accepted proposal prints both '
                      'passwords to you, labelled old (current Default) and new (proposed Default). Keep both '
                      'passwords out of agent chat. Report the account and proposal ID, then follow the '
                      "proposal's actual channels: Telegram and the private UI, or UI only; direct the owner to the "
                      "Passwords page for UI-only confirmation. Only the owner's bound reply to OS's Telegram "
                      'message or confirmation on the authenticated private-UI card lets OS apply it; no agent can '
                      'confirm. The global cap is ten nonexpired pending proposals across both partitions and all '
                      'channels (proposal_limit); a relay rate_limited refusal has no UI fallback.')
REMINDER = ('Delete the exported CSV from the device it came from, and this copy once you are done: it holds every '
            'password in plaintext. OS does not erase a file it did not create.')

# The wait's clock; the tests replace both.
sleep = time.sleep
clock = time.monotonic


class Parser(argparse.ArgumentParser):
    """argparse that never repeats what it was given: a value typed as an argument by mistake is not echoed."""

    def error(self, message):
        self.exit(2, 'Incorrect arguments; see omctl help ' + self.prog.removeprefix('omctl ') + '.\n')


def parser(verb):
    return Parser(prog='omctl secrets ' + verb, add_help=False, allow_abbrev=False)


def split_apply(args):
    args = list(args)
    return (args[:-1], True) if args[-1:] == ['apply'] else (args, False)


def emit(data):
    print(json.dumps(data, indent=2, ensure_ascii=False))


def explained(text):
    return s.Explained(text)


# ---------- who is asking ----------

def caller():
    """The principal this process is, from the same kernel facts the broker checks (om_pm_api.principal), or None.

    It only chooses between a direct Default change (the owner's login shell) and a proposal (every other context).
    The broker classifies each request itself, so a wrong guess here is refused there, never granted."""
    d = inspect(os.getpid())
    if 'error' in d or os.getuid() != os.geteuid() or d.get('euid') != os.geteuid():
        return None
    who = api.principal(d.get('mode'), d.get('cgroup'))
    if who == api.OWNER and (d.get('no_new_privileges') != 0 or pwd.getpwuid(os.getuid()).pw_name != s.OWNER):
        return None
    return who


def bound(alias):
    """not_bound, before any request, unless the catalog binds this alias's environment."""
    s.pm_binding(s.checked_catalog(s.protected_json(s.CONFIG)), alias)


def call(operation, alias, **fields):
    """One request, refused here when it exceeds the bound the broker enforces for its operation."""
    request = {'operation': operation, 'alias': alias, **fields}
    fields = None
    size = len(json.dumps(request, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
    if size > api.MAX_REQUEST_BY_OP.get(operation, api.MAX_REQUEST):
        raise s.Coded('too_large')
    return api.call(request)


# ---------- accounts, names and entries ----------

def word(segment):
    return segment.upper().replace('-', '_')


def names(account):
    """[SERVICE_ACCOUNT, CATEGORY_SERVICE_ACCOUNT]: the broker's names, else made from the path the same way."""
    given = account.get('names')
    if isinstance(given, list) and given:
        return given
    category, service, name = account['path'].strip('/').split('/')
    return [word(service) + '_' + word(name), word(category) + '_' + word(service) + '_' + word(name)]


def checked_path(text):
    """/CATEGORY/SERVICE/ACCOUNT/ with or without its last slash, as CE prints it."""
    parts = text[1:].removesuffix('/').split('/') if isinstance(text, str) and text.startswith('/') else []
    if len(text or '') > 200 or len(parts) != 3 or not all(api.SEGMENT.fullmatch(p) for p in parts):
        raise explained('An account path is /CATEGORY/SERVICE/ACCOUNT/ in lowercase slugs (a-z, 0-9, - and _).')
    return '/' + '/'.join(parts) + '/'


def split_field(name):
    """(stem, FIELD) of a name ending in _PASSWORD, _TOTP_SEED, _NOTE, _USERNAME or _ACCOUNT, else (name, None)."""
    field = next((f for f in api.FIELDS if name.endswith('_' + f) and len(name) > len(f) + 1), None)
    return (name[:-len(field) - 1], field) if field else (name, None)


def one(found):
    if not found:
        raise s.Coded('not_found')
    if len(found) > 1:
        raise s.Coded('ambiguous')
    return found[0]


def find(rows, reference):
    """The one account a path, an account id or a name (with or without its _FIELD) refers to."""
    if not isinstance(reference, str):
        raise explained('Give an account path (/CATEGORY/SERVICE/ACCOUNT/), id or name.')
    if reference.startswith('/'):
        path = checked_path(reference)
        return one([a for a in rows if a.get('path') == path])
    if s.UUID.fullmatch(reference):
        return one([a for a in rows if a.get('id') == reference])
    if not NAME.fullmatch(reference):
        raise explained('Give an account path (/CATEGORY/SERVICE/ACCOUNT/), id or name.')
    stem, field = split_field(reference)
    return one([a for a in rows if reference in names(a) or (field and stem in names(a))])


def by_name(rows, name):
    """(account, FIELD) for [CATEGORY_]SERVICE_ACCOUNT_FIELD; never guessed."""
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise explained('A name is uppercase letters, digits and underscores: [CATEGORY_]SERVICE_ACCOUNT_FIELD.')
    stem, field = split_field(name)
    if field is None:
        raise explained('A name ends with _PASSWORD, _TOTP_SEED, _NOTE, _USERNAME or _ACCOUNT.')
    return one([a for a in rows if stem in names(a)]), field


def tree(alias):
    found = call('pm.tree', alias)
    if not isinstance(found.get('accounts'), list) or not all(isinstance(a, dict) and isinstance(a.get('path'), str)
                                                              for a in found['accounts']):
        raise s.Refusal('Broker returned an invalid response.')
    return found


def account(alias, reference):
    return find(tree(alias)['accounts'], reference)


def checked_entry(text, option='ENTRY'):
    if not isinstance(text, str) or not ENTRY.fullmatch(text):
        raise explained(option + ' is a history entry id: e and 16 hex digits (secrets show lists them).')
    return text


def entry_of(view, entry_id):
    """The history entry of this account, by id; absent when it has none."""
    checked_entry(entry_id)
    found = [e for e in view.get('history') or () if isinstance(e, dict) and e.get('id') == entry_id]
    if not found:
        raise s.Coded('absent')
    return found[0]


def successor_of(view, successor):
    """The entry that becomes the Default when the Default entry goes: required while other entries remain."""
    others = [e.get('id') for e in view.get('history') or ()
              if isinstance(e, dict) and e.get('id') != view.get('default')]
    if successor is None:
        if others:
            raise explained('Removing the Default entry while other entries remain needs --successor ENTRY: the '
                            'entry that becomes the Default (secrets show lists them). Nothing was sent.')
        return None
    checked_entry(successor, '--successor')
    if successor not in others:
        raise explained('--successor names another history entry of this account. Nothing was sent.')
    return successor


def checked_wait(seconds):
    if seconds is None:
        return DEFAULT_WAIT
    if not 0 <= seconds <= api.PROPOSAL_EXPIRY_S:
        raise explained('--wait is 0 to ' + str(api.PROPOSAL_EXPIRY_S) + ' seconds.')
    return seconds


# ---------- values ----------

def read_value(from_stdin, limit=api.MAX_PASSWORD, what='Password'):
    """A value: the exact bytes of stdin, or a hidden prompt entered twice. Never from argv; never in an error."""
    value = problem = None
    if from_stdin:
        raw = sys.stdin.buffer.read(limit + 1)
        if len(raw) > limit:
            problem = 'too_large'
        else:
            try:
                value = raw.decode('utf-8')
            except UnicodeDecodeError:    # its .object is the input: refused below, outside this except
                problem = 'The value is not UTF-8; nothing was written.'
        raw = None
    else:
        if not sys.stdin.isatty():
            raise explained('No terminal for a hidden prompt; use --stdin.')
        value = getpass.getpass(what + ' (hidden): ')
        if not hmac.compare_digest(value.encode('utf-8', 'surrogatepass'),
                                   getpass.getpass('Repeat (hidden): ').encode('utf-8', 'surrogatepass')):
            value, problem = None, 'The two entries differ; nothing was written.'
        elif len(value.encode('utf-8', 'surrogatepass')) > limit:
            value, problem = None, 'too_large'
    if problem is None:
        try:
            api.checked_text(value, limit)
        except ValueError:
            value, problem = None, 'A value is nonempty UTF-8 text without NUL; nothing was written.'
    if problem == 'too_large':
        raise s.Coded('too_large')
    if problem:
        raise explained(problem)
    return value


def decoded(text):
    """The exact text of a proposal's old or new value; None stays None (no Default, or no new Default)."""
    if text is None:
        return None
    value = None
    try:
        value = api.from_b64(text, api.MAX_PASSWORD)
    except ValueError:
        value = None
    if value is None:
        raise s.Refusal('Broker returned an invalid value.')
    return value


def shown_value(value, missing):
    """A value as the owner must see it: exactly, or as a JSON string when spaces at an edge or invisible characters
    would not survive a terminal or a chat."""
    if value is None:
        return '(' + missing + ')'
    plain = value == value.strip() and not any(unicodedata.category(c) in ('Cc', 'Cf', 'Zl', 'Zp') for c in value)
    if plain:
        return value
    return (json.dumps(value, ensure_ascii=False)
            + '   (a JSON string: the value has spaces at an edge or invisible characters)')


def print_value(result):
    value = result.get('value')
    if not isinstance(value, str) or not value or '\x00' in value:
        raise s.Refusal('Broker returned an invalid value.')
    sys.stdout.buffer.write(value.encode('utf-8'))
    sys.stdout.buffer.flush()
    return 0


# ---------- writes and proposals ----------

def write(alias, path, action, **fields):
    """A direct pm.write; its answer as the 4.4 CLI printed it."""
    result = call('pm.write', alias, account=path, action=action, **fields)
    fields = None
    emit({'mode': 'applied', **result})
    return 0


def plan(verb, alias, path, route, **details):
    """A change's plan: what it would send, never a value."""
    data = {'mode': 'plan', 'verb': verb, 'alias': alias, 'account': path, 'route': route, **details}
    if route == 'proposal':
        data['owner_confirmation'] = OWNER_CONFIRMATION
    emit(dict(data, values_emitted=False))
    return 0


def account_line(account):
    """Example — https://example.test, user user1 (/web/example-test/user1/)"""
    label = str(account.get('label') or account.get('path') or account.get('id'))
    where = account.get('site') or next(iter(account.get('origins') or ()), '')
    user = account.get('username')
    return (label + (' — ' + where if where else '') + (', user ' + user if user else '')
            + (' (' + account['path'] + ')' if account.get('path') else ''))


def channels_text(view):
    names_ = [CHANNELS.get(c, c) for c in view.get('channels') or ('telegram',)]
    return ' and '.join(names_)


def proposal_text(proposal, account, old, new, wait):
    """Render the initial CLI proposal response (OD14)."""
    lines = ['Default change proposed to the owner (proposal ' + proposal['id'] + ').',
             'Account: ' + account_line(account),
             'old (current Default): ' + shown_value(old, 'none: the account has no Default yet'),
             'new (proposed Default): ' + shown_value(new, 'none: the account keeps no password')]
    if proposal.get('kind') == 'confirm_provisional':
        lines.append('The current Default is provisional (Default not confirmed); this proposal confirms or '
                     'replaces it.')
    lines += ['OS asked the owner in ' + channels_text(proposal) + ' to confirm or decline; nothing changes until '
              'the owner confirms. It expires at ' + str(proposal.get('expires_at')) + '.',
              'Keep both passwords out of agent chat. Report the account, proposal ID and confirmation channel.']
    if wait and proposal.get('state') == 'pending':
        lines.append('Waiting up to ' + str(wait) + ' s for the owner\'s answer...')
    return '\n'.join(lines)


def sync_line(result):
    """One R6 result without values: outcome, what changed, the Infisical versions before and after."""
    if not isinstance(result, dict):
        return str(result)
    text = str(result.get('outcome'))
    if result.get('sign_in'):
        text += ': sign-in to Infisical failed (' + str(result['sign_in']) + ')'
    changed = result.get('changed') or {}
    what = (['password'] if changed.get('password') else []) + list(changed.get('fields') or ())
    if what:
        text += ' (' + ', '.join(what) + ')'
    versions = result.get('versions') or {}
    before, after = versions.get('before') or {}, versions.get('after') or {}
    moved = [k + ' v' + str(before.get(k) or '-') + '→v' + str(after.get(k) or '-') for k in ('PASSWORD', 'ACCOUNT', 'NOTE', 'TOTP_SEED')
             if before.get(k) != after.get(k)]
    if moved:
        text += '; ' + ', '.join(moved)
    if result.get('history_added'):
        text += '; ' + str(len(result['history_added'])) + ' value(s) from Infisical kept as history entries'
    if result.get('merged'):
        text += '; the note edited in Infisical was merged into this one'
    if result.get('seed_left'):
        text += ('; the TOTP seed Infisical holds for ' + str(result.get('path')) + ' is not the one here, so both stay: '
                 'set the right one here, or delete TOTP_SEED there')
    if result.get('foreign_keys'):
        text += '; keys OS does not manage, left in place: ' + ', '.join(result['foreign_keys'])
    if result.get('outcome') in api.SYNC_FAILURES:
        text += '; the account stays marked and pending'
    return text


def outcome_text(alias, view):
    state = view.get('state')
    if state == 'applied':
        decided = view.get('decided') or {}
        channel = decided.get('channel')
        text = ('Outcome: applied. The owner confirmed' + (' in ' + CHANNELS.get(channel, channel) if channel else '')
                + (' at ' + str(decided['at']) if decided.get('at') else '') + '; '
                + ('the Default is now entry ' + str(view['new_entry']) if view.get('new_entry')
                   else 'the account keeps no password') + '.')
        if view.get('sync'):
            text += '\nSync to Infisical: ' + sync_line(view['sync'])
        return text
    if state == 'pending':
        return ('Outcome: still pending; the owner has not answered. The proposal expires at '
                + str(view.get('expires_at')) + '. Wait again with: omctl secrets proposal wait ' + alias + ' '
                + str(view.get('id')))
    return 'Outcome: ' + str(state) + '. ' + OUTCOMES.get(state, '')


def checked_view(view):
    if (not isinstance(view, dict) or not isinstance(view.get('id'), str)
            or view.get('state') not in api.PROPOSAL_STATES):
        raise s.Refusal('Broker returned an invalid response.')
    return view


def await_outcome(alias, view, seconds):
    """Read the proposal until the owner answers, it ends, or `seconds` pass. Reads only: nothing is retried."""
    view = checked_view(view)
    if view['state'] != 'pending' or seconds <= 0:
        return view
    deadline = clock() + seconds
    while True:
        sleep(max(0, min(POLL_SECONDS, deadline - clock())))
        try:
            view = checked_view(call('pm.proposal', alias, proposal=view['id']))
        except s.Coded as e:
            if e.code != 'busy':           # a write holds the lock (the confirmation itself, perhaps): read again
                raise
        if view['state'] != 'pending' or clock() >= deadline:
            return view


def propose(alias, view, kind, a, **fields):
    """Submit an agent proposal (OD14), return the values to the CLI caller and report the outcome."""
    wait = checked_wait(a.wait)
    result = call('pm.propose', alias, account=view['path'], kind=kind, **fields)
    fields = None
    proposal, about = result.get('proposal'), result.get('account')
    if not isinstance(about, dict):
        raise s.Refusal('Broker returned an invalid response.')
    if about.get('id') == view.get('id') and isinstance(view.get('origins'), list):
        # The answer's account names its site text only, often empty; the relay shows the owner the site or the
        # first origin, so the CLI can identify the account the same way.
        about = dict(about, origins=list(view['origins']))
    proposal = checked_view(proposal)
    old, new = decoded(result.get('old_b64')), decoded(result.get('new_b64'))
    result = None
    if not a.json:
        print(proposal_text(proposal, about, old, new, wait), flush=True)
    error = None
    try:
        final = await_outcome(alias, proposal, wait)
    except s.Coded as e:
        final, error = proposal, e.code
    if a.json:
        emit({'mode': 'proposed', 'outcome': 'unknown' if error else final['state'], 'code': error,
              'proposal': final, 'account': about,
              'old': {'label': 'old (current Default)', 'entry': final.get('old_entry'), 'value': old},
              'new': {'label': 'new (proposed Default)', 'entry': final.get('new_entry'), 'value': new},
              'values_emitted': True})
    elif error:
        print('Could not read the proposal\'s state (' + s.MESSAGES[error] + ') It may still be pending: '
              'omctl secrets proposal wait ' + alias + ' ' + proposal['id'])
    else:
        print(outcome_text(alias, final))
    return REFUSED if error else EXIT[final['state']]


# ---------- reads ----------

def execute(verb, catalog, alias, name=None, command=None):
    """get, list and info on a reserved alias, as om_secrets.execute calls them; run never reaches an account."""
    if verb == 'run':
        raise s.Refusal('Password Manager accounts are never injected into a command.')
    s.pm_binding(catalog, alias)
    if verb == 'get':
        return get_value(alias, {'name': checked_name(name)})
    if verb == 'list':
        rows = call('pm.accounts', alias).get('accounts')
        if not isinstance(rows, list):
            raise s.Refusal('Broker returned an invalid response.')
        emit([dict(row, names=names(row)) for row in rows])
        return 0
    if verb == 'info':
        emit(account(alias, name))
        return 0
    raise s.Refusal('Unknown verb.')


def checked_name(name):
    if not isinstance(name, str) or not NAME.fullmatch(name) or split_field(name)[1] is None:
        raise explained('A name is [CATEGORY_]SERVICE_ACCOUNT_FIELD; FIELD is PASSWORD, TOTP_SEED, NOTE, USERNAME or '
                        'ACCOUNT. With --field, give an account path or id instead.')
    return name


def get_value(alias, fields):
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    return print_value(call('pm.get', alias, **fields))


def cmd_get(args):
    p = parser('get')
    p.add_argument('alias')
    p.add_argument('name')
    p.add_argument('--entry')
    p.add_argument('--field', choices=api.FIELDS)
    a = p.parse_args(args)
    bound(a.alias)
    if a.field:
        reference = a.name
        if not (reference.startswith('/') or s.UUID.fullmatch(reference)):
            raise explained('With --field, give an account path (/CATEGORY/SERVICE/ACCOUNT/) or id.')
        fields = {'account': checked_path(reference) if reference.startswith('/') else reference, 'field': a.field}
    else:
        fields = {'name': checked_name(a.name)}
    if a.entry is not None:
        fields['entry'] = checked_entry(a.entry, '--entry')
    return get_value(a.alias, fields)


def cmd_list_info(verb, args):
    p = parser(verb)
    p.add_argument('alias')
    if verb == 'info':
        p.add_argument('name')
    a = p.parse_args(args)
    return execute(verb, s.checked_catalog(s.protected_json(s.CONFIG)), a.alias, getattr(a, 'name', None))


def cmd_tree(args, apply):
    p = parser('tree')
    p.add_argument('alias', nargs='?', default='password-manager')
    p.add_argument('--json', action='store_true')
    a = p.parse_args(args)
    if apply:
        raise explained('tree changes nothing; drop the word apply.')
    bound(a.alias)
    found = tree(a.alias)
    if a.json:
        emit(found)
    else:
        print(render_tree(a.alias, found))
    return 0 if found.get('complete') else 1


def cmd_search(args):
    p = parser('search')
    p.add_argument('alias')
    p.add_argument('query')
    p.add_argument('--json', action='store_true')
    a = p.parse_args(args)
    if not 1 <= len(a.query) <= 200 or '\x00' in a.query:
        raise explained('A search is 1 to 200 characters.')
    bound(a.alias)
    found = call('pm.search', a.alias, query=a.query)
    rows = found.get('accounts') or []
    matched = found.get('matched') or {}
    if a.json:
        emit({'accounts': rows, 'matched': matched})
        return 0
    lines = [str(len(rows)) + ' account(s) match.' if rows else 'No account matches.']
    for row in rows:
        lines.append('  ' + account_line(row) + ' — matched: ' + ', '.join(matched.get(row.get('id')) or ('?',)))
        if row.get('has_note'):
            lines.append('    has a note (read it with omctl secrets get ' + a.alias + ' ' + row['path'] + ' --field NOTE)')
    print('\n'.join(lines))
    return 0


def cmd_show(args):
    p = parser('show')
    p.add_argument('alias')
    p.add_argument('account')
    p.add_argument('--json', action='store_true')
    a = p.parse_args(args)
    bound(a.alias)
    found = tree(a.alias)
    view = find(found['accounts'], a.account)
    pending = [p_ for p_ in found.get('proposals') or ()
               if isinstance(p_, dict) and (p_.get('account') or {}).get('id') == view.get('id')]
    if a.json:
        emit({'account': view, 'proposals': pending})
    else:
        print(render_account(a.alias, view, pending))
    return 0


def cmd_proposal(args):
    p = parser('proposal')
    p.add_argument('action', choices=('show', 'wait'))
    p.add_argument('alias')
    p.add_argument('proposal')
    p.add_argument('--wait', type=int)
    p.add_argument('--json', action='store_true')
    a = p.parse_args(args)
    if not PROPOSAL.fullmatch(a.proposal):
        raise explained('A proposal id is p and 16 hex digits, as the proposal printed it.')
    wait = checked_wait(a.wait)
    bound(a.alias)
    view = checked_view(call('pm.proposal', a.alias, proposal=a.proposal))
    if a.action == 'wait':
        if not a.json and view['state'] == 'pending' and wait:
            print('Waiting up to ' + str(wait) + ' s for the owner\'s answer...', flush=True)
        view = await_outcome(a.alias, view, wait)
    if a.json:
        emit(view)
    else:
        print(render_proposal(a.alias, view))
    return EXIT[view['state']]


def cmd_audit(args):
    p = parser('audit')
    p.add_argument('alias')
    p.add_argument('account', nargs='?')
    p.add_argument('--limit', type=int)
    p.add_argument('--json', action='store_true')
    a = p.parse_args(args)
    bound(a.alias)
    fields = {}
    if a.limit is not None:
        if not 1 <= a.limit <= 1000:
            raise explained('--limit is 1 to 1000.')
        fields['limit'] = a.limit
    if a.account is not None:
        if a.account.startswith('/'):
            fields['account'] = checked_path(a.account)
        elif s.UUID.fullmatch(a.account):
            fields['account'] = a.account
        else:
            fields['account'] = account(a.alias, a.account)['id']
    found = call('pm.audit', a.alias, **fields)
    if a.json:
        emit(found)
        return 0
    rows = found.get('entries') or []
    lines = [] if rows else ['No audit entries.']
    for row in rows:
        lines.append('  '.join(str(x) for x in (
            row.get('at'), str(row.get('principal')) + (' (' + str(row['label']) + ')' if row.get('label') else ''),
            str(row.get('op')) + (' ' + str(row['action']) if row.get('action') else ''),
            row.get('account') or '-', str(row.get('outcome')) + (' via ' + str(row['channel']) if row.get('channel')
                                                                  else ''))))
    print('\n'.join(lines))
    return 0


def removed_items(alias):
    items = call('pm.removed', alias).get('items')
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise s.Refusal('Broker returned an invalid response.')
    return items


def cmd_removed(args):
    p = parser('removed')
    p.add_argument('alias')
    p.add_argument('--json', action='store_true')
    a = p.parse_args(args)
    bound(a.alias)
    items = removed_items(a.alias)
    if a.json:
        emit({'items': items})
        return 0
    lines = [] if items else ['Nothing removed is waiting to be restored.']
    for item in items:
        what = item.get('account') or {}
        entry = item.get('entry') or {}
        lines.append(str(item.get('item')) + '  ' + str(item.get('kind')) + '  ' + str(what.get('path'))
                     + (' entry ' + str(entry.get('id')) if entry else '')
                     + '  removed ' + str(item.get('removed_at')) + ' by '
                     + str((item.get('removed_by') or {}).get('principal')) + '; restorable until '
                     + str(item.get('purge_after')))
    print('\n'.join(lines))
    return 0


# ---------- the 4.4 changes: set, remove, account ----------

def cmd_set_remove(verb, args, apply):
    p = parser(verb)
    p.add_argument('alias')
    p.add_argument('name')
    if verb == 'set':
        p.add_argument('--stdin', action='store_true')
    else:
        p.add_argument('--successor')
    p.add_argument('--expect-version', type=int)
    p.add_argument('--acknowledge-unknown', action='store_true')
    p.add_argument('--wait', type=int)
    p.add_argument('--json', action='store_true')
    a = p.parse_args(args)
    bound(a.alias)
    if not NAME.fullmatch(a.name) or split_field(a.name)[1] not in SET_FIELDS:
        raise explained('Name a _PASSWORD, _TOTP_SEED or _USERNAME field; a note changes with secrets note, ACCOUNT '
                        'with secrets account.')
    field = split_field(a.name)[1]
    checked_wait(a.wait)
    if not apply:
        data = {'mode': 'plan', 'verb': verb, 'alias': a.alias, 'name': a.name, 'field': field,
                'value_from': ('stdin' if a.stdin else 'hidden prompt') if verb == 'set' else None,
                'values_emitted': False}
        if field == 'PASSWORD':
            # Read nothing for a plan (4.4): an account without any password takes a first one directly.
            data['default_change'] = 'direct' if caller() == api.OWNER else 'proposal'
            if data['default_change'] == 'proposal':
                data['owner_confirmation'] = OWNER_CONFIRMATION
        if getattr(a, 'successor', None):
            data['successor'] = a.successor
        emit(data)
        return 0
    view, field = by_name(tree(a.alias)['accounts'], a.name)
    path = view['path']
    fields = {}
    if a.expect_version is not None:
        fields['expected_version'] = a.expect_version
    if a.acknowledge_unknown:
        fields['acknowledge_unknown'] = True
    if verb == 'set':
        value = read_value(a.stdin, what=field.replace('_', ' ').capitalize())
        if field == 'USERNAME':
            return write(a.alias, path, 'meta', changes={'username': value}, **fields)
        encoded = api.to_b64(value)
        value = None
        if field == 'PASSWORD' and caller() != api.OWNER and view.get('default') is not None:
            return propose(a.alias, view, 'add_default', a, value_b64=encoded)
        return write(a.alias, path, 'set', field=field, value_b64=encoded, **fields)
    if field == 'USERNAME':
        return write(a.alias, path, 'meta', changes={'username': None}, **fields)
    if field == 'TOTP_SEED':
        return write(a.alias, path, 'remove_field', field=field, **fields)
    successor = successor_of(view, a.successor)
    extra = {'successor': successor} if successor else {}
    if caller() != api.OWNER:
        return propose(a.alias, view, 'remove_default', a, **extra)
    return write(a.alias, path, 'remove_field', field=field, **extra, **fields)


def record_options(p):
    p.add_argument('--label')
    p.add_argument('--service')
    p.add_argument('--username')
    p.add_argument('--site')
    p.add_argument('--origin', action='append')
    p.add_argument('--login-url')
    p.add_argument('--auth-method', choices=api.AUTH)
    p.add_argument('--idp-account')
    p.add_argument('--totp-auto', choices=('yes', 'no'))
    p.add_argument('--clear', action='append', choices=CLEARABLE)


def record_fields(a):
    fields = {'label': a.label, 'service': a.service, 'username': a.username, 'site': a.site,
              'login_url': a.login_url, 'auth': a.auth_method, 'idp_account': a.idp_account, 'origins': a.origin,
              'totp_auto': None if a.totp_auto is None else a.totp_auto == 'yes'}
    return {k: v for k, v in fields.items() if v is not None}


def cmd_account(args, apply):
    p = parser('account')
    p.add_argument('action', choices=('add', 'edit', 'move', 'remove'))
    p.add_argument('alias')
    p.add_argument('account')
    record_options(p)
    p.add_argument('--to')
    p.add_argument('--with-password', action='store_true')
    p.add_argument('--stdin', action='store_true')
    p.add_argument('--expect-version', type=int)
    p.add_argument('--acknowledge-unknown', action='store_true')
    a = p.parse_args(args)
    bound(a.alias)
    path = checked_path(a.account)
    fields = record_fields(a)
    request = {'alias': a.alias, 'account': path}
    if (a.with_password or a.stdin) and a.action != 'add':
        raise explained('--with-password and --stdin go with account add; a password changes with secrets password.')
    if a.stdin and not a.with_password:
        raise explained('--stdin reads the first password: give --with-password too.')
    if a.action == 'add':
        if a.clear or a.to:
            raise explained('add takes record options only.')
        request.update(action='add_account', record=fields)
    elif a.action == 'edit':
        changes = dict(fields, **{name: None for name in a.clear or ()})
        if not changes or a.to or set(fields) & set(a.clear or ()):
            raise explained('edit sets or clears at least one field, each once, and takes no --to.')
        request.update(action='meta', changes=changes)
        if a.expect_version is not None:
            request['expected_version'] = a.expect_version
    elif a.action == 'move':
        if fields or a.clear or not a.to:
            raise explained('move takes --to NEW_PATH only.')
        request.update(action='move_account', to=checked_path(a.to))
    else:
        if fields or a.clear or a.to:
            raise explained('remove takes no record options.')
        request.update(action='remove_account')
    if a.expect_version is not None and a.action != 'edit':
        raise explained('--expect-version applies to edit.')
    if a.acknowledge_unknown:
        request['acknowledge_unknown'] = True
    if not apply:
        data = {'mode': 'plan', 'verb': 'account ' + a.action, 'request': request, 'values_emitted': False}
        if a.with_password:
            data['first_password_from'] = 'stdin' if a.stdin else 'hidden prompt'
        emit(data)
        return 0
    if a.with_password:
        request['value_b64'] = api.to_b64(read_value(a.stdin))
    result = api.call({'operation': 'pm.write', **request})
    request = None
    emit({'mode': 'applied', **result})
    return 0


# ---------- history, the Default and notes ----------

def cmd_password(args, apply):
    p = parser('password')
    p.add_argument('action', choices=('add', 'remove'))
    p.add_argument('alias')
    p.add_argument('account')
    p.add_argument('entry', nargs='?')
    p.add_argument('--stdin', action='store_true')
    p.add_argument('--default', action='store_true')
    p.add_argument('--successor')
    p.add_argument('--expect-version', type=int)
    p.add_argument('--wait', type=int)
    p.add_argument('--json', action='store_true')
    a = p.parse_args(args)
    checked_wait(a.wait)
    if a.action == 'add' and (a.entry or a.successor):
        raise explained('password add takes ALIAS and ACCOUNT; the value comes from a hidden prompt or --stdin.')
    if a.action == 'remove' and (not a.entry or a.stdin or a.default):
        raise explained('password remove takes ALIAS, ACCOUNT and the ENTRY to remove.')
    bound(a.alias)
    view = account(a.alias, a.account)
    path, current = view['path'], view.get('default')
    owner = caller() == api.OWNER
    version = {'expected_version': a.expect_version} if a.expect_version is not None else {}
    if a.action == 'add':
        # The first password of an account becomes its Default by the store's rule: that is no Default change.
        proposal = a.default and current is not None and not owner
        as_default = {'as_default': True} if a.default and current is not None and owner else {}
        if not apply:
            if proposal:
                return plan('password add', a.alias, path, 'proposal', kind='add_default', old_entry=current,
                            value_from='stdin' if a.stdin else 'hidden prompt', wait_s=checked_wait(a.wait))
            return plan('password add', a.alias, path, 'direct', value_from='stdin' if a.stdin else 'hidden prompt',
                        request={'action': 'add_entry', **as_default, **version},
                        becomes_default=current is None or bool(as_default))
        encoded = api.to_b64(read_value(a.stdin))
        if proposal:
            return propose(a.alias, view, 'add_default', a, value_b64=encoded)
        return write(a.alias, path, 'add_entry', value_b64=encoded, **as_default, **version)
    entry = entry_of(view, a.entry)['id']
    if entry != current:
        if a.successor:
            raise explained('--successor applies only when the Default entry goes. Nothing was sent.')
        if not apply:
            return plan('password remove', a.alias, path, 'direct', request={'action': 'remove_entry', 'entry': entry,
                                                                              **version},
                        recoverable_days=api.RECOVERY_DAYS)
        return write(a.alias, path, 'remove_entry', entry=entry, **version)
    successor = successor_of(view, a.successor)
    extra = {'successor': successor} if successor else {}
    if not owner:
        if not apply:
            return plan('password remove', a.alias, path, 'proposal', kind='remove_default', old_entry=current,
                        new_entry=successor, wait_s=checked_wait(a.wait), recoverable_days=api.RECOVERY_DAYS)
        return propose(a.alias, view, 'remove_default', a, **extra)
    if not apply:
        return plan('password remove', a.alias, path, 'direct',
                    request={'action': 'remove_entry', 'entry': entry, **extra, **version},
                    recoverable_days=api.RECOVERY_DAYS)
    return write(a.alias, path, 'remove_entry', entry=entry, **extra, **version)


def cmd_default(args, apply):
    p = parser('default')
    p.add_argument('alias')
    p.add_argument('account')
    p.add_argument('entry')
    p.add_argument('--expect-version', type=int)
    p.add_argument('--wait', type=int)
    p.add_argument('--json', action='store_true')
    a = p.parse_args(args)
    wait = checked_wait(a.wait)
    checked_entry(a.entry)
    bound(a.alias)
    view = account(a.alias, a.account)
    path, current, confirmed = view['path'], view.get('default'), view.get('default_confirmed', True) is not False
    entry = entry_of(view, a.entry)['id']
    if entry == current and confirmed:
        emit({'mode': 'unchanged', 'verb': 'default', 'alias': a.alias, 'account': path, 'default': entry,
              'values_emitted': False})
        return 0
    if caller() == api.OWNER:
        version = {'expected_version': a.expect_version} if a.expect_version is not None else {}
        if not apply:
            return plan('default', a.alias, path, 'direct', old_entry=current, new_entry=entry,
                        request={'action': 'set_default', 'entry': entry, **version})
        return write(a.alias, path, 'set_default', entry=entry, **version)
    # A provisional Default (import, OD8) is confirmed or replaced by confirm_provisional; a confirmed one switched.
    if confirmed:
        kind, fields = 'switch', {'entry': entry}
    else:
        kind, fields = 'confirm_provisional', ({} if entry == current else {'entry': entry})
    if not apply:
        return plan('default', a.alias, path, 'proposal', kind=kind, old_entry=current, new_entry=entry, wait_s=wait)
    return propose(a.alias, view, kind, a, **fields)


def cmd_note(args, apply):
    p = parser('note')
    p.add_argument('alias')
    p.add_argument('account')
    p.add_argument('--stdin', action='store_true')
    p.add_argument('--clear-note', action='store_true')
    p.add_argument('--expect-version', type=int)
    a = p.parse_args(args)
    if a.stdin and a.clear_note:
        raise explained('Either set a note (hidden prompt or --stdin) or clear it with --clear-note.')
    bound(a.alias)
    path = account(a.alias, a.account)['path']
    version = {'expected_version': a.expect_version} if a.expect_version is not None else {}
    if not apply:
        return plan('note', a.alias, path, 'direct', request={'action': 'note', **version},
                    clears=a.clear_note, value_from=None if a.clear_note else 'stdin' if a.stdin else 'hidden prompt')
    note = None if a.clear_note else api.to_b64(read_value(a.stdin, api.MAX_NOTE, 'Note'))
    return write(a.alias, path, 'note', note_b64=note, **version)


def cmd_purge(args, apply):
    """Any writer purges removed items now, instead of after 30 days: the ITEMs named, or --all of those removed. The
    plan prints a digest of exactly the items it lists, and --all apply needs it, so apply never purges an item removed
    after this plan was read. Other writers can independently purge named items. Purged items cannot be restored. The
    broker serves this to the owner, private UI and agent writers."""
    p = parser('purge')
    p.add_argument('alias')
    p.add_argument('items', nargs='*')
    p.add_argument('--all', action='store_true')
    p.add_argument('--digest')
    a = p.parse_args(args)
    if a.all == bool(a.items):
        raise explained('Name the removed items (r and 16 hex digits, as secrets removed lists them), or --all.')
    if any(not ITEM.fullmatch(i) for i in a.items) or len(set(a.items)) != len(a.items):
        raise explained('An item is r and 16 hex digits, as secrets removed lists it, each named once.')
    bound(a.alias)
    listed = removed_items(a.alias)
    known = {i.get('item'): i for i in listed}
    chosen = sorted(known) if a.all else list(a.items)
    if not chosen or any(i not in known for i in chosen):
        raise s.Coded('absent')
    digest = hashlib.sha256(' '.join(sorted(chosen)).encode('ascii')).hexdigest()
    if not apply:
        emit({'mode': 'plan', 'verb': 'purge', 'alias': a.alias,
              'items': [{'item': i, 'kind': known[i].get('kind'), 'account': (known[i].get('account') or {}).get('path')}
                        for i in chosen],
              'digest': digest,
              'apply': 'omctl secrets purge ' + a.alias + (' --all --digest ' + digest if a.all
                                                              else ' ' + ' '.join(chosen)) + ' apply',
              'note': 'Purged items can never be restored. The owner and agent writers may purge.',
              'values_emitted': False})
        return 0
    if a.all and a.digest != digest:
        raise explained('The removed items are not the ones your plan listed (or --digest is missing): nothing was '
                        'purged. Run the plan again.')
    purged = []
    for n in range(0, len(chosen), api.MAX_PURGE_ITEMS):
        answer = call('pm.purge', a.alias, items=chosen[n:n + api.MAX_PURGE_ITEMS])
        purged += [i for i in answer.get('purged') or () if isinstance(i, str)]
    emit({'mode': 'applied', 'verb': 'purge', 'alias': a.alias, 'purged': purged, 'values_emitted': False})
    return 0


def cmd_restore(args, apply):
    p = parser('restore')
    p.add_argument('alias')
    p.add_argument('item')
    a = p.parse_args(args)
    if not ITEM.fullmatch(a.item):
        raise explained('An item is r and 16 hex digits, as secrets removed lists it.')
    bound(a.alias)
    item = next((i for i in removed_items(a.alias) if i.get('item') == a.item), None)
    about = (item or {}).get('account') or {}
    if not isinstance(about.get('id'), str):
        raise s.Coded('absent')
    if not apply:
        emit({'mode': 'plan', 'verb': 'restore', 'alias': a.alias, 'item': a.item, 'kind': item.get('kind'),
              'account': about, 'entry': item.get('entry'), 'route': 'direct',
              'request': {'action': 'restore', 'account': about['id'], 'item': a.item},
              'note': 'An entry comes back as a history entry, never as the Default; an account comes back with its '
                      'own Default. Restoring to a path that is taken is refused (exists).',
              'values_emitted': False})
        return 0
    return write(a.alias, about['id'], 'restore', item=a.item)


# ---------- import ----------

def read_file(path):
    """The exact bytes of a regular file the caller names, read with the caller's own rights; at most MAX_CSV."""
    data = problem = None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOCTTY)
    except OSError:
        fd, problem = None, 'unreadable'
    if fd is not None:
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                problem = 'unreadable'
            elif info.st_size > api.MAX_CSV:
                problem = 'too_large'
            else:
                with os.fdopen(os.dup(fd), 'rb') as f:
                    data = f.read(api.MAX_CSV + 1)
        except OSError:
            data, problem = None, 'unreadable'
        finally:
            os.close(fd)
    if data is not None and len(data) > api.MAX_CSV:
        data, problem = None, 'too_large'
    if problem == 'too_large':
        raise s.Coded('too_large')
    if problem:
        raise explained('OS could not read that path as a regular file; nothing was sent.')
    return data


def counts_of(answer):
    """The nonsecret part of an import answer: counts, refused rows by number and reason, the reading, the digest."""
    if not isinstance(answer, dict):
        return None
    counts = answer.get('counts') if isinstance(answer.get('counts'), dict) else {}
    refused = [{'row': r.get('row'), 'reason': r.get('reason')} for r in answer.get('refused') or ()
               if isinstance(r, dict) and type(r.get('row')) is int and isinstance(r.get('reason'), str)]
    out = {'reading': answer.get('reading'), 'counts': {k: counts[k] for k in COUNTS if type(counts.get(k)) is int},
           'refused': refused}
    if isinstance(counts.get('sites'), dict):
        out['counts']['sites'] = {k: counts['sites'][k] for k in SITE_KINDS if type(counts['sites'].get(k)) is int}
    for key in ('csv_sha256', 'changed', 'generation', 'sync_pending'):
        if key in answer and isinstance(answer[key], (str, int, bool)):
            out[key] = answer[key]
    return out


def counts_text(summary):
    c = summary['counts']
    lines = ['  reading: ' + str(summary.get('reading')),
             '  ' + ' · '.join(k.replace('_', ' ') + ' ' + str(c[k]) for k in COUNTS if k in c)]
    if 'sites' in c:
        lines.append('  sites: ' + ', '.join(k + ' ' + str(v) for k, v in c['sites'].items()))
    if summary['refused']:
        total = c.get('rows_refused')
        more = (' (the first ' + str(len(summary['refused'])) + ' of ' + str(total) + ')'
                if type(total) is int and total > len(summary['refused']) else '')
        lines.append('  refused rows' + more + ': ' + ', '.join(str(r['row']) + ' (' + r['reason'] + ')'
                                                             for r in summary['refused']))
        if any(r['reason'] == 'bad_quoting' for r in summary['refused']):
            # An unbalanced quote can swallow or split the records after it (4.5.0 review F13).
            lines.append('  A row refused as bad_quoting can make the rows after it read wrongly: check them in the '
                         'export before you apply.')
    if type(summary.get('sync_pending')) is int and summary['sync_pending']:
        # Import never syncs: a marked account that gained its first password waits, pending (4.5.0 review F4).
        lines.append('  ' + str(summary['sync_pending']) + ' account(s) marked for sync gained a password and wait '
                     'for sync: omctl secrets sync now ALIAS NAME... apply')
    return lines


def cmd_import(args, apply):
    p = parser('import')
    p.add_argument('alias')
    p.add_argument('file')
    p.add_argument('--sha256')
    p.add_argument('--json', action='store_true')
    a = p.parse_args(args)
    if a.sha256 is not None and not SHA256.fullmatch(a.sha256):
        raise explained('--sha256 is the 64 lowercase hex digits the plan printed.')
    bound(a.alias)
    data = read_file(a.file)
    digest = hashlib.sha256(data).hexdigest()
    if a.sha256 is not None and a.sha256 != digest:
        raise explained('The file changed since its plan (its sha256 differs); nothing was sent. Plan it again.')
    encoded = base64.b64encode(data).decode('ascii')
    data = None
    preview = call('pm.import', a.alias, mode='preview', csv_b64=encoded)
    if preview.get('csv_sha256') != digest:
        raise s.Refusal('Broker returned an invalid response.')
    result = call('pm.import', a.alias, mode='apply', csv_b64=encoded, preview_sha256=digest) if apply else None
    encoded = None
    summary, applied = counts_of(preview), counts_of(result)
    partial = bool(summary['refused'] or summary['counts'].get('rows_refused'))
    if a.json:
        emit({'mode': 'applied' if apply else 'plan', 'alias': a.alias, 'file_sha256': digest, 'preview': summary,
              'result': applied, 'reminder': REMINDER, 'values_emitted': False})
        return 1 if partial else 0
    lines = ['Import ' + ('applied' if apply else 'plan (the broker\'s preview)') + ' for ' + a.alias
             + ' (file sha256 ' + digest + '):']
    lines += counts_text(applied if applied and applied['counts'] else summary)
    if apply:
        lines.append('Imported in one store write; nothing was synced to Infisical and nothing was deleted.')
    else:
        lines.append('Nothing was imported. Apply exactly this file with: omctl secrets import ' + a.alias + ' '
                     + shlex.quote(a.file) + ' --sha256 ' + digest + ' apply')
    lines.append(REMINDER)
    print('\n'.join(lines))
    return 1 if partial else 0


# ---------- private-host certificate exceptions (R12 c) ----------

#: The plan's TLS connection: from the caller's own context, private hosts only, never verified (it reads what the
#: device presents), bounded.
CERT_TIMEOUT = 10
SHA256 = re.compile(r'[0-9a-f]{64}\Z')
#: OIDs the plan names a certificate's subject and issuer by.
NAME_OIDS = {'2.5.4.3': 'CN', '2.5.4.10': 'O', '2.5.4.11': 'OU', '2.5.4.6': 'C', '2.5.4.7': 'L', '2.5.4.8': 'ST'}
SAN_OID = '2.5.29.17'


def checked_cert_host(text):
    """(host, port) of HOST[:PORT] (IPv6 in brackets): a private host (om_pm_api.private_host), lowercase and
    canonical as an origin names it; the port 1-65535, 443 by default. Refused before anything connects."""
    if not isinstance(text, str) or not text or len(text) > 300:
        raise explained('HOST is a private host, optionally with :PORT (an IPv6 literal in brackets).')
    port = '443'
    if text.startswith('['):
        host, sep, rest = text[1:].partition(']')
        if not sep or (rest and not rest.startswith(':')):
            raise explained('An IPv6 host is written in brackets: [fd00::5] or [fd00::5]:8443.')
        port = rest[1:] if rest else port
    elif text.count(':') == 1:
        host, port = text.split(':')
    else:
        host = text
    if not re.fullmatch(r'[1-9][0-9]{0,4}', port) or int(port) > 65535:
        raise explained('PORT is 1 to 65535.')
    try:
        origin = api.checked_origin('https://' + ('[' + host + ']' if ':' in host else host)
                                    + ('' if port == '443' else ':' + port))
    except ValueError:
        origin = None
    if origin is None or not api.private_host(host):
        raise explained('Certificate exceptions are for private hosts only (R12): an address in 10/8, 172.16/12, '
                        '192.168/16, 169.254/16, fd00::/8 or fe80::/10, or a .local, .lan or .home.arpa name, in '
                        'lowercase. Nothing was contacted.')
    return host, int(port)


def resolved(host, port):
    """The addresses the caller's context reaches HOST at: every one must be private, or nothing is contacted (a .lan
    name that resolves to a public address is refused)."""
    try:
        return api.private_resolution(host, port)
    except ValueError as e:
        if str(e) == 'unknown':
            raise explained('The name ' + host + ' does not resolve from this context; nothing was contacted.') from None
        raise explained('The name ' + host + ' resolves to an address outside the private ranges; nothing was '
                        'contacted and nothing is accepted.') from None


def fetch_leaf(host, port) -> bytes:
    """The DER of the leaf certificate HOST:PORT presents now, read without verifying it (that is the point: the plan
    shows what the device presents), within CERT_TIMEOUT."""
    address = resolved(host, port)[0]
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    try:
        with socket.create_connection((address, port), timeout=CERT_TIMEOUT) as raw:
            with context.wrap_socket(raw, server_hostname=None if api.private_address(host) else host) as tls:
                der = tls.getpeercert(binary_form=True)
    except (OSError, ssl.SSLError):
        raise explained('OS could not read a certificate from ' + host + ':' + str(port) + ' (no TLS answer within '
                        + str(CERT_TIMEOUT) + ' s); nothing was accepted.') from None
    if not der:
        raise explained(host + ':' + str(port) + ' presented no certificate; nothing was accepted.')
    return der


def _tlv(data, i):
    if i + 2 > len(data):
        raise ValueError('short')
    tag, length = data[i], data[i + 1]
    i += 2
    if length & 0x80:
        count = length & 0x7f
        if not 1 <= count <= 4 or i + count > len(data):
            raise ValueError('length')
        length = int.from_bytes(data[i:i + count], 'big')
        i += count
    if i + length > len(data):
        raise ValueError('long')
    return tag, data[i:i + length], i + length


def _items(data):
    out, i = [], 0
    while i < len(data):
        tag, value, i = _tlv(data, i)
        out.append((tag, value))
    return out


def _oid(value):
    if not value:
        return ''
    parts = [value[0] // 40, value[0] % 40]
    n = 0
    for byte in value[1:]:
        n = (n << 7) | (byte & 0x7f)
        if not byte & 0x80:
            parts.append(n)
            n = 0
    return '.'.join(map(str, parts))


def _printable(raw, limit=200):
    """Text a certificate holds, shown safely: decoded leniently, every control or bidi character a question mark."""
    text = raw.decode('utf-8', 'replace') if isinstance(raw, bytes) else str(raw)
    text = ''.join('?' if unicodedata.category(c) in ('Cc', 'Cf', 'Cs', 'Co', 'Cn') else c for c in text)
    return text[:limit]


def _name(value):
    parts = []
    for _, rdn in _items(value):
        for _, pair in _items(rdn):
            items = _items(pair)
            if len(items) == 2:
                parts.append(NAME_OIDS.get(_oid(items[0][1]), _oid(items[0][1])) + '=' + _printable(items[1][1]))
    return ', '.join(parts)


def _time(tag, value):
    text = value.decode('ascii', 'replace')
    if tag == 0x17 and len(text) == 13:          # UTCTime YYMMDDHHMMSSZ
        year = int(text[:2])
        text = ('19' if year >= 50 else '20') + text
    if len(text) != 15 or not text.endswith('Z') or not text[:14].isdigit():
        return _printable(text, 32)
    return text[:4] + '-' + text[4:6] + '-' + text[6:8] + 'T' + text[8:10] + ':' + text[10:12] + ':' + text[12:14] + 'Z'


def describe_certificate(der) -> dict:
    """What the plan prints of a leaf: its SHA-256 (of the DER), subject, issuer, validity and names (subjectAltName
    DNS names and addresses). Nothing is verified; a part that cannot be read says so."""
    out = {'sha256': hashlib.sha256(der).hexdigest(), 'subject': None, 'issuer': None, 'not_before': None,
           'not_after': None, 'names': []}
    try:
        _, certificate, _ = _tlv(der, 0)
        tbs = _items(_items(certificate)[0][1])
        if tbs and tbs[0][0] == 0xa0:
            tbs = tbs[1:]                         # the explicit version
        _, _, issuer, validity, subject = tbs[:5]
        out['issuer'], out['subject'] = _name(issuer[1]), _name(subject[1])
        times = _items(validity[1])
        out['not_before'], out['not_after'] = _time(*times[0]), _time(*times[1])
        for tag, value in tbs[5:]:
            if tag != 0xa3:
                continue
            for _, extension in _items(_items(value)[0][1]):
                parts = _items(extension)
                if _oid(parts[0][1]) != SAN_OID:
                    continue
                for name_tag, name in _items(_items(parts[-1][1])[0][1]):
                    if name_tag == 0x82:
                        out['names'].append(_printable(name, 255))
                    elif name_tag == 0x87 and len(name) in (4, 16):
                        import ipaddress
                        out['names'].append(str(ipaddress.ip_address(name)))
    except (ValueError, IndexError, TypeError):
        out['unreadable'] = True
    out['names'] = out['names'][:50]
    return out


def cert_lines(info, indent='  '):
    lines = [indent + 'leaf sha256: ' + info['sha256'],
             indent + 'subject: ' + str(info.get('subject') or '-'),
             indent + 'issuer: ' + str(info.get('issuer') or '-'),
             indent + 'valid: ' + str(info.get('not_before') or '-') + ' to ' + str(info.get('not_after') or '-'),
             indent + 'names: ' + (', '.join(info['names']) if info.get('names') else '-')]
    if info.get('unreadable'):
        lines.append(indent + '(parts of the certificate could not be read; its sha256 is exact)')
    return lines


def exceptions_of(view):
    return [e for e in view.get('cert_exceptions') or () if isinstance(e, dict)]


def cmd_cert(args, apply):
    p = parser('cert')
    p.add_argument('action', choices=api.CERT_ACTIONS + ('list',))
    p.add_argument('alias')
    p.add_argument('account', nargs='?')
    p.add_argument('host', nargs='?')
    p.add_argument('--sha256')
    p.add_argument('--json', action='store_true')
    a = p.parse_args(args)
    if a.action == 'list':
        if apply or a.host is not None or a.sha256 is not None:
            raise explained('Use: omctl secrets cert list ALIAS [ACCOUNT] [--json].')
        bound(a.alias)
        found = tree(a.alias)
        views = [find(found['accounts'], a.account)] if a.account is not None else found['accounts']
        rows = [{'account': {k: v.get(k) for k in ('id', 'path', 'label')}, **{k: e.get(k) for k in (
            'host', 'sha256', 'error', 'accepted_by', 'accepted_at')}} for v in views for e in exceptions_of(v)]
        if a.json:
            emit({'alias': a.alias, 'exceptions': rows, 'values_emitted': False})
            return 0
        lines = ['Certificate exceptions in ' + a.alias + ':'] if rows else ['No certificate exceptions in ' + a.alias + '.']
        for r in rows:
            by = r.get('accepted_by') or {}
            who = str(by.get('principal')) + (' for ' + str(by['on_behalf']) if by.get('on_behalf') else '') + (
                ' (' + str(by['label']) + ')' if by.get('label') else '')
            lines.append('  ' + str(r['account']['path']) + '  ' + str(r['host']) + '  sha256 ' + str(r['sha256'])
                         + '  ' + str(r.get('error') or '-') + '  accepted by ' + who + ' at ' + str(r.get('accepted_at')))
        print('\n'.join(lines))
        return 0
    if a.account is None or a.host is None:
        raise explained('Use: omctl secrets cert ' + a.action + ' ALIAS ACCOUNT HOST' + ('[:PORT] [--sha256 HEX]'
                        if a.action == 'accept' else '') + ' [apply].')
    if a.sha256 is not None and (a.action != 'accept' or not SHA256.fullmatch(a.sha256)):
        raise explained('--sha256 is the 64 lowercase hex digits the accept plan printed.')
    bound(a.alias)
    view = account(a.alias, a.account)
    hosts = set()
    for origin in view.get('origins') or ():
        try:
            hosts.add(api.origin_host(origin))
        except Exception:
            continue
    if a.action == 'revoke':
        if (a.host.count(':') == 1 and not a.host.startswith('[')) or ']:' in a.host:
            raise explained('revoke names the host alone: an exception covers every port of it.')
        host = a.host[1:-1] if a.host.startswith('[') and a.host.endswith(']') else a.host
        held = [e for e in exceptions_of(view) if e.get('host') == host]
        if not apply:
            emit({'mode': 'plan', 'verb': 'cert revoke', 'alias': a.alias, 'account': view['path'], 'host': host,
                  'exceptions': [{k: e.get(k) for k in ('sha256', 'error', 'accepted_by', 'accepted_at')} for e in held],
                  'route': 'direct', 'request': {'action': 'revoke', 'account': view['id'], 'host': host},
                  'note': 'Every exception of this host on this account goes. A tab OM Browser still lets through on it '
                          'closes at its next load. Not a Default change: no confirmation.', 'values_emitted': False})
            return 0
        result = call('pm.cert', a.alias, account=view['id'], action='revoke', host=host)
        print('Revoked ' + str(result.get('removed')) + ' certificate exception(s) for ' + host + ' on '
              + str(view['path']) + '. A tab still showing it closes at its next load.')
        return 0
    host, port = checked_cert_host(a.host)
    if host not in hosts:
        raise explained(host + ' is not the host of one of ' + str(view['path']) + '\'s origins: add the origin first '
                        '(omctl secrets account edit ' + a.alias + ' ' + str(view['path']) + ' --origin https://'
                        + ('[' + host + ']' if ':' in host else host) + ' apply). Nothing was contacted.')
    info = describe_certificate(fetch_leaf(host, port))
    if a.sha256 is not None and not hmac.compare_digest(a.sha256, info['sha256']):
        raise explained('The certificate ' + host + ':' + str(port) + ' presents now differs from the one its plan '
                        'printed (sha256 ' + info['sha256'] + '); nothing was accepted. Plan it again and compare.')
    if not apply or a.sha256 is None:
        if apply:
            raise explained('accept ... apply needs --sha256 with the digest its plan printed: the exception names '
                            'exactly the certificate you looked at.')
        if a.json:
            emit({'mode': 'plan', 'verb': 'cert accept', 'alias': a.alias, 'account': view['path'], 'host': host,
                  'port': port, 'certificate': info, 'held': [e.get('sha256') for e in exceptions_of(view)
                                                              if e.get('host') == host], 'values_emitted': False})
            return 0
        lines = ['Certificate plan for ' + host + ':' + str(port) + ' (read now, not verified), account '
                 + str(view['path']) + ' in ' + a.alias + ':'] + cert_lines(info)
        if any(e.get('host') == host and e.get('sha256') == info['sha256'] for e in exceptions_of(view)):
            lines.append('This certificate is accepted already.')
        lines += ['An exception trusts whichever device presents this certificate on ' + host + ', on every port and '
                  'scheme. Check the digest on the device itself, then accept exactly it with:',
                  '  omctl secrets cert accept ' + a.alias + ' ' + shlex.quote(str(view['path'])) + ' '
                  + shlex.quote(a.host) + ' --sha256 ' + info['sha256'] + ' apply']
        print('\n'.join(lines))
        return 0
    try:
        call('pm.cert', a.alias, account=view['id'], action='accept', host=host, sha256=info['sha256'])
    except s.Coded as e:
        if e.code != 'exists':
            raise
        print('This certificate of ' + host + ' is accepted already for ' + str(view['path']) + '.')
        return 0
    print('Accepted this certificate of ' + host + ' (sha256 ' + info['sha256'] + ') for ' + str(view['path'])
          + '. OM Browser opens the host\'s pages through it; a changed certificate needs a new acceptance.')
    return 0


# ---------- sync (R6, R7) ----------

def cmd_sync(args, apply):
    p = parser('sync')
    p.add_argument('action', choices=api.SYNC_ACTIONS)
    p.add_argument('alias')
    p.add_argument('names', nargs='+')
    p.add_argument('--all', action='store_true')
    p.add_argument('--json', action='store_true')
    a = p.parse_args(args)
    if any(not 1 <= len(n) <= 200 or '\x00' in n for n in a.names):
        raise explained('Each name is 1 to 200 characters: a site, label, service or path.')
    if len(json.dumps(a.names, ensure_ascii=False).encode('utf-8')) > api.MAX_REQUEST - 200:
        raise explained('Too many names for one request; split them over several sync commands.')
    bound(a.alias)
    answer = call('pm.resolve', a.alias, names=list(a.names), **({'all': True} if a.all else {}))
    resolution = answer.get('resolution')
    if not isinstance(resolution, list) or not all(isinstance(r, dict) and r.get('status') in ('ok', 'ambiguous',
                                                                                               'not_found')
                                                   for r in resolution):
        raise s.Refusal('Broker returned an invalid response.')
    targets, seen = [], set()
    for row in resolution:
        if row['status'] != 'ok':
            continue
        for target in row.get('accounts') or ():
            if isinstance(target, dict) and target.get('id') not in seen:
                seen.add(target.get('id'))
                targets.append(target)
    unresolved = [r for r in resolution if r['status'] != 'ok']
    if not apply:
        if a.json:
            emit({'mode': 'plan', 'verb': 'sync ' + a.action, 'alias': a.alias, 'resolution': resolution,
                  'accounts': targets, 'values_emitted': False})
        else:
            print(render_resolution(a.action, a.alias, resolution, targets))
        return 1 if unresolved else 0
    results = []
    for target in targets:
        # One account at a time; a failure is that account's result, never the end of the others (R7).
        try:
            result = call('pm.sync', a.alias, account=target['id'], action=a.action)
        except s.Coded as e:
            result = {'account': target.get('id'), 'path': target.get('path'),
                      'outcome': e.code if e.code in api.SYNC_OUTCOMES else 'refused', 'code': e.code}
        except (s.Refusal, OSError):
            result = {'account': target.get('id'), 'path': target.get('path'), 'outcome': 'unknown', 'code': None}
        results.append(result)
    failed = [r for r in results if r.get('outcome') not in SYNC_SUCCESS]
    if a.json:
        emit({'mode': 'applied', 'verb': 'sync ' + a.action, 'alias': a.alias, 'resolution': resolution,
              'results': results, 'values_emitted': False})
    else:
        lines = [render_resolution(a.action, a.alias, resolution, targets, header=False)] if unresolved else []
        for result in results:
            line = str(result.get('path') or result.get('account')) + ': ' + sync_line(result)
            if result.get('code'):
                line += ' — ' + s.MESSAGES[result['code']]
            lines.append(line)
        lines.append(str(len(results) - len(failed)) + ' of ' + str(len(results)) + ' account(s) done'
                     + ('; ' + str(len(failed)) + ' failed and stay pending' if failed else '') + '.')
        print('\n'.join(lines))
    return 1 if failed or unresolved else 0


def render_resolution(action, alias, resolution, targets, header=True):
    lines = ['Sync ' + action + ' plan for ' + alias + ':'] if header else []
    for row in resolution:
        found = [t for t in row.get('accounts') or () if isinstance(t, dict)]
        if row['status'] == 'ok':
            lines.append('  ' + str(row.get('name')) + ' → ' + '; '.join(account_line(t) for t in found))
        elif row['status'] == 'ambiguous':
            lines.append('  ' + str(row.get('name')) + ' → ambiguous, not included: '
                         + '; '.join(account_line(t) for t in found)
                         + ' (name one of them, or add --all to take every match)')
        else:
            lines.append('  ' + str(row.get('name')) + ' → not found')
    if header:
        lines.append(str(len(targets)) + ' account(s) would get sync ' + action + '; each gets its own result. '
                     'Repeat with apply.')
    return '\n'.join(lines)


# ---------- adoption (root) ----------

def facts(argv):
    """A bounded systemctl or journalctl read's lines; none when it fails or hangs."""
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=30).stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        return []


def unit_state():
    """The adoption unit's systemd state, as key=value facts; nothing of the store."""
    return dict(line.split('=', 1) for line in facts(['systemctl', 'show', ADOPT_UNIT, '--property=LoadState,'
                                                      'ActiveState,Result,ExecMainStatus,InvocationID,'
                                                      'StateChangeTimestamp']) if '=' in line)


def cmd_adopt(args, apply):
    p = parser('adopt')
    p.parse_args(args)
    if os.geteuid() != 0:
        raise explained('Adoption is root-only: sudo omctl secrets adopt [apply].')
    catalog = s.checked_catalog(s.protected_json(s.CONFIG))
    binding = catalog.get('password_manager') if catalog['schema_version'] in (4, 5) else None
    if binding is None:
        raise s.Coded('not_bound')
    marker, store = (STORE / 'initialized').exists(), (STORE / 'store.json').exists()
    state = unit_state()
    lines = ['Password Manager adoption (' + ('apply' if apply else 'plan only') + '):',
             '  binding: project ' + binding['project_id'] + ', environments ' + ', '.join(binding['environments']),
             '  local store: ' + ('present' if store else 'MISSING although it was set up' if marker
                                  else 'not set up yet'),
             '  ' + ADOPT_UNIT + ': ' + state.get('LoadState', 'unknown') + ', last result '
             + state.get('Result', 'unknown')]
    if not apply:
        lines += ['With apply this starts ' + ADOPT_UNIT + ' once: a root oneshot in the broker\'s sandbox. It reads '
                  'every account of the bound environments into the local store with its ids, marks the accounts '
                  'that hold a PASSWORD as synced, changes nothing in Infisical, and reports without values what it '
                  'did not adopt. Running it again continues an incomplete adoption and changes nothing already '
                  'adopted.', 'Repeat with apply to start it.']
        print('\n'.join(lines))
        return 0
    print('\n'.join(lines), flush=True)
    started = subprocess.run(['systemctl', 'start', ADOPT_UNIT], capture_output=True, text=True)
    state = unit_state()
    report = facts(['journalctl', '--no-pager', '--output=cat', '--lines=200',
                    '_SYSTEMD_INVOCATION_ID=' + state['InvocationID']]) if state.get('InvocationID') else []
    ok = started.returncode == 0 and state.get('Result') == 'success'
    said = [] if ok else ['  ' + line for line in started.stderr.splitlines()[:20]]
    import om_settings
    print('\n'.join(['Adoption ' + ('finished' if ok else 'FAILED') + ': result ' + state.get('Result', 'unknown')
                     + ', exit status ' + state.get('ExecMainStatus', 'unknown') + '.'] + said
                    + (['Its report:'] + ['  ' + line for line in report] if report else [])
                    + [f"See it with: omctl secrets tree password-manager (as {om_settings.core_snapshot()['linux_user']})."]))
    return 0 if ok else 1


# ---------- rendering ----------

def render_tree(alias, found):
    """The human tree; the same accounts as --json, never a value or a note."""
    source = found.get('source') or {}
    lines = [alias + ' · ' + str(source.get('partition', source.get('environment'))) + ' · local store generation '
             + str(source.get('generation')) + ' · fetched ' + str(found.get('fetched_at')) + ' · '
             + ('complete' if found.get('complete') else 'PARTIAL')]
    adoption = found.get('adoption')
    if isinstance(adoption, dict) and adoption.get('state') not in (None, 'complete'):
        lines.append('adoption ' + str(adoption.get('state')) + ': ' + str(adoption.get('adopted', 0)) + ' adopted, '
                     + str(len(adoption.get('failed') or ())) + ' not adopted'
                     + ''.join('\n  not adopted: ' + str(f.get('path')) + ' (' + str(f.get('reason')) + ')'
                               for f in adoption.get('failed') or () if isinstance(f, dict)))
    rows = found.get('accounts') or []
    if not rows:
        lines.append('No accounts yet.')
    last = (None, None)
    for row in rows:
        category, service, name = row['path'].strip('/').split('/')
        if category != last[0]:
            lines.append('/' + category + '/')
        if (category, service) != last:
            lines.append('  ' + service + '/')
        last = (category, service)
        record = row.get('record') or {}
        detail = [str(row.get('label', record.get('label', '')))]
        if row.get('status', 'ok') != 'ok':
            detail.append(str(row['status']).upper())
        if row.get('username', record.get('username')):
            detail.append('user ' + str(row.get('username', record.get('username'))))
        if row.get('auth', record.get('auth')):
            detail.append(str(row.get('auth', record.get('auth'))))
        sync = row.get('sync') or {}
        if sync.get('marked'):
            detail.append('sync ' + str(sync.get('state')))
        lines.append('    ' + name + '/  ' + ' · '.join(d for d in detail if d))
        lines.append('      ' + entries_text(row))
        origins = row.get('origins', record.get('origins'))
        if origins:
            lines.append('      origins: ' + ', '.join(origins))
        lines.append('      names: ' + names(row)[0] + '_<FIELD>' + ('' if row.get('short_unique', True)
                                                                     else ' (ambiguous)')
                     + ', ' + names(row)[1] + '_<FIELD>')
    for proposal in found.get('proposals') or ():
        if isinstance(proposal, dict):
            lines.append('pending Default proposal ' + str(proposal.get('id')) + ': ' + str(proposal.get('kind'))
                         + ' on ' + str((proposal.get('account') or {}).get('path')) + ', expires '
                         + str(proposal.get('expires_at')))
    if found.get('removed_count'):
        lines.append('removed items: ' + str(found['removed_count']) + ' (omctl secrets removed ' + alias + ')')
    backup = found.get('backup') or {}
    if backup.get('backup_warning'):
        lines.append(backup['backup_warning'])
    if backup.get('pending_changes'):
        lines.append('changes not backed up: ' + str(backup['pending_changes']))
    for item in found.get('foreign_keys') or ():
        lines.append('foreign key (never served): ' + str(item.get('path')) + ' ' + str(item.get('key')))
    for path in found.get('foreign_folders') or ():
        lines.append('folder outside the layout: ' + str(path))
    for reason in found.get('partial_reasons') or ():
        lines.append('partial: ' + str(reason.get('reason'))
                     + (' ' + str(reason['path']) if 'path' in reason else ''))
    for entry in found.get('unresolved_writes') or ():
        lines.append('unresolved write: ' + str(entry.get('action')) + ' ' + ', '.join(entry.get('accounts') or [])
                     + (' ' + entry['field'] if entry.get('field') else '') + ' · ' + str(entry.get('status'))
                     + ' since ' + str(entry.get('time')))
    return '\n'.join(lines)


def entries_text(row):
    history = [e for e in row.get('history') or () if isinstance(e, dict)]
    extras = (['TOTP seed' + (' (automatic)' if (row.get('totp') or {}).get('auto') else '')]
              if (row.get('totp') or {}).get('has_seed') or row.get('has_totp') else [])
    extras += ['note'] if row.get('has_note') else []
    if history:
        text = (str(len(history)) + ' password entr' + ('y' if len(history) == 1 else 'ies') + ' · Default '
                + str(row.get('default'))
                + ('' if row.get('default_confirmed', True) else ' (Default not confirmed)'))
    else:
        text = 'password' if row.get('has_password') else 'no password'
    return ' · '.join([text] + extras)


def render_account(alias, view, pending):
    record = view.get('record') or {}
    sync = view.get('sync') or {}
    totp = view.get('totp') or {}
    lines = [view['path'] + '  (id ' + str(view.get('id')) + ', revision ' + str(view.get('revision')) + ')',
             'Account: ' + account_line(view),
             'Service: ' + str(view.get('service', record.get('service'))) + ' · sign-in: '
             + str(view.get('auth', record.get('auth'))),
             'Origins: ' + (', '.join(view.get('origins') or ()) or 'none (no fill origin)')
             + (' · login URL ' + view['login_url'] if view.get('login_url') else '')]
    history = [e for e in view.get('history') or () if isinstance(e, dict)]
    lines.append('Password history (' + str(len(history)) + '):' if history else 'Password history: none')
    for entry in history:
        login = entry.get('last_login') or {}
        lines.append('  ' + str(entry.get('id')) + ('  Default' + ('' if view.get('default_confirmed', True)
                                                                  else ' (not confirmed)')
                                                     if entry.get('id') == view.get('default') else '')
                     + '  from ' + str(entry.get('source')) + ' at ' + str(entry.get('added_at'))
                     + ('  last login ' + str(login.get('outcome')) + ' at ' + str(login.get('at')) if login else ''))
    lines.append('TOTP: ' + ('seed enrolled' + (', used automatically' if totp.get('auto') else '')
                             if totp.get('has_seed') else 'none'))
    lines.append('Note: ' + ('yes (read it with omctl secrets get ' + alias + ' ' + view['path'] + ' --field NOTE)'
                             if view.get('has_note') else 'none'))
    lines.append('Sync to Infisical: ' + ('marked, ' + str(sync.get('state')) if sync.get('marked') else 'not marked')
                 + (', with the TOTP seed' if sync.get('seed') else '')
                 + ('; last: ' + sync_line(sync['last']) if sync.get('last') else ''))
    use = view.get('last_use') or {}
    if use:
        lines.append('Last use: ' + str(use.get('op')) + ' by ' + str(use.get('principal')) + ' at '
                     + str(use.get('at')))
    lines.append('Names: ' + names(view)[0] + '_<FIELD>, ' + names(view)[1] + '_<FIELD>')
    for proposal in pending:
        lines.append('Pending Default proposal ' + str(proposal.get('id')) + ': ' + str(proposal.get('kind'))
                     + ', old ' + str(proposal.get('old_entry')) + ' → new ' + str(proposal.get('new_entry'))
                     + ', expires ' + str(proposal.get('expires_at')))
    return '\n'.join(lines)


def render_proposal(alias, view):
    proposer = view.get('proposer') or {}
    lines = ['Proposal ' + view['id'] + ': ' + str(view.get('kind')) + ', ' + view['state'],
             'Account: ' + account_line(view.get('account') or {}),
             'old (current Default): entry ' + str(view.get('old_entry')),
             'new (proposed Default): entry ' + str(view.get('new_entry')),
             'Proposed by ' + str(proposer.get('principal')) + (' (' + str(proposer['label']) + ')'
                                                                if proposer.get('label') else '')
             + ' at ' + str(view.get('created_at')) + '; expires at ' + str(view.get('expires_at')),
             outcome_text(alias, view)]
    return '\n'.join(lines)


# ---------- entry ----------

VERBS = {
    'tree': cmd_tree, 'set': lambda args, apply: cmd_set_remove('set', args, apply),
    'remove': lambda args, apply: cmd_set_remove('remove', args, apply), 'account': cmd_account,
    'password': cmd_password, 'default': cmd_default, 'note': cmd_note, 'restore': cmd_restore, 'purge': cmd_purge,
    'import': cmd_import, 'sync': cmd_sync, 'adopt': cmd_adopt, 'cert': cmd_cert,
}
READS = {'get': cmd_get, 'search': cmd_search, 'show': cmd_show, 'proposal': cmd_proposal, 'audit': cmd_audit,
         'removed': cmd_removed, 'list': lambda args: cmd_list_info('list', args),
         'info': lambda args: cmd_list_info('info', args)}


def main(verb, args):
    """Every Password Manager verb; om_secrets.main maps refusals to their fixed messages and exit 3."""
    if verb in READS:
        return READS[verb](list(args))
    if verb not in VERBS:
        raise s.Refusal('Unknown verb.')
    args, apply = split_apply(args)
    return VERBS[verb](args, apply)
