"""The CE administrator's durable records: operations, mode and epoch.

Everything here is root's and lives in /var/lib/om/admin (0700). Neither the permanent
Hermes process nor any coding worker can read or write it; a record a model or worker can edit
is a claim, never an authorization.

Durability rules:
- A record is written to an O_EXCL temporary file in the same directory, fsynced, renamed over
  the old one, and the directory is fsynced, so a crash leaves either the old or the new record.
- Intent is persisted before any effect starts.
- The store lock is a leaf: it is held for one transition and never while waiting on anything
  else, so it can sit under every resource lock without an ordering problem.

Time: boot ids and the boot clock (CLOCK_BOOTTIME) say what happened in which boot, so a wall clock
moved backwards changes nothing. Wall-clock times are recorded for people only.
"""
from __future__ import annotations

import contextlib
import datetime
import errno
import fcntl
import json
import os
import pathlib
import re
import secrets
import stat
import threading
import time
from contextvars import ContextVar

import om_core as c

ROOT = c.VAR / 'admin'
#: A second, independent record of this store's identity. A store whose instance differs was
#: restored or copied: every open operation then becomes unknown.
ANCHOR = c.ETC / 'admin/instance'
SCHEMA = 1
OP_ID = re.compile(r'op-[0-9a-f]{12}\Z')
#: A cached operation view is kept only for a file changed at least this long before the read
#: (git's racily-clean rule): two same-size rewrites inside one coarse timestamp tick can reuse
#: the inode and all timestamps, so a recent file is always read again.
RACY_NS = 1_000_000_000
GENERATION = ('prune-generation',)  # a cache's own entry: never an operation file name
PRUNE_GENERATION_LIMIT = 4096
_publication_reader = ContextVar('operation_publication_reader', default=None)
#: normal: requests run. stopped: nothing new starts and running work ends at its next safe point.
MODES = ('normal', 'stopped')
CONTROL_REPAIR_HINT = 'Inspect with sudo omctl host admin setup and repair via sudo omctl host admin setup apply.'
#: Exact subdirectories created by kit/templates/om-admin.tmpfiles under /var/lib/om/admin.
FRESH_SKELETON_DIRS = frozenset({'pub', 'relay', 'coordinator', 'telegram-inbox', 'ops', 'owner-requests', 'src'})
_INSTANCE_ID = re.compile(r'[0-9a-f]{32}\Z')

#: 'awaiting-approval', 'approved' and 'expired' are states of records written before 4.0.0; nothing
#: enters them now, and they stay readable as history.
STATES = ('requested', 'planned', 'starting', 'running', 'succeeded', 'failed', 'rejected', 'interrupted',
          'unknown', 'cancel-requested', 'safely-stopped', 'completed-after-cancel',
          'awaiting-approval', 'approved', 'expired')
TERMINAL = frozenset({'succeeded', 'failed', 'rejected', 'expired', 'interrupted', 'safely-stopped',
                      'completed-after-cancel'})
#: States in which an effect happened, or may have: the same instruction never runs that action again.
EFFECTED = frozenset({'starting', 'running', 'cancel-requested', 'unknown', 'succeeded', 'completed-after-cancel'})
#: States that must carry a typed failure code and non-empty message on the operation record.
REASON_REQUIRED_STATES = frozenset({'failed', 'rejected', 'unknown'})
_FAILURE_CODE_PREFIX = re.compile(r'^(?:not started:\s+|could not start after waiting:\s+)?([a-z][a-z0-9_.-]{1,63}):\s+(.+)$',
                                  re.DOTALL)
#: Every allowed transition. Anything else is a defect, refused rather than written.
TRANSITIONS = {
    'requested': {'planned', 'rejected', 'failed'},
    'planned': {'starting', 'rejected', 'interrupted', 'failed'},
    'starting': {'running', 'failed', 'unknown', 'interrupted', 'cancel-requested'},
    'running': {'running', 'succeeded', 'failed', 'unknown', 'cancel-requested'},
    'cancel-requested': {'safely-stopped', 'completed-after-cancel', 'failed', 'unknown'},
    'unknown': {'succeeded', 'failed', 'unknown', 'safely-stopped', 'completed-after-cancel'},
    # 3.x records still waiting at the 4.0.0 migration: a card nobody can tap any more, an approval
    # whose start never came. Neither had an effect, so they end; a fresh instruction plans anew.
    'awaiting-approval': {'expired'},
    'approved': {'interrupted'},
}


class StoreError(Exception):
    pass


class ControlStateError(StoreError):
    def __init__(self, reason, detail, *, io_error=None):
        super().__init__('Protected administration control/Stop state: ' + detail + '; refusing write effects. '
                         + CONTROL_REPAIR_HINT)
        self.reason = reason
        self.needs_check = reason == 'read_eagain'
        self.retryable_read = self.needs_check or io_error == errno.EIO


def _control_io(path, error):
    if error.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
        return ControlStateError('read_eagain', path.name + ' read returned EAGAIN and needs a check')
    return ControlStateError('unreadable', f'{path.name} is unreadable ({errno.errorcode.get(error.errno, type(error).__name__)})',
                             io_error=error.errno)


class LockBusy(BlockingIOError):
    """Nonblocking flock contention on the store lock (never a protected read EAGAIN)."""


class _OperationWithPublicationError(dict):
    """An already committed operation and its in-memory publication read fault."""

    def __init__(self, operation, error: ControlStateError):
        super().__init__(operation)
        self.publication_error = error


class RequestConflict(StoreError):
    """A stable request reference was reused for different canonical inputs."""


class PublicationReader:
    """A single sweep's terminal state memo, shared by its observation collectors.

    A data-only read failure under an unchanged fingerprint is visible at the
    next uncached read.
    """

    def __init__(self, store):
        self.store = store
        self.pid = os.getpid()
        self.memo = {}
        self.lock = threading.Lock()

    @contextlib.contextmanager
    def bound(self):
        token = _publication_reader.set(self)
        try:
            yield
        finally:
            _publication_reader.reset(token)


def boot_id() -> str:
    return c.boot_id()


def boottime_ns() -> int:
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME)


def may_have_effect(op):
    """A superseded binding ends the hold while keeping the original attempt consumed."""
    return op.get('state') in EFFECTED or bool(op.get('role_supersession'))


def role_settlement_label(op):
    """Show the proof operation ID already recorded on a role operation settled by a superseding or a later reconcile."""
    for field, words in (('role_supersession', 'settled as superseded by '),
                         ('role_reconcile_verified', 'settled by a later reconcile ')):
        receipt = op.get(field)
        proof = receipt.get('operation') if isinstance(receipt, dict) else None
        if isinstance(proof, str) and OP_ID.fullmatch(proof):
            return words + proof
    return None


def _default_failure_code(state: str) -> str:
    return {'failed': 'failed', 'rejected': 'refused', 'unknown': 'unknown_outcome'}.get(state, 'failed')


def normalize_failure(code, message) -> dict:
    """Validate and normalize one typed operation failure record ({code, message})."""
    clean_code = str(code or '').strip()[:100]
    clean_message = str(message or '').strip()[:600]
    if not clean_code or not clean_message:
        raise StoreError('Failed, refused or unknown operations require a non-empty failure code and message.')
    return {'code': clean_code, 'message': clean_message}


def record_failure(op: dict, code, message, *, verdict: str | None = None) -> dict:
    """Record a typed failure ({code, message}) and non-empty verdict on an operation record."""
    failure = normalize_failure(code, message)
    op['failure'] = failure
    clean_verdict = str(verdict).strip()[:600] if verdict is not None else ''
    if clean_verdict:
        op['verdict'] = clean_verdict
    elif not str(op.get('verdict') or '').strip():
        prefix = failure['code'] + ': '
        op['verdict'] = (failure['message'] if failure['message'].startswith(prefix)
                         else prefix + failure['message'])[:600]
    return failure


def _extract_role_failure(role_result, state: str) -> tuple[str, str] | None:
    if not isinstance(role_result, dict):
        return None
    code = str(role_result.get('code') or '').strip()
    message = str(role_result.get('message') or '').strip()
    if code and code != 'ok':
        return code, message or f'Role operation settled {state} ({code}).'
    results = role_result.get('results')
    if isinstance(results, list):
        bad = [item for item in results if isinstance(item, dict) and item.get('outcome') != 'succeeded']
        preferred = ([item for item in bad if item.get('outcome') == 'unknown'] or bad) if state == 'unknown' else bad
        if preferred:
            first_code = str(preferred[0].get('code') or '').strip()
            if not first_code or first_code == 'ok':
                first_code = 'role_unknown' if state == 'unknown' else 'role_failed'
            parts, seen_messages = [], []
            for item in preferred:
                item_msg = str(item.get('message') or '').strip()
                item_code = str(item.get('code') or '').strip()
                if item_msg and item_msg not in seen_messages:
                    seen_messages.append(item_msg)
                who = str(item.get('project') or item.get('role') or '').strip()
                piece = item_msg or item_code
                if who and piece:
                    parts.append(f'{who}: {piece}')
                elif piece:
                    parts.append(piece)
            if len(seen_messages) == 1:
                summary = seen_messages[0]
            elif parts:
                summary = '; '.join(parts)
            else:
                summary = f'Role operation settled {state} ({first_code}).'
            return first_code, summary
    if message:
        return ('role_unknown' if state == 'unknown' else 'role_failed'), message
    return None


def _extract_result_failure(result, state: str) -> tuple[str, str] | None:
    if not isinstance(result, dict):
        return None
    code = str(result.get('code') or result.get('error') or result.get('reason') or '').strip()
    message = str(result.get('message') or result.get('detail') or result.get('verdict')
                  or result.get('text') or '').strip()
    if code and code != 'ok':
        return code, message or f'Operation settled {state} ({code}).'
    if message:
        return _default_failure_code(state), message
    return None


def op_failure(op: dict) -> dict | None:
    """Return the typed failure ({code, message}) for a failed, refused or unknown op, including legacy records."""
    if not isinstance(op, dict):
        return None
    state = op.get('state')
    if state not in REASON_REQUIRED_STATES:
        return None
    existing = op.get('failure')
    if isinstance(existing, dict):
        code = str(existing.get('code') or '').strip()[:100]
        message = str(existing.get('message') or '').strip()[:600]
        if code and message:
            return {'code': code, 'message': message}
    role_pair = _extract_role_failure(op.get('role_result'), state)
    if role_pair is not None:
        return normalize_failure(*role_pair)
    result_pair = _extract_result_failure(op.get('result'), state)
    if result_pair is not None:
        return normalize_failure(*result_pair)
    for field in ('verdict', 'needs_check', 'front_error', 'launch_error'):
        raw = str(op.get(field) or '').strip()
        if not raw:
            continue
        match = _FAILURE_CODE_PREFIX.match(raw)
        if match:
            return normalize_failure(match.group(1), match.group(2))
        return normalize_failure(_default_failure_code(state), raw)
    return None


def finalize_failure(op: dict, before: str | None = None, before_failure=None) -> None:
    """Guarantee that every failed, refused or unknown op carries a non-empty typed failure and verdict."""
    after = op.get('state')
    if after not in REASON_REQUIRED_STATES:
        op.pop('failure', None)
        return
    if before is not None and after != before and before_failure is not None and op.get('failure') == before_failure:
        op.pop('failure', None)
    failure = op_failure(op)
    if failure is None:
        code = _default_failure_code(after)
        failure = normalize_failure(code, f'Operation settled {after} without a detailed reason.')
    op['failure'] = failure
    if not str(op.get('verdict') or '').strip():
        prefix = failure['code'] + ': '
        op['verdict'] = (failure['message'] if failure['message'].startswith(prefix)
                         else prefix + failure['message'])[:600]


def write_atomic(path: pathlib.Path, data: bytes, mode=0o600, *, before_replace=None):
    """Replace path with data durably: O_EXCL temp file, fsync, rename, fsync of the directory."""
    directory = path.parent
    tmp = directory / ('.' + path.name + '.' + secrets.token_hex(6))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    try:
        os.fchmod(fd, mode)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        os.unlink(tmp)
        raise
    os.close(fd)
    try:
        if before_replace is not None:
            before_replace()
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise
    dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


#: Automatic installs may not be switched on before Jan 11, 2027 00:00 China time (Asia/Shanghai).
INSTALLS_ON_EARLIEST = int(datetime.datetime(2027, 1, 11, tzinfo=datetime.timezone(datetime.timedelta(hours=8))).timestamp())


def _owner_switch_on(state, key: str) -> bool:
    """Shared fail-closed reader for an owner switch in admin state. Anything but exact on in normal mode is off."""
    setting = state.get(key) if isinstance(state, dict) and state.get('mode') == 'normal' else None
    return (isinstance(setting, dict) and setting.get('state') == 'on' and set(setting) <= {'state', 'since', 'by'}
            and type(since := setting.get('since', 0)) in (int, float) and 0 <= since < float('inf')  # nor NaN
            and isinstance(setting.get('by', ''), str))


def _owner_switch_display(state, key: str) -> str:
    """Human-readable status of an owner switch, derived solely from _owner_switch_on."""
    if _owner_switch_on(state, key):
        return 'on'
    if isinstance(state, dict) and state.get('mode') == 'stopped' and _owner_switch_on(dict(state, mode='normal'), key):
        return 'on, paused by Stop'
    return 'off'


def installs_on(state) -> bool: return _owner_switch_on(state, 'installs')
def installs_display(state) -> str: return _owner_switch_display(state, 'installs')
def single_seat_restart_on(state) -> bool: return _owner_switch_on(state, 'single_seat_restart')
def single_seat_restart_display(state) -> str: return _owner_switch_display(state, 'single_seat_restart')


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate key in private JSON record.')
        result[key] = value
    return result


def _reject_json_constant(_):
    raise ValueError('Nonfinite number in private JSON record.')


def _is_write_temp(path, target):
    return re.fullmatch(r'\.' + re.escape(target.name) + r'\.[0-9a-f]{12}', path.name)


def _private_file(info, owner, mask=0o077):
    return stat.S_ISREG(info.st_mode) and (owner is None or (info.st_uid == owner and not info.st_mode & mask))


def _read_json_bytes(path: pathlib.Path, *, strict=False, owner=None, mask=0o077) -> bytes:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(path, flags | os.O_NONBLOCK if strict else flags)
    with os.fdopen(fd, 'rb') as f:
        if strict:
            info = os.fstat(f.fileno())
            if not _private_file(info, owner, mask):
                raise StoreError('Expected a regular protected record at ' + str(path))
        data = f.read(4 * 1024 * 1024 + 1)
    if data is None:
        raise BlockingIOError(errno.EAGAIN, 'Record read would block')
    if len(data) > 4 * 1024 * 1024:
        raise StoreError('Record too large: ' + str(path))
    return data


def read_json(path: pathlib.Path, *, strict=False):
    data = _read_json_bytes(path, strict=strict)
    return _decode_strict_json(data) if strict else json.loads(data)


def _decode_strict_json(data):
    try:
        return json.loads(data, object_pairs_hook=_unique_json_object, parse_constant=_reject_json_constant)
    except RecursionError:
        raise ValueError('Private JSON record is nested too deeply.') from None


def canonical(value) -> bytes:
    """The one serialization digests are computed over."""
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()


def digest(value) -> str:
    import hashlib
    return 'sha256:' + hashlib.sha256(canonical(value)).hexdigest()


def request_source(source):
    return {key: source[key] for key in ('kind', 'update_id', 'repo', 'object', 'id', 'number', 'content_sha256', 'unit')
            if isinstance(source, dict) and source.get(key) is not None}


class Store:
    def __init__(self, root: pathlib.Path = ROOT, anchor: pathlib.Path = ANCHOR):
        self.root = pathlib.Path(root)
        self.anchor = pathlib.Path(anchor)
        self.owner = 0 if self.root == ROOT or self.anchor == ANCHOR else os.getuid()
        self.ops = self.root / 'ops'
        self.pub = self.root / 'pub'
        self.state_path = self.root / 'state.json'
        self.witness_path = self.root / 'control-epoch.json'
        self.meta_path = self.root / 'store.json'
        self.lock_path = self.root / 'store.lock'
        self.prune_path = self.root / 'prune.json'

    # ---------- layout ----------



    def _lstat(self, path):
        try:
            return path.lstat()
        except FileNotFoundError:
            return None
        except OSError as error:
            raise _control_io(path, error) from None

    def _protected_dir(self, path):
        info = self._lstat(path)
        if info is None:
            return False
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != self.owner or info.st_mode & 0o022:
            raise ControlStateError('invalid', f'{path.name} must be a service-owned protected directory')
        return True

    def _protected_read(self, path, *, raw=False, mask=0o077):
        try:
            data = _read_json_bytes(path, strict=True, owner=self.owner if mask is not None else None, mask=mask)
            if raw:
                return data
            row = _decode_strict_json(data)
            if isinstance(row, dict):
                return row
        except FileNotFoundError as error:
            if self._lstat(path) is None:
                return None
            raise _control_io(path, error) from None
        except OSError as error:
            raise _control_io(path, error) from None
        except StoreError as error:
            raise ControlStateError('invalid', str(error)) from None
        except ValueError:
            pass
        raise ControlStateError('invalid', f'{path.name} is malformed')

    def _identity(self):
        meta = self._protected_read(self.meta_path)
        if meta is not None and (type(meta.get('schema')) is not int or meta['schema'] != SCHEMA
                                 or not isinstance(meta.get('instance'), str) or not _INSTANCE_ID.fullmatch(meta['instance'])
                                 or not isinstance(meta.get('created_at'), str) or not meta['created_at']):
            raise ControlStateError('invalid', 'store.json is malformed')
        raw = self._protected_read(self.anchor, raw=True, mask=0o022) if self._protected_dir(self.anchor.parent) else None
        if raw is not None and (meta is None or len(raw) > 128 or raw.strip() != meta['instance'].encode('ascii')):
            raise ControlStateError('foreign', 'store metadata does not match its anchor')
        return meta, raw is not None

    def _fresh_temps(self, meta, anchored):
        """Accept only the tmpfiles skeleton and the next write in meta → anchor → state order."""
        pending = self.state_path if anchored else self.anchor if meta else self.meta_path
        temps = []
        try:
            for directory in (self.root, self.anchor.parent):
                if (anchored and directory != self.root) or not self._protected_dir(directory):
                    continue
                for path in directory.iterdir():
                    if directory != self.root and not _is_write_temp(path, self.anchor):
                        continue
                    info = path.lstat()
                    if info.st_uid != self.owner or info.st_mode & 0o022:
                        return None
                    if path.parent == self.root and path.name in FRESH_SKELETON_DIRS and stat.S_ISDIR(info.st_mode):
                        if not any(path.iterdir()):
                            continue
                    if not _private_file(info, self.owner):
                        return None
                    if (meta and path == self.meta_path) or (path == self.lock_path and info.st_size == 0):
                        continue
                    if path.parent != pending.parent or not _is_write_temp(path, pending):
                        return None
                    temps.append(path)
        except OSError as error:
            raise _control_io(pending, error) from None
        return temps

    def init(self) -> dict:
        """Create the store once; idempotent. Returns its metadata."""
        # The redacted pub/status.json is readable by name through the 0711 root.
        for path, mode in ((self.root, 0o711), (self.ops, 0o700), (self.pub, 0o755)):
            if not self._protected_dir(path):
                path.mkdir(mode=mode, parents=True, exist_ok=True)
            os.chmod(path, mode)
        with self.lock():
            meta, anchored = self._identity()
            raw = self._read_state_bytes()
            if raw is None:
                temps = self._fresh_temps(meta, anchored)
                if temps is None:
                    raise ControlStateError('ambiguous', 'cannot initialize a previously used store')
                for path in temps:
                    path.unlink(missing_ok=True)
                if meta is None:
                    meta = {'schema': SCHEMA, 'instance': secrets.token_hex(16), 'created_at': c.iso_now().isoformat()}
                    write_atomic(self.meta_path, canonical(meta))
                if not anchored:
                    self.anchor.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                    write_atomic(self.anchor, (meta['instance'] + '\n').encode())
                raw = canonical(self.default_state())
                write_atomic(self.state_path, raw)
            elif not anchored:
                raise ControlStateError('foreign', 'initialized state has no matching anchor')
            self._write_witness(self._decode_state(raw, allow_legacy=True), meta)
        self.publish()
        return meta

    def control_repair(self, *, by=None):
        """Plan read-only or recompute and apply under the writer lock."""
        with self.lock() if by is not None else contextlib.nullcontext():
            raw = self._read_state_bytes()
            if raw is not None:
                try:
                    self._decode_state(raw, allow_legacy=True)
                except ControlStateError:
                    pass  # Keep the protected malformed bytes for diagnostics.
                else:
                    return self._repair_witness(by, raw)
            meta, anchored = self._identity()
            if raw is None and (temps := self._fresh_temps(meta, anchored)) is not None:
                return {'fresh': True} if meta or temps else None
            if not anchored or not self._protected_dir(self.root):
                raise ControlStateError('foreign', 'repair requires matching store metadata and anchor')
            witness = self._read_witness(meta['instance'])
            if witness is None:
                raise ControlStateError('ambiguous', 'control-epoch.json is missing and the epoch ceiling is unknown')
            setup = witness['setup']
            journal = self._protected_read(self.root / 'activation.json')
            if journal is not None:
                completed = (('activate', 'done'),) if setup else (
                    ('activate', 'rolled-back'), ('deactivate', 'deactivated'))
                if ((journal.get('kind'), journal.get('state')) not in completed
                        or (setup and setup.get('journal') and setup['journal'] != journal.get('id'))):
                    raise ControlStateError('ambiguous', 'activation journal and control witness disagree or setup is incomplete')
            epoch, reason = witness['epoch'] + 1, 'missing' if raw is None else 'malformed'
            result = {'epoch': epoch, 'reason': reason + ' state.json', 'preserve': raw is not None}
            if by is None:
                return result
            if raw is not None:
                target = self.root / ('state.json.broken.' + secrets.token_hex(12))
                write_atomic(target, raw)
                result['diagnostic'] = target
            state = dict(self.default_state(), mode='stopped', epoch=epoch,
                         setup=dict(setup, repaired=True) if setup else None, monitoring={'state': witness['monitoring']},
                         history=[{'at': c.iso_now().isoformat(), 'field': 'mode', 'by': by, 'epoch': epoch,
                                   'from': 'repaired', 'to': 'stopped', 'reason': 'repaired ' + reason + ' control state'}])
            self._write_state(state)
        self.publish()
        return result

    def _repair_witness(self, by, raw):
        """Valid state, damaged or foreign witness: preserve it and reseed past both epochs."""
        meta, anchored = self._identity()
        if meta is None or not anchored:
            return None
        raw_witness = self._protected_read(self.witness_path, raw=True)
        try:
            self._decode_witness(raw_witness, meta['instance'])
            return None
        except ControlStateError as error:
            if error.reason not in ('invalid', 'foreign'):
                raise
            reason = error.reason
        if not self._protected_dir(self.root):
            raise ControlStateError('foreign', 'repair requires matching store metadata and anchor')
        state = self._decode_state(raw, allow_legacy=True)
        try:
            witness = _decode_strict_json(raw_witness)
        except ValueError:
            witness = None
        prior_epoch = witness.get('epoch') if isinstance(witness, dict) else None
        epoch = max(state['epoch'], prior_epoch if type(prior_epoch) is int else 0) + 1
        diagnostic = self.root / 'control-epoch.json.broken.*'
        result = {'epoch': epoch, 'reason': reason + ' control-epoch.json', 'preserve': True,
                  'diagnostic': diagnostic}
        if by is None:
            return result
        diagnostic = self.root / ('control-epoch.json.broken.' + secrets.token_hex(12))
        write_atomic(diagnostic, raw_witness)
        result['diagnostic'] = diagnostic
        state = {k: v for k, v in state.items() if k not in ('installs', 'single_seat_restart')}
        state = dict(state, mode='stopped', epoch=epoch,
                     history=(state.get('history') or []) + [{'at': c.iso_now().isoformat(), 'field': 'mode', 'by': by,
                              'epoch': epoch, 'from': 'repaired', 'to': 'stopped',
                              'reason': 'repaired ' + reason + ' control-epoch.json'}])
        self._write_state(state, repair_meta=meta)
        self.publish()
        return result

    def meta(self) -> dict:
        return read_json(self.meta_path)

    def foreign(self) -> bool:
        """True when this store is not the one the anchor recorded: restored, copied or tampered."""
        try:
            return self.anchor.read_text().strip() != self.meta()['instance']
        except (OSError, ValueError, KeyError):
            return True

    @contextlib.contextmanager
    def lock(self, *, _blocking=True):
        """One leaf transaction; private proof consumers may refuse contention."""
        try:
            fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        except BlockingIOError as error:
            raise _control_io(self.lock_path, error) from None
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX if _blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                if _blocking:
                    raise
                raise LockBusy(error.errno, error.strerror) from None
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    # ---------- control state: setup, mode, epoch ----------

    @staticmethod
    def default_state() -> dict:
        return {'schema': SCHEMA, 'setup': None, 'mode': 'normal', 'epoch': 1,
                'monitoring': {'state': 'inactive'}, 'history': []}


    @staticmethod
    def _decode_state(raw, *, allow_legacy=False):
        try:
            state = _decode_strict_json(raw)
        except ValueError:
            state = None
        modes = MODES + ('observe-only',) if allow_legacy else MODES
        if (not isinstance(state, dict) or type(state.get('schema')) is not int or state['schema'] != SCHEMA
                or state.get('mode') not in modes or type(state.get('epoch')) is not int or state['epoch'] < 1
                or any(state.get(key) is not None and not isinstance(state[key], dict) for key in ('setup', 'monitoring'))
                or not isinstance(state.get('history', []), list)):
            raise ControlStateError('invalid', 'state.json is malformed')
        return state

    def _read_state_bytes(self):
        return self._protected_read(self.state_path, raw=True)

    def _read_state(self, *, allow_fresh=False, allow_legacy=False):
        raw = self._read_state_bytes()
        if raw is not None:
            return self._decode_state(raw, allow_legacy=allow_legacy), raw
        if allow_fresh and self._identity() == (None, False) and self._fresh_temps(None, False) == []:
            return self.default_state(), None
        raise ControlStateError('missing', 'state.json is missing after initialization')

    def state(self) -> dict:
        state = self._read_state(allow_fresh=True)[0]
        try:
            meta, anchored = self._identity()
        except ControlStateError as error:
            if error.reason in ('read_eagain', 'unreadable'):
                raise
            return state  # A restored or copied store keeps its existing foreign handling.
        if meta is not None and anchored:
            self._read_witness(meta['instance'])  # A damaged witness refuses effects too, never only Stop.
        return state

    def _read_witness(self, instance):
        return self._decode_witness(self._protected_read(self.witness_path, raw=True), instance)

    @staticmethod
    def _decode_witness(raw, instance):
        if raw is None:
            return None
        try:
            row = _decode_strict_json(raw)
        except ValueError:
            row = None
        if (not isinstance(row, dict) or type(row.get('schema')) is not int or row['schema'] != SCHEMA
                or type(row.get('epoch')) is not int or row['epoch'] < 1
                or row.get('monitoring') not in ('active', 'inactive')
                or 'setup' not in row or (row['setup'] is not None and not isinstance(row['setup'], dict))):
            raise ControlStateError('invalid', 'control-epoch.json is malformed')
        if row.get('instance') != instance:
            raise ControlStateError('foreign', 'control-epoch.json belongs to a different store instance')
        return row

    def _write_witness(self, state, meta=None, *, repairing=False):
        """Under Store.lock, persist the ceiling before any writer can expose a new epoch."""
        if meta is None:
            meta, _ = self._identity()
        if meta is None:
            return
        prior = None if repairing else self._read_witness(meta['instance'])
        monitoring = (state.get('monitoring') or {}).get('state')
        witness = dict(schema=SCHEMA, instance=meta['instance'], epoch=state['epoch'], setup=state.get('setup'),
                       monitoring='active' if monitoring == 'active' else 'inactive')
        if prior is None or (prior['epoch'] <= witness['epoch'] and prior != witness):
            write_atomic(self.witness_path, canonical(witness))

    def _write_state(self, state, *, repair_meta=None):
        state['history'] = state.get('history', [])[-200:]
        raw = canonical(state)
        self._decode_state(raw)
        if repair_meta is None:
            self._write_witness(state)
        write_atomic(self.state_path, raw)
        if repair_meta is not None:
            # The bad witness already fences effects. Keep that fence until the stopped state is durable.
            self._write_witness(state, repair_meta, repairing=True)

    def update_state(self, mutate, *, skip_unchanged=False) -> dict:
        with self.lock():
            state, before = self._read_state()
            mutate(state)
            if skip_unchanged and canonical(state) == before:
                self._write_witness(state)
                return state
            self._write_state(state)
        self.publish()
        return state

    def update_state_if_changed(self, mutate) -> bool:
        """Write and publish only when the mutated, trimmed state differs from its disk bytes."""
        with self.lock():
            state, before = self._read_state(allow_legacy=True)
            mutate(state)
            state['history'] = state.get('history', [])[-200:]
            if canonical(state) == before:
                self._write_witness(state)  # Also seeds the witness for an unchanged store.
                return False
            self._write_state(state)
        self.publish()
        return True

    def set_mode(self, mode, *, by, reason='', skip_unchanged=False) -> dict:
        """Change the mode, bumping the epoch: work requested before a stop never starts after it."""
        if mode not in MODES:
            raise StoreError('Unknown mode: ' + str(mode))

        def mutate(state):
            current = state['mode']
            if mode != current:
                state['history'].append({'at': c.iso_now().isoformat(), 'field': 'mode', 'from': current, 'to': mode,
                                         'by': by, 'reason': reason[:200], 'epoch': state['epoch'] + 1})
                state['mode'] = mode
                state['epoch'] += 1
        return self.update_state(mutate, skip_unchanged=skip_unchanged)

    def set_installs(self, value, *, by, reason='', now=None) -> dict:
        """Turn automatic OS installs on (admitted owner card, normal mode, from Jan 11 China time) or off (always allowed)."""
        if value not in ('on', 'off'):
            raise StoreError('Unknown installs setting: ' + str(value))
        allowed_by = ('owner-card',) if value == 'on' else ('root', 'owner-card')
        if not isinstance(by, str) or by not in allowed_by:
            raise StoreError('Installs setting requires an admitted proof word.')
        when = time.time() if now is None else now
        if type(when) not in (int, float) or not (0 <= when < float('inf')):
            raise StoreError('Installs timestamp must be a finite non-negative number.')
        if value == 'on' and when < INSTALLS_ON_EARLIEST:
            raise StoreError('Automatic installs cannot be turned on before Jan 11 (China time).')

        def mutate(state):
            if value == 'on' and self.foreign():
                raise StoreError('Store is foreign (restored or copied); installs cannot be turned on.')
            if value == 'on' and state['mode'] != 'normal':
                raise StoreError('Administration is stopped; resume before turning installs on.')
            before = 'on' if installs_on(dict(state, mode='normal')) else 'off'
            state['installs'] = {'state': value, 'since': when, 'by': by}
            if value != before:
                state['history'].append({'at': c.iso_now().isoformat(), 'field': 'installs',
                                         'from': before, 'to': value, 'by': by, 'reason': reason[:200],
                                         'epoch': state['epoch']})
        return self.update_state(mutate)

    def bump_epoch(self, *, by, reason) -> dict:
        def mutate(state):
            state['epoch'] += 1
            state['history'].append({'at': c.iso_now().isoformat(), 'field': 'epoch', 'to': state['epoch'],
                                     'by': by, 'reason': reason[:200]})
        return self.update_state(mutate)

    # ---------- operations ----------

    def new_id(self) -> str:
        while True:
            ident = 'op-' + secrets.token_hex(6)
            if not (self.ops / (ident + '.json')).exists():
                return ident

    def path_of(self, op_id) -> pathlib.Path:
        if not isinstance(op_id, str) or not OP_ID.fullmatch(op_id):
            raise StoreError('Invalid operation id.')
        return self.ops / (op_id + '.json')

    def create(self, op: dict) -> dict:
        with self.lock():
            op = self._create_locked(op)
        self.publish()
        return op

    def create_unique(self, op: dict) -> tuple[dict, bool]:
        """Lookup and creation share one lock across all admission processes."""
        with self.lock():
            existing = self._find_request_locked(op)
            if existing is not None:
                return existing, False
            op = self._create_locked(op)
        return self._publish_operation(op), True

    def find_request(self, op: dict) -> dict | None:
        with self.lock():
            return self._find_request_locked(op)

    def _find_request_locked(self, op):
        """The operation this request repeats, or None.

        - A client_ref names one intended action in its requester's scope. The same ref returns that
          action's operation while it is open, unknown or done, so a retry, a lost reply or a resumed
          conversation never repeats it; one that ended with no effect (refused, failed before
          dispatch, interrupted) may run again. The same ref with other inputs is a conflict, unless
          only the owner's Telegram message moved (a newer one arrived before the retry): that is the
          same action.
        - Without the same ref, an identical request (capability, inputs, requester, owner instruction)
          is returned while still open or unknown: it is inspected, never doubled. Once it had an
          effect it is returned too when the row is not repeatable and the instruction is a Telegram
          message or a GitHub text (op['once']): a comment, a merge, a push or a Pod start happens once
          per instruction, whatever reference a regenerated turn picks. Repeatable rows (tests, CI, a
          command) run again under a new ref.
        """
        def key(record):
            ref = record.get('client_ref')
            return digest({'client_ref': ref, 'initiator': record.get('initiator')}) if ref else None
        request_key = key(op)
        for existing in self.list():
            state = existing.get('state')
            if request_key is not None and key(existing) == request_key:
                if existing.get('request_digest') != op['request_digest']:
                    # A generation change is meaningful for a new role admission. The same
                    # reference for a superseded instruction still names the consumed attempt.
                    superseded_retry = (existing.get('role_supersession')
                                        and all(existing.get(k) == op.get(k) for k in ('capability', 'args', 'verified_caller'))
                                        and request_source(existing.get('source')) == request_source(op.get('source')))
                    moved = (existing.get('inputs_digest') is not None
                             and existing.get('inputs_digest') == op.get('inputs_digest')
                             and (existing.get('source') or {}).get('kind') == 'telegram'
                             and (op.get('source') or {}).get('kind') == 'telegram')
                    if not (superseded_retry or moved):
                        raise RequestConflict('client_ref already binds different inputs in this requester scope.')
                if (state not in TERMINAL or may_have_effect(existing)
                        or existing.get('capability') == 'dev.roles.switch'):
                    return existing
                continue
            if existing.get('request_digest') != op['request_digest']:
                continue
            if state not in TERMINAL or (may_have_effect(existing) and (
                    op.get('once') or request_key is None and existing.get('role_supersession'))):
                return existing
        return None

    def _create_locked(self, op):
        self._read_state(allow_legacy=True)
        op = dict(op)
        op.setdefault('id', self.new_id())
        path = self.path_of(op['id'])
        if path.exists():
            raise StoreError('Operation exists: ' + op['id'])
        now = c.iso_now().isoformat()
        op.update(schema=SCHEMA, store_instance=self.meta()['instance'], created_at=now, updated_at=now,
                  history=[{'at': now, 'state': op.get('state', 'requested'), 'boot_id': boot_id()}])
        op.setdefault('state', 'requested')
        if op['state'] not in STATES:
            raise StoreError('Unknown state: ' + str(op['state']))
        finalize_failure(op)
        write_atomic(path, canonical(op))
        return op

    def read(self, op_id) -> dict:
        return read_json(self.path_of(op_id))

    def update(self, op_id, mutate) -> dict:
        """Apply mutate(op) under the store lock; a state change must be an allowed transition."""
        with self.lock():
            op = self.read(op_id)
            before = op['state']
            before_failure = dict(op['failure']) if isinstance(op.get('failure'), dict) else None
            mutate(op)
            after = op['state']
            if after != before or after == 'running':
                if after not in TRANSITIONS.get(before, set()) and not (after == before == 'running'):
                    raise StoreError('Refusing transition ' + before + ' -> ' + after + ' for ' + op_id)
            finalize_failure(op, before=before, before_failure=before_failure)
            if after != before:
                op.setdefault('history', []).append({'at': c.iso_now().isoformat(), 'state': after, 'boot_id': boot_id()})
            op['updated_at'] = c.iso_now().isoformat()
            write_atomic(self.path_of(op_id), canonical(op))
        return self._publish_operation(op)

    def _publish_operation(self, op: dict) -> dict:
        error = self.publish(report_control_error=True)
        return _OperationWithPublicationError(op, error) if error is not None else op

    def list(self, states=None, *, strict=False, cache=None, view=None, isolate_unreadable=False) -> list[dict]:
        if cache is None:
            return list(self._iter_ops(states, strict=strict, isolate_unreadable=isolate_unreadable))
        # An operation id that prune retired can be allocated again. A kept view belongs to the
        # prune generation it was read under, and any other generation empties the cache. A listing
        # that a prune overlapped is read again with nothing kept, so every file is read fresh.
        before = self.prune_generation()
        if before is None or cache.get(GENERATION) != before:
            cache.clear()
        ops = list(self._iter_ops(states, strict=strict, cache=cache, view=view))
        if before is not None and self.prune_generation() == before:
            cache[GENERATION] = before
            return ops
        cache.clear()
        if before is not None:  # a prune overlapped: read again, with nothing kept
            ops = list(self._iter_ops(states, strict=strict, cache=cache, view=view))
            cache.clear()
        return ops

    def prune_generation(self):
        """The token prune writes before it deletes anything; None when it cannot be read."""
        try:
            fd = os.open(self.prune_path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            return ''  # no prune has ever deleted an operation in this store
        except OSError:
            return None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > PRUNE_GENERATION_LIMIT:
                return None
            with os.fdopen(fd, 'rb', closefd=False) as stream:
                raw = stream.read(PRUNE_GENERATION_LIMIT + 1)
            if len(raw) > PRUNE_GENERATION_LIMIT:
                return None
            token = json.loads(raw).get('generation')
        except (OSError, ValueError, AttributeError):
            return None
        finally:
            os.close(fd)
        return token if isinstance(token, str) and token else None

    def _iter_ops(self, states=None, *, strict=False, cache=None, view=None, report_unreadable=False,
                  isolate_unreadable=False):
        """Read one operation at a time; public counts must not retain private history.

        A long-running reader may keep `cache` (its own dict) with `view`, the few fields it
        needs (always with `state`). A file whose inode, size and change times are unchanged then
        yields its kept view without being read again. Only a finished operation (TERMINAL: no
        transition leaves it) keeps a view, so every unfinished one, including any operation that
        reserves a resource, is read on every listing whatever the clock or timestamps do. A view
        is also kept only when the file changed at least RACY_NS before the read. Only strict
        listings are cached, so a kept view was always validated. `list` empties the cache when
        prune has deleted anything since, so a retired id that comes back is read as new.
        Publication reports unreadable files but refuses malformed rows to avoid publishing partial counts.
        Reconcile isolates damaged rows as unreadable so independent positive readbacks can still settle.
        Ordinary and strict listings keep their existing semantics.
        """
        if cache is not None and (not strict or view is None):
            raise ValueError('A cached operation listing is strict and keeps a view.')
        seen = set()
        for path in sorted(self.ops.glob('op-*.json')):
            # op-<id>.result.<n>.json are step results stored beside their operation.
            if not OP_ID.fullmatch(path.name[:-len('.json')]):
                continue
            key = None
            if cache is not None:
                seen.add(path.name)
                try:
                    info = os.lstat(path)
                    if time.time_ns() - info.st_ctime_ns >= RACY_NS:  # Never a racily clean file.
                        key = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                except OSError:
                    pass  # The read below decides; an unknown or recent file is never reused.
                kept = cache.get(path.name)
                if key is not None and kept is not None and kept[0] == key:
                    if states is None or kept[1].get('state') in states:
                        yield kept[1]
                    continue
            try:
                op = read_json(path)
            except (OSError, ValueError):
                if strict:
                    raise StoreError('Operation inventory unreadable: ' + path.name) from None
                if report_unreadable or isolate_unreadable:
                    yield {'state': 'unreadable'}
                continue
            except (StoreError, RecursionError):
                if strict or not isolate_unreadable:
                    raise
                yield {'state': 'unreadable'}
                continue
            if not isinstance(op, dict) or ((strict or isolate_unreadable) and (op.get('id') != path.stem
                    or not isinstance(op.get('state'), str) or op['state'] not in STATES
                    or not isinstance(op.get('capability'), str))):
                if isolate_unreadable and not strict:
                    yield {'state': 'unreadable'}
                    continue
                raise StoreError('Operation inventory malformed: ' + path.name)
            if cache is not None:
                # Stat before read: a file replaced in between is kept under its older key, so the
                # next listing reads it again. An unfinished operation is never kept.
                finished = op.get('state') in TERMINAL
                op = view(op)
                if key is not None and finished:
                    cache[path.name] = (key, op)
                else:
                    cache.pop(path.name, None)
            if states is None or op.get('state') in states:
                yield op
        if cache is not None:
            for name in set(cache) - seen - {GENERATION}:
                del cache[name]

    def prune(self, *, now=None, observe_days=3, other_days=30, keep=None, keep_with_inventory=None) -> list[str]:
        """Remove finished operations past their retention, with their step results. Observations
        (class O) go after `observe_days`, everything else after `other_days`; an open operation, one
        whose time cannot be read, or one a keeper still needs, is never removed. A keeper that needs
        other records can use `keep_with_inventory(op, operations)` with the complete strict inventory,
        read under the removal lock. Also discard settled owner.exec raw files and orphan raw files
        past `other_days`. Returns the removed ids."""
        import datetime
        now = now or c.iso_now()
        removed, due = [], []
        with self.lock():
            self._read_state(allow_legacy=True)
            operations = self.list(strict=True)
            for op in operations:
                if (op.get('state') not in TERMINAL or (keep is not None and keep(op))
                        or (keep_with_inventory is not None and keep_with_inventory(op, operations))):
                    continue
                try:
                    at = datetime.datetime.fromisoformat(op['updated_at'])
                except (KeyError, TypeError, ValueError):
                    continue
                days = observe_days if op.get('class') == 'O' else other_days
                if (now - at).total_seconds() < days * 86400:
                    continue
                due.append(op)
            self._prune_owner_raw(operations, now=now, days=other_days)
            if due:  # A new generation first: no cached view outlives the id it was read under.
                write_atomic(self.prune_path, canonical({'generation': secrets.token_hex(16)}))
            for op in due:
                for path in self.ops.glob(op['id'] + '.result.*.json'):
                    path.unlink(missing_ok=True)
                for path in self.ops.glob(op['id'] + '.result.*.output.log'):
                    path.unlink(missing_ok=True)
                self.path_of(op['id']).unlink(missing_ok=True)
                removed.append(op['id'])
        if removed:
            self.publish()
        return removed

    def _prune_owner_raw(self, operations, *, now, days):
        """Under the prune lock: never mistake an unreadable or open record for an orphan.

        Only exact raw basenames and regular files in the private owner folder are eligible;
        directory-relative stat/unlink never follow a planted folder or file symlink.
        """
        records = {op['id']: op for op in operations}
        try:
            fd = os.open(self.root / 'owner', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            return
        try:
            for name in os.listdir(fd):
                if not re.fullmatch(r'op-[0-9a-f]{12}\.(?:sh|log)', name):
                    continue
                op = records.get(name.rsplit('.', 1)[0])
                if op is not None and (op.get('capability') != 'owner.exec' or op.get('state') not in TERMINAL):
                    continue
                try:
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    if op is None and now.timestamp() - info.st_mtime <= days * 86400:
                        continue
                    os.unlink(name, dir_fd=fd)
                except FileNotFoundError:
                    pass  # Settlement can have removed its own raw files while prune held the record lock.
        finally:
            os.close(fd)

    def open_ops(self, *, strict=False) -> list[dict]:
        return [op for op in self.list(strict=strict) if op.get('state') not in TERMINAL]

    # ---------- the public, redacted view ----------

    def publish(self, *, report_control_error=False) -> ControlStateError | None:
        """pub/status.json: what anyone on the machine may read. No inputs, no plans, no nonces."""
        reader = _publication_reader.get()
        if reader is None or reader.store is not self or reader.pid != os.getpid():
            error = self._publish()
        else:
            # Order these publishers through the public write. This reader never takes Store.lock.
            with reader.lock:
                error = self._publish(reader.memo)
        return error if report_control_error else None

    def _publication_rows(self, memo):
        if memo is not None:
            try:
                return self.list(strict=True, cache=memo, view=lambda row: {'state': row['state']})
            except (OSError, ValueError, StoreError):
                # Preserve the public scan's unreadable and malformed-record behavior.
                memo.clear()
        return self._iter_ops(report_unreadable=True)

    def _publish(self, memo=None):
        try:
            state = self.state()
            counts = {}
            # Every publish builds fresh counts. Only revalidated terminal rows may reuse their state.
            for op in self._publication_rows(memo):
                counts[op.get('state', '?')] = counts.get(op.get('state', '?'), 0) + 1
        except ControlStateError as error:
            return error
        except (OSError, ValueError, StoreError):
            return
        setup = state.get('setup') or {}
        view = {'schema': SCHEMA, 'mode': state.get('mode'), 'epoch': state.get('epoch'),
                'ready': bool(setup), 'setup_at': setup.get('at'),
                'monitoring': (state.get('monitoring') or {}).get('state'),
                'installs': 'off' if self.foreign() else installs_display(state), 'operations': counts,
                'updated_at': c.iso_now().isoformat()}
        try:
            self.pub.mkdir(mode=0o755, parents=True, exist_ok=True)
            write_atomic(self.pub / 'status.json', canonical(view), mode=0o644)
        except OSError:
            pass


# ---------- Caller admission budget & diagnostics (relocated from om_work.py in R3) ----------
import contextvars
import sys

ADMISSION_SECONDS = 115
_admission = contextvars.ContextVar('om_admission_budget', default=None)
_admission_phase = contextvars.ContextVar('om_admission_phase', default=None)


def _admission_journal(value):
    try:
        encoded = json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(',', ':'))
        if len(encoded) > 8192:
            encoded = json.dumps({'event': 'diagnostic_omitted', 'phase': _admission_phase.get(),
                                  'reason': 'projection_limit'}, separators=(',', ':'))
        print('om-admission: ' + encoded, file=sys.stderr, flush=True)
    except (OSError, ValueError, TypeError):
        pass


def admission_diagnostic(event, **fields):
    """Bounded, nonsecret journal diagnostic for an active admission budget."""
    current = _admission.get()
    if current is not None:
        _admission_journal({'event': event, 'phase': _admission_phase.get(),
                            'deadline_ns': int(current['deadline'] * 1_000_000_000), **fields})


@contextlib.contextmanager
def refusal_field(field):
    """Mark a failed check with its code-owned field name."""
    try:
        yield
    except Exception as error:
        if not getattr(error, 'journal_field', None):
            error.journal_field = field
        raise


def refusal_detail(error, field, message):
    """Attach an installed check name and fixed explanation, preserving the wire exception."""
    error.journal_field = field
    error.journal_message = message
    return error


def checked_refusal_keys(obj, required, optional=(), *, field='request'):
    """Record schema names for missing keys. Unknown key names come from the caller."""
    optional = set(optional)
    try:
        c.checked_keys(obj, required, optional)
    except ValueError as error:
        if not isinstance(obj, dict):
            refusal_detail(error, field, 'Expected an object.')
        elif obj.keys() - required - optional:
            refusal_detail(error, field, 'The request contains unknown fields.')
        else:
            missing = sorted(required - obj.keys())
            missing_field = missing[0] if field == 'request' else field + '.' + missing[0]
            refusal_detail(error, missing_field, 'Required fields are missing: ' + ', '.join(missing) + '.')
        raise


def journal_refusal(error, field, *, message=None):
    """Write only code-owned diagnostics, even for a suppressed exception chain."""
    from om_admin_capabilities import Invalid

    exceptions, seen = [], set()
    while error is not None and id(error) not in seen and len(exceptions) < 8:
        seen.add(id(error))
        field = getattr(error, 'journal_field', None) or field
        entry = {'class': type(error).__name__}
        if isinstance(error, OSError) and type(error.errno) is int and error.errno in errno.errorcode:
            entry.update(errno=errno.errorcode[error.errno], message=os.strerror(error.errno))
        else:
            entry['message'] = getattr(error, 'journal_message', None) or (
                'Typed input failed validation.' if isinstance(error, Invalid)
                else 'Exception text withheld because it may include input values.')
        trace = error.__traceback__
        if trace is not None:
            while trace.tb_next is not None:
                trace = trace.tb_next
            code = trace.tb_frame.f_code
            entry['site'] = f'{os.path.basename(code.co_filename)}:{trace.tb_lineno}:{code.co_name}'
        exceptions.append(entry)
        # The wire reply may intentionally suppress context. Journal only the safe projection.
        error = error.__cause__ if error.__cause__ is not None else error.__context__
    record = {'event': 'refusal', 'field': field, 'exceptions': exceptions}
    if message is not None:
        record['message'] = message
    _admission_journal(record)


@contextlib.contextmanager
def admission_phase(name, **fields):
    if _admission.get() is None:
        yield
        return
    started = time.monotonic_ns()
    token = _admission_phase.set(name)
    try:
        yield
    finally:
        finished = time.monotonic_ns()
        admission_diagnostic('phase', start_ns=started, end_ns=finished,
                             elapsed_s=(finished - started) / 1_000_000_000, **fields)
        _admission_phase.reset(token)


def admission_deadline():
    current = _admission.get()
    return current['deadline'] if current is not None else None


def admission_check():
    current = _admission.get()
    if current is not None and time.monotonic() >= current['deadline']:
        from om_peer import Refusal
        raise Refusal('admission_deadline', 'The caller admission deadline expired; no further admission or start is '
                      'permitted. Earlier bookkeeping or attempted effects retain their original receipts; '
                      'this refusal is not proof of no effect or permission to retry.')
    if current is not None:
        for check in current['checks']:
            check()


@contextlib.contextmanager
def admission_budget(deadline_ns=None, *, check=None, seconds=None):
    from om_peer import Refusal
    if deadline_ns is not None and (type(deadline_ns) is not int or not 0 < deadline_ns < 2**63):
        raise Refusal('admission_budget', 'The local admission deadline must be a positive monotonic nanosecond integer.')
    parent = _admission.get()
    deadline = min(time.monotonic() + (ADMISSION_SECONDS if seconds is None else seconds),
                   deadline_ns / 1_000_000_000 if deadline_ns is not None else float('inf'),
                   admission_deadline() or float('inf'))
    checks = (parent or {}).get('checks', ()) + ((check,) if check is not None else ())
    token = _admission.set({'deadline': deadline, 'checks': checks})
    try:
        admission_check()
        yield
        admission_check()
    finally:
        _admission.reset(token)


@contextlib.contextmanager
def admission_lock(store):
    with admission_phase('records_lock'):
        with _admission_locked(store):
            yield


@contextlib.contextmanager
def _admission_locked(store):
    if admission_deadline() is None:
        with store.lock():
            yield
        return
    started = time.monotonic_ns()
    while True:
        admission_check()
        guard = store.lock(_blocking=False)
        try:
            guard.__enter__()
            break
        except LockBusy:
            time.sleep(min(.01, max(0, admission_deadline() - time.monotonic())))
    acquired = time.monotonic_ns()
    try:
        admission_check()
        yield
    finally:
        guard.__exit__(None, None, None)
        finished = time.monotonic_ns()
        admission_diagnostic('lock', phase_name='records_lock', start_ns=started,
                             acquired_ns=acquired, end_ns=finished,
                             elapsed_s=(finished - started) / 1_000_000_000,
                             wait_s=(acquired - started) / 1_000_000_000,
                             held_s=(finished - acquired) / 1_000_000_000)
