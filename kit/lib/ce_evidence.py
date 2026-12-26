"""Read-only, redacted access to the owner's evidence and CE reports."""
from __future__ import annotations

import argparse
from collections import Counter
import errno
import hashlib
import heapq
import json
import os
from pathlib import Path
import re
import stat

from ce_core import HOME
from ce_redact import sanitize

MAX_FILE = 1024 * 1024
MAX_DISPLAY = 20000
CONTROLS = re.compile(r'[\x00-\x08\x0b-\x1f\x7f-\x9f]')
CSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
_ASCII_POSITIVE = re.compile(r'[0-9]{1,9}\Z')
_O_PATH = getattr(os, 'O_PATH', os.O_RDONLY)
_DIR_STEP_FLAGS = _O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_DIR_READ_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class EvidenceError(ValueError):
    """Structured evidence refusal, keeping ValueError compatibility for existing callers."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def roots():
    return (HOME / 'evidence', HOME / '.local/state/ce-dev/reports')


_PATH_CONTROL = re.compile(r'[\x00-\x1f\x7f-\x9f]')


def resolve_evidence_path(rel_parts):
    """Resolve a validated relative path strictly under ~/evidence, refusing traversal and symlinks."""
    if not isinstance(rel_parts, (tuple, list)) or not rel_parts:
        raise EvidenceError('not_allowed', 'Choose a file under ~/evidence.')
    clean = []
    for part in rel_parts:
        if (not isinstance(part, str) or not part or part in ('.', '..')
                or '/' in part or '\\' in part
                or _PATH_CONTROL.search(part) or any(0xD800 <= ord(ch) <= 0xDFFF for ch in part)):
            raise EvidenceError('not_allowed', 'Choose a file under ~/evidence.')
        if len(part.encode('utf-8')) > 255:
            raise EvidenceError('not_allowed', 'Choose a file under ~/evidence.')
        clean.append(part)
    root = Path(os.path.abspath(roots()[0]))
    home = Path(os.path.abspath(HOME))
    candidate = root.joinpath(*clean)
    try:
        candidate.relative_to(root)
    except ValueError:
        raise EvidenceError('not_allowed', 'Choose a file under ~/evidence.') from None
    current = home
    for part in (None, *candidate.relative_to(home).parts):
        if part is not None:
            current /= part
        if current.is_symlink():
            raise EvidenceError('not_allowed', 'Evidence symlinks are not followed: ' + str(current))
    if not candidate.resolve().is_relative_to(root.resolve()):
        raise EvidenceError('not_allowed', 'Choose a file under ~/evidence.')
    return candidate


def _allowed(path):
    path = Path(os.path.abspath(Path(path).expanduser()))
    for root in roots():
        try:
            path.relative_to(root)
        except ValueError:
            continue
        current = HOME
        for part in (None, *path.relative_to(HOME).parts):
            if part is not None:
                current /= part
            if current.is_symlink():
                raise EvidenceError('not_allowed', 'Evidence symlinks are not followed: ' + str(current))
        if path.resolve().is_relative_to(root.resolve()):
            return path
    raise EvidenceError('not_allowed', 'Choose a file under ~/evidence or the OS reports folder.')


def relative(path):
    """evidence/<repo>/<task>/... or reports/...: the path the owner reads it by."""
    path = Path(path)
    for root, name in zip(roots(), ('evidence', 'reports')):
        try:
            return str(Path(name) / path.relative_to(root))
        except ValueError:
            continue
    return str(path)


def _group(root_name, relative_parts):
    """One project folder under ~/evidence, loose evidence files, or the CE reports."""
    if root_name == 'reports':
        return 'reports'
    return 'evidence/' + relative_parts[0] if len(relative_parts) > 1 else 'evidence'


def _positive(value):
    if isinstance(value, bool):
        raise EvidenceError('invalid_limit', 'The limit must be a positive whole number.')
    if isinstance(value, str):
        if not _ASCII_POSITIVE.fullmatch(value):
            raise EvidenceError('invalid_limit', 'The limit must be a positive whole number.')
        number = int(value)
    elif isinstance(value, int):
        number = value
    else:
        raise EvidenceError('invalid_limit', 'The limit must be a positive whole number.')
    if number < 1:
        raise EvidenceError('invalid_limit', 'The limit must be a positive whole number.')
    return number


def _open_root_dir(root: Path, root_name: str, errors: list[str]) -> int | None:
    """Open an allowed root directory without following symlinks on any path component."""
    resolved_root = Path(os.path.abspath(root))
    parts = resolved_root.parts
    if not parts:
        return None
    cur_fd = os.open(resolved_root.anchor, _DIR_STEP_FLAGS)
    current = Path(resolved_root.anchor)
    try:
        for index, part in enumerate(parts[1:], start=1):
            current = current / part
            is_last = index == len(parts) - 1
            flags = _DIR_READ_FLAGS if is_last else _DIR_STEP_FLAGS
            try:
                next_fd = os.open(part, flags, dir_fd=cur_fd)
            except FileNotFoundError:
                return None
            except OSError as error:
                if error.errno == errno.ELOOP:
                    if is_last:
                        errors.append(f'{root_name}: not a real folder, so it is not listed')
                    else:
                        errors.append(f'{root_name}: Evidence symlinks are not followed: {current}')
                elif error.errno == errno.ENOTDIR:
                    errors.append(f'{root_name}: not a real folder, so it is not listed')
                else:
                    errors.append(f'{root_name}: {error.strerror or type(error).__name__}')
                return None
            os.close(cur_fd)
            cur_fd = next_fd
        result, cur_fd = cur_fd, -1
        return result
    finally:
        if cur_fd >= 0:
            os.close(cur_fd)


def _open_subpath(root_fd: int, rel_dir: tuple[str, ...]) -> int:
    """Step hand-over-hand from `root_fd` to `rel_dir` without following symlinks."""
    cur_fd = root_fd
    try:
        for index, part in enumerate(rel_dir):
            if not part or part in ('.', '..') or '/' in part:
                raise OSError(errno.EINVAL, 'Invalid path component')
            flags = _DIR_READ_FLAGS if index == len(rel_dir) - 1 else _DIR_STEP_FLAGS
            next_fd = os.open(part, flags, dir_fd=cur_fd)
            if cur_fd != root_fd:
                os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except Exception:
        if cur_fd != root_fd:
            os.close(cur_fd)
        raise


def list_files(limit=400, *, include_tree=False):
    """Every allowed regular file is counted; at most `limit` of them are returned.

    Within each group (a project folder under ~/evidence, loose evidence files, the CE
    reports) files are newest first. The rows shown are taken from the groups in turn,
    reports first, so one large project cannot hide the reports or the other projects.
    A folder that could not be read is named in `errors`: an empty listing with errors
    is unknown, not empty. Only the best `limit` rows of each group are kept in memory.
    Directories are traversed strictly by no-follow directory descriptors anchored at
    each root, with each subdirectory descriptor closed immediately after scanning.
    """
    limit = _positive(limit)
    best, totals, newest, errors = {}, {}, {}, []
    dir_totals, dir_newest = {}, {}

    for root, root_name in zip(roots(), ('evidence', 'reports')):
        root_fd = _open_root_dir(root, root_name, errors)
        if root_fd is None:
            continue
        try:
            root_info = os.fstat(root_fd)
            visited = {(root_info.st_dev, root_info.st_ino)}
            pending = [()]
            while pending:
                rel_dir = pending.pop()
                folder_path = root.joinpath(*rel_dir) if rel_dir else root
                if rel_dir:
                    try:
                        dir_fd = _open_subpath(root_fd, rel_dir)
                    except (FileNotFoundError, NotADirectoryError):
                        continue
                    except OSError as error:
                        if error.errno == errno.ELOOP:
                            continue
                        errors.append(f'{relative(folder_path)}: {error.strerror or type(error).__name__}')
                        continue
                else:
                    dir_fd = root_fd
                try:
                    if rel_dir:
                        dir_info = os.fstat(dir_fd)
                        dir_id = (dir_info.st_dev, dir_info.st_ino)
                        if dir_id in visited:
                            continue
                        visited.add(dir_id)
                    try:
                        names = sorted(os.listdir(dir_fd))
                    except OSError as error:
                        errors.append(f'{relative(folder_path)}: {error.strerror or type(error).__name__}')
                        continue
                    subdirs = []
                    for name in names:
                        if not name or name in ('.', '..') or '/' in name:
                            continue
                        try:
                            info = os.lstat(name, dir_fd=dir_fd)
                        except FileNotFoundError:
                            continue   # removed while it was being listed
                        except OSError as error:
                            errors.append(f'{relative(folder_path / name)}: {error.strerror or type(error).__name__}')
                            continue
                        if stat.S_ISDIR(info.st_mode):
                            subdirs.append(rel_dir + (name,))
                            continue
                        if not stat.S_ISREG(info.st_mode):
                            continue
                        path = folder_path / name
                        rel_parts = (root_name, *rel_dir, name)
                        group = _group(root_name, (*rel_dir, name))
                        totals[group] = totals.get(group, 0) + 1
                        if group not in newest or info.st_mtime_ns > newest[group]:
                            newest[group] = info.st_mtime_ns
                        if include_tree:
                            for depth in range(1, len(rel_parts)):
                                prefix = rel_parts[:depth]
                                dir_totals[prefix] = dir_totals.get(prefix, 0) + 1
                                if prefix not in dir_newest or info.st_mtime_ns > dir_newest[prefix]:
                                    dir_newest[prefix] = info.st_mtime_ns
                        row = (info.st_mtime_ns, str(path), info.st_size,
                               'evidence' if root_name == 'evidence' else 'report', rel_parts)
                        heap = best.setdefault(group, [])
                        if len(heap) < limit:
                            heapq.heappush(heap, row)
                        else:
                            heapq.heappushpop(heap, row)
                    for sub in reversed(subdirs):
                        pending.append(sub)
                finally:
                    if dir_fd != root_fd:
                        os.close(dir_fd)
        finally:
            os.close(root_fd)

    order = sorted(totals, key=lambda g: (g != 'reports', -newest[g], g))
    ranked = {g: sorted(best[g], reverse=True) for g in order}
    shown = dict.fromkeys(order, 0)
    left = limit
    while left:
        took = False
        for g in order:
            if left and shown[g] < len(ranked[g]):
                shown[g] += 1
                left -= 1
                took = True
        if not took:
            break
    total = sum(totals.values())
    if not include_tree:
        rows = [{'path': path, 'size': size, 'kind': kind}
                for g in order for _, path, size, kind, _ in ranked[g][:shown[g]]]
        return {'files': rows, 'total': total, 'truncated': len(rows) < total,
                'groups': [{'name': g, 'total': totals[g], 'shown': shown[g]} for g in order],
                'errors': errors}
    rows = []
    subfolders = Counter(prefix[:-1] for prefix in dir_totals if len(prefix) > 1)
    folders = {}
    for g in order:
        for mtime_ns, path, size, kind, rel_parts in ranked[g][:shown[g]]:
            rows.append({'path': path, 'size': size, 'kind': kind,
                         'mtime_ns': mtime_ns, 'rel_parts': rel_parts})
            for depth in range(1, len(rel_parts)):
                prefix = rel_parts[:depth]
                if prefix not in folders:
                    folders[prefix] = {'total': dir_totals[prefix], 'newest_ns': dir_newest[prefix],
                                       'folders': subfolders[prefix]}
    return {'files': rows, 'total': total, 'truncated': len(rows) < total,
            'groups': [{'name': g, 'total': totals[g], 'shown': shown[g]} for g in order],
            'folders': folders,
            'errors': errors}


def display(text):
    """Normalize terminal controls, then redact the complete display text.

    Evidence is written by agents and read on the owner's terminal. Removing only the
    known ANSI forms left resets, DCS passthrough, cursor saves, carriage-return
    overwrites, C1 controls and unterminated OSC titles active, so every C0 control
    except newline and tab, ESC, DEL and all C1 controls are removed. Only CSI
    sequences are interpreted: an OSC payload must not swallow ordinary report
    lines. Redacting after normalization also catches secrets split by controls."""
    plain = CONTROLS.sub('', CSI.sub('', text))
    return sanitize(plain)[0]


def label(text):
    """`display` for one line: a newline or tab in a name is shown as \\n or \\t."""
    clean = display(text)
    if clean.endswith('\n') and not text.endswith('\n'):
        clean = clean[:-1]   # a redacted assignment is written back as a whole line
    return clean.replace('\n', '\\n').replace('\t', '\\t')


def label_parts(path):
    """Redacted display segments for a path under `roots()`, applying `label()` per segment."""
    rel = relative(path)
    parts = Path(rel).parts
    if not parts or parts[0] not in ('evidence', 'reports'):
        raise EvidenceError('not_allowed', 'Choose a file under ~/evidence or the OS reports folder.')
    return [label(part) for part in parts]


def _read_regular_bytes(path):
    """Open an already-validated path without following symlinks and return (raw_bytes, st_size)."""
    parent = os.open(path.anchor, _DIR_STEP_FLAGS)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, _DIR_STEP_FLAGS, dir_fd=parent)
            os.close(parent)
            parent = child
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise EvidenceError('not_regular', 'Choose a regular evidence file.')
        if info.st_size > MAX_FILE:
            raise EvidenceError('too_large', 'Choose a regular evidence file of at most 1 MiB.')
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            raw = stream.read(MAX_FILE + 1)
        if len(raw) > MAX_FILE:
            raise EvidenceError('too_large', 'Evidence file grew beyond the 1 MiB read limit.')
        return raw, info.st_size
    finally:
        os.close(fd)


def read_file_with_meta(path):
    """Read and redact an allowed evidence/report file, returning (display_text, size, sha256) from one safe fd."""
    path = _allowed(path)
    # Pin each parent without following links, including a link swapped after
    # validation. Evidence is writable by agents; the owner reads it here.
    raw, size = _read_regular_bytes(path)
    if b'\0' in raw:
        raise EvidenceError('binary', 'Binary evidence is not shown as terminal text.')
    try:
        decoded = raw.decode('utf-8', errors='strict')
    except UnicodeDecodeError:
        raise EvidenceError('binary', 'Binary evidence is not shown as terminal text.') from None
    # Redact the whole permitted file before cutting the visible excerpt.
    text = display(decoded)
    shown = text[:MAX_DISPLAY] + ('\n[Display truncated]\n' if len(text) > MAX_DISPLAY else '')
    return shown, size, hashlib.sha256(raw).hexdigest()


def read_file(path):
    return read_file_with_meta(path)[0]


def evidence_file_sha256(rel_parts):
    """Return SHA-256 hex of a regular ~/evidence file without following symlinks, or None if unavailable."""
    try:
        candidate = resolve_evidence_path(rel_parts)
        raw, _ = _read_regular_bytes(candidate)
    except (EvidenceError, OSError):
        return None
    return hashlib.sha256(raw).hexdigest()


def main(argv=None):
    ap = argparse.ArgumentParser(prog='omctl evidence')
    commands = ap.add_subparsers(dest='action', required=True)
    listing = commands.add_parser('list')
    listing.add_argument('--json', action='store_true')
    listing.add_argument('--limit', type=_limit, default=400)
    commands.add_parser('view').add_argument('path')
    args = ap.parse_args(argv)
    if args.action == 'view':
        print(read_file(args.path))
        return 0
    found = list_files(args.limit)
    if args.json:
        from ce_redact import scrub_json
        print(json.dumps(scrub_json(found), indent=2))
    else:
        print(render(found))
    return 1 if found['errors'] else 0


def _limit(value):
    try:
        return _positive(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


def summary(found):
    """Shown, total and whether the listing is complete, in one sentence."""
    shown, total = len(found['files']), found['total']
    if found['errors'] and not total:
        return f"Nothing could be listed: {len(found['errors'])} folder(s) not readable. This is unknown, not empty."
    if not total:
        return 'No evidence or reports recorded yet.'
    said = (f'Showing {shown} of {total} files (partial: newest first in each folder, taken in turn).'
            if found['truncated'] else f'Showing all {total} files.')
    if found['errors']:
        said += f" Incomplete: {len(found['errors'])} folder(s) not readable."
    return said


def render(found):
    lines = [f"{r['kind']:8} {r['size']:9}B  {label(r['path'])}" for r in found['files']]
    if found['truncated']:
        lines.append('per folder (shown/total): ' + ', '.join(
            f"{label(g['name'])} {g['shown']}/{g['total']}" for g in found['groups']))
    lines += ['not readable: ' + label(e) for e in found['errors']]
    lines.append(summary(found) + (' Use --limit N to show more.' if found['truncated'] else ''))
    return '\n'.join(lines)
