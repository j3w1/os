"""The executor side of one operation step: what runs inside a ce-govx or ce-govr unit.

The unit runs this as its own dynamic uid, with no home, no capabilities, no system bus and an
environment it did not inherit. Its instructions and credentials are files in the unit's private
credentials directory ($CREDENTIALS_DIRECTORY), put there by systemd from the credential service.
It performs exactly the capability its instructions name, with the inputs admission validated,
and writes one result to its private state directory, which the root settle step reads.

Rules every family follows:
- refuse to start unless every directory on sys.path is root-owned and not group/world-writable
  (no planted module can shadow CE's own code);
- never print, log or return a credential; errors are reduced to their type and a sanitized line;
- read back the native effect and return that, never the request, as the result.

The one exception is a row's ephemeral output (ce_admin_capabilities, 4.5.0): a value Hermes asked for. The
step returns it under EPHEMERAL beside its result; main takes it out before the result is scrubbed and written,
and prints it only on stdout when stdout is the pipe systemd-run --wait --pipe connects to the admission that
waits for it (a detached unit's stdout is the journal, which never gets it). Its ephemeral input arrives the same
way in, as one sealed memory file on stdin (ephemeral_input).
"""
from __future__ import annotations

import json
import contextvars
import os
import pathlib
import stat
import sys
import urllib.error
import urllib.request

API = 'https://api.github.com'
UA = 'ce-admin/3 (+https://github.com/j3w1/os)'
MAX_RESPONSE = 4 * 1024 * 1024
TIMEOUT = 30
DISPATCH = contextvars.ContextVar('ce_effect_dispatch', default=None)
#: The key under which a step returns its ephemeral output (never part of its stored result).
EPHEMERAL = 'ephemeral'
#: The largest ephemeral input: a note (ce_pm_api.MAX_NOTE, 16384 UTF-8 bytes) as JSON, which escapes a character
#: in at most six bytes, with its framing.
EPHEMERAL_LIMIT = 6 * 16384 + 1024
#: Rows outside G/git/E/X that record their own dispatch at the exact first effect (a wait comes first).
SELF_DISPATCH = frozenset({'dev.orca.maintain'})
#: These updates defer their marker to the protected child launch only for typed callers.
TYPED_UPDATE_DISPATCH = frozenset({'dev.release.install', 'dev.system.maintain'})


def dispatch(effect):
    """Persist intent before a native write. A missing answer after this point is unknown.

    The context is set only by the executor entry point; direct family unit tests may inject
    their own context without touching a real executor's files.
    """
    intent = DISPATCH.get()
    if intent is None:
        return
    intent['dispatched'] = True
    if intent.get('directory'):
        import ce_admin_store as st
        st.write_atomic(pathlib.Path(intent['directory']) / 'dispatch.json',
                        st.canonical({'op': intent['op'], 'n': intent['n'], 'effect': effect}))


class StepError(Exception):
    """A step's refusal or failure. definite=True: the step knows exactly what happened after its first
    effect (it undid it, or stopped before anything disruptive), so the outcome is failed, not unknown."""
    def __init__(self, code, message, *, definite=False, data=None):
        super().__init__(message)
        self.code = code
        self.definite = definite
        self.data = data


# ---------- the unit's own trust checks ----------

def trusted_path(paths=None) -> None:
    """Every import location must be root's alone; otherwise nothing runs."""
    for entry in (paths if paths is not None else sys.path):
        if not entry:
            raise StepError('import_path', 'An empty sys.path entry would import from the working directory.')
        try:
            info = os.stat(entry)
        except FileNotFoundError:
            continue
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise StepError('import_path', 'Refusing to run: ' + entry + ' is not root-owned and protected.')


_CREDENTIAL_HELPER_PATTERN = 'ce-gov-credential@*.service'
_KILLED_RESULTS = frozenset({'signal', 'core-dump', 'watchdog', 'timeout'})


def credential_empty_message(name: str, cause: str) -> str:
    """Honest verdict for an empty credential: never claim refusal unless proved."""
    if cause == 'oom':
        return 'Credential ' + name + ' is empty: credential helper ran out of memory.'
    if cause == 'killed':
        return 'Credential ' + name + ' is empty: credential helper was killed.'
    if cause == 'refused':
        return 'Credential ' + name + ' is empty: the credential service refused it.'
    return 'Credential ' + name + ' is empty: credential helper status unknown.'


def _since_arg(since) -> str:
    if isinstance(since, (int, float)) and since > 0:
        return '@' + str(max(0, int(since) - 5))
    if isinstance(since, str) and since.strip():
        from datetime import datetime
        try:
            ts = datetime.fromisoformat(since.strip().replace('Z', '+00:00')).timestamp()
            if ts > 0:
                return '@' + str(max(0, int(ts) - 5))
        except ValueError:
            pass
    return '-60s'


def _is_credential_helper_unit(unit_name) -> bool:
    return (isinstance(unit_name, str)
            and unit_name.startswith('ce-gov-credential@')
            and unit_name.endswith('.service')
            and len(unit_name) > len('ce-gov-credential@.service'))


def _current_executor_unit(proc_cgroup='/proc/self/cgroup') -> str | None:
    """Return this process's ce-govr/ce-govx systemd unit name from /proc/self/cgroup, or None."""
    try:
        text = pathlib.Path(proc_cgroup).read_text(errors='replace')
    except OSError:
        return None
    for line in text.splitlines():
        _, sep, cg_path = line.partition('::')
        leaf = (cg_path if sep else line.rsplit(':', 1)[-1]).strip().rsplit('/', 1)[-1]
        if leaf.startswith(('ce-govr-', 'ce-govx-')) and leaf.endswith('.service'):
            return leaf
    return None


def _parse_systemctl_helper_result(stdout: str) -> str | None:
    found = None
    block: dict[str, str] = {}

    def check(entry: dict[str, str]):
        nonlocal found
        if not entry:
            return
        unit_id = entry.get('Id', '').strip()
        if unit_id and not _is_credential_helper_unit(unit_id):
            return
        result = entry.get('Result', '').strip()
        if result == 'oom-kill':
            found = 'oom'
        elif result in _KILLED_RESULTS or entry.get('ExecMainCode', '').strip() in ('killed', '2', '3'):
            if found != 'oom':
                found = 'killed'

    for line in stdout.splitlines():
        if not line.strip():
            check(block)
            block = {}
            continue
        key, sep, val = line.partition('=')
        if sep:
            block[key.strip()] = val.strip()
    check(block)
    return found


def _parse_journal_helper_result(stdout: str, name: str, *, unit: str | None = None) -> str | None:
    entries = []
    for raw_line in stdout.splitlines():
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            row = json.loads(raw_line)
        except ValueError:
            continue
        if isinstance(row, dict):
            entries.append(row)
    for row in reversed(entries):
        systemd_unit = row.get('_SYSTEMD_UNIT')
        row_unit = row.get('UNIT')
        msg = row.get('MESSAGE')
        text = msg if isinstance(msg, str) else ''
        if unit is not None and _is_credential_helper_unit(systemd_unit) and text.startswith('{'):
            try:
                rec = json.loads(text)
            except ValueError:
                rec = None
            if (isinstance(rec, dict) and rec.get('category') == 'credential_refused'
                    and rec.get('credential') == name and rec.get('unit') == unit):
                return 'refused'
        if not (_is_credential_helper_unit(row_unit) or _is_credential_helper_unit(systemd_unit)):
            continue
        unit_result = str(row.get('UNIT_RESULT') or '').strip()
        from_systemd = (str(row.get('_PID') or '') == '1'
                        or row.get('SYSLOG_IDENTIFIER') == 'systemd'
                        or bool(unit_result))
        if from_systemd:
            if (unit_result == 'oom-kill' or "Failed with result 'oom-kill'" in text
                    or 'killed by the OOM killer' in text):
                return 'oom'
            if (unit_result in _KILLED_RESULTS
                    or any(f"Failed with result '{res}'" in text for res in _KILLED_RESULTS)):
                return 'killed'
    return None


def inspect_credential_helper(name: str, *, unit: str | None = None, since=None, run_cmd=None) -> str:
    """Ask systemd and the journal why ce-gov-credential@.service returned no data; 'unknown' when unproved."""
    import subprocess

    def run(argv):
        if run_cmd is not None:
            return run_cmd(argv)
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3)
        return proc.returncode, proc.stdout

    journal_cause = None
    try:
        rc, out = run([
            'journalctl', '-b', '--since', _since_arg(since),
            '--output-fields=MESSAGE,UNIT,_SYSTEMD_UNIT,UNIT_RESULT,_PID,SYSLOG_IDENTIFIER',
            '-n', '500', '-o', 'json', '--no-pager',
        ])
        if rc == 0 and out:
            journal_cause = _parse_journal_helper_result(out, name, unit=unit)
            if journal_cause == 'refused' and unit is not None:
                return 'refused'
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    try:
        rc, out = run(['systemctl', 'show', _CREDENTIAL_HELPER_PATTERN,
                       '-p', 'Id', '-p', 'Result', '-p', 'ExecMainCode', '-p', 'ExecMainStatus'])
        if rc == 0 and out:
            cause = _parse_systemctl_helper_result(out)
            if cause:
                return cause
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return journal_cause or 'unknown'


def credential(name, directory=None, *, helper_status=None) -> bytes:
    directory_arg = directory
    directory = directory or os.environ.get('CREDENTIALS_DIRECTORY')
    if not directory:
        raise StepError('credential', 'No credentials directory: this only runs inside a ce-govx unit.')
    path = pathlib.Path(directory) / name
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(fd, 'rb') as f:
            data = f.read(MAX_RESPONSE)
    except OSError:
        raise StepError('credential', 'Credential ' + name + ' was not delivered.')
    if not data:
        if helper_status is not None:
            cause = helper_status(name)
        elif directory_arg is None and os.geteuid() == 0:
            cause = inspect_credential_helper(name, unit=_current_executor_unit())
        else:
            cause = 'unknown'
        raise StepError('credential', credential_empty_message(name, cause),
                        data={'empty_credential': name, 'credential_cause': cause})
    return data


def ephemeral_input(fd=0, limit=EPHEMERAL_LIMIT) -> dict:
    """The row's ephemeral inputs: the one sealed memory file admission put on stdin, a JSON object of texts
    ({name: text}). Anything else (a pipe, an unsealed file, other JSON) is refused definitely, before any effect;
    the refusal never holds the bytes."""
    import ce_telegram_relay as relay
    data = value = None
    try:
        data = relay.sealed_bytes(fd, os.fstat(fd).st_size, limit)
    except (relay._Bad, OSError):
        data = None
    if data is not None:
        try:
            value = json.loads(data.decode('utf-8'))
        except (ValueError, RecursionError):
            value = None            # the decode error holds the bytes: dropped here, raised outside
    data = None
    if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
        value = None
        raise StepError('input', 'The ephemeral input did not arrive as OS sends it; nothing was changed.',
                        definite=True)
    return value


def waiting_caller(fd=1) -> bool:
    """Whether stdout is the pipe of a caller waiting on this step (systemd-run --wait --pipe), not the journal."""
    try:
        return stat.S_ISFIFO(os.fstat(fd).st_mode)
    except OSError:
        return False


# ---------- GitHub, by REST only ----------

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise StepError('redirect', 'GitHub answered with a redirect; OS does not follow it.')


def opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


def gh(token: bytes, method: str, path: str, body=None, *, open_=None):
    """One GitHub REST call; returns (status, headers, json). `path` comes from a fixed template."""
    if not path.startswith('/') or '//' in path or '..' in path.split('/'):
        raise StepError('route', 'Refusing an unexpected API path.')
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(API + path, data=data, method=method)
    req.add_header('Accept', 'application/vnd.github+json')
    req.add_header('X-GitHub-Api-Version', '2022-11-28')
    req.add_header('User-Agent', UA)
    req.add_header('Authorization', 'Bearer ' + token.decode().strip())
    if data is not None:
        req.add_header('Content-Type', 'application/json')
    try:
        if method not in ('GET', 'HEAD'):
            dispatch('github:' + method)
        with (open_ or opener().open)(req, timeout=TIMEOUT) as resp:
            raw = resp.read(MAX_RESPONSE + 1)
            status, headers = resp.status, dict(resp.headers)
    except urllib.error.HTTPError as e:
        raw = e.read(MAX_RESPONSE + 1)
        status, headers = e.code, dict(e.headers or {})
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        raise StepError('network', 'GitHub could not be reached (' + type(e).__name__ + ').')
    if len(raw) > MAX_RESPONSE:
        raise StepError('too_large', 'GitHub\'s answer exceeds ' + str(MAX_RESPONSE) + ' bytes.')
    try:
        value = json.loads(raw) if raw else None
    except ValueError:
        value = None
    return status, headers, value


def identity(token, owner, *, open_=None) -> dict:
    """Every GitHub step first proves it acts as the owner: GET /user must say so."""
    status, headers, value = gh(token, 'GET', '/user', open_=open_)
    if status != 200 or not isinstance(value, dict):
        raise StepError('identity', 'GitHub refused the identity readback (HTTP ' + str(status) + ').')
    if value.get('login') != owner:
        raise StepError('identity', 'The credential belongs to another GitHub account; nothing was done.')
    scopes = sorted(s.strip() for s in (headers.get('X-OAuth-Scopes') or headers.get('x-oauth-scopes') or '').split(',') if s.strip())
    return {'login': value['login'], 'id': value.get('id'), 'scopes': scopes}


def _expect(status, value, ok=(200,)):
    if status not in ok:
        message = value.get('message') if isinstance(value, dict) else None
        raise StepError('github', 'GitHub answered HTTP ' + str(status) + (': ' + str(message)[:160] if message else '') + '.')


def steps() -> dict:
    """capability id -> (function, credential): every family's executor steps."""
    import ce_admin_families
    return ce_admin_families.steps()


# ---------- the step ----------

def readback_step(step, read_credential=credential, open_=None) -> dict:
    """The family's native readback of an unknown operation, with the credentials its row lists. It
    reports what it found ('succeeded', 'failed' or nothing) and changes nothing."""
    import inspect
    import ce_admin_families as families
    readback = families.readback(str(step.get('capability')))
    if readback is None:
        raise StepError('readback', 'This capability has no native readback.')
    params = inspect.signature(readback).parameters
    kwargs = {}
    if 'token' in params:
        kwargs['token'] = read_credential('github-native')
    if 'open_' in params:
        kwargs['open_'] = open_
    if 'credential' in params:
        kwargs['credential'] = read_credential
    outcome = readback(step.get('op_view') or {}, **kwargs)
    outcome = outcome if outcome in ('succeeded', 'failed') else None
    return {'verdict': 'native readback: ' + (outcome or 'still unknown'), 'native': {'outcome': outcome},
            'data': {'outcome': outcome}}


def run_step(step, read_credential=credential, open_=None) -> dict:
    key = str(step.get('capability'))
    if step.get('kind') == 'readback' and key + ':readback' not in steps():
        return readback_step(step, read_credential, open_)
    if step.get('kind'):
        # An intermediate step of that capability (Admin.launch_step kind=): its own entry, never the main one.
        key += ':' + str(step['kind'])
    entry = steps().get(key)
    if entry is None:
        raise StepError('not_implemented', 'This executor does not implement ' + key[:60] + '.')
    function, cred = entry
    token = read_credential(cred) if cred else None
    return function(step, token, open_=open_) if token is not None else function(step, open_=open_)


def write_result(result, directory=None):
    directory = pathlib.Path(directory or os.environ.get('STATE_DIRECTORY', ''))
    if not directory.is_dir():
        raise StepError('state', 'No private state directory.')
    path = directory / 'result.json'
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump(result, f)
        f.flush()
        os.fsync(f.fileno())


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    result = {'ok': False, 'verdict': 'not started'}
    intent = {'dispatched': False}
    definite = False
    handed = None
    context_token = DISPATCH.set(intent)
    try:
        trusted_path()
        if len(argv) != 2:
            raise StepError('usage', 'ce-admin-exec OP STEP')
        step = json.loads(credential('step'))
        if step.get('op') != argv[0] or str(step.get('n')) != argv[1]:
            raise StepError('step', 'The instructions do not belong to this unit.')
        if 'caller_native' in step:
            import ce_admin_credential as delivery
            try:
                delivery.verify_root_launch(step)
            except delivery.Refused as error:
                raise StepError('binding', str(error)) from None
        intent.update(op=step['op'], n=step['n'], directory=os.environ.get('STATE_DIRECTORY'))
        # G/git/E/X persist at their exact native dispatch seam. Other material families
        # conservatively persist before entering their implementation.
        import ce_admin_capabilities as caps
        cap = caps.get(step['capability'])
        if cap.id == 'dev.pins.publish':
            raise StepError('pins', caps.PINS_UNAVAILABLE, definite=True)
        typed_update = 'caller_native' in step and cap.id in TYPED_UPDATE_DISPATCH
        if (cap.cls != 'O' and not step.get('kind') and cap.family not in ('G', 'git', 'E', 'X')
                and cap.id not in SELF_DISPATCH and not typed_update):
            dispatch(cap.id)
        out = run_step(step)
        if isinstance(out, dict) and EPHEMERAL in out:
            out = dict(out)
            handed = out.pop(EPHEMERAL) if cap.ephemeral_out and not step.get('kind') else None
            out.pop(EPHEMERAL, None)
        result = {'ok': True, **out}
    except StepError as e:
        result = {'ok': False, 'code': e.code, 'verdict': str(e)[:600]}
        if e.data is not None:
            result['data'] = e.data
        definite = e.definite
    except Exception as e:      # never a traceback with values in it
        result = {'ok': False, 'code': 'internal', 'verdict': 'executor error: ' + type(e).__name__}
    finally:
        DISPATCH.reset(context_token)
    result['outcome'] = ('succeeded' if result.get('ok') else 'failed' if definite
                         else 'unknown' if intent['dispatched'] else 'not-dispatched')
    to_caller = handed is not None and result.get('ok') is True and waiting_caller()
    if handed is not None:
        # The record says only whether a value was handed over, never what (PoD#18).
        result[EPHEMERAL] = ('returned once to the waiting caller; not kept' if to_caller else
                             'not returned: no caller was waiting on this step; not kept')
    try:
        from ce_redact import scrub_json
        result = scrub_json(result)
    except ImportError:          # pragma: no cover
        pass
    try:
        write_result(result)
    except (OSError, StepError):
        pass
    line = {k: result.get(k) for k in ('ok', 'code', 'verdict')}
    if to_caller:
        line[EPHEMERAL] = handed
    handed = None
    try:
        print(json.dumps(line), flush=True)
    except OSError:              # the caller went away: what it would have got is simply gone
        pass
    line = None
    return 0 if result.get('ok') else 1
