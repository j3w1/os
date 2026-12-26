"""Inspect outgoing data without exposing matches or reading paths from a checkout as code."""
import datetime
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import tarfile
import zipfile
import zlib
from io import BytesIO
from xml.etree import ElementTree

CONFIG = Path('/etc/ce-dev')
ROOT_UID = 0
WORDS = 'private-words'
REVIEWS = 'picture-reviews'
WRITES = {'github.issue.create', 'github.issue.edit', 'github.issue.comment', 'github.pr.create', 'git.push'}
MAX_BINARY_TEXT = 1024 * 1024
LIMIT = 16 * MAX_BINARY_TEXT
PATTERNS = (
    re.compile(r'-----BEGIN (?:OPENSSH|RSA|EC|DSA|ENCRYPTED) PRIVATE KEY-----'),
    re.compile(r'\bgh[pousr]_[A-Za-z0-9]{30,}\b'),
    re.compile(r'\bgithub_pat_[A-Za-z0-9_]{50,}\b'),
    re.compile(r'\bdop_v1_[a-f0-9]{50,}\b'),
    re.compile(r'orca://pair\?code=[A-Za-z0-9_-]{40,}'),
    re.compile(r'\bnapi_[A-Za-z0-9_-]{30,}\b'),
    re.compile(r'\bsk-ant-[A-Za-z0-9_-]{30,}\b'),
    re.compile(r'\btskey-[A-Za-z0-9-]{20,}\b'),
    re.compile(r'(?<![A-Za-z0-9_])(?:bot)?\d{5,15}:[A-Za-z0-9_-]{30,}'),  # a Telegram bot token
)

# Standard JPEG luminance and chrominance Huffman codes resemble Telegram tokens.
JPEG_TABLES = tuple(digits + ':CDEFGHIJSTUVWXYZcdefghijstuvwxyz' for digits in ('456789', '56789'))


def inflate_text(data):
    stream = zlib.decompressobj()
    text = stream.decompress(data, MAX_BINARY_TEXT + 1)
    if len(text) > MAX_BINARY_TEXT or not stream.eof or stream.unused_data:
        raise ValueError('invalid compressed PNG text')
    return text


def png_text(data):
    if not data.startswith(b'\x89PNG\r\n\x1a\n'):
        raise ValueError('invalid PNG signature')
    offset = 8
    while offset + 12 <= len(data):
        length = int.from_bytes(data[offset:offset + 4], 'big')
        label = data[offset + 4:offset + 8]
        end = offset + 8 + length
        if end + 4 > len(data):
            raise ValueError('truncated PNG chunk')
        if zlib.crc32(data[offset + 4:end]) != int.from_bytes(data[end:end + 4], 'big'):
            raise ValueError('invalid PNG checksum')
        chunk = data[offset + 8:end]
        offset = end + 4
        if label == b'IEND':
            if length or offset != len(data):
                raise ValueError('invalid PNG ending')
            return
        if label == b'tEXt':
            yield chunk.decode('latin-1')
        elif label == b'zTXt':
            keyword, payload = chunk.split(b'\0', 1)
            if not payload.startswith(b'\0'):
                raise ValueError('invalid PNG compression method')
            yield keyword.decode('latin-1')
            yield inflate_text(payload[1:]).decode('latin-1')
        elif label == b'iTXt':
            keyword, payload = chunk.split(b'\0', 1)
            flag, method = payload[:2]
            if flag not in (0, 1) or method != 0:
                raise ValueError('invalid PNG international text')
            language, translated, text = payload[2:].split(b'\0', 2)
            yield keyword.decode('latin-1')
            yield language.decode('ascii')
            yield translated.decode('utf-8')
            yield (inflate_text(text) if flag else text).decode('utf-8')
    raise ValueError('missing PNG ending')


class Refused(Exception):
    """Only fixed diagnostics or checked locations may cross this boundary."""


def policy_names(capability):
    if capability == 'git.push':
        return WORDS, REVIEWS
    return (WORDS,) if capability in WRITES else ()


def overflow_owner():
    ranges = [(int(a), int(a) + int(n)) for a, _, n in (
        line.split() for line in Path('/proc/self/uid_map').read_text().splitlines() if line.strip())]
    if not ranges or any(a <= 0 < b for a, b in ranges):
        return None
    uid = int(Path('/proc/sys/kernel/overflowuid').read_text())
    return None if any(a <= uid < b for a, b in ranges) else uid


def policy_file(name):
    from ce_core import uidgid
    dir_fd = None
    try:
        dir_fd = os.open(CONFIG, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd), 'rb') as stream:
            info = os.fstat(stream.fileno())
            owner_ok = info.st_uid == ROOT_UID
            if not owner_ok and ROOT_UID == 0 and (uid := overflow_owner()) is not None:
                parent = os.fstat(dir_fd)
                owner_ok = (info.st_uid == uid and parent.st_uid == uid and not parent.st_mode & 0o022
                            and not os.access('.', os.W_OK, dir_fd=dir_fd, effective_ids=True)
                            and not os.access(name, os.W_OK, dir_fd=dir_fd, effective_ids=True, follow_symlinks=False))
            if (stat.S_ISREG(info.st_mode) and owner_ok and not info.st_mode & 0o037
                    and (not info.st_mode & 0o040 or info.st_gid == uidgid()[1])
                    and 0 < info.st_size <= 256 * 1024):
                data = stream.read(info.st_size + 1)
                if len(data) == info.st_size:
                    return data
    except (OSError, KeyError, ValueError):
        pass
    finally:
        if dir_fd is not None:
            os.close(dir_fd)
    return b''


def _timeout(*_):
    raise Refused('Privacy pattern time limit reached.')


def rules(raw):
    found = []
    try:
        for number, line in enumerate(raw.decode().split('\n'), 1):
            line = line.removesuffix('\r')
            if not line.strip() or line.startswith('#'):
                continue
            kind, _, value = line.partition(':')
            if kind not in ('literal', 'regex') or not value.strip():
                raise ValueError
            pattern = re.compile(re.escape(value) if kind == 'literal' else value, re.I)
            if pattern.search(''):
                raise ValueError
            found.append((number, pattern))
    except (ValueError, re.error, OverflowError, RecursionError):
        raise Refused('Invalid privacy list rule.') from None
    if not found:
        raise Refused('Privacy list missing, unsafe, unreadable or empty.')
    return found


def reviewed(raw):
    for line in raw.decode().splitlines():
        row = json.loads(line)
        if isinstance(row.get('reader'), str) and row['reader'].strip():
            datetime.date.fromisoformat(row['date'])
            yield row['path'], row['sha256']


def git(repo, *args):
    result = subprocess.run(['/usr/bin/git', '--no-replace-objects', '--no-lazy-fetch', *args], cwd=repo,
                            capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
    if result.returncode:
        raise Refused('Unreadable Git object or ref. Fetch missing history before pushing.')
    return result.stdout


class Scan:
    def __init__(self, credentials=None):
        def read(name):
            if credentials is None:
                return policy_file(name)
            try:
                return (Path(credentials) / name).read_bytes()
            except OSError:
                return b''
        self.rules = [('secret', pattern) for pattern in PATTERNS] + rules(read(WORDS))
        self.read = read
        self.reviews = None
        self.issues = []
        self.pictures = []
        self.remaining = 256 * MAX_BINARY_TEXT
        self.seen = set()

    def report(self):
        return '\n'.join([*self.issues, *self.pictures, 'FAIL' if self.issues else 'PASS'])

    def require_clean(self):
        if self.issues:
            raise Refused('\n'.join(self.issues[:20]))

    def text(self, place, value):
        old = signal.signal(signal.SIGALRM, _timeout)
        signal.setitimer(signal.ITIMER_REAL, 2)
        try:
            for number, pattern in self.rules:
                previous, line = 0, 1
                for match in pattern.finditer(value):
                    if pattern is PATTERNS[-1] and match.group() in JPEG_TABLES:
                        continue
                    line += value.count('\n', previous, match.start())
                    previous = match.start()
                    self.issues.append(f'{place}:{line} rule {number}')
                    if len(self.issues) > 10000:
                        raise Refused('Privacy finding limit reached.')
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old)

    def file(self, path, data, depth=0, public=False, prefix='', masked=False):
        self.remaining -= len(data) + 256
        if depth > 4 or self.remaining < 0 or len(data) > LIMIT:
            raise Refused('Privacy archive or file scan limit reached.')
        before = len(self.issues)
        label = prefix + 'file-' + hashlib.sha256(path.encode()).hexdigest()[:12]
        self.text(label, path)
        masked = masked or before != len(self.issues) or not path.isprintable()
        if not masked:
            label = prefix + path
        if data.startswith((b'version https://git-lfs.github.com/spec/', b'version https://hawser.github.com/spec/')):
            raise Refused(f'{label}:1 Git LFS pointers cannot be inspected for publication.')
        text = data.decode('utf-8', 'replace')
        self.text(label, text)
        if data.startswith((b'\xff\xfe', b'\xfe\xff')):
            self.text(label, data.decode('utf-16'))
        if b'\0' in data:
            self.text(label, text.replace('\0', ''))
        suffix = Path(path).suffix.lower()
        visual = False
        if suffix == '.svg' or re.match(rb'\s*(?:<\?xml[^>]*>\s*)?<svg\b', data):
            root = ElementTree.fromstring(data)
            self.text(label, ''.join(root.itertext()))
            for node in root.iter():
                if node.tag.split('}')[-1] in ('image', 'feImage') or 'data:image/' in (node.text or '').lower():
                    visual = True
                for attr in node.attrib.values():
                    self.text(label, attr)
                    visual |= 'data:image/' in attr.lower()
        if data.startswith(b'\x89PNG') or suffix == '.png':
            for item in png_text(data):
                self.text(label, item)
        if zipfile.is_zipfile(BytesIO(data)) or suffix in ('.zip', '.xlsx', '.jar'):
            with zipfile.ZipFile(BytesIO(data)) as archive:
                for member in archive.infolist():
                    with archive.open(member) as stream:
                        self.file(path + '/' + member.filename, stream.read(LIMIT + 1), depth + 1, public, prefix, masked)
        elif data.startswith(b'\x1f\x8b') or suffix in ('.gz', '.tgz', '.svgz'):
            with gzip.GzipFile(fileobj=BytesIO(data)) as stream:
                inner = 'data.svg' if suffix == '.svgz' else Path(path).stem if suffix == '.gz' else 'data'
                self.file(path + '/' + inner, stream.read(LIMIT + 1), depth + 1, public, prefix, masked)
        elif data[257:262] == b'ustar' or suffix == '.tar':
            with tarfile.open(fileobj=BytesIO(data), mode='r:') as archive:
                for member in archive:
                    if not (member.isfile() or member.isdir()):
                        raise Refused('Unsupported archive member.')
                    payload = archive.extractfile(member).read(LIMIT + 1) if member.isfile() else b''
                    self.file(path + '/' + member.name, payload, depth + 1, public, prefix, masked)
        elif visual or re.search(r'[\x00-\x08\x0b\x0e-\x1f\x7f\ufffd]', text):
            digest = hashlib.sha256(data).hexdigest()
            if self.reviews is None:
                self.reviews = set(reviewed(self.read(REVIEWS)))
            if not public and (path, digest) not in self.reviews:
                self.issues.append(f'{label}:1 needs visual review {digest}')
            else:
                self.pictures.append(f'{label}:1 reviewed {digest}')

    def commits(self, repo, tip, bases, run=None):
        read = run or (lambda *args: git(repo, *args))

        def objects(commit):
            for entry in read('ls-tree', '-rz', commit).split(b'\0'):
                if entry:
                    meta, path = entry.split(b'\t', 1)
                    yield path.decode(), meta.split()[-1].decode()

        def blob(path, oid, prefix, public):
            key = path, oid, public
            if key not in self.seen:
                self.seen.add(key)
                if int(read('cat-file', '-s', oid)) > LIMIT:
                    raise Refused('Privacy file scan limit reached.')
                self.file(path, read('cat-file', 'blob', oid), public=public, prefix=prefix)

        while read('cat-file', '-t', tip).strip() == b'tag':
            tag = read('cat-file', 'tag', tip)
            self.text('tag', tag.decode(errors='replace'))
            tip = tag.splitlines()[0].split()[1].decode()
        if read('cat-file', '-t', tip).strip() != b'commit':
            raise Refused('Only tags pointing to commits can be inspected.')
        commits = dict.fromkeys(read('rev-list', tip, '--not', *bases).decode().splitlines())
        if not commits:
            return
        public_ids = {oid for base in bases for _, oid in objects(base)}
        for commit in commits:
            prefix = commit[:12] + '/'
            raw = read('cat-file', 'commit', commit)
            header, _, message = raw.partition(b'\n\n')
            self.text(prefix + 'commit', header.decode(errors='replace'))
            self.text(prefix + 'message', message.decode(errors='replace'))
            current = dict(objects(commit))
            for path, oid in current.items():
                blob(path, oid, prefix, oid in public_ids)
            for parent in re.findall(rb'^parent ([a-f0-9]+)$', header, re.M):
                if parent.decode() not in commits:
                    for path, oid in objects(parent.decode()):
                        if current.get(path) != oid:
                            blob(path, oid, prefix + 'removed/', True)

    def update(self, repo, local, tip, remote, base, extra=()):
        self.text('local-ref', local)
        self.text('remote-ref', remote)
        if tip.strip('0'):
            self.commits(repo, tip, [base] if base.strip('0') else extra)


def guarded(action):
    """Do not propagate parser, filesystem, Git or archive diagnostics containing input."""
    try:
        return action()
    except Refused:
        raise
    except Exception:
        raise Refused('Unreadable file, object or malformed privacy input. Nothing sent.') from None
