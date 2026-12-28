"""Shared generated-file updates with drift prompts and small rollback copies."""
from __future__ import annotations
import contextlib,ctypes,difflib,errno,hashlib,json,os,pathlib,re,secrets,stat,sys,time
from om_core import ROLLBACK,VAR,atomic,uidgid
STATE=VAR/'install-files.json'
MAX_MANAGED_BYTES=4*1024*1024
_RENAME_NOREPLACE=1
_RENAME_EXCHANGE=2
_HUNK_RE=re.compile(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@')


AUTO=set()
# A drift conflict is content nobody has reviewed: the whole point of REPLACE is that a
# human reads the diff first. No command line may pre-answer it.
NEVER_AUTO={'REPLACE'}
# Installed-code-only scoped exact-diff REPLACE approvals (never a CLI or JSON parameter).
_REPLACE_APPROVAL=[]


class DetachedConfirmationRequired(ValueError):
    exit_codes = {'REPLACE': 75, 'DRAINED': 76}

    def __init__(self, phrase, message):
        self.exit_code = self.exit_codes[phrase]
        super().__init__(f'Detached release requires {phrase} from j3w1. {message}')


class ReplaceApproval:
    """Exact-diff REPLACE approval bound to verified per-path hashes and a live recheck hook."""
    def __init__(self, entries, *, check=None, on_progress=None):
        if isinstance(entries, dict):
            self.entries = {str(k): dict(v) for k, v in entries.items()}
        else:
            self.entries = {str(e['path']): dict(e) for e in entries}
        self.check = check
        self.applied = set()
        self.identities = {}
        self.rollbacks = {}
        self.intents = {}
        self.on_progress = on_progress

    def verify_replace(self, path, raw: bytes, target_text: str):
        key = str(path)
        entry = self.entries.get(key)
        if not entry or entry.get('kind') != 'replace':
            raise ValueError('replace_diff_changed: unapproved managed file for REPLACE: ' + key)
        if hashlib.sha256(raw).hexdigest() != entry.get('current_sha256'):
            raise ValueError('replace_diff_changed: managed file changed since the REPLACE card was issued: ' + key)
        if hashlib.sha256(target_text.encode('utf-8')).hexdigest() != entry.get('target_sha256'):
            raise ValueError('replace_diff_changed: proposed managed content changed since the REPLACE card was issued: ' + key)
        if self.check is not None:
            self.check()

    def verify_retire(self, path, raw: bytes):
        key = str(path)
        entry = self.entries.get(key)
        if not entry or entry.get('kind') != 'retire':
            raise ValueError('replace_diff_changed: unapproved retired managed file for REPLACE: ' + key)
        if hashlib.sha256(raw).hexdigest() != entry.get('current_sha256'):
            raise ValueError('replace_diff_changed: retired managed file changed since the REPLACE card was issued: ' + key)
        if self.check is not None:
            self.check()

    def record_intent(self, path, rollback_path, staged_path):
        key = str(path)
        self.rollbacks[key] = str(rollback_path)
        self.intents[key] = str(staged_path)
        if self.on_progress is not None:
            self.on_progress(self)

    def record_applied(self, path, installed=None):
        key = str(path)
        self.applied.add(key)
        if installed is not None:
            self.identities[key] = (installed.st_dev, installed.st_ino)
        if self.on_progress is not None:
            self.on_progress(self)

    def finish(self, path):
        self.intents.pop(str(path), None)
        if self.on_progress is not None:
            self.on_progress(self)


@contextlib.contextmanager
def replace_approval(entries, *, check=None, on_progress=None):
    """Scope exact-diff verified REPLACE writes/retirements inside installed root code only."""
    approval = ReplaceApproval(entries, check=check, on_progress=on_progress)
    _REPLACE_APPROVAL.append(approval)
    try:
        yield approval
    finally:
        _REPLACE_APPROVAL.pop()


def _split_lf(text: str) -> list[str]:
    """Split strictly on LF (\\n), preserving CR (\\r) and exact presence/absence of trailing LF."""
    if not text:
        return []
    return re.findall(r'[^\n]*\n|[^\n]+', text)


def unified_diff_text(current: str, target: str, path, *, tofile: str | None = None, kind: str = 'replace') -> str:
    """Canonical byte-exact unified diff text (no ANSI colour codes) for REPLACE review and hashing.

    Always emits a non-empty file section for retired empty files, emits standard
    '\\ No newline at end of file' markers when a line lacks trailing LF, and preserves CR bytes.
    """
    to_label = tofile if tofile is not None else (str(path) + ' (kit)')
    if kind == 'retire' and current == '':
        return f'--- {path}\n+++ {to_label}\n@@ -0,0 +0,0 @@\n'
    raw_lines = list(difflib.unified_diff(
        _split_lf(current), _split_lf(target),
        fromfile=str(path), tofile=to_label,
    ))
    if not raw_lines:
        if kind == 'retire':
            return f'--- {path}\n+++ {to_label}\n@@ -0,0 +0,0 @@\n'
        return ''
    out = []
    for idx, line in enumerate(raw_lines):
        if idx < 2 or line.startswith('@@'):
            out.append(line if line.endswith('\n') else line + '\n')
        elif line.endswith('\n'):
            out.append(line)
        else:
            out.append(line + '\n\\ No newline at end of file\n')
    return ''.join(out)


def diff_counts(diff: str) -> tuple[int, int, int]:
    """(total diff lines, added lines, removed lines) counting hunk body lines accurately.

    Source lines starting with '++' or '--' become '+++' / '---' inside hunk bodies and are
    counted accurately because hunk line budgets from @@ headers distinguish headers from bodies.
    """
    lines = _split_lf(diff)
    added = removed = 0
    old_rem = new_rem = 0
    for raw in lines:
        line = raw[:-1] if raw.endswith('\n') else raw
        if old_rem == 0 and new_rem == 0:
            m = _HUNK_RE.match(line)
            if m:
                old_rem = int(m.group(2)) if m.group(2) is not None else 1
                new_rem = int(m.group(4)) if m.group(4) is not None else 1
            continue
        if line == '\\ No newline at end of file':
            continue
        if line.startswith('+'):
            added += 1
            if new_rem > 0:
                new_rem -= 1
        elif line.startswith('-'):
            removed += 1
            if old_rem > 0:
                old_rem -= 1
        elif line.startswith(' '):
            if old_rem > 0:
                old_rem -= 1
            if new_rem > 0:
                new_rem -= 1
    return len(lines), added, removed


def _open_parent_nofollow(path: pathlib.Path) -> int:
    """Walk from / one component at a time with O_NOFOLLOW|O_DIRECTORY to pin path.parent."""
    if not path.is_absolute():
        raise ValueError('Refusing relative managed path: ' + str(path))
    if any(part in ('', '.', '..') for part in path.parts[1:]):
        raise ValueError('Refusing non-canonical managed path: ' + str(path))
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in path.parent.parts[1:]:
            try:
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            except FileNotFoundError:
                raise
            except OSError as exc:
                try:
                    if stat.S_ISLNK(os.stat(part, dir_fd=fd, follow_symlinks=False).st_mode):
                        raise ValueError('Refusing managed-file symlink ancestor: ' + str(path)) from None
                except OSError:
                    pass
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError('Refusing unsafe managed-file parent: ' + str(path)) from None
                raise
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_regular_stable(path, *, max_bytes: int = MAX_MANAGED_BYTES, require_single_link: bool = False) -> tuple[os.stat_result | None, bytes | None]:
    """Single bounded descriptor-relative read verifying stable bytes and inode identity.

    Returns (None, None) if the file or an ancestor directory does not exist.
    Raises ValueError on symlinks, non-regular files (FIFOs/devices/sockets/dirs),
    hard-linked files (when require_single_link), oversized files, or mid-read edits.
    """
    path = pathlib.Path(path)
    try:
        dir_fd = _open_parent_nofollow(path)
    except FileNotFoundError:
        return None, None
    try:
        st1, raw1 = _read_regular_at(dir_fd, path.name, path, max_bytes=max_bytes,
                                     require_single_link=require_single_link)
        if st1 is None:
            return None, None
        st2, raw2 = _read_regular_at(dir_fd, path.name, path, max_bytes=max_bytes,
                                     require_single_link=require_single_link)
        if st2 is None or (st2.st_dev, st2.st_ino) != (st1.st_dev, st1.st_ino) or raw2 != raw1:
            raise ValueError('Managed file changed while it was read: ' + str(path))
        return st1, raw1
    finally:
        os.close(dir_fd)


def _renameat2_exchange(dir_fd: int, src_name: str, dst_name: str) -> None:
    _renameat2(dir_fd, src_name, dst_name, _RENAME_EXCHANGE)


def _renameat2(dir_fd: int, src_name: str, dst_name: str, flag: int) -> None:
    rename = getattr(ctypes.CDLL(None, use_errno=True), 'renameat2', None)
    if rename is None:
        raise ValueError('Kernel renameat2 is unavailable; refusing unsafe commit.')
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(dir_fd, os.fsencode(src_name), dir_fd, os.fsencode(dst_name), flag):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def never_auto(phrase) -> bool:
    return phrase in NEVER_AUTO


def pacman_answers() -> list:
    """pacman's own prompts take its default answers only when PACKAGES was pre-authorized (--yes).
    A typed PACKAGES keeps pacman's prompts for the owner to read. A conflict's default is no, so a
    conflicting transaction still stops."""
    return ['--noconfirm'] if 'PACKAGES' in AUTO else []


def authorize(*phrases):
    """Pre-answer named confirmations for this process, from an explicit command-line flag.

    Each phrase must be authorized by name, so a flag can never answer a question the
    caller did not know it was answering."""
    refused={p for p in phrases if never_auto(p)}
    if refused:
        raise ValueError('Refusing to pre-authorize '+', '.join(sorted(refused))
                         +': a drift conflict means content nobody has reviewed, and an administrator decision'
                         ' is the owner\'s own. Answer it at a terminal.')
    AUTO.update(phrases)


def _ask(message,phrase):
    """The question, styled on a terminal: the risk in warning colour, the word to type bold.

    On a terminal the question stands on its own line and the explanation after it is
    wrapped and muted underneath, after a blank line that separates it from the plan
    above. Plain everywhere else, and the phrase compared is always the bare word."""
    if phrase in ('REPLACE', 'DRAINED') and os.environ.get('OM_DETACHED_RELEASE') == '1':
        raise DetachedConfirmationRequired(phrase, message)
    from omctl.style import detect
    st=detect(sys.stdout)
    if st.plain: return st,message
    icon='drain' if phrase=='DRAINED' else 'warn'
    head,sep,rest=message.partition('? ')
    lines=['',st.icon(icon)+st.paint(head+'?' if sep else message,'warn')]
    if sep and rest.strip(): lines+=[st.muted(line) for line in st.wrap(rest.strip(),indent=3)]
    return st,'\n'.join(lines)


def _typed(st,phrase,prompt=None):
    return prompt or ('Type '+st.command(phrase)+' to continue: ')


class ConfirmationRequired(ValueError):
    """Raised when interactive confirmation is required or declined before a change."""

    def __init__(self, message, *, phrase=None):
        super().__init__(message)
        self.phrase = phrase


def confirm(message,phrase='APPLY'):
    st,shown=_ask(message,phrase)
    if phrase in AUTO and not never_auto(phrase):
        print(shown);print(st.muted('('+phrase+' pre-authorized on the command line)'));return
    if not sys.stdin.isatty(): raise ConfirmationRequired(message+'; interactive confirmation required.', phrase=phrase)
    print(shown)
    try:
        typed = input(_typed(st,phrase))
    except EOFError as error:
        raise ConfirmationRequired(message+'; interactive confirmation required.', phrase=phrase) from error
    if typed!=phrase: raise ConfirmationRequired('Cancelled; confirmation did not match.', phrase=phrase)


def offer(message,phrase='APPLY',prompt=None):
    """Optional escalation: returns True only on an exact phrase match.

    Unlike confirm(), declining is a normal outcome rather than an error, so a
    caller can ask mid-operation without turning 'not now' into a failed run.
    Anything that is not the exact phrase — including a non-interactive stdin —
    declines, because the disruptive branch must never be reached by accident.
    """
    st,shown=_ask(message,phrase)
    if phrase in AUTO and not never_auto(phrase):
        print(shown);print(st.muted('('+phrase+' pre-authorized on the command line)'));return True
    print(shown)
    if not sys.stdin.isatty():
        print(st.muted('(not a terminal; deferring)'))
        return False
    try:
        answer=input(prompt or ('Type '+st.command(phrase)+' to continue, or press Enter to defer: ')).strip()
    except EOFError:
        return False
    if answer==phrase: return True
    if answer: print(st.muted('Not '+phrase+'; deferring.'))
    return False


def diff_text(current,text,name):
    """The difference REPLACE asks about: coloured on a styled stderr, verbatim otherwise."""
    from omctl.style import detect
    st=detect(sys.stderr)
    lines=[]
    for line in difflib.unified_diff(current.splitlines(True),text.splitlines(True),fromfile=name,tofile='proposed'):
        body=line.rstrip('\n');end=line[len(body):]
        role='' if st.plain else ('heading' if line.startswith(('---','+++')) else 'ok' if line.startswith('+')
                                  else 'error' if line.startswith('-') else 'info' if line.startswith('@@') else '')
        lines.append((st.paint(body,role) if role else body)+end)
    return ''.join(lines)


def managed_write(path,text,mode=0o644,force=False,owner=False,*,writer=None,unattended=False,uid=None,gid=None):
    # Installed callers may supply their existing guarded atomic port. This is
    # never a command/JSON parameter; default callers retain the original path.
    write=atomic if writer is None else writer
    if not callable(write):raise ValueError('Invalid managed-file writer.')
    path=pathlib.Path(path)
    if path.is_symlink(): raise ValueError('Refusing generated-file symlink: '+str(path))
    approval=_REPLACE_APPROVAL[-1] if _REPLACE_APPROVAL else None
    if approval is not None and not force and not unattended:
        dir_fd=_open_parent_nofollow(path)
        tmp_name=None
        try:
            st1,raw1=_read_regular_at(dir_fd,path.name,path,require_single_link=True)
            if st1 is None:
                raise ValueError('replace_diff_changed: managed file disappeared before REPLACE: '+str(path))
            state=json.loads(STATE.read_text()) if STATE.exists() else {}
            known=state.get(str(path))
            target_bytes=text.encode('utf-8')
            digest=hashlib.sha256(target_bytes).hexdigest()
            if hashlib.sha256(raw1).hexdigest()==known:
                raise ValueError('replace_diff_changed: managed file is no longer hand-edited: '+str(path))
            approval.verify_replace(path,raw1,text)
            # Stage output inside the pinned parent dir_fd and set mode & ownership on that fd before commit.
            if owner:
                target_uid,target_gid=uidgid()
            else:
                target_uid,target_gid=uid,gid
            tmp_name='.'+path.name+'.om-replace-'+secrets.token_hex(8)
            tfd=os.open(tmp_name,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW|os.O_CLOEXEC,0o600,dir_fd=dir_fd)
            try:
                view=memoryview(target_bytes)
                while view:
                    view=view[os.write(tfd,view):]
                os.fchmod(tfd,mode)
                if target_uid is not None or target_gid is not None:
                    os.fchown(tfd,target_uid if target_uid is not None else -1,
                              target_gid if target_gid is not None else -1)
                os.fsync(tfd)
                staged_stat=os.fstat(tfd)
            finally:
                os.close(tfd)
            # Write rollback copy of exact reviewed bytes (blocking prep).
            backup=_write_rollback_bytes(path,raw1)
            approval.record_intent(path,backup,path.with_name(tmp_name))
            try:
                approval.verify_replace(path,raw1,text)
                st3,raw3=_read_regular_at(dir_fd,path.name,path,require_single_link=True)
                if st3 is None or (st3.st_dev,st3.st_ino)!=(st1.st_dev,st1.st_ino) or raw3!=raw1:
                    raise ValueError('replace_diff_changed: managed file changed before final write: '+str(path))
            except (ValueError,OSError):
                approval.finish(path)
                raise
            # Atomic exchange: tmp_name receives the exact inode replaced at path.name so a competing
            # concurrent edit is detected and restored/preserved rather than silently overwritten.
            _renameat2_exchange(dir_fd,tmp_name,path.name)
            displaced,tmp_name=tmp_name,None  # the displaced inode is no longer ours to discard
            try:
                st_swapped,raw_swapped=_read_regular_at(dir_fd,displaced,path,require_single_link=True)
            except (OSError,ValueError):
                st_swapped,raw_swapped=None,None
            if (st_swapped is None or (st_swapped.st_dev,st_swapped.st_ino)!=(st1.st_dev,st1.st_ino)
                    or raw_swapped!=raw1):
                # Competing edit won the race: preserve or restore it and fail closed.
                try:
                    cur_info=os.stat(path.name,dir_fd=dir_fd,follow_symlinks=False)
                    if (cur_info.st_dev,cur_info.st_ino)==(staged_stat.st_dev,staged_stat.st_ino):
                        _renameat2_exchange(dir_fd,displaced,path.name)
                        moved,moved_raw=_read_regular_at(dir_fd,displaced,path)
                        if (moved is not None and (moved.st_dev,moved.st_ino)==(staged_stat.st_dev,staged_stat.st_ino)
                                and moved_raw==target_bytes):
                            os.unlink(displaced,dir_fd=dir_fd)
                            approval.finish(path)
                except (OSError,ValueError):
                    pass
                os.fsync(dir_fd)
                raise ValueError('replace_diff_changed: competing concurrent edit detected and preserved for '+str(path))
            approval.record_applied(path,staged_stat)
            os.unlink(displaced,dir_fd=dir_fd)
            os.fsync(dir_fd)
            state[str(path)]=digest
            write(STATE,json.dumps(state,indent=2)+'\n',0o600)
            _sync_parent(STATE)
            installed,raw=_read_regular_at(dir_fd,path.name,path,require_single_link=True)
            if (installed is None or (installed.st_dev,installed.st_ino)!=(staged_stat.st_dev,staged_stat.st_ino)
                    or raw!=target_bytes):
                raise ValueError('replace_diff_changed: managed file changed after the reviewed write: '+str(path))
            approval.finish(path)
            return True
        finally:
            if tmp_name is not None:
                try:
                    os.unlink(tmp_name,dir_fd=dir_fd)
                except OSError:
                    pass
            os.close(dir_fd)
    current=path.read_text() if path.exists() else None
    state=json.loads(STATE.read_text()) if STATE.exists() else {}
    digest=hashlib.sha256(text.encode()).hexdigest()
    if current==text:
        if writer is None:os.chmod(path,mode)
        else:write(path,text,mode)  # mode/adoption must also cross the caller's fence
        if owner: os.chown(path,*uidgid())
        # Adopt exact stock bytes too: older generators did not keep provenance.
        # The next release must recognise this value even when its template changes.
        if state.get(str(path))!=digest:
            state[str(path)]=digest
            write(STATE,json.dumps(state,indent=2)+'\n',0o600)
        return False
    known=state.get(str(path))
    if current is not None and hashlib.sha256(current.encode()).hexdigest()!=known and not force:
        if unattended:raise ValueError('policy_drift')
        print(diff_text(current,text,str(path)),file=sys.stderr)
        if os.environ.get('OM_DETACHED_RELEASE') == '1':
            raise DetachedConfirmationRequired('REPLACE', 'Review existing configuration at ' + str(path))
        if owner and not sys.stdin.isatty():
            # /etc drift can wait for a terminal; a hand-edited shell config must never
            # be replaced by an unattended run that has nobody to show the diff to.
            raise ValueError('Refusing to replace hand-edited '+str(path)+' non-interactively. '
                             'Rerun from a terminal to review the diff, or move your changes into the documented local override file.')
        confirm('Existing configuration is not the last kit-generated value: '+str(path),'REPLACE')
    if current is not None:
        write(_rollback_path(path),current,0o600)
    write(path,text,mode)
    if owner: os.chown(path,*uidgid())
    state[str(path)]=digest
    write(STATE,json.dumps(state,indent=2)+'\n',0o600)
    return True


def hand_edit_conflicts(changes, non_symlink_aliases=()) -> list[str]:
    """Read-only list of managed or alias paths that have local hand edits before an install."""
    found = [c.subject for c in changes if getattr(c, 'action', None) in ('conflict', 'unmanaged')]
    for alias in non_symlink_aliases:
        text = str(alias)
        if text not in found:
            found.append(text)
    return found


def managed_diff(path,text,*,ledger=None):
    """What managed_write would do for `path`, without doing it.

    'unchanged', 'new', 'changed' (the last kit-generated value, replaced without
    asking), 'conflict' (content nobody reviewed; REPLACE at a terminal) or
    'not_tested'.

    Refuses symlinks and non-regular files (such as FIFOs) before reading."""
    path=pathlib.Path(path)
    try:
        info=os.lstat(path)
    except FileNotFoundError:
        try: os.stat(path.parent)
        except OSError: return 'not_tested'
        return 'new'
    except OSError:
        return 'not_tested'
    if not stat.S_ISREG(info.st_mode): return 'conflict'
    try: current=path.read_text(newline='')
    except TypeError:
        try: current=path.read_text()
        except OSError: return 'not_tested'
    except OSError: return 'not_tested'
    if current==text: return 'unchanged'
    if ledger is None:
        try: known=(json.loads(STATE.read_text()) if STATE.exists() else {}).get(str(path))
        except (OSError,ValueError): return 'not_tested'
    else:
        known=ledger.get(str(path))
    return 'changed' if hashlib.sha256(current.encode()).hexdigest()==known else 'conflict'


def managed_owner_write(path,text,mode=0o644,force=False):
    """A generated file inside the owner's home.

    atomic() sets mode but never ownership, so every /etc call site is fine leaving the
    file root-owned; a file in ~ must belong to j3w1 or the owner's own shell cannot
    read it back. Drift handling is stricter here for the reason in managed_write."""
    return managed_write(path,text,mode,force,owner=True)


def _read_all(fd, max_bytes: int = MAX_MANAGED_BYTES) -> bytes:
    chunks=[]
    total=0
    while True:
        chunk=os.read(fd,65536)
        if not chunk: break
        total+=len(chunk)
        if total>max_bytes:
            raise ValueError('Managed file exceeds maximum inspectable size ('+str(max_bytes)+' bytes).')
        chunks.append(chunk)
    return b''.join(chunks)


def _forget_ledger_entry(path):
    """Drop one retired key from STATE, preserving every other entry in the shared ledger."""
    if not STATE.exists(): return
    state=json.loads(STATE.read_text())
    key=str(path)
    if key not in state: return
    del state[key]
    atomic(STATE,json.dumps(state,indent=2)+'\n',0o600)
    _sync_parent(STATE)


def _sync_parent(path):
    fd=_open_parent_nofollow(path)
    try: os.fsync(fd)
    finally: os.close(fd)


def _rollback_path(path):
    # Keep a readable basename while separating identical names in different directories.
    key = hashlib.sha256(os.fsencode(os.path.abspath(path))).hexdigest()
    return ROLLBACK / f'managed-{time.time_ns()}-{key}-{path.name[:40]}'


def _write_rollback_bytes(path,raw: bytes):
    # Approval journals can retain this path. Keep it outside release retention.
    import om_admin_store as st
    backup=ROLLBACK/(str(time.time_ns())+'-'+path.name)
    backup.parent.mkdir(parents=True,exist_ok=True)
    st.write_atomic(backup,raw)
    return backup


def _read_regular_at(dir_fd,name,full_path,*,max_bytes: int = MAX_MANAGED_BYTES,require_single_link: bool = False):
    """Open `name` under `dir_fd` without following symlinks or blocking on FIFOs.

    Returns (stat_result, raw_bytes), or (None, None) if already absent.
    Raises ValueError on symlinks, non-regular files, oversized files, or mid-read edits.
    """
    try:
        fd=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC,dir_fd=dir_fd)
    except FileNotFoundError:
        return None,None
    except OSError as exc:
        if exc.errno==errno.ELOOP:
            raise ValueError('Refusing managed-file symlink: '+str(full_path)) from None
        raise
    try:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('Refusing non-regular managed file: '+str(full_path))
        if require_single_link and info.st_nlink != 1:
            raise ValueError('Refusing hard-linked managed file: '+str(full_path))
        if info.st_size > max_bytes:
            raise ValueError('Managed file exceeds maximum inspectable size: '+str(full_path))
        raw=_read_all(fd, max_bytes=max_bytes)
        after=os.fstat(fd)
        if (after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns)!=(info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns) or len(raw)!=info.st_size:
            raise ValueError('Managed file changed while being read: '+str(full_path))
        return info,raw
    finally:
        os.close(fd)


def managed_retire_diff(path,known):
    """What managed_retire would do for a retired ledger entry `path`, without changing it.

    'forget' (already absent; drop the ledger entry without asking),
    'remove' (matches its recorded hash; remove and drop without asking),
    'conflict' (hand-edited, symlink, or non-regular; REPLACE at a terminal or refuse),
    or 'not_tested' (unreadable from this context).
    """
    path=pathlib.Path(path)
    if not path.is_absolute(): return 'conflict'
    try:
        dir_fd=_open_parent_nofollow(path)
    except FileNotFoundError:
        return 'forget'
    except ValueError:
        return 'conflict'
    except OSError:
        return 'not_tested'
    try:
        try:
            info,raw=_read_regular_at(dir_fd,path.name,path,max_bytes=MAX_MANAGED_BYTES)
        except ValueError:
            return 'conflict'
        except OSError:
            return 'not_tested'
        if info is None: return 'forget'
    finally:
        os.close(dir_fd)
    return 'remove' if hashlib.sha256(raw).hexdigest()==known else 'conflict'


def _finalize_retire_unlink(dir_fd,path,expected_stat,expected_raw,before_unlink,*,approval=None,backup=None):
    """Atomically take the directory entry, then verify which inode moved before removing it."""
    check = approval.check if approval is not None else None
    held = '.' + path.name + '.om-retire-' + secrets.token_hex(8)
    if approval is not None:
        approval.record_intent(path,backup,path.with_name(held))
    if before_unlink is not None:
        if check is not None:
            check()
        before_unlink()
    st3,raw3=_read_regular_at(dir_fd,path.name,path,max_bytes=MAX_MANAGED_BYTES)
    if st3 is None:
        if approval is not None:
            approval.finish(path)
            raise ValueError('replace_diff_changed: retired managed file disappeared: '+str(path))
        _forget_ledger_entry(path)
        return 'forgotten'
    if (st3.st_dev,st3.st_ino)!=(expected_stat.st_dev,expected_stat.st_ino) or raw3!=expected_raw:
        if approval is not None:
            approval.finish(path)
        raise ValueError('Retired managed file changed before unlink; retained: '+str(path))
    if check is not None:
        try:
            check()
        except (OSError,ValueError):
            approval.finish(path)
            raise
    _renameat2(dir_fd,path.name,held,_RENAME_NOREPLACE)
    try:
        moved,raw=_read_regular_at(dir_fd,held,path,require_single_link=approval is not None)
        matched=(moved is not None
                 and (moved.st_dev,moved.st_ino)==(expected_stat.st_dev,expected_stat.st_ino)
                 and raw==expected_raw)
    except (OSError,ValueError):
        matched=False
    if not matched:
        try:
            _renameat2(dir_fd,held,path.name,_RENAME_NOREPLACE)
        except OSError:
            raise ValueError('Competing retired file preserved at '+str(path.with_name(held))) from None
        os.fsync(dir_fd)
        if approval is not None:
            approval.finish(path)
        raise ValueError('Retired managed file changed before unlink; retained: '+str(path))
    if approval is not None:
        approval.record_applied(path)
    os.unlink(held,dir_fd=dir_fd)
    os.fsync(dir_fd)
    try:
        os.stat(path.name,dir_fd=dir_fd,follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        raise ValueError('A competing retired managed file was retained: '+str(path))
    _forget_ledger_entry(path)
    if approval is not None:
        approval.finish(path)
    return 'removed'


def managed_retire(path,known=None,*,before_unlink=None,allow_untracked=False,absent_only=False):
    """Reconcile a recorded managed path that the current kit no longer generates.

    - Already absent: drop the ledger entry without prompting ('forgotten').
    - Regular file matching its recorded hash: unlink and drop without prompting ('removed').
    - Hand-edited regular file: show the diff and path, offer owner-terminal REPLACE as a
      removal; on REPLACE save a rollback copy, unlink and drop ('removed'); on decline keep
      both the file and the ledger entry ('retained').
    - Symlinks, symlinked parents, non-regular files, or mid-check modifications are refused
      so unsafe paths and concurrent edits are never silently deleted.
    - Optional `before_unlink` runs only after removal is confirmed and re-verified, right
      before unlinking (e.g. disabling/stopping a retired systemd unit).
    - With `absent_only`, present files are retained without reading or unlinking them.
    """
    if before_unlink is not None and not callable(before_unlink):
        raise ValueError('Invalid before_unlink hook.')
    path=pathlib.Path(path)
    if not path.is_absolute():
        raise ValueError('Refusing relative retired managed path: '+str(path))
    state=json.loads(STATE.read_text()) if STATE.exists() else {}
    if str(path) not in state and not allow_untracked: return 'absent'
    recorded=state.get(str(path)) if known is None else known
    approval=_REPLACE_APPROVAL[-1] if _REPLACE_APPROVAL else None
    try:
        dir_fd=_open_parent_nofollow(path)
    except FileNotFoundError:
        if approval is not None:
            raise ValueError('replace_diff_changed: retired managed file parent disappeared: '+str(path)) from None
        _forget_ledger_entry(path)
        return 'forgotten'
    try:
        if absent_only:
            try:
                os.stat(path.name,dir_fd=dir_fd,follow_symlinks=False)
            except FileNotFoundError:
                st1,raw=None,None
            else:
                return 'retained'
        else:
            st1,raw=_read_regular_at(dir_fd,path.name,path,max_bytes=MAX_MANAGED_BYTES)
        if st1 is None:
            if approval is not None and str(path) in approval.entries:
                raise ValueError('replace_diff_changed: retired managed file disappeared before REPLACE: '+str(path))
            _forget_ledger_entry(path)
            return 'forgotten'
        known_hashes = recorded if isinstance(recorded, (set, frozenset)) else ({recorded} if recorded is not None else set())
        if hashlib.sha256(raw).hexdigest() in known_hashes:
            if approval is not None and str(path) in approval.entries:
                raise ValueError('replace_diff_changed: retired managed file is no longer hand-edited: '+str(path))
            # Re-verify before hook/unlink so a concurrent edit cannot be silently removed.
            st2,raw2=_read_regular_at(dir_fd,path.name,path,max_bytes=MAX_MANAGED_BYTES)
            if st2 is None:
                _forget_ledger_entry(path)
                return 'forgotten'
            if (st2.st_dev,st2.st_ino)==(st1.st_dev,st1.st_ino) and raw2==raw:
                return _finalize_retire_unlink(dir_fd,path,st1,raw,before_unlink)
            # File changed between read and unlink; fall through to the hand-edited path.
            st1,raw=st2,raw2
        if approval is not None:
            approval.verify_retire(path,raw)
        else:
            print(diff_text(raw.decode('utf-8',errors='replace'),'',str(path)),file=sys.stderr)
            if not offer('Remove hand-edited retired configuration '+str(path)+'? '
                         'This file is no longer generated by OS; a rollback copy will be retained.','REPLACE'):
                return 'retained'
        st2,raw2=_read_regular_at(dir_fd,path.name,path,max_bytes=MAX_MANAGED_BYTES)
        if st2 is None:
            if approval is not None:
                raise ValueError('replace_diff_changed: retired managed file disappeared during REPLACE verification: '+str(path))
            _forget_ledger_entry(path)
            return 'forgotten'
        if (st2.st_dev,st2.st_ino)!=(st1.st_dev,st1.st_ino) or raw2!=raw:
            raise ValueError('Retired managed file changed during REPLACE confirmation; retained: '+str(path))
        backup=_write_rollback_bytes(path,raw)
        return _finalize_retire_unlink(dir_fd,path,st1,raw,before_unlink,approval=approval,backup=backup)
    finally:
        os.close(dir_fd)
