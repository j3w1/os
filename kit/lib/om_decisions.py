"""Pure owner decision bindings.

Only the root owner-request service writes these records. A caller's JSON is
never a decision, and a question answer cannot be promoted into one.

Two decision types are live: `confirm` (a confirmation card) and `default` (the yolo default card). A stored
`answer` row (a lead's answer to a Pod 0.21 question) still validates and renders; nothing verifies, delivers
or creates one (#403). OS relays no merge consent and no standing scope to Pod any more: a stored `consent`
or `standing` row is a record only, never validated, rendered, verified or created again.
"""
from __future__ import annotations

import datetime as dt
import json
import re

import om_admin_store as st
import om_core as c
from om_owner_requests import Refused, text

SCOPES = ['publish', 'merge', 'release', 'install', 'cleanup']
EXCLUSIONS = ['deploy', 'paid_resources', 'secrets', 'unique_deletion', 'scope_growth']


def exact(value, keys):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise Refused('Malformed decision binding.')
    return value


# ---- The confirmation list (OS status): operations that need j3w1's own decision each time ----
# CONFIRM is the ONE table: capability -> (which of its validated args are listed, how long its card waits for
# j3w1, the effect in plain words). confirm_row is its only reader. It has two consumers and nothing else decides:
#   - om_admin_callers._scope refuses a listed operation under the Director's standing duty;
#   - om_admin_callers.propose_card lets the Director (a lead only for `admin.resolve`) ask for exactly a listed
#     operation on a confirm card, which root admits after j3w1's Approve tap (om_admin.Admin.admit_card).
# An operation that is absent here is neither refused by the duty nor ever a card.
ROLE_OPTIONS = ('model', 'effort', 'agent')            # j3w1's per-session launch choices (om_roles.OPTION_KEYS)
HOUR, DAY = 3600, 86400
CONFIRM_LIMIT = 3              # open confirm cards in total; a fourth proposal is refused
CONFIRM_TAP_SECONDS = 900      # an Approve tap older than this admits nothing
SHIP_CAPABILITY = 'dev.release.install'
SHIP_REPO = 'j3w1/os'
SHIP_BINDING_FIELDS = frozenset({'repo', 'base', 'candidate'})
SHIP_RELEASE_BINDING_FIELDS = frozenset({'repo', 'tag', 'commit', 'archive_sha256', 'manifest_digest'})
SHIP_RECEIPT_FIELDS = frozenset({'id', 'answered_at', 'answer_date'})
SHIP_OPTIONS = ['Ship it', 'Decline']
SHIP_TAP_SECONDS = DAY         # Ship it stays eligible across PR review and merge
CONFIRM_LINE = 700             # the card shows the whole operation: capability and args in at most this many characters
DRAIN_CONFIRM_MAX_TEXT = 250_000  # complete-list DRAINED cards page across Telegram messages (up to 1000 x 200-char rows)
CONFIRM_PROPOSERS = ('director', 'lead')        # om_work role targets: the Director and a repository lead
RECOVER_PROPOSER = 'relay'                      # model-free /os_recover relay proposer on j3w1's private command
RECOVER_ACTIONS = ('director', 'restart_idle', 'drain_restart', 'reboot')
RECOVER_RUN = re.compile(r'ce-recover:rec-[0-9a-f]{24}\Z')
REASON = re.compile(r'[\x20-\x7e]{1,200}\Z')           # the agent's one line: printable ASCII only, shown quoted
_SHA = re.compile(r'[0-9a-f]{40}\Z')
_HEX64 = re.compile(r'[0-9a-f]{64}\Z')
_SHA256_REF = re.compile(r'sha256:[0-9a-f]{64}\Z')
_RELEASE_TAG = re.compile(r'v(?:0|[1-9][0-9]{0,3})\.(?:0|[1-9][0-9]{0,3})\.(?:0|[1-9][0-9]{0,3})\Z')


def _role_options(args):
    return any(key in args for key in ROLE_OPTIONS)


_LEGACY_SWITCH_EFFECT = (
    'Save a handoff and replace each listed role on its chosen or retained route after verifying the old session '
    'and shell have exited. A role with uncertain proof stays held.'
)


def _switch_effect(args):
    targets = args.get('targets')
    if not isinstance(targets, list) or not targets:
        return None
    if all(target['role'] == 'director' for target in targets):
        return _LEGACY_SWITCH_EFFECT
    return ('Replace each listed role on its chosen or retained route after verifying the old session '
            'and shell have exited. A role with uncertain proof stays held.')


def _project_command(args):
    """Exactly {"argv": ["omctl", "projects", "add" | "unregister", SLUG, "apply"], "as": "root"}.

    Every element is compared: no other key, user, word, option, path prefix or extra element matches, and SLUG is
    one repository name (om_core.REPO, which cannot start with a dash). `rename` and `migrate` need Orca stopped
    and stay j3w1's own commands."""
    argv = args.get('argv')
    return (set(args) == {'argv', 'as'} and args['as'] == 'root' and type(argv) is list and len(argv) == 5
            and all(type(word) is str for word in argv) and argv[:2] == ['omctl', 'projects']
            and argv[2] in ('add', 'unregister') and argv[4] == 'apply'
            and c.REPO.fullmatch(argv[3]) is not None and argv[3] != 'apply')


def _role_words(args):
    name = {'director': 'the Director'}.get(args['role'])
    return name or 'the ' + args['project'] + ' lead'


def _route_words(args):
    chosen = [key + ' ' + args[key] for key in ('agent', 'model', 'effort') if key in args]
    return ' with ' + ', '.join(chosen) if chosen else ''


_SEATS_RETURN = ('The Director, leads and most other running seats come back by themselves once Orca runs again; '
                 'the seat report names the rest.')
#: The sentence before #1304. A card that was opened with it stays valid: it names the same operation.
_LEGACY_SEATS_HELD = 'OS holds captured sessions, including the Director and leads, for manual recovery.'


def _orca_effect(args):
    if args.get('drain') is True:
        action = args.get('action')
        if action not in ('restart', 'update'):
            return None
        if 'wait_minutes' in args and type(args['wait_minutes']) is not int:
            raise TypeError('wait_minutes')
        if action == 'restart':
            return ('Drain and restart Orca (DRAINED): stops Orca without waiting for busy work, ending only '
                    'the exact live sessions listed below (never parks, retires or edits role records or receipts).')
        target = args.get('target') or 'latest'
        if target not in ('latest', 'reviewed'):
            return None
        return ('Drain and update Orca to the ' + target + ' release (DRAINED): stops Orca without waiting for '
                'busy work, ending only the exact live sessions listed below (never parks, retires or edits '
                'role records or receipts).')
    minutes = args.get('wait_minutes', 30)
    if type(minutes) is not int:
        raise TypeError('wait_minutes')
    return ('Restart Orca, once no terminal is busy (OS waits up to ' + str(minutes)
            + ' minutes for a complete, idle inventory). A failed drain check prevents the restart. '
            'A restart ends every Orca terminal and agent session. ' + _SEATS_RETURN)


def _config_replace_effect(args):
    if args != {}:
        return None
    return ('Replace hand-edited managed configuration files (REPLACE): overwrite or retire the exact managed '
            'files summarized below to match the installed OS kit, keeping rollback copies.')


def _system_effect(args):
    """om_admin_fam_dev.system_maintain: a run of named tools (`only`) updates only those tools; a full run
    updates system packages and developer tools while Orca keeps running."""
    if args.get('only'):
        return ('Update only ' + ', '.join(args['only']) + f' on {c.DEV_HOST}. Orca keeps running'
                + ('; Hermes restarts once its new release is built' if 'hermes' in args['only']
                   else '') + '.')
    if args.get('reboot') is True:
        return (f'Install the planned system package and developer-tool updates on {c.DEV_HOST}, and reboot only if '
                'the update needs it. ' + _SEATS_RETURN)
    return (f'Install the planned system package and developer-tool updates on {c.DEV_HOST}. Orca keeps running. '
            'Hermes restarts if the update moves it.')


def _release_install_effect(args):
    """Exact ship-install proposal form: full 40-hex candidate SHA only; no overrides or implicit latest."""
    sha = args.get('sha')
    if set(args) != {'sha'} or not isinstance(sha, str) or _SHA.fullmatch(sha) is None:
        return None
    return ('Ship release candidate ' + sha + ' of ' + SHIP_REPO + ': OS will run the normal release gate '
            f'and install the resulting merge on {c.DEV_HOST} once.')


CONFIRM = {
    # Class 1: host restarts, system updates and release shipping.
    'dev.reboot': (lambda args: True, HOUR, lambda args: (
        f"Reboot {c.DEV_HOST}. Orca, Hermes and the relay start at boot. See Orca restart and reboot recovery "
        "in /usr/local/lib/om/docs/agents/ROLES.md.")),
    'dev.orca.maintain': (lambda args: args.get('action') == 'restart'
                          or (args.get('action') == 'update' and args.get('drain') is True), HOUR, _orca_effect),
    'dev.config.replace': (lambda args: True, HOUR, _config_replace_effect),
    'dev.system.maintain': (lambda args: True, HOUR, _system_effect),
    'dev.release.install': (lambda args: True, DAY, _release_install_effect),
    'dev.release.auto_install_on': (lambda args: True, DAY, lambda args: None if args != {} else (
        f'Turn automatic OS release installs on for {c.DEV_HOST}: finished Cut releases on main '
        'will install without a tap (refused before Jan 11 China time; switch off anytime with '
        '`sudo omctl host admin installs off apply`).')),
    'edge.release.install': (lambda args: True, HOUR, lambda args: (
        'Update the gateway (ce-edge) from its current release to ' + args['tag']
        + ' (commit ' + args['commit'][:12] + '). If an install step fails, the gateway rolls back automatically; '
        'if the connection drops, manual check is required.')),
    'edge.release.undo': (lambda args: True, HOUR, lambda args: (
        'Roll back the gateway (ce-edge) from ' + args['tag'][1:] + ' to ' + args['expected_previous']
        + ' (commit ' + args['commit'][:12] + '). Refuses with no change if ' + args['tag'][1:] + ' is not currently live.')),
    # Class 2: starting or retiring a role, and j3w1's per-session route choices. One day.
    'dev.roles.start': (lambda args: True, DAY, lambda args: (
        'Start ' + _role_words(args) + _route_words(args)
        + (' from the handoff file ' + args['handoff'] if 'handoff' in args else '') + '.')),
    'dev.roles.retire': (lambda args: True, DAY, lambda args: (
        'Retire the role record of ' + _role_words(args) + '. If Orca shows the recorded terminal is connected, '
        'OS requests its closure before marking the role retired. This can end the running session.')),
    'dev.roles.switch': (lambda args: True, DAY, _switch_effect),
    'dev.roles.resume': (_role_options, DAY, lambda args: 'Resume ' + _role_words(args) + _route_words(args) + '.'),
    'dev.roles.reestablish': (_role_options, DAY, lambda args: (
        'Launch ' + _role_words(args) + ' again after its retirement' + _route_words(args) + '.')),
    # Class 3: registering or unregistering a repository name, as this one fixed root command. One day.
    'owner.exec': (_project_command, DAY, lambda args: (
        ('Register the repository name ' if args['argv'][2] == 'add' else 'Unregister the empty repository ')
        + args['argv'][3] + f' on {c.DEV_HOST}, by running exactly `' + ' '.join(args['argv']) + '` as root.')),
    # Class 4: settling an operation whose outcome no machine reading proves. One day. Which settlements a card
    # may make (only `resolve_without_role`) is decided from the live preview at proposal and again at admission.
    'admin.resolve': (lambda args: True, DAY, lambda args: (
        'Settle operation ' + args['op'] + ' as ' + args['outcome'] + ': OS records that outcome on j3w1\'s '
        'word and runs nothing; no role is restored.')),
    'github.labels.delete': (lambda args: True, DAY, lambda args: (
        'Archive ' + args['repo'] + '\'s labels and affected issues and pull requests, then '
        'delete only the exact names listed below.')),
}


def confirm_row(capability, args):
    """(card expiry in seconds, the effect in plain words) for this exact operation, or None: not on the list.

    Args are the capability's own validated args. Anything else on a listed capability (not a dict, or a dict the
    row's own grammar would refuse) still counts as listed, so the standing duty refuses it, but it has no effect
    text (None) and therefore can never become a card."""
    entry = CONFIRM.get(capability) if isinstance(capability, str) else None
    if entry is None:
        return None
    listed, expires, effect = entry
    try:
        if not isinstance(args, dict):
            return expires, None
        if not listed(args):
            return None
        return expires, effect(args)
    except (KeyError, TypeError, AttributeError):
        return expires, None


def operation_line(capability, args):
    """The exact operation as the card shows it, with control characters escaped."""
    return capability + ' ' + json.dumps(args, ensure_ascii=True,
                                         sort_keys=True, separators=(', ', ': '))


def proposer_words(proposer):
    if proposer['role'] == 'director':
        return 'The Director'
    if proposer['role'] == RECOVER_PROPOSER:
        return 'Telegram /os_recover'
    return 'The ' + proposer['project'] + ' lead'


def recover_operation(capability, args) -> str | None:
    """The exact /os_recover action this (capability, args) pair names, or None."""
    if not isinstance(capability, str) or not isinstance(args, dict):
        return None
    if capability == 'dev.roles.switch' and args == {'targets': [{'role': 'director', 'action': 'bring-back'}]}:
        return 'director'
    if capability == 'dev.orca.maintain' and args == {'action': 'restart'}:
        return 'restart_idle'
    if capability == 'dev.orca.maintain' and args == {'action': 'restart', 'drain': True}:
        return 'drain_restart'
    if capability == 'dev.reboot' and args == {}:
        return 'reboot'
    return None


def is_recover_confirm(row) -> bool:
    """True only for a root-sealed /os_recover confirmation card proposed by the authenticated relay."""
    if not isinstance(row, dict) or row.get('kind') != 'decision' or row.get('decision_origin') != 'owner-card':
        return False
    value = row.get('decision')
    if not isinstance(value, dict) or value.get('type') != 'confirm':
        return False
    proposer = value.get('proposer')
    return isinstance(proposer, dict) and proposer.get('role') == RECOVER_PROPOSER


def switch_target_keys(args):
    return [target['role'] + ':' + target.get('project', 'os') for target in args['targets']]


def is_single_seat_restart(capability, args) -> bool:
    """True only for dev.roles.switch targeting one lead seat for same-conversation restart without route overrides.

    Restarting the Director itself stays on the confirmation card so the caller is never the seat being closed."""
    if capability != 'dev.roles.switch' or not isinstance(args, dict) or set(args) != {'targets'}:
        return False
    targets = args.get('targets')
    if not isinstance(targets, list) or len(targets) != 1 or not isinstance(targets[0], dict):
        return False
    target = targets[0]
    return (target.get('action') == 'restart' and target.get('role') == 'lead'
            and set(target) == {'role', 'project', 'action'}
            and isinstance(target.get('project'), str) and bool(target['project']))


def is_ship_confirm(row) -> bool:
    """True only for a root-sealed dev.release.install confirm card (stored as kind=question for --ship)."""
    if not isinstance(row, dict) or row.get('kind') != 'question' or row.get('decision_origin') != 'owner-card':
        return False
    value = row.get('decision')
    return (isinstance(value, dict) and value.get('type') == 'confirm'
            and value.get('capability') == SHIP_CAPABILITY)


def is_ship_release_binding(binding) -> bool:
    """True when `binding` has the exact published-release ship keys (with or without receipt fields)."""
    return isinstance(binding, dict) and (set(binding) == SHIP_RELEASE_BINDING_FIELDS
                                          or set(binding) == SHIP_RELEASE_BINDING_FIELDS | SHIP_RECEIPT_FIELDS)


def valid_ship_card_keys(ship) -> bool:
    """True when an operation's `ship_card` has exact keys for a checkout or published-release ship card."""
    if not isinstance(ship, dict):
        return False
    checkout = SHIP_BINDING_FIELDS | SHIP_RECEIPT_FIELDS
    release = SHIP_RELEASE_BINDING_FIELDS | SHIP_RECEIPT_FIELDS
    return ship.keys() in (checkout, checkout | {'merge'}, release)


def confirm(value):
    """Validate one sealed confirm decision: exactly a listed operation, root's own effect text, a quoted reason."""
    fields = {'type', 'capability', 'args', 'effect', 'reason', 'proposer', 'binding'}
    wrapped = {'kind': 'decision', 'decision_origin': 'owner-card', 'decision': value}
    recover = is_recover_confirm(wrapped)
    if 'plan_digest' in value or recover:
        fields.add('plan_digest')
        if ((not is_word_confirm(wrapped) and not recover)
                or not isinstance(value.get('plan_digest'), str)
                or _SHA256_REF.fullmatch(value['plan_digest']) is None):
            raise Refused('Malformed confirmation plan digest.')
    exact(value, fields)
    capability, args, proposer = value['capability'], value['args'], value['proposer']
    listed = confirm_row(capability, args)
    legacy_switch = capability == 'dev.roles.switch' and value['effect'] == _LEGACY_SWITCH_EFFECT
    legacy_seats = (capability == 'dev.orca.maintain' and listed is not None and listed[1] is not None
                    and value['effect'] == listed[1].replace(_SEATS_RETURN, _LEGACY_SEATS_HELD))
    if (listed is None or listed[1] is None or len(listed[1]) > 400
            or value['effect'] != listed[1] and not legacy_switch and not legacy_seats):
        raise Refused('card_not_listed: this operation is not on the confirmation-card list; nothing was asked.')
    if not isinstance(value['reason'], str) or not REASON.fullmatch(value['reason']) or not value['reason'].strip():
        raise Refused('A confirmation card needs your reason as one line of plain ASCII text, at most 200 characters.')
    if capability == 'edge.release.install' and isinstance(args, dict):
        reason_lc = value['reason'].lower()
        for key in ('test_hostname', 'test_target'):
            val = args.get(key)
            if isinstance(val, str) and val and (val.lower() in reason_lc or (key == 'test_target' and val.split(':', 1)[0] in reason_lc)):
                raise Refused('Confirmation reason must not include test_hostname or test_target.')
    exact(proposer, {'role', 'project', 'run', 'terminal', 'worktree'})
    for item in proposer.values():
        text(item, 300)
    if proposer['role'] not in (*CONFIRM_PROPOSERS, RECOVER_PROPOSER):
        raise Refused('card_proposer: only the Director or a repository lead proposes a confirmation card; '
                      'nothing was asked.')
    if proposer['role'] == RECOVER_PROPOSER:
        if (recover_operation(capability, args) is None
                or proposer['project'] != 'os'
                or proposer['terminal'] != 'telegram-relay'
                or proposer['worktree'] != 'none'
                or RECOVER_RUN.fullmatch(proposer['run']) is None):
            raise Refused('card_scope: /os_recover proposes only the fixed recovery operations.')
        if capability == 'dev.roles.switch' and value['binding'] is None:
            raise Refused('Malformed switch target binding.')
    if proposer['role'] == 'lead' and capability != 'admin.resolve':
        raise Refused('card_scope: a lead proposes only the settlement of its own repository\'s operation.')
    if capability == 'admin.resolve':
        # The settled operation as root read it for this card: its unchanging identity, capability and class.
        exact(value['binding'], {'operation', 'capability', 'class'})
        for item in value['binding'].values():
            text(item, 100)
    elif capability == SHIP_CAPABILITY:
        binding = value['binding']
        if isinstance(binding, dict) and 'tag' in binding:
            exact(binding, SHIP_RELEASE_BINDING_FIELDS)
            if (binding['repo'] != SHIP_REPO
                    or not isinstance(binding['tag'], str) or _RELEASE_TAG.fullmatch(binding['tag']) is None
                    or not isinstance(binding['commit'], str) or _SHA.fullmatch(binding['commit']) is None
                    or binding['commit'] != args['sha']
                    or not isinstance(binding['archive_sha256'], str) or _HEX64.fullmatch(binding['archive_sha256']) is None
                    or not isinstance(binding['manifest_digest'], str) or _HEX64.fullmatch(binding['manifest_digest']) is None):
                raise Refused('Malformed release ship binding.')
        else:
            keys = SHIP_BINDING_FIELDS | {'merge'} if isinstance(binding, dict) and 'merge' in binding else SHIP_BINDING_FIELDS
            exact(binding, keys)
            commits = [binding[key] for key in keys - {'repo'}]
            if (binding['repo'] != SHIP_REPO or binding['candidate'] != args['sha']
                    or any(not isinstance(sha, str) or _SHA.fullmatch(sha) is None for sha in commits)
                    or len(set(commits)) != len(commits)):
                raise Refused('Malformed release ship binding.')
    elif is_drain_operation(capability, args):
        drain = value['binding']
        if not isinstance(drain, dict):
            raise Refused('Malformed Orca drain session binding.')
        allowed = {'down', 'runtime', 'count', 'names', 'digest'} | ({'rows'} if 'rows' in drain else set())
        if capability == 'dev.system.maintain' and 'inactive_seats' in drain:
            allowed.add('inactive_seats')
            seats = drain['inactive_seats']
            if not isinstance(seats, list) or not 0 < len(seats) <= 1000:
                raise Refused('Malformed inactive seat list.')
            for seat in seats:
                if not text(seat, 512) or not seat.isprintable():
                    raise Refused('Malformed inactive seat name.')
        drain = exact(drain, allowed)
        if (type(drain['down']) is not bool or type(drain['count']) is not int
                or not 0 <= drain['count'] <= 1000
                or not isinstance(drain['names'], list) or len(drain['names']) != drain['count']
                or not isinstance(drain['digest'], str) or _SHA256_REF.fullmatch(drain['digest']) is None):
            raise Refused('Malformed Orca drain session binding.')
        if drain['down']:
            if drain['runtime'] is not None or drain['count'] != 0:
                raise Refused('Malformed Orca drain session binding.')
        elif (not isinstance(drain['runtime'], str) or not 0 < len(drain['runtime']) <= 512
              or not drain['runtime'].isprintable()):
            raise Refused('Malformed Orca drain session binding.')
        for item in drain['names']:
            text(item, 200)
        if 'rows' in drain:
            rows = drain['rows']
            if not isinstance(rows, list) or len(rows) != drain['count']:
                raise Refused('Malformed Orca drain session binding.')
            for item in rows:
                r = exact(item, {'handle', 'incarnation', 'agent', 'worktree', 'conversation', 'sleeping'})
                text(r['handle'], 128)
                if type(r['sleeping']) is not bool or any(r[k] is not None and not text(r[k], 512) for k in ('incarnation', 'agent', 'worktree', 'conversation')):
                    raise Refused('Malformed Orca drain session binding.')
    elif capability == 'dev.config.replace':
        rep = exact(value['binding'], {'diff_sha256', 'entries', 'document', 'installed_commit', 'live_effects'})
        if (not isinstance(rep['diff_sha256'], str) or _SHA256_REF.fullmatch(rep['diff_sha256']) is None
                or (rep['installed_commit'] is not None
                    and (not isinstance(rep['installed_commit'], str) or _SHA.fullmatch(rep['installed_commit']) is None))
                or not isinstance(rep['entries'], list) or not 1 <= len(rep['entries']) <= 100
                or not isinstance(rep['live_effects'], list) or len(rep['live_effects']) > 40):
            raise Refused('Malformed REPLACE diff binding.')
        for eff in rep['live_effects']:
            text(eff, 200)
        seen_paths = []
        for entry in rep['entries']:
            exact(entry, {'path', 'kind', 'current_sha256', 'target_sha256', 'diff_lines', 'added', 'removed'})
            path = text(entry['path'], 512)
            if not path.startswith('/') or entry['kind'] not in ('replace', 'retire'):
                raise Refused('Malformed REPLACE diff entry.')
            if (not isinstance(entry['current_sha256'], str) or _HEX64.fullmatch(entry['current_sha256']) is None
                    or type(entry['diff_lines']) is not int or not 1 <= entry['diff_lines'] <= 10_000_000
                    or type(entry['added']) is not int or not 0 <= entry['added'] <= 10_000_000
                    or type(entry['removed']) is not int or not 0 <= entry['removed'] <= 10_000_000):
                raise Refused('Malformed REPLACE diff entry.')
            if entry['kind'] == 'replace':
                if not isinstance(entry['target_sha256'], str) or _HEX64.fullmatch(entry['target_sha256']) is None:
                    raise Refused('Malformed REPLACE diff entry.')
            elif entry['target_sha256'] is not None:
                raise Refused('Malformed REPLACE diff entry.')
            seen_paths.append(path)
        if seen_paths != sorted(set(seen_paths)):
            raise Refused('Malformed REPLACE diff binding.')
        doc = exact(rep['document'], {'filename', 'sha256', 'size', 'message_id', 'file_unique_id', 'file_size'})
        text(doc['filename'], 128)
        if (not isinstance(doc['sha256'], str) or doc['sha256'] != rep['diff_sha256'][7:]
                or type(doc['size']) is not int or not 0 < doc['size'] <= 50_000_000
                or type(doc['message_id']) is not int or not 0 < doc['message_id'] < 10**16
                or not isinstance(doc['file_unique_id'], str)
                or re.fullmatch(r'[A-Za-z0-9_-]{1,128}', doc['file_unique_id']) is None
                or type(doc['file_size']) is not int or doc['file_size'] != doc['size']):
            raise Refused('Malformed REPLACE diff document binding.')
    elif capability == 'dev.roles.switch' and value['binding'] is not None:
        # Historical cards remain readable. Admission requires a sealed current binding.
        exact(value['binding'], set(switch_target_keys(args)))
        for target in value['binding'].values():
            exact(target, {'generation', 'binding'})
            if (type(target['generation']) is not int or not 0 <= target['generation'] < 2**63
                    or not isinstance(target['binding'], str) or not re.fullmatch(r'sha256:[a-f0-9]{64}', target['binding'])):
                raise Refused('Malformed switch target binding.')
    elif value['binding'] is not None:
        raise Refused('Malformed decision binding.')
    line_limit = 1900 if capability in ('dev.roles.switch', 'github.labels.delete') else CONFIRM_LINE
    if len(operation_line(capability, args)) > line_limit:
        raise Refused('A confirmation card shows the whole operation in at most ' + str(line_limit)
                      + ' characters; shorten its arguments.')
    if is_drain_confirm_value(value):
        if len(confirm_text(value)) > DRAIN_CONFIRM_MAX_TEXT:
            raise Refused('Too many items to list completely on a confirmation card; resolve at a terminal.')
    elif capability in ('dev.config.replace', 'github.labels.delete') or recover:
        if len(confirm_text(value)) > 2400:
            raise Refused('Too many items to list completely on one confirmation card; resolve at a terminal.')
    return value


#: How a drain census labels a sleeping tab: Orca has no terminal session for it.
SLEEPING_TAB = 'sleeping: '


def drain_names(drain) -> tuple[list, list]:
    """A drain binding's names as (live sessions, sleeping tabs)."""
    asleep = [name for name in drain['names'] if name.startswith(SLEEPING_TAB)]
    return [name for name in drain['names'] if not name.startswith(SLEEPING_TAB)], asleep


def confirm_text(value):
    """Render the sealed operation as root's text, with the agent's printable ASCII reason on the last line.

    The reason uses JSON string quotes, or curly quotes on a switch card with target bindings.
    """
    settled = value['binding'] if value['capability'] == 'admin.resolve' else None
    is_recover = value['proposer']['role'] == RECOVER_PROPOSER
    plan_line = ('\nPlan digest: ' + value['plan_digest']) if is_recover and value.get('plan_digest') else ''
    why_label = '\nWhy: ' if is_recover else "\nWhy (the agent's words): "
    if value['capability'] == SHIP_CAPABILITY:
        ship = value['binding']
        if is_ship_release_binding(ship):
            version = ship['tag'][1:]
            effect = (f'Install published OS release {version} ({ship["tag"]}, commit {ship["commit"][:12]}) '
                      f'once on {c.DEV_HOST} after the release checks pass.')
            return (proposer_words(value['proposer']) + ' asks: ' + effect
                    + '\nRepository: ' + ship['repo']
                    + '\nPublished release: ' + version + ' (' + ship['tag'] + ')'
                    + '\nCommit: ' + ship['commit'][:12] + ' (' + ship['commit'] + ')'
                    + '\nArchive SHA-256: ' + ship['archive_sha256']
                    + '\nManifest SHA-256: ' + ship['manifest_digest']
                    + '\nOperation: ' + operation_line(value['capability'], value['args'])
                    + "\nWhy (the agent's words): " + json.dumps(value['reason'], ensure_ascii=True))
        effect = (f'Approve installation only for this merged release, once on {c.DEV_HOST} after the release checks pass.'
                  if 'merge' in ship else value['effect'])
        return (proposer_words(value['proposer']) + ' asks: ' + effect
                + '\nRepository: ' + ship['repo']
                + '\nCandidate: ' + ship['candidate']
                + '\nApproved main base: ' + ship['base']
                + ('\nMerged main commit: ' + ship['merge'] if 'merge' in ship else '')
                + '\nOperation: ' + operation_line(value['capability'], value['args'])
                + "\nWhy (the agent's words): " + json.dumps(value['reason'], ensure_ascii=True))
    if is_drain_operation(value['capability'], value.get('args')):
        drain = value['binding']
        live, asleep = drain_names(drain)
        def _render_drain(sessions_text, asleep_text):
            return (proposer_words(value['proposer']) + ' asks: ' + value['effect']
                    + '\nLive sessions ending (' + str(len(live)) + '):' + sessions_text
                    + ('\nSleeping tabs without a terminal session (' + str(len(asleep)) + '):' + asleep_text if asleep else '')
                    + ('\nNo running agent in ' + ', '.join(drain['inactive_seats']) + '.' if drain.get('inactive_seats') else '')
                    + '\nNote: a terminal opened in the last moment before the stop may also end.'
                    + '\nSession plan digest: ' + drain['digest']
                    + plan_line
                    + '\nOperation: ' + operation_line(value['capability'], value['args'])
                    + why_label + json.dumps(value['reason'], ensure_ascii=True))
        sessions = ('none (Orca is not running)' if drain['down'] else
                    ', '.join(live) or 'none')
        rendered = _render_drain(' ' + sessions, ' ' + ', '.join(asleep))
        if not drain['down'] and drain['count'] > 1 and len(rendered) > 2400:
            rendered = _render_drain(*('\n' + '\n'.join('- ' + name for name in names or ['none'])
                                       for names in (live, asleep)))
        return rendered
    if value['capability'] == 'dev.config.replace':
        rep = value['binding']
        files = '; '.join(
            f"{e['path']} ({e['kind']}, +{e['added']}/-{e['removed']}, {e['diff_lines']} diff lines)"
            for e in rep['entries']
        )
        effects = '; '.join(rep['live_effects']) if rep['live_effects'] else 'none (managed files only)'
        doc = rep['document']
        return (proposer_words(value['proposer']) + ' asks: ' + value['effect']
                + '\nHand-edited files (' + str(len(rep['entries'])) + '): ' + files
                + '\nLive effects: ' + effects
                + '\nDiff SHA-256: ' + rep['diff_sha256']
                + '\nFull diff attachment: ' + doc['filename'] + ' (replied to above, message #'
                + str(doc['message_id']) + ', ' + str(doc['size']) + ' bytes)'
                + '\nOperation: ' + operation_line(value['capability'], value['args'])
                + "\nWhy (the agent's words): " + json.dumps(value['reason'], ensure_ascii=True))
    if value['capability'] == 'dev.roles.switch' and value['binding'] is not None:
        generations = ', '.join(
            str(value['binding'][key]['generation']) for key in switch_target_keys(value['args']))
        if is_recover:
            return (proposer_words(value['proposer']) + ' asks: Bring back the Director on its retained session after exit proof.'
                    + '\nBinding generations (target order): ' + generations
                    + plan_line
                    + '\nOperation: ' + operation_line(value['capability'], value['args'])
                    + why_label + json.dumps(value['reason'], ensure_ascii=True))
        # Plain ASCII reason text cannot end the curly quotes or start a new line. This keeps the full
        # 1,900-character operation, eight 19-digit generations and 200-character reason within 2,400.
        summary = ('Switch after exit proof.' if any(target['role'] == 'lead' for target in value['args']['targets'])
                   else 'Switch after handoff and exit proof.')
        return (proposer_words(value['proposer']) + ' asks: ' + summary
                + '\nOperation: ' + operation_line(value['capability'], value['args'])
                + '\nBinding generations (target order): ' + generations
                + "\nWhy (the agent's words): “" + value['reason'] + '”')
    if value['capability'] == 'edge.release.install':
        args = value['args']
        safe_args = {k: args[k] for k in ('tag', 'commit', 'archive_sha256') if k in args}
        return (proposer_words(value['proposer']) + ' asks: ' + value['effect']
                + '\nLive test: checks one reserved preview address on this machine before switching on.'
                + plan_line
                + '\nOperation: ' + operation_line(value['capability'], safe_args)
                + why_label + json.dumps(value['reason'], ensure_ascii=True))
    if value['capability'] == 'edge.release.undo':
        args = value['args']
        return (proposer_words(value['proposer']) + ' asks: ' + value['effect']
                + '\nIf it fails: stops and leaves the operation unknown for manual check.'
                + plan_line
                + '\nOperation: ' + operation_line(value['capability'], args)
                + why_label + json.dumps(value['reason'], ensure_ascii=True))
    return (proposer_words(value['proposer']) + ' asks: ' + value['effect']
            + ('\nIt settles: ' + settled['capability'] + ', whose outcome is unknown.' if settled else '')
            + plan_line
            + '\nOperation: ' + operation_line(value['capability'], value['args'])
            + why_label + json.dumps(value['reason'], ensure_ascii=True))


def is_drain_operation(capability, args) -> bool:
    """True for operations governed by j3w1's complete-list DRAINED confirmation card."""
    return isinstance(args, dict) and ((capability == 'dev.orca.maintain' and args.get('drain') is True)
                                       or (capability == 'dev.system.maintain' and args.get('reboot') is True))

def is_word_confirm(row) -> bool:
    """True for DRAINED or REPLACE confirmation cards that carry a strict 15-minute tap freshness bound."""
    if not isinstance(row, dict) or row.get('kind') != 'decision' or row.get('decision_origin') != 'owner-card':
        return False
    value = row.get('decision')
    if not isinstance(value, dict) or value.get('type') != 'confirm':
        return False
    cap = value.get('capability')
    return cap == 'dev.config.replace' or is_drain_operation(cap, value.get('args'))

def is_drain_confirm_value(value) -> bool:
    return isinstance(value, dict) and value.get('type') == 'confirm' and is_drain_operation(value.get('capability'), value.get('args'))

def is_drain_confirm(row):
    return is_word_confirm(row) and is_drain_operation(row['decision']['capability'], row['decision'].get('args'))


def _finite_ts(value) -> bool:
    return type(value) in (int, float) and value == value and value != float('inf') and value != float('-inf')


def word_tap_fresh(row, now) -> bool:
    """True only when a DRAINED/REPLACE card tap is proven within CONFIRM_TAP_SECONDS of `now`.

    Telegram supplies no callback tap timestamp (only the card message date), so in addition to
    checking the preserved first-observed receipt timestamp (`answered_at` and `answer_source.date`),
    enforce a conservative 15-minute bound from the known card time (`created_at`, `card.sent_at`,
    `card.message_date`) so an old queued tap delivered after a relay outage cannot mint a new window.
    """
    if not isinstance(row, dict) or not _finite_ts(now):
        return False
    answered = row.get('answered_at')
    source_date = (row.get('answer_source') or {}).get('date')
    if not _finite_ts(answered) or not _finite_ts(source_date):
        return False
    if not (0 <= now - answered <= CONFIRM_TAP_SECONDS and 0 <= now - source_date <= CONFIRM_TAP_SECONDS):
        return False
    card = row.get('card') if isinstance(row.get('card'), dict) else {}
    card_times = [t for t in (row.get('created_at'), card.get('sent_at'), card.get('message_date')) if _finite_ts(t)]
    if not card_times:
        return False
    earliest_card = min(card_times)
    return 0 <= now - earliest_card <= CONFIRM_TAP_SECONDS


def confirm_refusal(row, state, now, *, recovering=None):
    """Why j3w1's tap on this confirm row admits nothing, or None when it may admit its operation once.

    Read only, and records only: admission calls it before it plans and again under the store lock at the write
    that consumes the approval. The row must be j3w1's authentic owner-card Approve (authentic), still waiting
    for its delivery (answered or unknown: not withdrawn, superseded, expired or settled), of this
    administration epoch while administration runs, recorded under the table's current waiting time, tapped at
    most CONFIRM_TAP_SECONDS ago, and not used yet."""
    value = row.get('decision') if isinstance(row, dict) else None
    if (not isinstance(value, dict) or value.get('type') != 'confirm' or value.get('capability') == SHIP_CAPABILITY
            or row.get('decision_origin') != 'owner-card'
            or not authentic(row) or state.get('mode') != 'normal' or row.get('epoch') is None
            or row.get('epoch') != state.get('epoch')):
        return 'card_changed: this is not j3w1\'s current approval of a confirmation card; nothing ran.'
    if ('confirm_operation' in row and (recovering is None or row['confirm_operation'] != recovering)
            or 'confirm_refused' in row):
        return 'card_changed: this confirmation card was already used; nothing ran again.'
    listed = confirm_row(value.get('capability'), value.get('args'))
    expected_expiry = CONFIRM_TAP_SECONDS if is_recover_confirm(row) else (listed[0] if listed is not None else None)
    if (listed is None or listed[1] is None or type(row.get('expires_in_s')) is not int
            or row['expires_in_s'] != expected_expiry):
        # The table's own waiting time is part of what j3w1 was shown: a card recorded under another one is void.
        return 'card_changed: the operation or the card list changed since this card; nothing ran.'
    if row.get('state') not in ('answered', 'unknown'):
        return 'card_changed: this confirmation card no longer waits for its delivery; nothing ran.'
    if is_word_confirm(row) or is_recover_confirm(row):
        if not word_tap_fresh(row, now):
            return 'card_stale: the approval is older than 15 minutes; nothing ran. Ask again.'
    elif not 0 <= now - row['answered_at'] <= CONFIRM_TAP_SECONDS:
        return 'card_stale: the approval is older than 15 minutes; nothing ran. Ask again.'
    return None


def ship_tap_fresh(row, now) -> bool:
    """True only when a ship card's authenticated tap time is finite and within SHIP_TAP_SECONDS of `now`."""
    answered = row.get('answered_at') if isinstance(row, dict) else None
    return (type(answered) in (int, float)
            and answered == answered and answered != float('inf') and answered != float('-inf')
            and type(now) in (int, float)
            and now == now and now != float('inf') and now != float('-inf')
            and 0 <= now - answered <= SHIP_TAP_SECONDS)


def ship_confirm_refusal(row, state, now):
    """Why j3w1's tap on this ship card admits no post-merge dev install, or None when it may admit once."""
    if not is_ship_confirm(row):
        return 'card_changed: this is not a sealed release-ship confirmation card; nothing ran.'
    value = row['decision']
    if state.get('mode') != 'normal' or row.get('epoch') is None or row.get('epoch') != state.get('epoch'):
        return 'card_changed: this is not j3w1\'s current Ship it approval; nothing ran.'
    if 'confirm_operation' in row or 'confirm_refused' in row:
        return 'card_changed: this confirmation card was already used; nothing ran again.'
    listed = confirm_row(value.get('capability'), value.get('args'))
    if listed is None or listed[1] is None or type(row.get('expires_in_s')) is not int or row['expires_in_s'] != listed[0]:
        return 'card_changed: the operation or the card list changed since this card; nothing ran.'
    disposition = (row.get('delivery') or {}).get('invalidated') or row.get('state')
    if disposition == 'closed':
        return 'card_changed: the release-ship confirmation card was withdrawn; nothing ran.'
    if disposition == 'superseded':
        return 'card_changed: the release-ship confirmation card was superseded; nothing ran.'
    if not authentic_receipt(row):
        return 'card_changed: this is not j3w1\'s current Ship it approval; nothing ran.'
    if row.get('state') == 'expired' or not ship_tap_fresh(row, now):
        return 'card_stale: the Ship it approval is older than 24 hours; nothing ran. Ask again.'
    if not authentic(row) or row.get('state') not in ('answered', 'unknown', 'delivered'):
        return 'card_changed: this confirmation card is no longer active; nothing ran.'
    return None


def confirm_notice(row):
    """The one plain notice the asking agent gets after j3w1 answered its card. It authorizes nothing."""
    value = row['decision']
    card = 'confirmation card ' + row['id'] + ' (' + value['capability'] + ')'
    if row.get('confirm_operation'):
        head = ('j3w1 approved your ' + card + '. OS admitted it as ' + row['confirm_operation']
                + '; read its state and result with: omctl tasks operation show ' + row['confirm_operation']
                + ' --json' if value['capability'] != 'admin.resolve' else
                'j3w1 approved your ' + card + '. OS settled ' + row['confirm_operation'] + ' as '
                + value['args']['outcome'] + '.')
    elif row.get('confirm_refused'):
        head = 'j3w1 approved your ' + card + ', but nothing ran: ' + row['confirm_refused']
    elif is_ship_confirm(row) and row.get('answer') == 'Ship it':
        ship = value['binding']
        if is_ship_release_binding(ship):
            head = ('j3w1 approved your ' + card + ' for published release ' + ship['tag']
                    + ' at commit ' + ship['commit']
                    + '. This approval covers installation only. Nothing ran yet. After checking the release gate, '
                    + 'request dev.release.install with SHA ' + ship['commit']
                    + ' and authority {"request": "' + row['id'] + '"}.')
        else:
            head = 'j3w1 approved your ' + card + ' for candidate ' + ship['candidate'] + ' on main base ' + ship['base']
            if 'merge' in ship:
                head += ('. This approval covers installation only. Nothing ran yet. After checking the release gate, '
                         'request dev.release.install with SHA '
                         + ship['merge'] + ' and authority {"request": "' + row['id'] + '"}.')
            else:
                head += ('. Nothing ran yet. Run the release checks, merge the release PR, then request '
                         'dev.release.install with the exact merged SHA '
                         'and authority {"request": "' + row['id'] + '"}.')
    elif row.get('answer') == 'Decline':
        head = 'j3w1 declined your ' + card + '; nothing ran.'
    else:
        head = 'OS cannot verify j3w1\'s answer to your ' + card + '; nothing ran.'
    return (head + '\nThis notice authorizes nothing. After reading, acknowledge this exact delivery: '
            'omctl tasks acknowledge-request ' + row['id'] + ' ' + row['delivery']['retry_id'])


def instant(value):
    if not isinstance(value, str):
        raise Refused('Expected UTC decision time.')
    try:
        stamp = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        if stamp.tzinfo is None or stamp.utcoffset() != dt.timedelta():
            raise ValueError('UTC required')
        return stamp.timestamp()
    except (ValueError, OverflowError):
        raise Refused('Expected UTC decision time.') from None


def utc(value):
    return dt.datetime.fromtimestamp(value, dt.timezone.utc).isoformat().replace('+00:00', 'Z')


def target(value):
    exact(value, {'repository', 'remote', 'base'})
    for item in value.values():
        text(item, 256)
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', value['repository']):
        raise Refused('Expected repository owner/name.')
    return value


def validate(value):
    if not isinstance(value, dict):
        raise Refused('Expected decision object.')
    kind = value.get('type')
    common = {'type', 'objective', 'project', 'target'}
    if kind == 'default':
        exact(value, {'type', 'operation', 'scope', 'widening'})
        if value['operation'] not in ('on', 'off') or value['scope'] != SCOPES or value['widening'] != []:
            raise Refused('The owner default has fixed scope and no widening.')
        return value
    elif kind == 'confirm':
        return confirm(value)
    elif kind == 'answer':
        exact(value, common | {'answer', 'responder', 'reason'})
        exact(value['answer'], {'question', 'text'})
        text(value['answer']['question'], 512)
        text(value['answer']['text'], 4096)
        text(value['responder'], 300)
        text(value['reason'], 700)
    else:
        raise Refused('Unknown decision type.')
    text(value['objective'], 256)
    text(value['project'], 100)
    target(value['target'])
    return value


def render(value, *, task=None, issue=None):
    validate(value)
    kind = value['type']
    if kind == 'default':
        return ('Yolo by default for every task\nScope: ' + ', '.join(SCOPES)
                + '\nExclusions: ' + ', '.join(EXCLUSIONS) + '\nAgents can never set or widen this.')
    if kind == 'confirm':
        return confirm_text(value)
    title = (task or value['objective']) + (' (#' + str(issue) + ')' if issue else '')
    return 'Lead answer for ' + title + ': ' + value['answer']['text']


def authentic_receipt(row):
    """Check service-written owner-card receipt integrity, separate from active new-effect eligibility.

    Used for read-only lookup of an already-spent card's original operation after retirement, Stop or
    expiry. Never use this alone to authorize a new effect; call `authentic(row)` for active approval."""
    if not isinstance(row, dict):
        return False
    value = row.get('decision') or {}
    if not isinstance(value, dict):
        return False
    ship = is_ship_confirm(row)
    if ship:
        expected_options, expected_answer = SHIP_OPTIONS, 'Ship it'
    elif row.get('kind') == 'decision' and value.get('capability') != SHIP_CAPABILITY:
        expected_options, expected_answer = ['Approve', 'Decline'], 'Approve'
    else:
        return False
    if (row.get('decision_seal') != st.digest(value)
            or row.get('answer') != expected_answer
            or row.get('state') not in ('answered', 'unknown', 'delivered', 'closed', 'superseded', 'expired')):
        return False
    source = row.get('answer_source') or {}
    if not isinstance(source, dict):
        return False
    if row.get('decision_origin') == 'owner-card':
        card = row.get('card') or {}
        receipt = row.get('decision_receipt') or {}
        uid_ok = type(source.get('update_id')) is int and (not ship or source['update_id'] > 0)
        answered = row.get('answered_at')
        answered_ok = (type(answered) in (int, float)
                       and (not ship or (answered > 0 and answered == answered
                                         and answered != float('inf') and answered != float('-inf'))))
        date_ok = not ship or (type(source.get('date')) is int and source['date'] > 0)
        parts = card.get('parts')
        parts_ok = (not is_drain_confirm(row)
                    or parts is None
                    or (isinstance(parts, dict) and parts.get('state') == 'sent'))
        return (row.get('options') == expected_options and row.get('answer_option') == 0
                and source.get('kind') == 'telegram' and card.get('status') == 'sent'
                and parts_ok
                and type(card.get('owner')) is int and card['owner'] > 0
                and receipt == {'owner': card['owner'], 'chat': card['owner'], 'message_id': card.get('message_id'),
                                'update_id': source.get('update_id')}
                and source.get('message_id') == card.get('message_id')
                and uid_ok and answered_ok and date_ok)
    return False


def authentic(row):
    """Check active service-written receipts for new-effect eligibility, never caller-supplied claims."""
    return (authentic_receipt(row)
            and row.get('state') in ('answered', 'unknown', 'delivered', 'closed')
            and not (row.get('delivery') or {}).get('invalidated'))
