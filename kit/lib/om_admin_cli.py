"""`omctl host admin ACTION`: the owner's side of the CE administrator.

OM Hermes acts on the owner's instructions; nothing here approves anything. These commands look at
what it did and does, set it up, stop and resume it, and settle what no readback could:

- `status` without sudo shows the public, redacted view; `capabilities` prints the typed operations.
- `ops` and `show` read root's own records (sudo).
- `setup` binds the owner, writes the policy and placements and brings the administrator up, once.
- `stop` stops all administration at once, from any root shell, the VM console included; `resume`
  turns it back on. Telegram's /os_stop stops administration without the model.
- `resolve OP succeeded|failed` settles an unknown outcome after you checked the native state.
- `reconcile` settles operations whose executor ended without a result; `probe` runs the executor
  boundary probe (synthetic values only; it changes nothing but its own transient units).
"""
from __future__ import annotations

import argparse
import contextlib
import datetime
import io
import json
import os
import pathlib
import re
import sys

import om_admin
import om_admin_capabilities as caps
import om_admin_store as st
import om_core as c
from omctl.model import Refused
from omctl.style import echo

ACTIONS = ('status', 'capabilities', 'ops', 'show', 'setup', 'stop', 'resume', 'installs', 'resolve', 'reconcile',
           'probe', 'monitor')
#: Actions without the apply word: they read, or (probe) touch only transient units of their own.
READ = ('status', 'capabilities', 'ops', 'show', 'probe', 'monitor')
JSON = ('status', 'capabilities', 'ops', 'show', 'probe', 'monitor')
TARGETED = {'show': 'OP', 'resolve': 'OP', 'installs': 'on|off'}
HINT = om_admin.OWNER_HINT
DIGEST = re.compile(r'sha256:([0-9a-f]{64})\Z')
#: Values longer than this are cut in `show`; a record is evidence, not a place to read a whole body.
SHOW_LIMIT = 200
LATER = 'the owner\'s step: sudo omctl host admin setup apply, once. Until then every request is refused (not_set_up).'
FAMILIES = caps.FAMILIES


# ---------- seams (tests replace these) ----------

def _store() -> st.Store:
    return st.Store()


def _admin() -> om_admin.Admin:
    return om_admin.Admin(store=_store())


# ---------- small helpers ----------

def _unsafe(o: int) -> bool:
    return o < 32 or 127 <= o < 160 or 0x200b <= o <= 0x200f or 0x202a <= o <= 0x202e or 0x2066 <= o <= 0x2069


def safe(text) -> str:
    """Text for a terminal: no control, escape or bidirectional characters, whatever a record holds."""
    return ''.join(ch for ch in str(text) if ch == '\n' or not _unsafe(ord(ch)))


def when(value) -> str:
    return c.local_time(value) if value else '-'


def need_root(action):
    if os.geteuid() != 0:
        raise Refused(('The boundary probe starts root units' if action == 'probe' else 'The administrator\'s records are '
                       'root\'s') + '. Run: sudo omctl host admin ' + action)


def principal() -> dict:
    """The owner at an SSH terminal, or a refusal. Asked first, before anything is read or changed."""
    try:
        return om_admin.owner_principal()
    except om_admin.Refusal as e:
        raise Refused(str(e)) from None
    except Exception as e:      # any doubt about the principal is a refusal, never a pass
        raise Refused('The owner principal could not be established (' + type(e).__name__ + '); nothing was changed.') \
            from None


def operations(store, states=None, *, isolate_unreadable=False) -> list[dict]:
    """Operation records only (the ops folder also holds results), newest first."""
    out = [op for op in store.list(isolate_unreadable=isolate_unreadable)
           if isinstance(op.get('id'), str) and st.OP_ID.fullmatch(op['id'])
           and (states is None or op.get('state') in states)]
    return sorted(out, key=lambda op: str(op.get('created_at') or ''), reverse=True)


def op_id(target, action) -> str:
    if not isinstance(target, str) or not st.OP_ID.fullmatch(target):
        raise ValueError(action + ' takes an operation id, op- and 12 hex digits; see sudo omctl host admin ops.')
    return target


def read_op(store, ident) -> dict:
    try:
        return store.read(ident)
    except FileNotFoundError:
        raise ValueError('No operation ' + ident + ' on this machine; see sudo omctl host admin ops --all.') from None


def row(op) -> dict:
    """One operation for listings: what it is, where it stands, who asked and on which instruction."""
    source = op.get('source') or {}
    failure = st.op_failure(op)
    return {'id': op['id'], 'capability': op.get('capability'), 'class': op.get('class'), 'state': op.get('state'),
            'verdict': op.get('verdict'), 'created_at': op.get('created_at'), 'updated_at': op.get('updated_at'),
            'initiator': (op.get('initiator') or {}).get('kind'), 'source': source.get('kind'),
            'notice': (op.get('notice') or {}).get('text'),
            **({'failure': failure} if failure else {})}


def redact(value, limit=SHOW_LIMIT):
    """A record for `show`: the nonce hash cut to 8 hex, every long value cut to `limit` characters."""
    if isinstance(value, dict):
        return {k: (v[:8] + '…' if k == 'nonce_sha256' and isinstance(v, str) else redact(v, limit))
                for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, limit) for v in value]
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + '… (' + str(len(value)) + ' characters)'
    return value


def counts(ops) -> dict:
    out = {}
    for op in ops:
        out[op.get('state', '?')] = out.get(op.get('state', '?'), 0) + 1
    return out


def count_line(n: dict) -> str:
    return ('running ' + str(n.get('running', 0) + n.get('starting', 0) + n.get('cancel-requested', 0))
            + ' · waiting ' + str(n.get('planned', 0)) + ' · unknown ' + str(n.get('unknown', 0))
            + ' · total ' + str(sum(n.values()))
            + (' · unreadable ' + str(n['unreadable']) if n.get('unreadable') else ''))


# ---------- status ----------

def status_model() -> dict:
    store = _store()
    if os.geteuid() != 0:
        path = store.pub / 'status.json'
        try:
            with open(path, 'rb') as f:
                view = json.loads(f.read(65536))
        except FileNotFoundError:
            return {'source': 'public', 'readable': True, 'published': False, 'ready': False}
        except PermissionError:
            return {'source': 'public', 'readable': False, 'published': None, 'ready': None,
                    'detail': str(path) + ' is not readable from this account.'}
        except (OSError, ValueError) as e:
            return {'source': 'public', 'readable': False, 'published': None, 'ready': None,
                    'detail': str(path) + ': ' + type(e).__name__}
        if not isinstance(view, dict):
            view = {}
        keep = ('mode', 'epoch', 'ready', 'setup_at', 'monitoring', 'operations', 'updated_at')
        installs = view.get('installs')
        return {'source': 'public', 'readable': True, 'published': True, **{k: view.get(k) for k in keep},
                'installs': installs if installs in ('on', 'on, paused by Stop') else 'off'}
    state = store.state()
    ops = operations(store)
    setup = state.get('setup') or {}
    initialised = store.meta_path.exists()
    foreign = store.foreign() if initialised else False
    unknown = [row(op) for op in ops if op.get('state') == 'unknown']
    return {'source': 'store', 'readable': True, 'initialised': initialised,
            'foreign': foreign, 'ready': bool(setup),
            'setup': {k: setup.get(k) for k in ('release', 'at', 'by') if k in setup} or None,
            'mode': state.get('mode'), 'epoch': state.get('epoch'),
            'monitoring': (state.get('monitoring') or {}).get('state'),
            'installs': 'off' if foreign else st.installs_display(state), 'operations': counts(ops),
            'unknown': unknown, 'history': [h for h in state.get('history', []) if h.get('field') == 'mode'][-5:]}


def status_exit(m) -> int:
    if not m.get('readable'):
        return 1
    counts = m.get('operations') or {}
    return 1 if m.get('foreign') or counts.get('unknown') or counts.get('unreadable') else 0


def render_status(m) -> str:
    lines = ['OS ADMINISTRATOR STATUS' + (' (public view)' if m['source'] == 'public' else ''), '']
    if not m.get('readable'):
        return '\n'.join(lines + ['  NOT_TESTED  ' + safe(m.get('detail')),
                                  '  Run: sudo omctl host admin status'])
    if m['source'] == 'public' and not m.get('published'):
        return '\n'.join(lines + ['  Set up               no (nothing published yet)', '  Next                 ' + LATER])
    ready = m.get('ready')
    lines.append('  Set up               ' + ('yes' + ((', since ' + when(m['setup_at'])) if m.get('setup_at') else '')
                                            if ready else 'no'))
    if not ready:
        lines.append('  Next                 ' + LATER)
    lines.append('  Mode                 ' + str(m.get('mode')) + ' (epoch ' + str(m.get('epoch')) + ')')
    lines.append('  Operations           ' + count_line(m.get('operations') or {}))
    lines.append('  Monitoring           ' + str(m.get('monitoring') or 'inactive'))
    lines.append('  Installs             ' + str(m.get('installs') or 'off'))
    if m['source'] == 'public':
        lines += ['  Updated              ' + when(m.get('updated_at')), '',
                  'Full detail: sudo omctl host admin status']
        return '\n'.join(lines)
    store = ('not initialised (install creates it)' if not m.get('initialised') else
             'RESTORED OR COPIED: it does not match its anchor; nothing runs until you check it' if m.get('foreign')
             else 'ok')
    lines.append('  Store                ' + store)
    if m.get('mode') == 'stopped':
        lines.append('  Resume               ' + HINT + ' resume apply from the owner\'s SSH session')
    unknown = m.get('unknown') or []
    if unknown:
        lines += ['', 'Outcome unknown (' + str(len(unknown)) + '): check the native state, then ' + HINT
                  + ' resolve OP succeeded|failed apply']
        for r in unknown:
            lines.append('  ' + r['id'] + '  ' + safe(r['capability']) + '  ' + safe(r.get('verdict') or ''))
    return '\n'.join(lines)


# ---------- capabilities ----------

def milestone(cap) -> str:
    """Where a row stands: built, planned for a milestone, or neither."""
    return 'built' if cap.implemented else ('planned ' + cap.planned if cap.planned else 'not yet')


def capabilities_model() -> dict:
    return {'capabilities': caps.table(),
            'note': 'The typed operations OS runs reliably. Work they do not describe runs through owner.exec.'}


def render_capabilities() -> str:
    width = max(len(cap.id) for cap in caps.CAPABILITIES)
    lines = ['OS ADMINISTRATOR CAPABILITIES', '',
             'Classes: ' + ' · '.join(k + ' ' + v for k, v in caps.CLASS_NAMES.items())
             + '. Nothing waits for approval; a D row first tells the owner its consequence.']
    seen = []
    for cap in caps.CAPABILITIES:
        if cap.family not in seen:
            seen.append(cap.family)
    for family in seen:
        lines += ['', FAMILIES.get(family, family)]
        for cap in caps.CAPABILITIES:
            if cap.family == family:
                lines.append('  ' + cap.id.ljust(width) + '  ' + (cap.cls + ' ' + caps.CLASS_NAMES[cap.cls]).ljust(18)
                             + cap.status.ljust(10) + milestone(cap))
    lines += ['', 'The table is a catalogue, not a limit: owner.exec runs what it does not describe. Details: '
              'omctl host admin capabilities --json, or docs/run/ADMIN.md.']
    return '\n'.join(lines)


# ---------- operations ----------

def render_ops(rows, show_all) -> str:
    lines = ['OS ADMINISTRATOR OPERATIONS (' + ('all' if show_all else 'open') + ', newest first)', '']
    if not rows:
        return '\n'.join(lines + ['  None.' + ('' if show_all else ' Finished ones: sudo omctl host admin ops --all')])
    for r in rows:
        lines.append('  ' + r['id'] + '  ' + str(r['state']).ljust(18) + str(r.get('class') or '?') + '  '
                     + safe(r['capability']).ljust(28) + when(r.get('created_at')) + '  ' + safe(r.get('initiator') or '?'))
        failure = r.get('failure') if isinstance(r.get('failure'), dict) else None
        if r.get('verdict'):
            line = safe(r['verdict'])
            if failure and failure.get('code'):
                code = safe(failure['code'])
                if not line.startswith(code + ':') and code not in line[:160]:
                    line = code + ': ' + line
            lines.append('      ' + line[:160])
        elif failure:
            lines.append('      ' + safe(failure['code'] + ': ' + failure['message'])[:160])
    return '\n'.join(lines)


def show_lines(rec) -> list[str]:
    try:
        cap = caps.recorded(rec['capability'])
        what, cls = cap.summary, cap.cls
    except caps.Invalid:
        what, cls = 'not in this release\'s table', rec.get('class')
    initiator = rec.get('initiator') or {}
    source = rec.get('source') or {}
    lines = ['OPERATION ' + rec['id'], '',
             '  Capability   ' + safe(rec['capability']) + ': ' + safe(what),
             '  Class        ' + str(cls) + ' ' + caps.CLASS_NAMES.get(cls, '?'),
             '  State        ' + safe(rec.get('state')),
             '  Verdict      ' + safe(rec.get('verdict') or '-'),
             *(('  Failure      ' + safe(failure['code']) + ': ' + safe(failure['message']),)
               if (failure := st.op_failure(rec)) else ()),
             '  Requested    ' + when(rec.get('created_at')) + ' by ' + safe(initiator.get('kind') or '?')
             + (' (' + safe(initiator['unit']) + ')' if initiator.get('unit') else ''),
             '  Source       ' + safe(json.dumps({k: v for k, v in source.items() if v is not None}, ensure_ascii=False)
                                     if source else '-'),
             '  Notice       ' + safe((rec.get('notice') or {}).get('text') or '-'),
             '  Plan         ' + safe(str(rec.get('plan_digest') or '-')[:23]) + '…']
    if rec.get('needs_check') and rec['needs_check'] != rec.get('verdict'):
        lines.append('  Needs check  ' + safe(rec['needs_check']))
    args = rec.get('args') or {}
    if args:
        lines.append('  Arguments')
        for key, value in args.items():
            shown = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            lines.append('    ' + safe(key).ljust(18) + safe(str(shown).replace('\n', ' ↵ ')))
    if rec.get('steps'):
        lines.append('  Steps')
        for step in rec['steps']:
            lines.append('    ' + str(step.get('n')) + ' ' + safe(step.get('unit')) + '  ' + safe(step.get('state'))
                         + '  started ' + when(step.get('started_at')))
    if rec.get('history'):
        lines.append('  History')
        lines += ['    ' + when(h.get('at')) + '  ' + safe(h.get('state')) for h in rec['history']]
    return lines


# ---------- setup, stop, resume, resolve ----------

def setup(do_apply) -> int:
    need_root('setup')
    who = principal() if do_apply else None
    import om_admin_setup
    return om_admin_setup.run(do_apply, by='owner-ssh session ' + str((who or {}).get('session')))


def stop(do_apply) -> int:
    """Lowering authority is never gated: any root may stop, the VM console included."""
    need_root('stop')
    admin = _admin()
    if not do_apply:
        state = admin.state()
        if state.get('mode') == 'stopped':
            echo('Already stopped (epoch ' + str(state.get('epoch')) + ').')
            return 0
        running = operations(admin.store, {'starting', 'running'})
        echo('Would: stop all administration, move the epoch, end ' + str(len(operations(admin.store, {'planned'})))
             + ' waiting operation(s) and ask ' + str(len(running)) + ' running one(s) to stop at their next safe point.')
        echo('To stop: ' + HINT + ' stop apply')
        return 0
    out = admin.stop('root', HINT + ' stop')
    for op_id in out.get('left_running') or []:
        echo('  Left running: ' + op_id + ' (a package transaction holds pacman\'s lock; it finishes first)')
    if out['changed']:
        echo('✓ Stopped. From the owner\'s SSH session, run ' + HINT + ' resume apply.')
    else:
        echo('Already stopped (epoch ' + str(out['epoch']) + ').')
    return 0


def resume(do_apply) -> int:
    need_root('resume')
    admin = _admin()
    if admin.state().get('mode') == 'normal':
        echo('Already running.')
        return 0
    if not do_apply:
        echo('Would: resume administration. To resume: ' + HINT + ' resume apply')
        return 0
    who = principal()
    out = admin.resume('owner-ssh session ' + str(who.get('session')), HINT + ' resume')
    echo('✓ Resumed (epoch ' + str(out['epoch']) + ').')
    return 0


def installs(target, do_apply) -> int:
    """Turn automatic OS installs on (owner SSH + normal mode) or off (any root, always allowed)."""
    if target not in ('on', 'off'):
        raise ValueError('installs takes on or off.')
    need_root('installs')
    store = _store()
    state = store.state()
    if target == 'on' and store.foreign():
        raise Refused('Store is foreign (restored or copied); installs cannot be turned on.')
    if target == 'on' and state.get('mode') != 'normal':
        raise Refused('Administration is stopped; resume before turning installs on.')
    if not do_apply:
        echo(f'Would: turn automatic installs {target}. To apply: {HINT} installs {target} apply')
        return 0
    if target == 'on':
        principal()
        by = 'owner-ssh'
    else:
        by = 'root'
    store.set_installs(target, by=by, reason=HINT + ' installs ' + target)
    echo(f'✓ Automatic installs {target}.')
    if target == 'off':
        echo('Next automatic install will not start; one already running finishes (use Stop to halt it).')
    return 0


def resolve(target, outcome, do_apply) -> int:
    """An unknown outcome, settled by the owner after checking native state."""
    ident = op_id(target, 'resolve')
    if outcome not in ('succeeded', 'failed'):
        raise ValueError('resolve takes the outcome you found: succeeded or failed.')
    need_root('resolve')
    who = principal() if do_apply else None
    admin = _admin()
    preview = admin.preview_resolution(ident, outcome)
    render_resolution(preview)
    if not do_apply or preview['outcome'] == 'refused':
        return 3 if preview['outcome'] == 'refused' else 0
    result = admin.resolve(ident, outcome, who, 'checked by the owner over SSH', expected=preview['reason']['binding'])
    return render_resolution(result)


def render_resolution(result) -> int:
    """Total renderer for the one mandatory ResolveResult shape; no lane dispatch."""
    op, reason, settlement = result['op'], result['reason'], result['settlement']
    ident = op['id'] if op is not None else 'operation unverified'
    state = op['state'] if op is not None else 'unverified'
    echo(ident + ' ' + state + ' — ' + result['class'] + ': ' + reason['code'])
    echo(reason['message'])
    if settlement is not None and settlement['target'] is not None:
        target = settlement['target']
        echo('Original role: terminal ' + target['terminal'] + ', Run ' + target['run'] +
             ', worktree ' + target['worktree'] + ', ORIGINAL route ' + json.dumps(target['route'], sort_keys=True) + '.')
    echo('Role restored: ' + ('yes' if result['role_restored'] else 'no') + '.')
    if reason['next_instruction'] is not None:
        echo('next: ' + reason['next_instruction'])
    if reason['next_command'] is not None:
        echo('next command: ' + reason['next_command'])
    return 3 if result['outcome'] == 'refused' else 0


# ---------- reconcile ----------

def reconcile(do_apply) -> int:
    need_root('reconcile')
    admin = _admin()
    open_ops = [op for op in operations(admin.store, isolate_unreadable=True) if op.get('state') not in st.TERMINAL]
    echo('Open operations: ' + str(len(open_ops)))
    for op in open_ops:
        echo('  ' + op['id'] + '  ' + str(op.get('state')).ljust(18) + safe(op.get('capability')))
    echo('Would: end operations requested before a reboot that never started, mark every operation whose executor unit is gone '
         'without a settled result unknown (never success), retry settlement from retained receipts, and start admitted '
         'waiting operations whose blockers are clear. '
         'No running, unknown or settled operation is repeated.')
    if not do_apply:
        echo('To reconcile: ' + HINT + ' reconcile apply')
        return 0
    changed = admin.reconcile()
    unreadable = getattr(changed, 'unreadable', 0)
    if unreadable:
        echo('Unreadable operation records skipped: ' + str(unreadable))
    if not changed and not unreadable:
        echo('✓ Nothing to settle.')
    for op in changed:
        echo('✓ ' + op['id'] + ' → ' + str(op.get('state')) + ': ' + safe(op.get('verdict') or ''))
    return 0


# ---------- the boundary probe ----------

def probe(as_json, evidence) -> int:
    folder = None
    if evidence is not None:
        folder = pathlib.Path(evidence)
        if not folder.is_dir() or folder.is_symlink():
            raise ValueError('--evidence needs an existing folder (not a link): ' + str(evidence))
    need_root('probe')
    import om_admin_probe
    result = om_admin_probe.probe()
    written = None
    if folder is not None:
        written = record(folder, result)
    def text():
        lines = ['OS ADMINISTRATOR BOUNDARY PROBE', '']
        for check in result.get('checks') or []:
            lines.append('  ' + safe(check.get('level')).ljust(11) + safe(check.get('check'))
                         + ('  ' + safe(check['detail'])[:120] if check.get('detail') else ''))
        lines += ['', 'Verdict: ' + safe(result.get('verdict')) + '  (synthetic values only; executor '
                  + safe(str(result.get('executor') or '?')[:23]) + '…)']
        if written:
            lines.append('Recorded: ' + str(written))
        return '\n'.join(lines)
    report(as_json, result, text)
    return 0 if result.get('verdict') == 'PASS' else 1


def record(folder, result) -> pathlib.Path:
    """DIR/admin-probe-<UTC time>.json, created new: an existing file is never overwritten."""
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    path = folder / ('admin-probe-' + stamp + '.json')
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
    except FileExistsError:
        raise ValueError(str(path) + ' already exists; nothing was overwritten.') from None
    with os.fdopen(fd, 'w') as f:
        f.write(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False) + '\n')
        sudo_uid, sudo_gid = os.environ.get('SUDO_UID', ''), os.environ.get('SUDO_GID', '')
        if sudo_uid.isdigit() and sudo_gid.isdigit():
            try:        # the owner's evidence stays the owner's
                os.fchown(f.fileno(), int(sudo_uid), int(sudo_gid))
            except OSError:
                pass
    return path


# ---------- entry ----------

def parser():
    ap = argparse.ArgumentParser(prog='omctl host admin', description=__doc__.splitlines()[0])
    ap.add_argument('action', choices=ACTIONS)
    ap.add_argument('target', nargs='?')
    ap.add_argument('outcome', nargs='?')
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--all', action='store_true')
    ap.add_argument('--evidence')
    return ap


def report(as_json, data, text):
    """JSON is the interface; the text is for people, styled on a terminal."""
    current = caps.contract()
    if as_json:
        print(json.dumps(dict(data, contract=current), indent=2, sort_keys=True, ensure_ascii=False))
    else:
        echo(text())
        echo(contract_line(current))


def contract_line(current) -> str:
    return 'OS ' + current['release'] + ' · ' + current['guide']


def _main(argv) -> int:
    from om_core import take_apply
    argv, do_apply = take_apply(argv)
    a = parser().parse_args(argv)
    if a.action in TARGETED and not a.target:
        raise ValueError(a.action + ' needs ' + TARGETED[a.action] + '.')
    if a.action not in TARGETED and a.target:
        raise ValueError(a.action + ' takes no ' + ('target' if a.action != 'status' else 'argument') + '.')
    if (a.outcome is not None) != (a.action == 'resolve'):
        raise ValueError('resolve takes OP and the outcome you found: succeeded or failed.' if a.action == 'resolve'
                         else a.action + ' takes no second argument.')
    if a.json and a.action not in JSON:
        raise ValueError('--json is supported for ' + ', '.join(JSON) + ' only.')
    if a.all and a.action != 'ops':
        raise ValueError('--all belongs to ops.')
    if a.evidence is not None and a.action != 'probe':
        raise ValueError('--evidence belongs to probe.')
    if do_apply and a.action in READ:
        raise ValueError('apply is not valid for ' + a.action + ', which only reads.')
    if a.action == 'setup':
        return setup(do_apply)
    if a.action == 'stop':
        return stop(do_apply)
    if a.action == 'resume':
        return resume(do_apply)
    if a.action == 'installs':
        return installs(a.target, do_apply)
    if a.action == 'status':
        m = status_model()
        report(a.json, m, lambda: render_status(m))
        return status_exit(m)
    if a.action == 'capabilities':
        report(a.json, capabilities_model(), render_capabilities)
        return 0
    if a.action == 'ops':
        need_root('ops')
        rows = [row(op) for op in operations(_store()) if a.all or op.get('state') not in st.TERMINAL][:200]
        report(a.json, {'operations': rows, 'all': a.all}, lambda: render_ops(rows, a.all))
        return 0
    if a.action == 'show':
        ident = op_id(a.target, 'show')
        need_root('show')
        raw = read_op(_store(), ident)
        rec = redact(raw)
        failure = st.op_failure(raw)
        if failure and 'failure' not in rec:
            rec['failure'] = redact(failure)
        report(a.json, {'operation': rec}, lambda: '\n'.join(show_lines(rec)))
        return 0
    if a.action == 'probe':
        return probe(a.json, a.evidence)
    if a.action == 'monitor':
        # The monitor's last sweep, open incidents and outbox: the full view a Telegram report points to.
        need_root('monitor')
        import om_monitor
        if a.json:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                result = om_monitor.main(['status', '--json'])
            try:
                value = json.loads(out.getvalue())
            except (ValueError, RecursionError):
                if result:
                    return result
                raise
            report(True, value, None)
        else:
            result = om_monitor.main(['status'])
            echo(contract_line(caps.contract()))
        return result
    if a.action == 'resolve':
        return resolve(a.target, a.outcome, do_apply)
    return reconcile(do_apply)


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        return _main(argv)
    except om_admin.Refusal as e:
        raise Refused(str(e)) from None
    except st.StoreError as e:
        raise ValueError(str(e)) from None


if __name__ == '__main__':
    sys.exit(main())
