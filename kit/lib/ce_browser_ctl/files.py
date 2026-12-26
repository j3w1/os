"""Files the controller touches for clients: uploads, downloads, unpacked extensions, its own state.

Uploads: a path an agent names is resolved (realpath), must lie inside one of its principal's folders
(policy.upload_roots) and must not be a key, credential or environment file. The file is then
copied, through a descriptor opened without following links, into a staging folder the browser can
read (~/Downloads/ce-browser/.ce-uploads/session-<random>), and the browser gets the copy: what it reads is
what was checked, whatever happens to the original afterwards. Staged copies go when their session
ends and at every controller start.

Downloads are verified only inside ~/Downloads/ce-browser; extensions load only from ~/dev and
~/worktrees, which the browser unit can read, never with a manifest key that gives the id of an
extension CE loads itself (RESERVED_EXTENSION_IDS: the Password Manager, which the native host trusts),
and never with a manifest that could reach file: URLs (file_access): an unpacked load over CDP has file
access, and no browser policy keeps an extension's own requests from the files the browser unit can see.
The browser loads a copy of the checked folder that only the controller writes (stage_extension), never the
agent's folder: an extension reloads itself (chrome.runtime.reload) from where it was loaded, so a manifest
changed there after the check would take effect unchecked.
"""
from __future__ import annotations

import base64
import errno
import fcntl
import hashlib
import json
import os
import pathlib
import re
import shutil
import stat
import urllib.parse

from . import KIT, policy
from .control import Refused


def atomic_json(path: pathlib.Path, value) -> None:
    """Write a small state file, 0600, replaced in one step, never through a link."""
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name('.' + path.name + '.new')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump(value, f, indent=1)
        f.write('\n')
    os.replace(tmp, path)


def read_json(path: pathlib.Path, default=None, limit: int = 4 * 1024 * 1024):
    """A small JSON file, read only if it is a regular file (O_NONBLOCK: a FIFO there cannot hang the loop)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return default
    try:
        with os.fdopen(fd, 'rb') as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
                return default
            return json.loads(f.read(limit))
    except (OSError, ValueError):
        return default


def inside(path: pathlib.Path, roots) -> pathlib.Path | None:
    """The root that holds `path` (both resolved), or None."""
    for root in roots:
        try:
            real_root = pathlib.Path(os.path.realpath(root))
        except OSError:
            continue
        if path == real_root or real_root in path.parents:
            return real_root
    return None


def _open_exact(real: pathlib.Path, code: str) -> int:
    """A descriptor of exactly `real`, a regular file (no link anywhere on the way): the path that was checked is
    the file read. O_NONBLOCK, so a FIFO put there is refused instead of blocking the controller."""
    try:
        fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        raise Refused(code, 'No such file: ' + str(real)) from None
    except OSError as e:
        raise Refused(code, str(real) + ' cannot be opened (' + type(e).__name__ + ').') from None
    try:
        if os.readlink('/proc/self/fd/' + str(fd)) != str(real):
            raise Refused(code, 'The file moved while it was checked.')
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Refused(code, str(real) + ' is not a regular file.')
        return fd
    except BaseException:
        os.close(fd)
        raise


def check_upload(config, principal: str, path) -> pathlib.Path:
    """The resolved path of a file this principal may upload; Refused otherwise."""
    if not isinstance(path, str) or not path.startswith('/') or '\x00' in path:
        raise Refused('upload_path', 'Uploads name absolute file paths.')
    real = pathlib.Path(os.path.realpath(path))
    roots = policy.upload_roots(config, principal)
    root = inside(real, roots)
    if root is None:
        raise Refused('upload_path', 'You may upload files only from ' + ', '.join(str(r) for r in roots) + '.')
    if (real.name and policy.SECRET_NAMES.fullmatch(real.name)) or policy.SECRET_DIRS & set(real.relative_to(root).parts):
        raise Refused('upload_path', 'Keys, credentials and environment files are never uploaded.')
    if inside(real, [config.uploads, config.extension_copies]) is not None:
        raise Refused('upload_path', 'Name the original file, not a staged copy.')
    return real


def open_upload(config, principal, path):
    """Open an admitted regular file and keep its identity through the transfer."""
    return _open_upload_source(check_upload(config, principal, path))


def upload_visible(fd):
    """Refuse files carrying reserved upload markers, including unfinished publications."""
    try:
        attributes = os.listxattr(f'/proc/self/fd/{fd}')
    except OSError as error:
        return error.errno == errno.ENOTSUP
    return not any(key.startswith('user.ce_') and key.endswith('_upload') for key in attributes)


def _open_upload_source(real):
    fd = _open_exact(real, 'upload_path')
    try:
        if not upload_visible(fd):
            raise Refused('upload_path', 'The upload publication has not finished.')
        return fd
    except BaseException:
        os.close(fd)
        raise


def check_file_urls(config, value):
    """Check file targets without reading their contents; return canonical URLs, preserving outer schemes.

    Both the named path and its resolved target must pass the upload secret-name exclusions. Resolving before
    dispatch prevents a harmless-looking symlink from naming a private folder. No private path enters an error.
    """
    if isinstance(value, dict):
        return {k: check_file_urls(config, v) for k, v in value.items()}
    if isinstance(value, list):
        return [check_file_urls(config, v) for v in value]
    if not isinstance(value, str) or not policy.file_url(value):
        return value
    text = re.sub(r'[\t\n\r]', '', value).strip(''.join(chr(i) for i in range(33)))
    end = policy.FILE_URL.match(text.lower()).end()
    try:
        url = urllib.parse.urlsplit(text[end - 5:].replace('\\', '/'))
        name = urllib.parse.unquote(url.path, errors='strict')
        if url.netloc.lower() not in ('', 'localhost') or not name.startswith('/') or '\x00' in name:
            raise ValueError()
        named = pathlib.Path(name)
        real = named.resolve(strict=True)
        rules = policy.file_policy(config)
        for path in (named, real):
            if (set(rules['secret_dirs']) & set(path.parts)
                    or any(policy.SECRET_NAMES.fullmatch(p) for p in path.parts)
                    or inside(path, rules['blocked_roots']) is not None):
                raise ValueError()
        if not real.is_file():
            raise ValueError()
    except (ValueError, OSError, RuntimeError):
        raise Refused('file_url', 'Protected, missing or invalid file target; nothing was sent.') from None
    return text[:end - 5] + real.as_uri() + (('?' + url.query) if url.query else '') + (('#' + url.fragment) if url.fragment else '')


def stage_uploads(config, principal: str, session_dir: pathlib.Path, paths) -> list:
    """Check every path, then copy each into this session's staging folder; the staged paths, in order."""
    if not isinstance(paths, list) or not paths or len(paths) > policy.MAX_UPLOAD_FILES:
        raise Refused('upload_path', 'paths is a list of 1 to ' + str(policy.MAX_UPLOAD_FILES) + ' files.')
    checked = [check_upload(config, principal, p) for p in paths]
    return _stage_checked(config, checked, session_dir)


def stage_file_urls(config, session_dir: pathlib.Path, value, *, staged=None):
    """Open only checked copies: Chromium's permanent policy blocks every original file URL."""
    checked = check_file_urls(config, value)
    urls = [v for v in policy._strings(checked) if policy.file_url(v)]
    if not urls:
        return checked
    parts = [urllib.parse.urlsplit(v[policy.FILE_URL.match(v.lower()).end() - 5:]) for v in urls]
    copies = _stage_checked(config, [pathlib.Path(urllib.parse.unquote(u.path)) for u in parts], session_dir)
    if staged is not None:
        staged.extend(copies)
    replacements = iter(v[:policy.FILE_URL.match(v.lower()).end() - 5] + pathlib.Path(p).as_uri()
                        + (('?' + u.query) if u.query else '') + (('#' + u.fragment) if u.fragment else '')
                        for v, u, p in zip(urls, parts, copies))
    def replace(item):
        if isinstance(item, dict):
            return {k: replace(v) for k, v in item.items()}
        if isinstance(item, list):
            return [replace(v) for v in item]
        return next(replacements) if isinstance(item, str) and policy.file_url(item) else item
    return replace(checked)


def _stage_checked(config, checked, session_dir):
    """The existing upload copy port, shared by checked file-page originals."""
    session_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = os.open(session_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        # Serialize capacity checks and copies, including concurrent controller threads.
        fcntl.flock(lock, fcntl.LOCK_EX)
        existing = [p.lstat() for p in session_dir.rglob('*') if not p.is_dir()]
        if len(existing) + len(checked) > policy.MAX_SESSION_UPLOAD_FILES:
            raise Refused('upload_path', 'Too many staged files in this session.')
        return _copy_checked(config, checked, session_dir, sum(st.st_size for st in existing))
    finally:
        os.close(lock)


def _copy_checked(config, checked, session_dir, total):
    sources = []
    sizes = []
    try:
        for real in checked:
            fd = _open_upload_source(real)
            sources.append(fd)
            sizes.append(os.fstat(fd).st_size)
            total += sizes[-1]
            if total > policy.MAX_UPLOAD_BYTES:
                raise Refused('upload_path', 'Uploads are at most ' + str(policy.MAX_UPLOAD_BYTES // 2**20)
                              + ' MiB per session.')
        batch = session_dir / os.urandom(6).hex()
        out = []
        try:
            batch.mkdir(parents=True, mode=0o700)
            for real, fd, size in zip(checked, sources, sizes):
                target = batch / str(len(out)) / real.name
                target.parent.mkdir(mode=0o700)
                dst = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
                with os.fdopen(dst, 'wb') as w, os.fdopen(os.dup(fd), 'rb') as r:
                    remaining = size
                    while remaining:
                        chunk = r.read(min(remaining, 1024 * 1024))
                        if not chunk:
                            raise OSError('source changed')
                        w.write(chunk)
                        remaining -= len(chunk)
                    if r.read(1):
                        raise OSError('source grew')
                out.append(str(target))
        except OSError as e:
            clear_staging(batch)
            raise Refused('upload_failed', 'The file could not be staged (' + type(e).__name__ + ').') from None
        return out
    finally:
        for fd in sources:
            os.close(fd)


def clear_staging(path: pathlib.Path):
    shutil.rmtree(path, ignore_errors=True)


# ---------- downloads ----------

def verify_download(config, path, *, sha256: str | None = None, size: int | None = None,
                    max_bytes: int | None = None) -> dict:
    """Hash a finished download and compare the supplied size and digest."""
    if not isinstance(path, str) or not path.startswith('/'):
        raise Refused('download_path', 'Name the downloaded file by its absolute path.')
    real = pathlib.Path(os.path.realpath(path))
    if inside(real, [config.downloads]) is None or inside(real, [config.uploads, config.extension_copies]) is not None:
        raise Refused('download_path', 'Only files in ' + str(config.downloads) + ' are verified.')
    if real.suffix == '.crdownload':
        raise Refused('download_unfinished', 'The download has not finished.')
    if (sha256 is not None and not (isinstance(sha256, str) and len(sha256) == 64)) or \
            (size is not None and (not isinstance(size, int) or isinstance(size, bool))):
        raise Refused('invalid', 'sha256 is 64 hex digits and size a number of bytes.')
    fd = _open_exact(real, 'download_path')
    digest, total = hashlib.sha256(), 0
    try:
        with os.fdopen(fd, 'rb') as f:
            if not upload_visible(f.fileno()):
                raise Refused('download_unfinished', 'The upload publication has not finished.')
            if max_bytes is not None and os.fstat(f.fileno()).st_size > max_bytes:
                raise Refused('download_size', 'The finished download exceeds its allowed size.')
            for chunk in iter(lambda: f.read(1024 * 1024), b''):
                total += len(chunk)
                if max_bytes is not None and total > max_bytes:
                    raise Refused('download_size', 'The finished download exceeds its allowed size.')
                digest.update(chunk)
        out = {'path': str(real), 'size': total, 'sha256': digest.hexdigest()}
        if sha256 is not None:
            out['sha256_matches'] = out['sha256'] == sha256.lower()
        if size is not None:
            out['size_matches'] = total == size
    except OSError as e:
        raise Refused('download_path', 'The file could not be read (' + type(e).__name__ + ').') from None
    return out


# ---------- extensions ----------

RESERVED_EXTENSION_IDS = policy.RESERVED_EXTENSION_IDS
#: The CE extension as installed: what the launcher loads, and what CE loads again if a load replaced it.
CE_EXTENSION = KIT / 'browser/extension'
MAX_MANIFEST = 1024 * 1024
_ID_DIGITS = str.maketrans('0123456789abcdef', 'abcdefghijklmnop')
_PEM_HEAD, _PEM_KEY, _PEM_FOOT = '-----BEGIN', 'KEY-----', '-----END'


def extension_id(data: bytes) -> str:
    """Chromium's extension id of a manifest key's bytes, or of an unpacked folder's path when its manifest has no
    key (crx_file::id_util::GenerateId): the first 32 hex digits of their sha256, with 0-f written a-p."""
    return hashlib.sha256(data).hexdigest()[:32].translate(_ID_DIGITS)


def _collapse_whitespace(text: str) -> str:
    """base::CollapseWhitespaceASCII(text, true): runs of whitespace become one space, and runs that hold a line
    break, like those at either end, go."""
    out, run, newline = [], False, False
    for c in text:
        if c in ' \t\n\v\f\r':
            run, newline = True, newline or c in '\r\n'
            continue
        if run and out and not newline:
            out.append(' ')
        run = newline = False
        out.append(c)
    return ''.join(out)


def key_ids(key: str) -> tuple:
    """(the id Chromium gives a manifest `key`, or None, every id the key could give). Chromium reads the key with
    Extension::ParsePEMKeyBytes: a PEM block's body, then strict base64. It is read once more with every armour line
    and all whitespace taken out, so that no difference in reading hides an id."""
    exact = key
    if key.startswith(_PEM_HEAD):
        text = _collapse_whitespace(key)
        start, end = text.find(_PEM_KEY, len(_PEM_HEAD)), text.rfind(_PEM_FOOT)
        exact = text[start + len(_PEM_KEY):end] if 0 <= start and start + len(_PEM_KEY) < end else ''
    loose = ''.join(''.join(line.split()) for line in key.splitlines() if not line.strip().startswith('-----'))
    found = []
    for form in (exact, loose):
        try:
            data = base64.b64decode(form, validate=True)
        except (ValueError, TypeError):
            data = b''
        found.append(extension_id(data) if data else None)
    return found[0], {i for i in found if i}


class _Manifest(dict):
    repeated_key = False


def _manifest_object(pairs) -> _Manifest:
    obj = _Manifest(pairs)
    obj.repeated_key = sum(1 for k, _ in pairs if k == 'key') > 1
    return obj


def _without_comments(text: str) -> str:
    """JSON with the comments and trailing commas Chromium's manifest reader tolerates taken out (outside strings)."""
    out, i, quoted = [], 0, False
    while i < len(text):
        c = text[i]
        if quoted:
            out.append(text[i:i + 2] if c == '\\' else c)
            quoted = c != '"'
            i += 2 if c == '\\' else 1
            continue
        if text.startswith('//', i):                    # to the next \n, as Chromium 154 reads it
            end = text.find('\n', i)
            end = len(text) if end < 0 else end
            if '\r' in text[i:end].rstrip('\r'):        # a CRLF line end is no ambiguity
                raise ValueError('a carriage return inside a comment')       # read two ways: never guessed
            i = end
            continue
        if text.startswith('/*', i):
            end = text.find('*/', i + 2)
            if end < 0:
                raise ValueError('unterminated comment')
            out.append(' ')
            i = end + 2
            continue
        if c in '}]':
            k = len(out) - 1
            while k >= 0 and out[k].isspace():
                k -= 1
            if k >= 0 and out[k] == ',':
                del out[k]
        quoted = c == '"'
        out.append(c)
        i += 1
    return ''.join(out)


def read_manifest(folder: pathlib.Path) -> dict:
    """An extension folder's manifest.json as Chromium would read it; Refused when it cannot be read, so that CE
    never loads a folder whose key it could not check."""
    try:
        fd = _open_exact(folder / 'manifest.json', 'extension_path')
    except Refused:
        raise Refused('extension_path', str(folder) + ' has no readable manifest.json.') from None
    with os.fdopen(fd, 'rb') as f:
        data = f.read(MAX_MANIFEST + 1)
    text = data.decode('utf-8-sig', 'replace')
    manifest = None
    for attempt in (text, None):
        try:
            manifest = json.loads(attempt if attempt is not None else _without_comments(text), strict=False,
                                  object_pairs_hook=_manifest_object)
            break
        except ValueError:
            continue
    if len(data) > MAX_MANIFEST or not isinstance(manifest, _Manifest):
        raise Refused('extension_manifest', str(folder) + '/manifest.json is not a JSON object OS can read.')
    if manifest.repeated_key:
        raise Refused('extension_manifest', str(folder) + '/manifest.json names `key` more than once.')
    return manifest


def manifest_ids(folder: pathlib.Path, manifest: dict | None = None) -> tuple:
    """(the id Chromium gives this folder, every id its manifest key could give): from the key when the manifest
    (read here, unless the caller read it) has one, else from the folder's path. Refused for a key Chromium would not
    read."""
    manifest = read_manifest(folder) if manifest is None else manifest
    if 'key' not in manifest:
        own = extension_id(str(folder).encode())
        return own, {own}
    exact, ids = key_ids(manifest['key']) if isinstance(manifest['key'], str) else (None, set())
    if exact is None:
        raise Refused('extension_manifest', str(folder) + '/manifest.json has a `key` Chromium does not read.')
    return exact, ids


#: Manifest fields that hold match patterns for what an extension may reach (MV3 and MV2), each a list.
PATTERN_FIELDS = ('host_permissions', 'optional_host_permissions', 'permissions', 'optional_permissions')


def _reaches_files(pattern) -> bool:
    """Whether a match pattern covers file: URLs: <all_urls> or a file: scheme (in any case, around spaces). The *
    scheme of *://*/* is http and https only."""
    if not isinstance(pattern, str):
        return False
    text = pattern.strip().lower()
    return text == '<all_urls>' or text.startswith('file:')


#: API permissions that read local files on their own (live, with *://*/* alone): chrome.downloads.download({url:
#: 'file:///...'}) copies one into the download folder, where agents can upload it from; chrome.debugger sends
#: DOM.setFileInputFiles to a page, which then reads it.
FILE_PERMISSIONS = frozenset({'downloads', 'debugger'})


def file_access(manifest) -> str | None:
    """The first manifest entry that could reach file: URLs (`host_permissions: file:///*`), or None: the
    PATTERN_FIELDS lists, every content script's matches, and FILE_PERMISSIONS."""
    for name in PATTERN_FIELDS:
        values = manifest.get(name)
        for value in values if isinstance(values, list) else ():
            if _reaches_files(value) or (name.endswith('permissions') and 'host' not in name and isinstance(value, str)
                                         and value.strip().lower() in FILE_PERMISSIONS):
                return name + ': ' + value
    scripts = manifest.get('content_scripts')
    for i, script in enumerate(scripts if isinstance(scripts, list) else ()):
        matches = script.get('matches') if isinstance(script, dict) else None
        for value in matches if isinstance(matches, list) else ():
            if _reaches_files(value):
                return 'content_scripts[' + str(i) + '].matches: ' + value
    return None


def check_extension(config, path) -> pathlib.Path:
    """An unpacked extension folder under ~/dev or ~/worktrees with a manifest.json whose key is not one of CE's and
    that asks for no file: URLs."""
    if not isinstance(path, str) or not path.startswith('/'):
        raise Refused('extension_path', 'Name the extension folder by its absolute path.')
    real = pathlib.Path(os.path.realpath(path))
    roots = [config.home / n for n in config.extension_roots]
    if inside(real, roots) is None:
        raise Refused('extension_path', 'Extensions load only from ' + ', '.join(str(r) for r in roots)
                      + ', which the browser can read.')
    manifest = real / 'manifest.json'
    if not real.is_dir() or not manifest.is_file() or manifest.is_symlink():
        raise Refused('extension_path', str(real) + ' has no manifest.json.')
    check_manifest(real)
    return real


def check_manifest(folder: pathlib.Path):
    """Refused unless the folder's manifest carries no key of CE's and asks for no file: URLs."""
    _, ids = manifest_ids(folder)
    if ids & RESERVED_EXTENSION_IDS:
        raise Refused('extension_reserved', 'This manifest carries the key of the OS Password Manager extension: OS '
                      'never loads another folder under its id. Remove the `key` (or use a key of your own).')
    entry = file_access(read_manifest(folder))
    if entry is not None:
        raise Refused('extension_file_access', 'This manifest could reach local files (' + entry[:200] + '): an '
                      'extension an agent loads never gets file: URLs, through which it would read the owner\'s files '
                      'and the browser\'s profile. Use *://*/* (http and https) instead of a file: pattern or '
                      '<all_urls>; the downloads and debugger permissions reach local files as well, so they are not '
                      'loaded either.')


#: What a copy of an agent's extension may hold (files, bytes); a version control folder is left out.
MAX_EXTENSION_FILES = 20000
MAX_EXTENSION_BYTES = 256 * 1024 * 1024
NOT_COPIED = frozenset({'.git'})
#: At most this many of the paths a copy left out are named.
SKIPPED_NAMED = 20


def extension_copy(config, source: pathlib.Path) -> pathlib.Path:
    """Where the copy of an extension folder lives: one place per source folder, so a keyless extension keeps its id
    (Chromium's id of the copy's path) across loads."""
    return config.extension_copies / hashlib.sha256(str(source).encode()).hexdigest()[:32]


def stage_extension(config, source: pathlib.Path) -> tuple:
    """(the copy, the paths left out) of a checked extension folder: made through descriptors that follow no link,
    checked again, and put in place of the previous copy, so what the browser loads, and reloads, is what was checked.
    Links, anything but folders and regular files, and keys, credentials and environment files (policy.SECRET_NAMES,
    SECRET_DIRS) are left out; each file is copied at the size it had when opened. Refused over MAX_EXTENSION_FILES or
    _BYTES, for a file that grows while it is copied, or when the copy cannot be made. One copy at a time per folder
    (tools.load_extension holds its lock)."""
    dest = extension_copy(config, source)
    tmp = dest.with_name('.' + dest.name + '.' + os.urandom(4).hex())
    count = size = 0
    skipped = []
    try:
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        for dirpath, dirnames, filenames in os.walk(source, followlinks=False):
            here = pathlib.Path(dirpath)
            keep = []
            for d in sorted(dirnames):
                if d in NOT_COPIED:
                    continue
                if os.path.islink(here / d) or d in policy.SECRET_DIRS:
                    skipped.append(str((here / d).relative_to(source)))
                    continue
                keep.append(d)
            dirnames[:] = keep
            (tmp / here.relative_to(source)).mkdir(mode=0o700, parents=True, exist_ok=True)
            for name in sorted(filenames):
                path = here / name
                st = os.lstat(path)
                if not stat.S_ISREG(st.st_mode) or policy.SECRET_NAMES.fullmatch(name):
                    skipped.append(str(path.relative_to(source)))
                    continue
                fd = _open_exact(path, 'extension_path')
                with os.fdopen(fd, 'rb') as src, open(tmp / path.relative_to(source), 'xb') as out:
                    length = os.fstat(src.fileno()).st_size
                    count, size = count + 1, size + length
                    if count > MAX_EXTENSION_FILES or size > MAX_EXTENSION_BYTES:
                        raise Refused('extension_path', str(source) + ' holds more than ' + str(MAX_EXTENSION_FILES)
                                      + ' files or ' + str(MAX_EXTENSION_BYTES // (1024 * 1024)) + ' MiB.')
                    left = length
                    while left:
                        chunk = src.read(min(left, 1024 * 1024))
                        if not chunk:
                            break
                        out.write(chunk)
                        left -= len(chunk)
                    if src.read(1):
                        raise Refused('extension_path', str(path) + ' changed while it was copied; load it again.')
        check_manifest(tmp)
        if dest.exists():
            old = dest.with_name('.' + dest.name + '.old.' + os.urandom(4).hex())
            os.rename(dest, old)
            os.rename(tmp, dest)
            shutil.rmtree(old, ignore_errors=True)
        else:
            os.rename(tmp, dest)
    except OSError as e:
        shutil.rmtree(tmp, ignore_errors=True)
        raise Refused('extension_path', str(source) + ' could not be copied (' + type(e).__name__ + ').') from None
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return dest, skipped


def clear_partial_copies(config):
    """At start: copies left half made or half replaced by a controller that stopped (their names begin with a dot)."""
    try:
        names = os.listdir(config.extension_copies)
    except OSError:
        return
    for name in names:
        if name.startswith('.'):
            shutil.rmtree(config.extension_copies / name, ignore_errors=True)


def options_page(folder: pathlib.Path) -> str | None:
    manifest = read_json(folder / 'manifest.json', {}) or {}
    page = (manifest.get('options_ui') or {}).get('page') if isinstance(manifest.get('options_ui'), dict) else None
    page = page or manifest.get('options_page')
    return page.lstrip('/') if isinstance(page, str) and page and '..' not in page.split('/') else None


class ExtensionRegistry:
    """Unpacked extensions agents loaded: CDP loads last only for the browser's session, so the controller
    loads them again whenever a new engine connects (after a browser restart)."""

    def __init__(self, path: pathlib.Path):
        self.path = pathlib.Path(path)
        data = read_json(self.path, {}) or {}
        items = data.get('extensions') if isinstance(data, dict) else None
        self.items = [e for e in items if isinstance(e, dict) and isinstance(e.get('path'), str)
                      and e.get('id') not in RESERVED_EXTENSION_IDS] if isinstance(items, list) else []
        self.errors: dict = {}

    def save(self):
        atomic_json(self.path, {'schema': 1, 'extensions': self.items})

    def add(self, path: str, ext_id: str, by: str, at: str):
        if ext_id in RESERVED_EXTENSION_IDS:
            return
        self.items = [e for e in self.items if e['path'] != path and e.get('id') != ext_id]
        self.items.append({'path': path, 'id': ext_id, 'loaded_by': by, 'loaded_at': at})
        self.errors.pop(path, None)
        self.save()

    def drop(self, path: str):
        self.items = [e for e in self.items if e['path'] != path]
        self.save()

    def remove(self, ext_id: str) -> bool:
        before = len(self.items)
        self.items = [e for e in self.items if e.get('id') != ext_id]
        if len(self.items) != before:
            self.save()
            return True
        return False

    def path_of(self, ext_id: str) -> str | None:
        return next((e['path'] for e in self.items if e.get('id') == ext_id), None)

    def principal_of(self, ext_id: str) -> str | None:
        """The kind of principal that loaded this extension, or None when no agent did."""
        found = next((e for e in self.items if e.get('id') == ext_id), None)
        return str(found.get('loaded_by') or '').split(' ', 1)[0] if found else None

    def ids_of(self, principal: str) -> frozenset:
        """The ids of the extensions this principal loaded (`loaded_by` is its kind, then the session's label)."""
        return frozenset(e['id'] for e in self.items if isinstance(e.get('id'), str)
                         and str(e.get('loaded_by') or '').split(' ', 1)[0] == principal)
