"""Owner-level execution (family X): owner.exec, secrets.reveal, owner.file.send and the
Password Manager rows (secrets.pm.*).

owner.exec is how OM Hermes does whatever the typed rows do not describe: one command or script in
a transient `ce-admin-<op12>` unit, built by ce_agent.unit_argv (the CE ADMIN AGENT unit), as the
owner with sudo, the owner's environment and logins, and `omctl secrets` for vault values. It
is owner-level authority and no sandbox: what it may do is what the owner may do.

What CE adds is reliability, not permission:

- The command reaches the unit as a root-only file on stdin (a script) or as argv; its output goes
  to a root-only log. At settle, owner.exec keeps the redacted output (ce_redact), capped at 16 MiB,
  beside the private operation records. Retention is best effort: a redaction resource or write
  failure records only a private error category and never changes the command's native outcome.
  Only the existing redacted tail reaches the requester. The raw log and script are deleted even
  on failure.
- A command that matches a destructive pattern (DESTRUCTIVE) needs a `consequence`, which the core
  sends the owner before the unit starts. The patterns catch common irreversible commands; they
  are not exhaustive and a script can always do more than they see.
- Exit 0 succeeds and another exit fails; a script succeeds only when it also printed its completion
  marker after its last line (EXEC_SCRIPT, #384). A unit that was killed or ran out of time, or a script
  that exited 0 before its last line, has an unknown outcome: the same instruction never runs it again
  until its effect is checked and resolved.
- A cancel stops the unit; a stop of all administration lets it finish.

secrets.reveal runs as root in a ce-govr step: the value goes from the
vault to the relay, in a sealed memory file, and on to the owner's Telegram DM as exact, copyable
text, and never into Hermes or the record. owner.file.send does the same with one of the owner's
files (ce_delivery says which ones).

The Password Manager rows (4.5.0, PES #149) are root steps too, and clients of the root secrets broker
(ce_pm_api.call): the broker classifies each as principal `hermes` and alone opens the store or reaches the
Password Manager project; no row takes its lock or journal. Hermes has full control (OD5) except the Default,
which it only proposes (secrets.pm.default.propose, OD14). The proposal's actual channels name where the owner can
confirm: CE's delivered Telegram message and the authenticated private-UI card, or the Passwords page only when
Telegram is unavailable or the values exceed one message. Only the owner's confirmation before the 15-minute
expiry lets CE apply it; a relay rate_limited refusal has no UI fallback. The initial result returns the
plaintext passwords labelled old and new in ephemeral output. Hermes reports the account, proposal ID
and confirmation channel, and keeps both passwords out of agent chat before waiting with secrets.pm.proposal.
Values cross a row only these ways, never through the operation record (PoD#18):

- in: the owner's Telegram reply (secrets.pm.password: the relay hands it to admission in a sealed memory file,
  admission gives that descriptor to the step on its stdin), or a row's ephemeral input (a password or note the
  owner gave Hermes), which admission puts in such a file itself;
- out: secrets.reveal to the owner's DM, or a row's ephemeral output (secrets.pm.value, a proposal's old and new
  passwords) returned once to the waiting caller (ce_admin_exec.EPHEMERAL).

Results keep metadata, ids and counts; _clean drops any value-carrying key from a broker answer first.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

UNIT = 'ce-admin-'
PYTHON = '/usr/bin/python3'
#: The root settle starts from an empty environment: none of the unit's HOME, PATH or GIT_* reaches
#: root. systemd expands the results it sets for ExecStopPost= into the command line.
SETTLE_ENV = ('/usr/bin/env', '-i', 'PATH=/usr/bin', 'LANG=C.UTF-8', 'SERVICE_RESULT=${SERVICE_RESULT}',
              'EXIT_CODE=${EXIT_CODE}', 'EXIT_STATUS=${EXIT_STATUS}')
DEFAULT_MINUTES = 30
TAIL_BYTES = 64 * 1024
TAIL_CHARS = 8000
#: Retained owner.exec output, after redaction; the agent-facing tail is unchanged.
OUTPUT_LOG_BYTES = 16 * 1024 * 1024
#: Leave time for settlement within the unit's 30-second stop hook. The child alone bears the
#: whole-log redactor's memory cost; failure never prevents settling the command's native outcome.
OUTPUT_LOG_SECONDS = 10
OUTPUT_LOG_MEMORY = 256 * 1024 * 1024
#: How long a request waits for a quick command to settle before answering "running".
WAIT_S = 60
BASH = ('/bin/bash', '--noprofile', '--norc', '-s')
#: Common irreversible commands. A match needs a consequence the owner is told first. Not exhaustive.
#: A practical check, not an exhaustive one (docs/agents/ROLES.md): what a command looks like it destroys.
DESTRUCTIVE = (
    (r'\bgit\s+push\b[^\n;|&]*(?:\s--force(?:-with-lease)?\b|\s-f\b|\s--delete\b|\s--mirror\b|\s\+\S|\s:\S)',
     'a force push or a remote branch delete'),
    (r'\bgit\s+(?:reset\s+--hard|clean\s+-[a-zA-Z]*f|branch\s+(?:-D\b|--delete\s+--force\b|-d\s+-f\b))',
     'discarding local Git work'),
    (r'\bgh\s+repo\s+(?:delete|archive|rename)\b|\bgh\s+repo\s+edit\b[^\n]*--visibility', 'a repository delete, archive, '
     'rename or visibility change'),
    (r'\bgh\s+(?:release|secret|variable|ruleset|label)\s+delete\b', 'deleting a GitHub release, secret, variable, '
     'ruleset or label'),
    (r'\bgh\s+api\b[^\n;|&]*(?:-X\s*|--method[\s=]+)DELETE\b', 'a GitHub API delete'),
    (r'(?i)\b(?:drop|truncate)\s+(?:table|database|schema)\b', 'dropping database data'),
    (r'\bmkfs(?:\.\w+)?\b|\bdd\b[^\n]*\bof=/dev/|\bwipefs\b|\bsgdisk\b|\bparted\b', 'formatting or writing a disk'),
    (r'\b(?:systemctl|service)\b[^\n;|&]*\b(?:stop|disable|mask|kill)\b[^\n;|&]*\b(?:sshd|ssh|tailscaled|nftables|firewalld|ufw)\b'
     r'|\bservice\s+(?:sshd|ssh|tailscaled|nftables|firewalld|ufw)\s+stop\b', 'stopping remote access or the firewall'),
    (r'\btailscale\s+(?:down|logout|up\b[^\n]*--reset)', 'leaving the tailnet'),
    (r'\bnft\s+flush\b|\biptables\s+-[FX]\b|\bufw\s+(?:disable|reset)\b', 'flushing the firewall'),
    (r'\b(?:userdel|deluser|passwd\s+-[ld])\b', 'removing or locking an account'),
    (r'\bsystemctl\s+(?:-\S+\s+)*(?:poweroff|halt|reboot|kexec)\b', 'powering a machine off or rebooting it'),
    (r'\b(?:doctl|neonctl|vercel|aws|gcloud|az)\b[^\n]*\b(?:delete|destroy|rm|remove)\b', 'deleting a cloud resource'),
    (r'\bpacman\s+-R', 'removing packages'),
)
#: Recursive deletes under these are scratch, not destruction.
def _scratch_prefixes(home=None) -> tuple[str, ...]:
    import ce_core
    import ce_settings
    raw = ce_core.HOME if home is None else home
    home_str = str(raw) if raw is not None else ''
    err = ce_settings._check_value(ce_settings._BY_SECTION['']['home'], home_str)
    if err:
        raise ValueError(err)
    return (
        '/tmp/', '/var/tmp/', home_str.rstrip('/') + '/.cache/',
        '~/.cache/', '$HOME/.cache/', '${HOME}/.cache/', '$TMPDIR/', '${TMPDIR}/',
    )


SCRATCH = _scratch_prefixes()
_RM = re.compile(r'\brm\s+((?:[^\n;|&]|\\\n)*)')
_FIND_DELETE = re.compile(r'\bfind\s+([^\n;|&]*?)\s-delete\b')


def _recursive_delete_outside_scratch(text) -> bool:
    scratch = _scratch_prefixes()
    for m in _RM.finditer(text):
        words = m.group(1).split()
        flags = [w for w in words if w.startswith('-')]
        if not any(w in ('--recursive',) or (not w.startswith('--') and set('rR') & set(w[1:])) for w in flags):
            continue
        targets = [w.strip('"\'') for w in words if not w.startswith('-')]
        if not targets or any(not t.startswith(scratch) or '..' in t for t in targets):
            return True
    for m in _FIND_DELETE.finditer(text):
        roots = [w.strip('"\'') for w in m.group(1).split() if not w.startswith(('-', '(', '!', ')'))][:1]
        if not roots or not roots[0].startswith(scratch) or '..' in roots[0]:
            return True
    return False


#: Simple-command boundaries, and the words that run the command after them.
_BOUNDARY = re.compile(r'\|\||&&|[;&|\n(){}`]|\$\(|(?:^|(?<=\s))(?:then|do|else|elif|!)(?=\s)')
_WRAPPERS = {'sudo', 'doas', 'nohup', 'exec', 'env', 'nice', 'ionice', 'timeout', 'stdbuf', 'command', 'time', 'setsid',
             'xargs', 'ssh', 'bash', 'sh', 'zsh', 'dash', 'su', 'runuser', 'systemd-run', 'watch'}
#: Options of a wrapper that take the next word as their value.
_OPTION_VALUE = {'sudo': set('ugpChrtUD'), 'doas': set('uC'), 'ssh': set('pilFoJbcEeLRDWwSOQmBI'),
                 'timeout': set('sk'), 'nice': set('n'), 'ionice': set('cnp'), 'env': set('uCS'), 'su': set('gGs'),
                 'runuser': set('ugGs'), 'watch': set('nd'), 'xargs': set('aEeIilLnPs')}
POWER = {'reboot', 'shutdown', 'poweroff', 'halt'}


def command_words(text) -> list[str]:
    """The command each simple command runs, past wrappers (sudo -u root, nohup, ssh -p 22 HOST, bash -c …),
    by basename. Quotes are dropped, so `bash -c "sudo reboot"` reads as the reboot it is."""
    words_out = []
    for part in _BOUNDARY.split(text.replace('"', ' ').replace("'", ' ')):
        words, i = part.split(), 0
        while i < len(words):
            w = words[i]
            base = w.rsplit('/', 1)[-1]
            if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*=\S*', w):
                i += 1
                continue
            if base not in _WRAPPERS:
                words_out.append(base)
                break
            i += 1
            takes = _OPTION_VALUE.get(base, set())
            command_next = False
            while i < len(words) and words[i].startswith('-'):
                opt = words[i]
                i += 1
                if opt == '--' or (base in ('su', 'runuser', 'bash', 'sh', 'zsh', 'dash')
                                   and re.fullmatch(r'-[a-z]*c', opt)):
                    command_next = True                 # what follows is the command itself
                    break
                if len(opt) == 2 and opt[1] in takes and i < len(words):
                    i += 1
            if command_next:
                continue
            if base == 'ssh' and i < len(words):
                i += 1                                  # the host
            elif base == 'timeout' and i < len(words) and re.fullmatch(r'[0-9.]+[smhd]?', words[i]):
                i += 1
            elif base in ('su', 'runuser') and i < len(words) and not words[i].startswith('-'):
                i += 1                                  # the account; `-c COMMAND` may follow it
                while i < len(words) and words[i].startswith('-'):
                    opt = words[i]
                    i += 1
                    if opt == '--' or re.fullmatch(r'-[a-z]*c', opt):
                        break
    return words_out


def destructive(text) -> list[str]:
    """What a command looks like it destroys, by the patterns above; [] when nothing matched."""
    found = ['a recursive delete'] if _recursive_delete_outside_scratch(text) else []
    if POWER & set(command_words(text)):
        found.append('powering a machine off or rebooting it')
    for pattern, what in DESTRUCTIVE:
        if re.search(pattern, text, re.M) and what not in found:
            found.append(what)
    return found


def command_text(args) -> str:
    return args['script'] if 'script' in args else ' '.join(args.get('argv') or ())


def folder(admin) -> pathlib.Path:
    """Root-only: scripts the units read on stdin and the logs they write."""
    return admin.store.root / 'owner'


def paths(admin, op_id) -> tuple[pathlib.Path, pathlib.Path]:
    return folder(admin) / (op_id + '.sh'), folder(admin) / (op_id + '.log')


# ---------- planners ----------

def plan_exec(args, ctx) -> dict:
    """What the command is, and what it looks like it destroys. A destructive match without a
    consequence is refused before anything is recorded: say what it does first."""
    from ce_admin_families import PlanError
    found = destructive(command_text(args))
    if found and not args.get('consequence'):
        raise PlanError('consequence', 'This looks like ' + ' and '.join(found) + '. Tell the owner the concrete '
                        'consequence in `consequence` (OS sends it before the command runs), or ask them first when '
                        'the request did not clearly mean it.')
    return {'as': args.get('as', 'owner'), 'destructive': found,
            'cwd': args.get('cwd') or str(_home()), 'minutes': args.get('timeout_minutes', DEFAULT_MINUTES)}


def _home() -> pathlib.Path:
    import ce_core as c
    return c.HOME


#: owner.exec stages its script inside braces so bash reads
#: all of it before any command runs, and </dev/null keeps every command (an ssh without -n, a cat) off the script.
#: Only when the script reaches its end with status 0 does it print the operation's nonce marker on its own line;
#: settle requires it, so exit 0 without it (bash ending at EOF early, or an exit before the last line) is unknown.
EXEC_SCRIPT = '''{
%(script)s
} </dev/null
set -- "$?"
[ "$1" != 0 ] || printf '\\n%%s\\n' %(marker)s
exit "$1"
'''
EXEC_MARKER = 'ce-owner-exec-complete '


def exec_completed(log, marker) -> bool:
    """The marker as a whole line in the last TAIL_BYTES of the log: the script ran past its last line."""
    try:
        size = os.path.getsize(log)
        with open(log, 'rb') as f:
            f.seek(max(0, size - TAIL_BYTES))
            data = f.read(TAIL_BYTES)
    except OSError:
        return False
    return bool(marker) and ('\n' + marker + '\n').encode() in data


# ---------- launch ----------

def unit_argv(admin, op, command, *, cwd, minutes, stdin=None) -> list[str]:
    import ce_agent
    script, log = paths(admin, op['id'])
    props = ['RuntimeMaxSec=' + str(minutes * 60),
             'StandardInput=' + ('file:' + str(stdin) if stdin else 'null'),
             'StandardOutput=append:' + str(log), 'StandardError=append:' + str(log),
             'ExecStopPost=+' + ' '.join([*SETTLE_ENV, PYTHON, '-I', str(_installed_self()), 'settle', op['id'], '1'])]
    argv = ce_agent.unit_argv(UNIT + op['id'][3:], op['capability'], None, cwd, admin=True,
                              options=('--no-block', '--service-type=exec', '--expand-environment=no'), props=props,
                              env={'CE_ADMIN_OP': op['id']})
    return argv + ['--', *command]


def _installed_self() -> pathlib.Path:
    import ce_core as c
    return c.INSTALLED / 'lib/ce_admin_fam_owner.py'


def _command(op) -> tuple[list[str], bool]:
    """(argv, reads stdin): the command the unit runs. A script is read from a root-only file."""
    args, facts = op['args'], (op.get('plan') or {}).get('facts') or {}
    root = facts.get('as') == 'root'
    if 'script' in args:
        return (['sudo', '-n', *BASH] if root else list(BASH)), True
    return (['sudo', '-n', '--', *args['argv']] if root else list(args['argv'])), False


def launch(admin, op, cap) -> dict:
    """LAUNCH for owner.exec: stage, record the step, start the unit, then wait
    briefly so a quick command answers with its result."""
    import ce_admin as adm
    import ce_admin_store as st
    import ce_core as c
    facts = (op.get('plan') or {}).get('facts') or {}
    argv, reads = _command(op)
    if not reads and not shutil.which(argv[0], path=c.env_values()['PATH']) and not argv[0].startswith('/'):
        raise adm.Refusal('command', argv[0] + ' is not on the owner\'s PATH.')
    script, log = paths(admin, op['id'])
    unit = UNIT + op['id'][3:] + '.service'
    now = c.iso_now().isoformat()
    step = {'n': 1, 'unit': unit, 'credentials': [], 'delivered': [], 'state': 'starting', 'started_at': now}
    try:
        folder(admin).mkdir(mode=0o700, parents=True, exist_ok=True)
        marker = None
        if reads:
            import secrets
            marker = EXEC_MARKER + secrets.token_hex(16)
            text = EXEC_SCRIPT % {'script': op['args']['script'], 'marker': "'" + marker + "'"}
            st.write_atomic(script, text.encode())

        def record(o):
            o.setdefault('steps', []).append(step)
            o.update(state='starting')
            if marker is not None:
                o['exec_marker'] = marker
        admin.store.update(op['id'], record)
    except (OSError, st.StoreError) as e:
        return {'op': admin.view(_fail(admin, op['id'], 'could not stage the command (' + type(e).__name__ + ')',
                                       code='stage_failed',
                                       message=str(e) or ('could not stage the command (' + type(e).__name__ + ')'))),
                'run': 'failed'}
    cwd = facts.get('cwd') or str(c.HOME)
    command = unit_argv(admin, op, argv, cwd=cwd, minutes=facts.get('minutes', DEFAULT_MINUTES),
                        stdin=script if reads else None)
    if (op.get('verified_caller') is not None
            or (op.get('initiator') or {}).get('kind') in ('typed-caller', 'admitted-continuation')):
        from ce_admin_families import PlanError
        try:
            # Staging can outlive a new requirement or stop. Re-prove the
            # private upkeep scope at dispatch, with no native call under lock.
            admin.effect_binding(admin.store.read(op['id']), cap, replan=True)
            admin.store.update(op['id'], lambda current: admin.effect_binding(current, cap, locked=True))
        except (adm.Refusal, PlanError, ValueError, OSError) as error:
            _discard(admin, op['id'])
            err_code = str(getattr(error, 'code', '') or '').strip() or 'dispatch_proof_changed'
            err_msg = str(error).strip() or ('operation proof changed before dispatch (' + type(error).__name__ + ')')
            return {'op': admin.view(_fail(admin, op['id'],
                'not started: operation proof changed before dispatch (' + type(error).__name__ + ')',
                code=err_code, message=err_msg)),
                    'run': 'failed'}
    rc, _, err = admin.runner(command, timeout=60)
    if rc != 0:
        detail = (err.decode(errors='replace') if isinstance(err, bytes) else str(err or '')).strip().splitlines()
        _discard(admin, op['id'])
        return {'op': admin.view(_fail(admin, op['id'], 'systemd-run did not start ' + unit + ' (exit ' + str(rc) + ': '
                                       + (detail[-1][:120] if detail else 'no message') + ')',
                                       code='systemd_start_failed')), 'run': 'failed'}
    invocation = adm.unit_invocation(unit, admin.runner)

    def started(o):
        if o['state'] == 'starting':
            o['state'] = 'running'
        if o['steps'][-1].get('state') == 'starting':
            o['steps'][-1]['state'] = 'running'
        o['steps'][-1]['invocation_id'] = invocation
    op = admin.store.update(op['id'], started)
    return wait(admin, op['id'], unit)


def wait(admin, op_id, unit, seconds=WAIT_S, sleep=None) -> dict:
    import time
    import ce_admin_store as st
    sleep = sleep or time.sleep
    deadline = time.monotonic() + seconds
    op = admin.store.read(op_id)
    while op['state'] not in st.TERMINAL and op['state'] != 'unknown' and time.monotonic() < deadline:
        sleep(0.5)
        op = admin.store.read(op_id)
    reply = {'op': admin.view(op), 'run': 'settled' if op['state'] in st.TERMINAL or op['state'] == 'unknown'
             else 'running', 'unit': unit}
    if reply['run'] == 'settled':
        try:
            reply['result'] = admin.result(op_id, 1)
        except (OSError, ValueError, st.StoreError):
            pass
    return reply


#: Where a command that never started ends, from each state it can be in.
ENDS = {'planned': 'failed', 'starting': 'failed'}


def _fail(admin, op_id, verdict, *, code='owner_exec_not_started', message=None):
    import ce_admin_store as st
    def mutate(o):
        if o['state'] not in ENDS:
            return
        for step in o.get('steps') or []:
            if step.get('state') == 'starting':
                step['state'] = 'failed'
        msg = str(verdict or '').strip() or 'owner.exec did not start'
        fail_code = str(code or '').strip() or 'owner_exec_not_started'
        fail_msg = str(message or '').strip() or msg
        o.update(state=ENDS[o['state']], verdict=msg[:300])
        st.record_failure(o, fail_code, fail_msg, verdict=msg[:300])
    return admin.store.update(op_id, mutate)


def _discard(admin, op_id):
    for path in paths(admin, op_id):
        try:
            path.unlink()
        except OSError:
            pass


# ---------- settle (root, ExecStopPost) ----------

def output_tail(log) -> tuple[str, int]:
    """The last TAIL_CHARS characters of the log, redacted, and the log's size."""
    from ce_redact import sanitize
    try:
        size = os.path.getsize(log)
        with open(log, 'rb') as f:
            f.seek(max(0, size - TAIL_BYTES))
            text = f.read(TAIL_BYTES).decode('utf-8', 'replace')
    except OSError:
        return '', 0
    return sanitize(text)[0][-TAIL_CHARS:], size


def _redacted_output(log, limit) -> tuple[bytes, int]:
    """Child only: redact before cutting, including secrets and PEM blocks spanning a cut."""
    from ce_redact import sanitize
    try:
        raw = log.read_bytes()
    except FileNotFoundError:
        raw = b''
    clean = sanitize(raw.decode('utf-8', 'replace'))[0].encode('utf-8')
    omitted = 0
    if len(clean) > limit:
        template = '\n[CE output: %d redacted bytes omitted from the middle]\n'
        budget = limit - len((template % len(clean)).encode())
        first = clean[:budget // 2].decode('utf-8', 'ignore').encode('utf-8')
        last = clean[-(budget - budget // 2):].decode('utf-8', 'ignore').encode('utf-8')
        omitted = len(clean) - len(first) - len(last)
        clean = first + (template % omitted).encode() + last
    return clean, omitted


def retain_output(admin, op, n, log) -> dict:
    """Best-effort private evidence. A bounded child returns only redacted bytes; it writes no file.
    Resource and write failures become a private category, never a failed native command outcome."""
    import ce_admin_store as st
    path = admin.store.ops / (op['id'] + '.result.' + str(n) + '.output.log')
    try:
        if not log.exists() and op.get('output_log'):
            return op['output_log']
        answer = subprocess.run([sys.executable, '-I', str(pathlib.Path(__file__).resolve()),
                                 'redact-output', str(log), str(OUTPUT_LOG_BYTES)],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=OUTPUT_LOG_SECONDS,
                                env={'PATH': '/usr/bin', 'LANG': 'C.UTF-8'})
        if answer.returncode:
            return {'error': 'MemoryError' if answer.returncode == 3 else 'redaction'}
        header, clean = answer.stdout.split(b'\n', 1)
        omitted = json.loads(header)['omitted_bytes']
        if len(clean) > OUTPUT_LOG_BYTES or type(omitted) is not int or omitted < 0:
            return {'error': 'redaction'}
        st.write_atomic(path, clean)
        return {'path': str(path), 'bytes': len(clean), 'omitted_bytes': omitted}
    except subprocess.TimeoutExpired:
        return {'error': 'timeout'}
    except (OSError, MemoryError) as error:
        return {'error': type(error).__name__}
    except (ValueError, KeyError):
        return {'error': 'redaction'}


def settle(op_id, n, environ=None, admin=None) -> dict:
    """The unit's result becomes the operation's: exit 0 succeeds, another exit fails, a kill or a timeout
    leaves it unknown (its effect may be partial). Retain owner.exec output privately, return the same
    redacted tail, then delete the raw log."""
    import ce_admin as adm
    environ = os.environ if environ is None else environ
    admin = admin or adm.Admin()
    op = admin.store.read(op_id)
    step = next((s for s in op.get('steps') or [] if s.get('n') == n), None)
    if op.get('capability') not in LAUNCH or not step or step.get('unit') != UNIT + op_id[3:] + '.service':
        raise adm.Refusal('settle', op_id + ' step ' + str(n) + ' is not an owner-level unit.')
    try:
        return _settle_output(admin, op, n, step, environ)
    finally:
        _discard(admin, op_id)


def _settle_output(admin, op, n, step, environ) -> dict:
    import ce_admin_store as st
    op_id = op['id']
    service, status, code = environ.get('SERVICE_RESULT', ''), environ.get('EXIT_STATUS', ''), environ.get('EXIT_CODE', '')
    reported = {'service_result': service, 'exit_code': code, 'exit_status': status}
    malformed = any('${' in str(value) for value in reported.values())
    if malformed:
        native = _native_result(op, getattr(admin, 'runner', None), settling=True)
        if native:
            service, code, status = native['SERVICE_RESULT'], native['EXIT_CODE'], native['EXIT_STATUS']
    _, log = paths(admin, op_id)
    tail, size = output_tail(log)
    ok = service == 'success' and code == 'exited' and status == '0'
    if ok:
        outcome, verdict = 'succeeded', 'exit 0'
    elif (code == 'exited' and service in ('success', 'exit-code')
          and status.isdecimal() and 0 < int(status) <= 255):
        outcome, verdict = 'failed', 'exit ' + (status or '?')
    else:
        outcome, verdict = 'unknown', ('stopped at its time limit' if service == 'timeout' else 'stopped ('
                                       + (code or service or '?') + ')') + '; its effect may be partial'
    if op['capability'] == 'owner.exec' and 'script' in (op.get('args') or {}):
        marker = op.get('exec_marker') or ''
        if ok and not exec_completed(log, marker):
            ok, outcome, verdict = False, 'unknown', ('the script exited 0 but did not reach its last line; its effect '
                                                      'may be partial')
        if marker and tail.endswith('\n' + marker + '\n'):
            tail = tail[:-len(marker) - 2]
    # Admin.settle reads `outcome`: succeeded, failed (a definite answer) or dispatched (unknown).
    result = {'ok': ok, 'outcome': {'unknown': 'dispatched'}.get(outcome, outcome), 'verdict': verdict,
              'native': {'unit': step['unit'], 'invocation_id': step.get('invocation_id'), 'service_result': service,
                         'exit_code': code, 'exit_status': status, 'output_bytes': size},
              'data': {'output_tail': tail}}
    if malformed:
        result['native']['reported_malformed_result'] = reported
        result['native']['recovered_by'] = 'invocation-bound systemd readback' if native else None
    if op['capability'] == 'owner.exec':
        retained = retain_output(admin, op, n, log)
        # Private record only: result()/view() must not expose more output or a new log reader.
        admin.store.update(op_id, lambda o: o.update(output_log=retained))
    root = folder(admin) / (op_id[3:] + '-' + str(n))
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    st.write_atomic(root / 'result.json', st.canonical(result))
    # Remove raw material before Admin can persist a terminal state or announce completion.
    _discard(admin, op_id)
    return admin.settle(op_id, n, service_result=service, exit_status=status, state_root=folder(admin))


def _native_result(op, runner=None, *, settling=False):
    import ce_admin as adm
    step = (op.get('steps') or [{}])[-1]
    if not str(step.get('unit', '')).startswith(UNIT) or not step.get('invocation_id'):
        return None
    rc, out, _ = (runner or adm._systemd)(['systemctl', 'show', step['unit'], '-p', 'LoadState', '-p', 'ActiveState',
                                           '-p', 'Result', '-p', 'ExecMainCode', '-p', 'ExecMainStatus', '-p',
                                           'InvocationID'], timeout=20)
    text = out.decode(errors='replace') if isinstance(out, bytes) else str(out)
    props = dict(line.split('=', 1) for line in text.splitlines() if '=' in line)
    if rc or props.get('LoadState') != 'loaded' or props.get('InvocationID') != step['invocation_id'] \
            or props.get('ActiveState') not in (('inactive', 'failed', 'deactivating') if settling
                                                else ('inactive', 'failed')):
        return None
    if props.get('ExecMainCode') not in ('1', 'exited') or props.get('Result') not in ('success', 'exit-code'):
        return None
    status = props.get('ExecMainStatus', '')
    if not status.isdecimal() or not 0 <= int(status) <= 255:
        return None
    return {'SERVICE_RESULT': props['Result'], 'EXIT_CODE': 'exited', 'EXIT_STATUS': status}


def readback(op, runner=None) -> str | None:
    """Only the loaded, exact invocation's explicit exit proves an outcome, never collected defaults."""
    result = _native_result(op, runner)
    if not result:
        return None
    if result['SERVICE_RESULT'] == 'success' and result['EXIT_STATUS'] == '0':
        # Only a complete log proves that an owner script reached its end.
        return None if 'script' in (op.get('args') or {}) else 'succeeded'
    return 'failed' if int(result['EXIT_STATUS']) > 0 else None


# ---------- secrets.reveal (root step) ----------

def reveal(step, *, open_=None, control=None, call=None) -> dict:
    """One vault value, read as root and sent by the relay to the owner's DM as exact, copyable text. The value
    is never returned, logged or stored; the result names only where it went. A catalog alias reads its
    binding; password-manager and password-manager-dev ask the secrets broker for a Password Manager name
    (pm.get: the Default, or the history entry `entry` names)."""
    import ce_delivery
    import ce_secrets as s
    import ce_telegram_relay as relay
    from ce_admin_exec import StepError, dispatch
    alias, name = step['args']['alias'], step['args']['name']
    entry = step['args'].get('entry')
    native_extra = {}
    if alias in s.PM_ALIASES:
        try:
            answer = _pm(step, 'pm.get', call=call, alias=alias, name=name, **({'entry': entry} if entry else {}))
        except StepError as e:
            raise StepError('secret', e.code + ': ' + str(e)[:200]) from None
        value = answer.get('value') if isinstance(answer, dict) else None
        if isinstance(answer, dict):
            native_extra = {'entry': answer.get('entry'), 'default': answer.get('default')}
        answer = None
        if not isinstance(value, str) or not value:
            value = None
            raise StepError('secret', 'The broker returned no value; nothing was sent.')
    else:
        try:
            catalog = s.checked_catalog(s.protected_json(s.CONFIG))
            item = (catalog['aliases'].get(alias) or {}).get('secrets', {}).get(name)
            if item is None:
                raise s.Refusal('Unknown secret binding.')
            s.eligible(item)
            value = s.Client(catalog['endpoint']).fetch(item)
        except (s.Refusal, OSError, ValueError, KeyError) as e:
            raise StepError('secret', str(e)[:200]) from None
    binding = alias + '/' + name + (', history entry ' + entry if entry else '')
    label = binding + ' (you asked OM Hermes for it):'
    text, _ = relay.secret_text(label, value)
    long = relay._utf16_len(text) > 4096
    text = None
    if long:
        value = None
        raise StepError('too_long', binding + ' is too long for one Telegram message; nothing was sent. '
                        'Read it in a terminal with omctl secrets get.')
    data = value.encode('utf-8')
    value = None
    fd = ce_delivery.sealed(data)
    request = {'v': 1, 'op': 'secret.send', 'label': label, 'utf8_size': len(data),
               'dedupe_key': 'reveal:' + step['op']}
    data = None
    if type(step.get('reply_to')) is int:
        request['reply_to'] = step['reply_to']
    try:
        dispatch('relay:secret.send')       # from here a lost answer is unknown: the message may have arrived
        try:
            reply = (control or relay.control)(request, fds=[fd])
        except (OSError, ValueError):
            reply = None
    finally:
        os.close(fd)
    if isinstance(reply, dict) and reply.get('ok') is True:
        native = {'sent_to': 'owner Telegram DM', 'message_id': reply.get('message_id'), 'binding': alias + '/' + name,
                  'exact': reply.get('exact') is True or reply.get('deduped') is True, **native_extra}
        return {'verdict': binding + ' sent to your Telegram DM', 'native': native, 'data': native}
    if isinstance(reply, dict) and reply.get('sent') is False:
        error = str(reply.get('error') or 'refused')
        code = 'too_long' if error.startswith('too_long') else 'relay'
        raise StepError(code, ('The value is too long for one Telegram message; nothing was sent.' if code == 'too_long'
                               else 'Telegram did not show it exactly or refused it (' + error[:160] + '); nothing '
                               'usable was sent.'), definite=True)
    raise StepError('relay', 'The relay did not confirm the message; the value may not have arrived.')


# ---------- the Password Manager rows (root steps, clients of the secrets broker) ----------
#
# Each row sends ce_pm_api requests to the root secrets broker, which classifies this step from the kernel as
# principal `hermes` (a CE GOVERNED ROOT STEP) and is the only process that opens the store or reaches the
# Password Manager project. Nothing here takes its lock or journal. A value enters a step only as an ephemeral
# input or the owner's Telegram reply (a sealed memory file on stdin) and leaves it only as an ephemeral output
# (EPHEMERAL, printed on the waiting caller's pipe) or to the relay (secrets.reveal); results and verdicts hold
# metadata, ids and counts.

#: How long CE waits for the owner's password reply in Telegram.
INPUT_EXPIRY_S = 600
FIELD_WORDS = {'PASSWORD': 'password', 'TOTP_SEED': 'TOTP seed'}
#: Refusal codes after which a write may have taken effect (an Infisical write without a valid answer, a readback
#: that differed): CE never repeats it, and the operation stays unknown until it is checked. Every other code is
#: the broker refusing before it wrote anything.
UNCERTAIN = frozenset({'unknown_outcome', 'readback_mismatch'})
#: Keys that carry a value in a broker answer. A step takes the one it hands over (pm.get's value, pm.propose's
#: old and new) and drops every other before anything is stored: a second line behind the broker's own rule that
#: metadata answers never hold one, and before CE's redaction.
VALUE_KEYS = frozenset({'value', 'value_b64', 'note', 'notes', 'note_b64', 'old_b64', 'new_b64', 'seed', 'csv_b64'})
#: The pm.tree answer a row keeps.
TREE_KEYS = ('source', 'fetched_at', 'complete', 'partial_reasons', 'adoption', 'accounts', 'proposals',
             'removed_count', 'backup', 'unresolved_writes', 'base', 'foreign_keys', 'foreign_folders')
#: pm.import's answer as a row keeps it: counts and refused rows by number and reason, never a parsed row or note.
IMPORT_KEYS = ('mode', 'reading', 'records', 'counts', 'applied')
#: pm.write's answer as a row keeps it (never a value).
WRITE_KEYS = ('action', 'account', 'account_id', 'revision', 'entry', 'default', 'changed', 'verified', 'sync')
#: Words for the refusals Hermes most needs to act on; the rest are ce_secrets.MESSAGES (the CLI's).
WORDS = {'confirmation_required': 'Only the owner changes a Default directly. Nothing was written. Propose it with '
                                  'secrets.pm.default.propose. Keep both passwords out of agent chat. Report the '
                                  'account, proposal ID and actual confirmation channels, then wait for the owner '
                                  'with secrets.pm.proposal. OS shows the passwords on the private UI\'s '
                                  'Passwords page and in its own Telegram message when delivered.'}
#: A bulk sync starts no new account after this long, so it reports instead of meeting its unit's limit.
SYNC_BUDGET_S = 700
#: How often a waiting secrets.pm.proposal asks again.
PROPOSAL_POLL_S = 3
OLD_LABEL, NEW_LABEL = 'old (current Default)', 'new (proposed Default)'


def _clean(answer):
    """A broker answer without any value-carrying key, at any depth (VALUE_KEYS)."""
    if isinstance(answer, dict):
        return {k: _clean(v) for k, v in answer.items() if k not in VALUE_KEYS}
    if isinstance(answer, list):
        return [_clean(v) for v in answer]
    return answer


def _alias(step) -> str:
    return step['args'].get('alias', 'password-manager')


def _ref(account) -> str:
    """An account as the broker takes it: an id, or a path with its closing slash."""
    return account + '/' if account.startswith('/') and not account.endswith('/') else account


def _pm(step, operation, *, call=None, write=False, **fields) -> dict:
    """One pm.* request to the secrets broker from this root step (principal hermes), labelled with the
    operation for the audit. A refusal is a StepError with the broker's code and fixed words; a read changes
    nothing whatever happens. A write that may have been applied (a lost answer, an UNCERTAIN code) is unknown,
    and CE never repeats it."""
    import ce_pm_api as api
    import ce_secrets as s
    from ce_admin_exec import StepError, dispatch
    request = {'operation': operation, **fields, 'label': step['op']}
    fields = None
    if write:
        dispatch('broker:' + operation)       # from here a lost answer may have changed the store
    try:
        answer = (call or api.call)(request)
    except s.Coded as e:
        code, definite = e.code, not write or e.code not in UNCERTAIN
    except (FileNotFoundError, ConnectionRefusedError, PermissionError):
        code, definite = 'unavailable', True    # never connected: nothing was sent
    except (s.Refusal, OSError, ValueError):
        code, definite = 'unavailable', not write
    else:
        request = None
        if not isinstance(answer, dict):
            raise StepError('malformed', 'The broker answered ' + operation + ' with no result.', definite=not write)
        return answer
    request = None
    if not definite:
        raise StepError('unknown', 'The broker\'s answer to ' + operation + ' was lost or uncertain (' + code + '), '
                        'so the change may have been made; OS does not repeat it. Check with secrets.pm.show or '
                        'secrets.pm.audit, then settle it with admin_resolve.')
    raise StepError(code, WORDS.get(code) or s.MESSAGES.get(code) or code, definite=True)


def _write_native(result, **extra) -> dict:
    native = {k: result.get(k) for k in WRITE_KEYS if k in result}
    return dict(_clean(native), **extra)


def pm_tree(step, *, open_=None, call=None) -> dict:
    """secrets.pm.tree: the accounts of one partition, without values or notes, so Hermes can say which account
    the owner means ("my GitHub j3w1 account" is /personal/github/j3w1/)."""
    alias = _alias(step)
    tree = _clean(_pm(step, 'pm.tree', call=call, alias=alias))
    data = {'alias': alias, **{k: tree[k] for k in TREE_KEYS if k in tree}}
    accounts = data.get('accounts') if isinstance(data.get('accounts'), list) else []
    complete = tree.get('complete') is not False
    verdict = str(len(accounts)) + ' accounts in ' + alias + ('' if complete else ' (partial)')
    return {'verdict': verdict, 'data': data, 'native': {'alias': alias, 'accounts': len(accounts), 'complete': complete}}


def pm_search(step, *, open_=None, call=None) -> dict:
    """secrets.pm.search: label, site, origins, username, path and notes (notes are searched, never returned)."""
    alias = _alias(step)
    found = _clean(_pm(step, 'pm.search', call=call, alias=alias, query=step['args']['query']))
    accounts = found.get('accounts') if isinstance(found.get('accounts'), list) else []
    data = {'alias': alias, 'accounts': accounts, 'matched': found.get('matched') or {}}
    return {'verdict': str(len(accounts)) + ' accounts match in ' + alias, 'data': data,
            'native': {'alias': alias, 'matches': len(accounts)}}


def _view(tree, ref):
    return next((a for a in tree.get('accounts') or () if isinstance(a, dict) and ref in (a.get('id'), a.get('path'))),
                None)


def pm_show(step, *, open_=None, call=None) -> dict:
    """secrets.pm.show: one account's view (its history entries and which is the Default, sync state, last use), its
    pending proposal and its last 20 audit entries; never a value or a note."""
    from ce_admin_exec import StepError
    alias, ref = _alias(step), _ref(step['args']['account'])
    tree = _clean(_pm(step, 'pm.tree', call=call, alias=alias))
    view = _view(tree, ref)
    if view is None:
        raise StepError('absent', 'No account ' + ref + ' in ' + alias + '.', definite=True)
    proposals = [p for p in tree.get('proposals') or () if isinstance(p, dict)
                 and (p.get('account') or {}).get('id') == view.get('id')]
    audit = _clean(_pm(step, 'pm.audit', call=call, alias=alias, account=view.get('id'), limit=20))
    data = {'alias': alias, 'account': view, 'proposals': proposals, 'recent': audit.get('entries') or []}
    native = {'alias': alias, 'account': view.get('path'), 'id': view.get('id'),
              'entries': len(view.get('history') or ()), 'default': view.get('default')}
    return {'verdict': str(view.get('path')) + ' in ' + alias + ': ' + str(native['entries']) + ' password entries'
                       + (', a Default change pending' if proposals else ''), 'data': data, 'native': native}


def pm_value(step, *, open_=None, call=None) -> dict:
    """secrets.pm.value: one value into Hermes's own context (OD4), through pm.get. It leaves only as this step's
    ephemeral output; the result says what was read, never the value."""
    from ce_admin_exec import EPHEMERAL, StepError
    args, alias = step['args'], _alias(step)
    fields = {'alias': alias, 'account': _ref(args['account']), 'field': args['field']}
    if args.get('entry'):
        fields['entry'] = args['entry']
    answer = _pm(step, 'pm.get', call=call, **fields)
    value = answer.get('value')
    native = _clean({k: answer.get(k) for k in ('account_id', 'field', 'entry', 'default')})
    answer = None
    if not isinstance(value, str):
        value = None
        raise StepError('malformed', 'The broker returned no value; nothing was read.', definite=True)
    handed = {'value': value}
    value = None
    native.update(alias=alias, account=fields['account'])
    which = ('the Default' if native.get('default') else 'history entry ' + str(native.get('entry'))) \
        if args['field'] == 'PASSWORD' else args['field']
    return {'verdict': args['field'] + ' of ' + fields['account'] + ' (' + which + ') read; returned once, not kept',
            'native': native, 'data': native, EPHEMERAL: handed}


def read_input(fd=0, limit=4096) -> str:
    """The owner's protected input from a sealed memory file on stdin: exactly its UTF-8 text."""
    import ce_telegram_relay as relay
    from ce_admin_exec import StepError
    text = None
    try:
        size = os.fstat(fd).st_size
        text = relay.sealed_bytes(fd, size, limit).decode('utf-8')
    except (relay._Bad, OSError, UnicodeDecodeError):
        text = None
    if text is None:
        # Raised after the except: a UnicodeDecodeError holds the owner's bytes, and `from None` only hides an
        # exception's __context__ from display, it does not drop it.
        raise StepError('input', 'The answer was not a sealed UTF-8 text within the input limit; nothing was saved.',
                        definite=True)
    return text


def _ephemeral(stdin, name, limit) -> str:
    """One named ephemeral input from the sealed memory file on stdin, checked as an exact value."""
    import ce_pm_api as api
    from ce_admin_exec import StepError, ephemeral_input
    given = ephemeral_input(stdin)
    value = given.get(name)
    given = None
    try:
        return api.checked_text(value, limit)
    except ValueError:
        value = None
    raise StepError('input', 'The ephemeral ' + name + ' is missing or is not a value OS stores; nothing was '
                    'changed.', definite=True)


def _save(step, alias, account, field, value, *, call=None, acknowledge=False) -> dict:
    """A password or TOTP seed into the store. TOTP_SEED replaces the seed. A password becomes the Default only
    when the account holds none (its first password is not a Default change); otherwise the broker answers
    confirmation_required and the value joins the history instead, never as the Default (OD14)."""
    import ce_pm_api as api
    from ce_admin_exec import StepError
    try:
        value_b64 = api.to_b64(api.checked_text(value, api.MAX_PASSWORD))
    except ValueError:
        value_b64 = None
    value = None
    if value_b64 is None:
        raise StepError('refused', 'The value is not nonempty UTF-8 text without NUL within 4096 bytes; nothing was '
                        'saved.', definite=True)
    account = _ref(account)
    extra = {'acknowledge_unknown': True} if acknowledge else {}
    try:
        try:
            result = _pm(step, 'pm.write', call=call, write=True, alias=alias, action='set', account=account,
                         field=field, value_b64=value_b64, **extra)
        except StepError as e:
            if field != 'PASSWORD' or e.code != 'confirmation_required':
                raise
            result = _pm(step, 'pm.write', call=call, write=True, alias=alias, action='add_entry', account=account,
                         value_b64=value_b64)
    finally:
        value_b64 = None
    native = _write_native(result, field=field)
    path = str(result.get('account') or account)
    if field == 'TOTP_SEED':
        verdict = 'TOTP seed saved for ' + path
    elif native.get('action') == 'add_entry' or result.get('action') == 'add_entry':
        verdict = ('password added to ' + path + ' as history entry ' + str(native.get('entry')) + '; the Default is '
                   'unchanged (secrets.pm.default.propose makes it the Default, with the owner\'s confirmation)')
    else:
        verdict = 'password saved for ' + path + ' as its Default (its first password)'
    return {'verdict': verdict, 'native': native, 'data': native}


def pm_password(step, *, open_=None, stdin=0, call=None) -> dict:
    """secrets.pm.password: the owner's Telegram reply, read from stdin (a sealed memory file admission passed
    on), saved through the broker (_save). The value never leaves this process except to the broker."""
    args = step['args']
    value = read_input(stdin)
    try:
        return _save(step, args['alias'], args['account'], args.get('field', 'PASSWORD'), value, call=call,
                     acknowledge=bool(args.get('acknowledge_unknown')))
    finally:
        value = None


def pm_entry_add(step, *, open_=None, stdin=0, call=None) -> dict:
    """secrets.pm.entry.add: a password the owner gave Hermes, as this step's ephemeral input (_save)."""
    import ce_pm_api as api
    args = step['args']
    value = _ephemeral(stdin, 'value', api.MAX_PASSWORD)
    try:
        return _save(step, args['alias'], args['account'], 'PASSWORD', value, call=call)
    finally:
        value = None


def _write(step, action, *, call=None, account=None, words=None, **fields) -> dict:
    """One pm.write (any action but set) and its result without values; `words` rewords a refusal code."""
    from ce_admin_exec import StepError
    args = step['args']
    try:
        return _pm(step, 'pm.write', call=call, write=True, alias=args['alias'], action=action,
                   account=_ref(account or args['account']), **fields)
    except StepError as e:
        if e.definite and (words or {}).get(e.code):
            raise StepError(e.code, words[e.code], definite=True) from None
        raise


def pm_entry_remove(step, *, open_=None, call=None) -> dict:
    """secrets.pm.entry.remove: a non-Default history entry to the removed items (restorable for 30 days)."""
    entry = step['args']['entry']
    result = _write(step, 'remove_entry', call=call, entry=entry, words={'confirmation_required': (
        'That entry is the Default: removing it is a Default change. Propose it with secrets.pm.default.propose '
        'kind remove_default (with a successor while other entries remain); nothing was removed.')})
    native = _write_native(result, entry=entry)
    return {'verdict': 'history entry ' + entry + ' removed from ' + str(result.get('account') or step['args']['account'])
                       + '; restorable for 30 days (secrets.pm.removed, secrets.pm.restore)',
            'native': native, 'data': native}


def pm_restore(step, *, open_=None, call=None) -> dict:
    """secrets.pm.restore: a removed account (with its own Default) or entry (as a history entry, never the
    Default), found in pm.removed for the account it belongs to."""
    from ce_admin_exec import StepError
    args = step['args']
    removed = _clean(_pm(step, 'pm.removed', call=call, alias=args['alias']))
    item = next((i for i in removed.get('items') or () if isinstance(i, dict) and i.get('item') == args['item']), None)
    account = (item or {}).get('account') or {}
    if not isinstance(account.get('id'), str):
        raise StepError('absent', 'No removed item ' + args['item'] + ' in ' + args['alias'] + ' (restored already, '
                        'or purged after 30 days).', definite=True)
    result = _write(step, 'restore', call=call, account=account['id'], item=args['item'])
    native = _write_native(result, item=args['item'], kind=item.get('kind'))
    return {'verdict': ('account ' if item.get('kind') == 'account' else 'history entry ') + 'restored to '
                       + str(result.get('account') or account.get('path') or account['id']),
            'native': native, 'data': native}


def pm_move(step, *, open_=None, call=None) -> dict:
    """secrets.pm.account.move: a new path; a marked account's Infisical copy follows (its sync result)."""
    to = _ref(step['args']['to'])
    result = _write(step, 'move_account', call=call, to=to)
    native = _write_native(result, to=to)
    return {'verdict': 'moved to ' + to + ('' if not result.get('sync') else '; sync '
                                           + str((result.get('sync') or {}).get('outcome'))),
            'native': native, 'data': native}


def pm_note(step, *, open_=None, stdin=0, call=None) -> dict:
    """secrets.pm.note: the whole note from this step's ephemeral input, or none (clear). Never recorded."""
    import ce_pm_api as api
    args = step['args']
    note_b64 = None
    if not args.get('clear'):
        note = _ephemeral(stdin, 'note', api.MAX_NOTE)
        note_b64 = api.to_b64(note)
        note = None
    try:
        result = _write(step, 'note', call=call, note_b64=note_b64)
    finally:
        note_b64 = None
    native = _write_native(result, cleared=bool(args.get('clear')))
    return {'verdict': ('note cleared for ' if args.get('clear') else 'note set for ')
                       + str(result.get('account') or args['account']), 'native': native, 'data': native}


def pm_propose(step, *, open_=None, stdin=0, call=None) -> dict:
    """Submit pm.propose for the owner to confirm through the proposal's actual channels (R4, OD14).

    OS shows the old and new passwords on the private UI's Passwords page and in its own Telegram message
    when delivered. The caller receives labelled values only in ephemeral output and keeps both passwords out of
    agent chat. Report the account, proposal ID and actual confirmation channels, then follow with
    secrets.pm.proposal. The stored result keeps the proposal without values.
    """
    import ce_pm_api as api
    from ce_admin_exec import EPHEMERAL
    from ce_pm_cli import channels_text
    args = step['args']
    fields = {'alias': args['alias'], 'account': _ref(args['account']), 'kind': args['kind']}
    for key in ('entry', 'successor'):
        if args.get(key):
            fields[key] = args[key]
    if args['kind'] == 'add_default':
        value = _ephemeral(stdin, 'value', api.MAX_PASSWORD)
        fields['value_b64'] = api.to_b64(value)
        value = None
    try:
        answer = _pm(step, 'pm.propose', call=call, write=True, **fields)
    finally:
        fields.pop('value_b64', None)
    handed = {}
    for key, label in (('old', OLD_LABEL), ('new', NEW_LABEL)):
        text = answer.get(key + '_b64')
        try:
            value = None if text is None else api.from_b64(text)
        except ValueError:
            value = None
        handed[key] = {'label': label, 'value': value}
        value = None
    kept = _clean({k: answer.get(k) for k in ('proposal', 'account', 'old_entry', 'new_entry', 'telegram')})
    answer = None
    proposal = kept.get('proposal') or {}
    account = kept.get('account') or {}
    native = {'proposal': proposal.get('id'), 'state': proposal.get('state'), 'expires_at': proposal.get('expires_at'),
              'kind': args['kind'], 'account': account.get('path') or fields['account'],
              'old_entry': kept.get('old_entry'), 'new_entry': kept.get('new_entry'),
              'channels': list(proposal.get('channels') or ['telegram'])}
    verdict = ('Default change proposed for ' + str(native['account']) + ': OS asked the owner in '
               + channels_text(proposal) + ' (until '
               + str(native['expires_at']) + '). The ephemeral output contains the passwords labelled old and new. '
               'Keep both passwords out of agent chat. Report the account, proposal ID and confirmation channel, '
               'then wait with secrets.pm.proposal.')
    if native['channels'] == ['ui']:
        verdict += ' Open the Passwords page in the private UI to confirm or decline.'
    return {'verdict': verdict, 'native': native, 'data': kept, EPHEMERAL: handed}


def pm_proposal(step, *, open_=None, call=None, sleep=None, clock=None) -> dict:
    """secrets.pm.proposal: one proposal's state, asked again every PROPOSAL_POLL_S while it is pending, for at
    most wait_seconds."""
    import time
    sleep, clock = sleep or time.sleep, clock or time.monotonic
    args, alias = step['args'], _alias(step)
    deadline = clock() + int(args.get('wait_seconds') or 0)
    while True:
        view = _clean(_pm(step, 'pm.proposal', call=call, alias=alias, proposal=args['proposal']))
        left = deadline - clock()
        if view.get('state') != 'pending' or left <= 0:
            break
        sleep(min(PROPOSAL_POLL_S, left))
    native = {'proposal': args['proposal'], 'state': view.get('state'), 'decided': view.get('decided'),
              'applied': view.get('applied'), 'sync': view.get('sync')}
    return {'verdict': 'proposal ' + args['proposal'] + ' is ' + str(view.get('state')), 'native': _clean(native),
            'data': view}


def pm_sync(step, *, open_=None, call=None, clock=None) -> dict:
    """secrets.pm.sync: pm.resolve for the names, then one pm.sync per account found (R7). One account's failure
    neither stops nor undoes another; each gets its own result (an R6 outcome, or the refusal), and a name that
    is ambiguous or matches nothing is reported with its candidates."""
    import time
    import ce_pm_api as api
    from ce_admin_exec import StepError
    clock = clock or time.monotonic
    args = step['args']
    resolving = {'alias': args['alias'], 'names': list(args['names'])}
    if args.get('all'):
        resolving['all'] = True
    resolution = [r for r in (_clean(_pm(step, 'pm.resolve', call=call, **resolving)).get('resolution') or ())
                  if isinstance(r, dict)]
    accounts, seen = [], set()
    for row in resolution:
        for account in (row.get('accounts') or ()) if row.get('status') == 'ok' else ():
            if isinstance(account, dict) and isinstance(account.get('id'), str) and account['id'] not in seen:
                seen.add(account['id'])
                accounts.append(account)
    results, started = [], clock()
    for account in accounts:
        where = {'account': account['id'], 'path': account.get('path')}
        if clock() - started > SYNC_BUDGET_S:
            results.append(dict(where, outcome='not_attempted', code='time'))
            continue
        try:
            got = _clean(_pm(step, 'pm.sync', call=call, write=True, alias=args['alias'], account=account['id'],
                             action=args['action']))
        except StepError as e:
            outcome = (e.code if e.code in api.SYNC_OUTCOMES else 'refused') if e.definite else 'unknown'
            results.append(dict(where, outcome=outcome, code=e.code, message=str(e)[:200]))
            continue
        results.append(dict(got, **{k: v for k, v in where.items() if not got.get(k)}))
    counts = {}
    for row in results:
        counts[str(row.get('outcome'))] = counts.get(str(row.get('outcome')), 0) + 1
    names = {status: [r.get('name') for r in resolution if r.get('status') == status]
             for status in ('ambiguous', 'not_found')}
    words = [str(len(results)) + ' account' + ('' if len(results) == 1 else 's')
             + (' (' + ', '.join(str(n) + ' ' + k for k, n in sorted(counts.items())) + ')' if counts else '')]
    words += [status.replace('_', ' ') + ': ' + ', '.join(map(str, found)) for status, found in names.items() if found]
    data = {'action': args['action'], 'resolution': resolution, 'results': results, 'counts': counts}
    return {'verdict': 'sync ' + args['action'] + ': ' + '; '.join(words),
            'native': {'action': args['action'], 'counts': counts, **{k: v for k, v in names.items() if v}},
            'data': data}


def pm_import(step, *, open_=None, stdin=0, call=None, read=None) -> dict:
    """secrets.pm.import: the CSV file read as the owner (read_as_owner, as owner.file.send reads one), then
    pm.import. preview counts it and hands the file's digest back only as the ephemeral output; apply takes that
    digest as its ephemeral input, so it applies exactly the previewed file, all or nothing, and no record holds
    anything derived from the file."""
    import base64
    import hashlib
    import hmac
    import re as re_
    import ce_pm_api as api
    from ce_admin_exec import EPHEMERAL, StepError, ephemeral_input
    args = step['args']
    data = (read or read_as_owner)(args['path'], nothing='nothing was imported')
    if len(data) > api.MAX_CSV:
        data = None
        raise StepError('too_large', api.MESSAGES['too_large'], definite=True)
    fields = {'alias': args['alias'], 'mode': args['mode'], 'csv_b64': base64.b64encode(data).decode('ascii')}
    if args['mode'] == 'apply':
        digest = ephemeral_input(stdin).get('preview_sha256')
        if not isinstance(digest, str) or not re_.fullmatch(r'[0-9a-f]{64}', digest):
            data = fields = None
            raise StepError('input', 'apply needs the preview\'s csv_sha256 in ephemeral.preview_sha256; nothing was '
                            'imported.', definite=True)
        # As the CLI does: a file that changed since its preview is refused here, by its own word, before anything is
        # sent (the broker refuses it too, but only as refused).
        if not hmac.compare_digest(hashlib.sha256(data).hexdigest(), digest):
            data = fields = None
            raise StepError('conflict', 'The file changed since its preview (its sha256 differs); nothing was '
                            'imported. Preview it again.', definite=True)
        fields['preview_sha256'] = digest
    data = None
    try:
        answer = _pm(step, 'pm.import', call=call, write=args['mode'] == 'apply', **fields)
    finally:
        fields = None
    digest = answer.get('csv_sha256')
    kept = _clean({k: answer[k] for k in IMPORT_KEYS if k in answer})
    kept['refused'] = [{k: r.get(k) for k in ('row', 'reason')} for r in answer.get('refused') or ()
                       if isinstance(r, dict)]
    answer = None
    counts = kept.get('counts') if isinstance(kept.get('counts'), dict) else {}
    summary = ', '.join(str(v) + ' ' + str(k).replace('_', ' ') for k, v in counts.items() if type(v) is int)
    out = {'verdict': args['mode'] + ' of ' + args['path'] + ': ' + (summary or 'done'),
           'native': {'mode': args['mode'], 'counts': counts}, 'data': kept}
    if args['mode'] == 'preview' and isinstance(digest, str):
        out[EPHEMERAL] = {'csv_sha256': digest}
    return out


def pm_audit(step, *, open_=None, call=None) -> dict:
    """secrets.pm.audit: newest first, without values (the broker never records one)."""
    args, alias = step['args'], _alias(step)
    fields = {'alias': alias, **({'account': _ref(args['account'])} if args.get('account') else {}),
              **({'limit': args['limit']} if args.get('limit') else {})}
    entries = _clean(_pm(step, 'pm.audit', call=call, **fields)).get('entries') or []
    return {'verdict': str(len(entries)) + ' audit entries in ' + alias, 'data': {'alias': alias, 'entries': entries},
            'native': {'alias': alias, 'entries': len(entries)}}


def pm_removed(step, *, open_=None, call=None) -> dict:
    """secrets.pm.removed: what can still be restored, and when each item is purged."""
    alias = _alias(step)
    items = _clean(_pm(step, 'pm.removed', call=call, alias=alias)).get('items') or []
    return {'verdict': str(len(items)) + ' removed items in ' + alias, 'data': {'alias': alias, 'items': items},
            'native': {'alias': alias, 'items': len(items)}}


def pm_cert_list(step, *, open_=None, call=None) -> dict:
    """secrets.pm.cert.list: each account's private-host certificate exceptions, from pm.tree (no values)."""
    from ce_admin_exec import StepError
    args, alias = step['args'], _alias(step)
    accounts = [a for a in _clean(_pm(step, 'pm.tree', call=call, alias=alias)).get('accounts') or ()
                if isinstance(a, dict)]
    if args.get('account'):
        ref = _ref(args['account'])
        accounts = [a for a in accounts if ref in (a.get('id'), a.get('path'))]
        if not accounts:
            raise StepError('absent', 'No account ' + args['account'] + ' in ' + alias + '.', definite=True)
    rows = [{'account': {k: a.get(k) for k in ('id', 'path', 'label')},
             **{k: e.get(k) for k in ('host', 'sha256', 'error', 'accepted_by', 'accepted_at')}}
            for a in accounts for e in a.get('cert_exceptions') or () if isinstance(e, dict)]
    return {'verdict': str(len(rows)) + ' certificate exceptions in ' + alias,
            'data': {'alias': alias, 'exceptions': rows}, 'native': {'alias': alias, 'exceptions': len(rows)}}


def pm_cert_revoke(step, *, open_=None, call=None) -> dict:
    """secrets.pm.cert.revoke: every exception of one host on one account (pm.cert revoke); not a Default change."""
    args = step['args']
    host = args['host'][1:-1] if args['host'].startswith('[') and args['host'].endswith(']') else args['host']
    result = _pm(step, 'pm.cert', call=call, write=True, alias=args['alias'], account=_ref(args['account']),
                 action='revoke', host=host)
    native = {'host': host, 'removed': result.get('removed'), 'exceptions': result.get('exceptions')}
    return {'verdict': 'revoked ' + str(result.get('removed')) + ' certificate exception(s) for ' + host + ' on '
                       + str(result.get('account') or args['account']),
            'native': native, 'data': native}


def pm_account(step, *, open_=None, call=None) -> dict:
    """secrets.pm.account.add / .edit / .remove and secrets.pm.field.remove: metadata and recoverable removals, no
    values, through pm.write."""
    args = dict(step['args'])
    args.pop('alias')
    args.pop('account')
    cid = step['capability']
    record = {k: v for k, v in args.items() if k not in ('clear', 'field')}
    if cid == 'secrets.pm.account.add':
        action, fields = 'add_account', {'record': record}
    elif cid == 'secrets.pm.account.edit':
        action, fields = 'meta', {'changes': dict(record, **{k: None for k in args.get('clear') or ()})}
    elif cid == 'secrets.pm.field.remove':
        action, fields = 'remove_field', {'field': args['field']}
    else:
        action, fields = 'remove_account', {}
    result = _write(step, action, call=call, words={'confirmation_required': (
        'The password is the account\'s Default: removing it is a Default change. Propose it with '
        'secrets.pm.default.propose kind remove_default (with a successor while other entries remain); nothing was '
        'removed.')}, **fields)
    native = _write_native(result)
    return {'verdict': action.replace('_', ' ') + ' done for ' + str(result.get('account') or step['args']['account']),
            'native': native, 'data': native}



# ---------- ordinary-domain rows (root steps, broker principal hermes) ----------

def _vault(step, operation, *, call=None, write=False, **fields):
    """One contract request. Diagnostics are fixed words; a lost write is unknown, never replayed."""
    import ce_vault_api as api
    import ce_secrets as secrets
    from ce_admin_exec import StepError, dispatch
    request = {'operation': operation, **fields, 'label': step['op']}
    fields = None
    if write:
        dispatch('broker:' + operation)
    try:
        answer = (call or api.call)(request)
    except secrets.Coded as e:
        code, definite = e.code, not write or e.code not in UNCERTAIN
    except (FileNotFoundError, ConnectionRefusedError, PermissionError):
        code, definite = 'unavailable', True
    except (secrets.Refusal, OSError, ValueError):
        code, definite = 'unavailable', not write
    else:
        request = None
        if isinstance(answer, dict):
            return _clean(answer)
        raise StepError('malformed', 'The broker returned no vault result.', definite=not write)
    request = None
    if not definite:
        raise StepError('unknown', 'The vault change may have been made (' + code + '). OS never repeats it. '
                        'Inspect secrets.tree and secrets.recovery, settle admin_resolve, then explicitly '
                        'acknowledge_unknown on a new write.')
    raise StepError(code, api.MESSAGES.get(code) or 'The vault request was refused.', definite=True)


def vault_row(step, *, open_=None, call=None):
    """Metadata-only reads and the value-free delete/restore writes; return the broker answer intact."""
    operation = 'vault.' + step['capability'].removeprefix('secrets.')
    answer = _vault(step, operation, call=call, write=operation in ('vault.delete', 'vault.restore'), **step['args'])
    verdict = operation + ' completed'
    if operation == 'vault.tree' and answer.get('complete') is False:
        verdict += ' (partial; inspect the reasons)'
    if operation == 'vault.delete':
        verdict += '; recoverable for 30 days; no provider revocation or removal of copies elsewhere'
    if operation == 'vault.restore':
        verdict += '; no alias or runtime admission changed'
    return {'verdict': verdict, 'data': answer, 'native': answer}


def vault_input(step, *, open_=None, stdin=0, call=None):
    """Only the protected owner reply reaches value_b64; the pinned prompt target cannot drift."""
    import ce_vault_api as api
    from ce_admin_exec import StepError
    args = step['args']
    target = _input_target(step)
    value = read_input(stdin, limit=api.MAX_VALUE)
    try:
        try:
            value_b64 = api.to_b64(value)
            api.value_from_b64(value_b64)
        except ValueError:
            value_b64 = None
        value = None
        if value_b64 is None:
            raise StepError('input', 'The value is not nonempty UTF-8 without NUL within 64 KiB; nothing was saved.',
                            definite=True)
        fields = {k: args[k] for k in ('expected_version', 'create_folders', 'acknowledge_unknown') if k in args}
        answer = _vault(step, 'vault.' + args['op'], call=call, write=True, target=target,
                        value_b64=value_b64, **fields)
    finally:
        value = value_b64 = None
    return {'verdict': args['op'] + ' completed for ' + target + '; no alias or runtime admission changed',
            'data': answer, 'native': answer}


def vault_input_plan(step, *, open_=None, call=None):
    fields = {k: v for k, v in step['args'].items() if k != 'acknowledge_unknown'}
    answer = _vault(step, 'vault.plan', call=call, **fields)
    return {'verdict': 'ordinary input target inspected', 'data': answer, 'native': answer}


def _input_target(step, store=None):
    """Read the immutable prompt binding from the root-owned operation, never from a client field."""
    import ce_admin_store as st
    import ce_vault_api as api
    from ce_admin_exec import StepError
    try:
        op = (store or st.Store()).read(step['op'])
        target = op['input']['target']
        api.parse_target(target)
        if op['capability'] == 'secrets.input' and op['args'] == step['args']:
            return target
    except (OSError, ValueError, KeyError, st.StoreError):
        pass
    raise StepError('input', 'The input has no exact target binding; nothing was saved.', definite=True)


def launch_input(admin, op, cap) -> dict:
    """LAUNCH for secrets.pm.password and secrets.input: ask the owner in Telegram for the value, then wait for the reply. The
    operation runs (status "waiting") until the relay hands the reply to admission, which starts the step; it
    fails, with nothing written, when the owner cancels, it expires or administration stops."""
    import ce_admin_store as st
    args = op['args']
    ordinary = cap.id == 'secrets.input'
    target = None
    if ordinary:
        import ce_vault_api as api
        reply = admin.launch_step(op, cap, kind='target')
        op = admin.store.read(op['id'])
        if op['state'] != 'running':
            return reply
        result = reply.get('result') or {}
        plan = result.get('data') or {}
        target = plan.get('target')
        try:
            api.parse_target(target)
        except api.TargetError:
            target = None
        acknowledged = plan.get('code') == 'unresolved_unknown' and args.get('acknowledge_unknown') is True
        if (result.get('ok') is not True or target is None or plan.get('allowed') is not True
                or (plan.get('code') is not None and not acknowledged)):
            def fail_vault(o):
                msg = 'The vault plan refused the input request; nothing was saved'
                code = str(plan.get('code') or result.get('code') or 'vault_plan_refused').strip() or 'vault_plan_refused'
                o.update(state='failed', verdict=msg)
                st.record_failure(o, code, msg, verdict=msg)
            op = admin.store.update(op['id'], fail_vault)
            return {'op': admin.view(op), 'run': 'failed', 'result': result}

    # A target lookup may block. Refresh the caller/source after it, then use
    # only protected records while claiming the existing input under its lock.
    admin.effect_binding(admin.store.read(op['id']), cap, replan=True)
    def begin(o):
        admin.effect_binding(o, cap, locked=True)
        if o['state'] not in ('planned', 'running') or o.get('input') or any(
                not step.get('kind') for step in o.get('steps') or ()):
            raise st.StoreError(o['id'] + ' already asked for its input.')
        if o['state'] == 'planned':
            o['state'] = 'starting'
        # The relay closes the prompt and tells the owner the outcome; no second completion notice follows.
        o['notices'] = 0
        o['input'] = {'request_id': o['id'], 'state': 'requesting', 'expires_at': int(admin.wall()) + INPUT_EXPIRY_S,
                      **({'target': target} if ordinary else {})}
    admin.store.update(op['id'], begin)
    op = admin.store.update(op['id'], lambda o: o.update(state='running') if o['state'] == 'starting' else None)
    request = {'v': 1, 'op': 'input.request', 'request_id': op['id'], 'expires_in_s': INPUT_EXPIRY_S,
               'field_label': 'value' if ordinary else FIELD_WORDS[args.get('field', 'PASSWORD')],
               'account_label': target if ordinary else args['account'],
               'service_label': args['op'] if ordinary else args['account'].strip('/').split('/')[1],
               **({'vault_op': args['op']} if ordinary else {})}
    source = op.get('source') or {}
    if source.get('kind') == 'telegram' and type(source.get('message_id')) is int:
        request['reply_to'] = source['message_id']
    try:
        reply = admin.relay(request)
    except (OSError, ValueError):
        reply = None
    if isinstance(reply, dict) and reply.get('ok') is True and type(reply.get('message_id')) is int:
        def waiting(o):
            if (o.get('input') or {}).get('state') == 'requesting':
                o['input'].update(state='waiting', prompt=reply['message_id'])
        op = admin.store.update(op['id'], waiting)
        return {'op': admin.view(op), 'run': 'waiting-input', 'prompt_message_id': reply['message_id'],
                'note': 'OS asked the owner in Telegram for the ' + request['field_label'] + ': the owner replies to '
                        'that message, OS saves it and tells the owner. You never see it; do not ask for it.'}
    # Nothing can be written without the step, which needs the owner's reply: the outcome is definite.
    relay_detail = 'The relay did not send the request: ' + str((reply or {}).get('error') or 'no answer')[:200]
    op = admin.end_input(op, 'failed', 'OS could not ask the owner in Telegram; nothing was saved',
                         code='relay', message=relay_detail)
    return {'op': admin.view(op), 'run': 'failed', 'error': 'relay',
            'message': relay_detail}


def readback_input(op):
    """An unknown secrets.pm.password: never started its step (nothing written) or not provable here."""
    if not [s for s in op.get('steps') or () if not s.get('kind')]:
        return 'failed'
    return None


# ---------- owner.file.send (root step) ----------

def read_as_owner(path, *, run=None, nothing='nothing was sent') -> bytes:
    """The file's bytes, read by ce_delivery as the owner in as_owner's confinement (no sudo, ~/.ssh and
    /run/user hidden), so root never opens a path in the owner's home itself. `nothing` ends a refusal."""
    import subprocess
    import ce_delivery
    from ce_admin_exec import StepError
    from ce_core import INSTALLED, as_owner
    argv = as_owner([PYTHON, '-I', str(INSTALLED / 'lib/ce_delivery.py'), 'read', path])
    try:
        proc = (run or subprocess.run)(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=180)
    except (OSError, subprocess.TimeoutExpired):
        raise StepError('read', 'The file could not be read in time; ' + nothing + '.', definite=True) from None
    if proc.returncode == 3:
        try:
            reason = json.loads(proc.stderr.decode('utf-8', 'replace').strip().splitlines()[-1])['refused']
        except (ValueError, KeyError, IndexError, TypeError):
            reason = 'The file was refused.'
        raise StepError('refused', str(reason)[:300] + ' ' + nothing[:1].upper() + nothing[1:] + '.', definite=True)
    if proc.returncode != 0 or not 0 < len(proc.stdout) <= ce_delivery.MAX_BYTES:
        raise StepError('read', 'The file could not be read (exit ' + str(proc.returncode) + '); ' + nothing + '.',
                        definite=True)
    return proc.stdout


def deliver_document_bytes(data: bytes, raw_name: str, *, dedupe_key: str, caption: str | None = None,
                           reply_to: int | None = None, control=None, on_dispatch=None,
                           require_receipt: bool = False) -> dict:
    """Shared owner.file.send document delivery: scan for credentials, seal in memory, upload via relay."""
    import hashlib
    import html
    import ce_delivery
    import ce_telegram_relay as relay
    from ce_admin_exec import StepError
    if not isinstance(data, (bytes, bytearray)) or not 0 < len(data) <= ce_delivery.MAX_BYTES:
        raise StepError('size', 'The file is empty or exceeds the Telegram size limit; nothing was sent.', definite=True)
    data = bytes(data)
    findings = ce_delivery.secret_findings(data)
    if findings:
        where = [f for f in findings if f.startswith('line ')]
        kinds = sorted(set(f for f in findings if not f.startswith('line ')))
        raise StepError('credential', 'That file holds what looks like a credential (' + ', '.join(kinds)
                        + (', first at ' + where[0] if where else '') + '), so OS does not send it; nothing was sent. '
                        'Remove the value (or send a copy without it) and ask again.', definite=True)
    name = ce_delivery.filename(raw_name)
    digest = hashlib.sha256(data).hexdigest()
    request = {'v': 1, 'op': 'document.send', 'sha256': digest, 'size': len(data), 'filename': name,
               'dedupe_key': dedupe_key}
    if caption:
        request['caption_html'] = html.escape(caption)
    if type(reply_to) is int:
        request['reply_to'] = reply_to
    fd = ce_delivery.sealed(data)
    data = None
    try:
        if on_dispatch is not None:
            on_dispatch()
        try:
            reply = (control or relay.control)(request, timeout=relay.DOCUMENT_TIMEOUT + 30, fds=[fd])
        except (OSError, ValueError):
            reply = None
    finally:
        os.close(fd)
    if isinstance(reply, dict) and reply.get('ok') is True:
        mid = reply.get('message_id')
        r_name = reply.get('filename')
        r_sha = reply.get('sha256')
        r_size = reply.get('size')
        if require_receipt:
            if (type(mid) is not int or mid <= 0
                    or r_name != name or r_sha != digest or r_size != request['size']
                    or not isinstance(reply.get('file_unique_id'), str) or not reply['file_unique_id']
                    or type(reply.get('file_size')) is not int or reply['file_size'] != request['size']):
                raise StepError('relay', 'The relay returned an incomplete or mismatched attachment receipt; '
                                'check the DM before retrying.')
        return {'sent_to': 'owner Telegram DM', 'message_id': mid,
                'file_unique_id': reply.get('file_unique_id'), 'file_size': reply.get('file_size'),
                'filename': r_name if r_name is not None else name,
                'sha256': r_sha if r_sha is not None else digest,
                'size': r_size if r_size is not None else request['size']}
    if isinstance(reply, dict) and reply.get('sent') is False:
        raise StepError('relay', 'Telegram did not take the file: ' + str(reply.get('error'))[:200] + '. Nothing was sent.',
                        definite=True)
    raise StepError('relay', 'The relay did not confirm the upload; the file may have arrived. Check the DM before '
                    'sending it again.')


def send_file(step, *, open_=None, read=None, control=None) -> dict:
    """One of the owner's files to the owner's DM: read as the owner, scanned for credentials, sealed in
    memory and handed to the relay, which checks it and uploads it. Nothing is written to disk. Once the
    relay may have it, a lost answer is unknown and nothing resends it."""
    from ce_admin_exec import dispatch
    path = step['args']['path']
    data = (read or read_as_owner)(path)
    result = deliver_document_bytes(
        data, pathlib.PurePosixPath(path).name, dedupe_key='file:' + step['op'],
        caption=step['args'].get('caption'), reply_to=step.get('reply_to'), control=control,
        on_dispatch=lambda: dispatch('relay:document.send'),
    )
    native = {k: result[k] for k in ('sent_to', 'message_id', 'file_unique_id', 'file_size', 'filename', 'sha256')}
    return {'verdict': 'Attached: ' + native['filename'], 'native': native, 'data': native}


def launch_file(admin, op, cap) -> dict:
    """LAUNCH for owner.file.send: the root step, then a short wait, so an ordinary file answers with
    Telegram's receipt in the same reply instead of a detached operation to ask about."""
    reply = admin.launch_step(op, cap)
    return wait(admin, op['id'], reply['unit']) if reply.get('run') == 'detached' else reply


def main(argv) -> int:
    """`settle OP N` as root, from ExecStopPost; its isolated redaction child has no file output."""
    import ce_admin_store as st
    try:
        if len(argv) == 3 and argv[0] == 'redact-output' and argv[2].isdigit():
            import resource
            resource.setrlimit(resource.RLIMIT_AS, (OUTPUT_LOG_MEMORY, OUTPUT_LOG_MEMORY))
            clean, omitted = _redacted_output(pathlib.Path(argv[1]), int(argv[2]))
            sys.stdout.buffer.write(json.dumps({'omitted_bytes': omitted}).encode() + b'\n' + clean)
            return 0
        if len(argv) == 3 and argv[0] == 'settle' and st.OP_ID.fullmatch(argv[1]) and argv[2].isdigit():
            settle(argv[1], int(argv[2]))
            return 0
    except Exception as e:      # the record stays as it was; reconcile marks it unknown
        print('ce_admin_fam_owner ' + argv[0] + ': ' + type(e).__name__, file=sys.stderr)
        return 3 if isinstance(e, MemoryError) else 1
    print('usage: ce_admin_fam_owner.py settle OP N', file=sys.stderr)
    return 2


STEPS = {'secrets.reveal': (reveal, None), 'owner.file.send': (send_file, None), 'secrets.pm.tree': (pm_tree, None),
         'secrets.pm.search': (pm_search, None), 'secrets.pm.show': (pm_show, None),
         'secrets.pm.value': (pm_value, None), 'secrets.pm.password': (pm_password, None),
         'secrets.pm.entry.add': (pm_entry_add, None), 'secrets.pm.entry.remove': (pm_entry_remove, None),
         'secrets.pm.restore': (pm_restore, None), 'secrets.pm.account.move': (pm_move, None),
         'secrets.pm.note': (pm_note, None), 'secrets.pm.default.propose': (pm_propose, None),
         'secrets.pm.proposal': (pm_proposal, None), 'secrets.pm.sync': (pm_sync, None),
         'secrets.pm.import': (pm_import, None), 'secrets.pm.audit': (pm_audit, None),
         'secrets.pm.removed': (pm_removed, None), 'secrets.pm.account.add': (pm_account, None),
         'secrets.pm.account.edit': (pm_account, None), 'secrets.pm.account.remove': (pm_account, None),
         'secrets.pm.field.remove': (pm_account, None), 'secrets.pm.cert.list': (pm_cert_list, None),
         'secrets.pm.cert.revoke': (pm_cert_revoke, None),
         **{cid: (vault_row, None) for cid in ('secrets.tree', 'secrets.plan', 'secrets.delete',
                                              'secrets.recovery', 'secrets.restore')},
         'secrets.input': (vault_input, None), 'secrets.input:target': (vault_input_plan, None)}
PLANNERS = {'owner.exec': plan_exec}
NETWORK = {}
LAUNCH = {'owner.exec': launch, 'owner.file.send': launch_file,
          'secrets.pm.password': launch_input, 'secrets.input': launch_input}
FRONT = {}
READBACK = {'owner.exec': readback, 'secrets.pm.password': readback_input,
            'secrets.input': readback_input}

if __name__ == '__main__':
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    sys.exit(main(sys.argv[1:]))
