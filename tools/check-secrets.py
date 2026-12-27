#!/usr/bin/env python3
"""Release hygiene: no private key, live token, pairing code or credential file in the tree.

This is a net for mistakes, not a proof that arbitrary text holds no secret; a
reviewer still reads every change. Files come from `git ls-files`, so an ignored
local file is never reported and a tracked one is never missed. Outside a git
checkout the tree is walked instead.

tests/test_redact.py is the one exemption, by exact name: it holds synthetic
secret-shaped strings on purpose, to prove the redactor catches them.
"""
from hashlib import sha256
from io import BytesIO
import os
import pathlib
import struct
import subprocess
import sys
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile, is_zipfile
import zlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'kit/lib'))
from ce_privacy import MAX_BINARY_TEXT, PATTERNS, png_text

SKIP = {'.git', '.venv', '__pycache__', 'dist'}
EXEMPT = {'tests/test_redact.py'}
PINNED_BINARIES = {
    # #590 Agent Map vendored font: adobe-fonts/source-code-pro 2.042R-u/1.062R-i/1.026R-vf (803b7e23), no metadata/private blocks.
    'kit/browser/ui/static/fonts/SourceCodeVF-Upright.ttf.woff2':
        'd95dc751b4d82141259f5c00c9838addaadd3b4eac30dd7db4a0da4921d77792',
    # Site subsets of Hack Nerd Font Regular and Bold from j3w1/theme at ae45cfef366ec1c2ff27a3d0eb077a4ca09bed06.
    'site/hack-400.woff2': '973bcbb9bf032938bceeb4376136430c514842bca547bcf172b514d54aba338a',
    'site/hack-700.woff2': '4b4664ca4e6441dba28b0279119871d38e9a2d8c89e39474cccb119de6473793',
    # #870 dev-renovation v3.2.10 reference frames (411x793, 750x665 and 1440x900).
}

MAX_WOFF2_TABLES = 256
WOFF2_KNOWN_TAGS = (
    b'cmap', b'head', b'hhea', b'hmtx', b'maxp', b'name', b'OS/2', b'post',
    b'cvt ', b'fpgm', b'glyf', b'loca', b'prep', b'CFF ', b'VORG', b'EBDT',
    b'EBLC', b'gasp', b'hdmx', b'kern', b'LTSH', b'PCLT', b'VDMX', b'vhea',
    b'vmtx', b'BASE', b'GDEF', b'GPOS', b'GSUB', b'EBSC', b'JSTF', b'MATH',
    b'CBDT', b'CBLC', b'COLR', b'CPAL', b'SVG ', b'sbix', b'acnt', b'avar',
    b'bdat', b'bloc', b'bsln', b'cvar', b'fdsc', b'feat', b'fmtx', b'fvar',
    b'gvar', b'hsty', b'just', b'lcar', b'mort', b'morx', b'opbd', b'prop',
    b'trak', b'Zapf', b'Silf', b'Glat', b'Gloc', b'Feat', b'Sill',
)
FIXED_BINARY_DIAGNOSTICS = {
    'unexpected workbook member',
    'unexpected WOFF2 payload',
    'unsupported pinned binary',
}
FORBIDDEN_SUFFIXES = ('.zip', '.bundle', '.gz', '.key', '.pem', '.p12')
FORBIDDEN_NAMES = ('auth.json', 'hosts.yml', 'config.yaml')
ALLOWED_CONFIGS = {'.pod/config.yaml'}
ALLOWED_SYMLINK = ('CLAUDE.md', 'AGENTS.md')


def allowed_symlink(rel: str, path: pathlib.Path) -> bool:
    if rel != ALLOWED_SYMLINK[0]:
        return False
    try:
        return os.readlink(path) == ALLOWED_SYMLINK[1]
    except OSError:
        return False


def tracked_files():
    rc = subprocess.run(['git', '-C', str(ROOT), 'ls-files', '-z'], capture_output=True, text=True)
    if rc.returncode == 0 and rc.stdout:
        return sorted(p for p in rc.stdout.split('\0') if p)
    return sorted(str(p.relative_to(ROOT)) for p in ROOT.rglob('*')
                  if (p.is_symlink() or p.is_file()) and not SKIP & set(p.relative_to(ROOT).parts))


def workbook_text(data):
    macro_markers = ('macroenabled', 'macrosheet', 'vbaproject')
    with ZipFile(BytesIO(data)) as archive:
        members = archive.infolist()
        if sum(member.file_size for member in members) > MAX_BINARY_TEXT:
            raise ValueError('workbook text exceeds the scan limit')
        for member in members:
            name = member.filename.lower()
            if any(marker in name for marker in macro_markers):
                raise ValueError('unexpected workbook member')
            if member.is_dir():
                if member.file_size:
                    raise ValueError('unexpected workbook member')
                continue
            if not name.endswith(('.xml', '.rels', '.txt', '.csv')) or member.flag_bits & 1:
                raise ValueError('unexpected workbook member')
            content = archive.read(member)
            if is_zipfile(BytesIO(content)):
                raise ValueError('unexpected workbook member')
            encoding = 'utf-16' if content.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig'
            text = content.decode(encoding)
            if '\0' in text:
                raise ValueError('unexpected workbook member')
            if name.endswith(('.xml', '.rels')):
                if '<!DOCTYPE' in text:
                    raise ValueError('unexpected workbook member')
                for element in ElementTree.fromstring(text).iter():
                    if any(marker in value.lower() for value in (element.tag, *element.attrib.values())
                           for marker in macro_markers):
                        raise ValueError('unexpected workbook member')
            yield text


def read_uint_base128(data, offset):
    value = 0
    for index in range(5):
        if offset >= len(data):
            raise ValueError('truncated WOFF2 integer')
        byte = data[offset]
        offset += 1
        if index == 0 and byte == 0x80:
            raise ValueError('invalid WOFF2 integer')
        if value & 0xFE000000:
            raise ValueError('WOFF2 integer overflow')
        value = (value << 7) | (byte & 0x7F)
        if not (byte & 0x80):
            return value, offset
    raise ValueError('invalid WOFF2 integer')


def woff2_text(data):
    if len(data) < 48 or len(data) > MAX_BINARY_TEXT:
        raise ValueError('invalid WOFF2 size')
    (signature, flavor, length, num_tables, reserved, total_sfnt, total_compressed,
     _major, _minor, meta_offset, meta_length, meta_orig_length,
     priv_offset, priv_length) = struct.unpack('>4s4sIHHIIHHIIIII', data[:48])
    if signature != b'wOF2' or flavor not in (b'\x00\x01\x00\x00', b'OTTO'):
        raise ValueError('invalid WOFF2 header')
    if length != len(data) or reserved != 0 or not 1 <= num_tables <= MAX_WOFF2_TABLES:
        raise ValueError('invalid WOFF2 header')
    if not 1 <= total_sfnt <= MAX_BINARY_TEXT or not 1 <= total_compressed <= len(data) - 48:
        raise ValueError('invalid WOFF2 bounds')
    if any((meta_offset, meta_length, meta_orig_length, priv_offset, priv_length)):
        raise ValueError('unexpected WOFF2 payload')

    offset = 48
    seen = set()
    glyf_loca = {}
    computed_sfnt = 12 + 16 * num_tables
    for _ in range(num_tables):
        if offset >= len(data):
            raise ValueError('truncated WOFF2 directory')
        flags = data[offset]
        offset += 1
        tag_index = flags & 0x3F
        transform_version = (flags >> 6) & 0x03
        if tag_index == 63:
            if offset + 4 > len(data):
                raise ValueError('truncated WOFF2 tag')
            tag = data[offset:offset + 4]
            offset += 4
            if not all(0x20 <= byte <= 0x7E for byte in tag):
                raise ValueError('invalid WOFF2 tag')
        else:
            tag = WOFF2_KNOWN_TAGS[tag_index]
        if tag == b'SVG ':
            raise ValueError('unexpected WOFF2 payload')
        if tag in seen:
            raise ValueError('duplicate WOFF2 table')
        seen.add(tag)
        if (flavor == b'\x00\x01\x00\x00' and tag == b'CFF ') or (flavor == b'OTTO' and tag in (b'glyf', b'loca')):
            raise ValueError('invalid WOFF2 flavor table')

        orig_length, offset = read_uint_base128(data, offset)
        if orig_length > MAX_BINARY_TEXT:
            raise ValueError('WOFF2 table exceeds limit')
        if tag in (b'glyf', b'loca'):
            if transform_version not in (0, 3):
                raise ValueError('invalid WOFF2 transform')
            if transform_version == 0:
                transform_length, offset = read_uint_base128(data, offset)
                if transform_length > MAX_BINARY_TEXT or (tag == b'loca' and transform_length != 0):
                    raise ValueError('invalid WOFF2 transform')
            glyf_loca[tag] = transform_version
        elif tag == b'hmtx':
            if transform_version not in (0, 1):
                raise ValueError('invalid WOFF2 transform')
            if transform_version == 1:
                transform_length, offset = read_uint_base128(data, offset)
                if transform_length > MAX_BINARY_TEXT:
                    raise ValueError('invalid WOFF2 transform')
        else:
            if transform_version != 0:
                raise ValueError('invalid WOFF2 transform')

        computed_sfnt += (orig_length + 3) & ~3
        if computed_sfnt > MAX_BINARY_TEXT:
            raise ValueError('WOFF2 font exceeds limit')

    if glyf_loca and (len(glyf_loca) != 2 or glyf_loca[b'glyf'] != glyf_loca[b'loca']):
        raise ValueError('invalid WOFF2 glyf/loca pairing')
    if computed_sfnt != total_sfnt:
        raise ValueError('invalid WOFF2 sfnt size')

    compressed_end = offset + total_compressed
    padding = (4 - (compressed_end % 4)) % 4
    if compressed_end > len(data) or compressed_end + padding != len(data):
        raise ValueError('invalid WOFF2 layout')
    if data[compressed_end:] != b'\x00' * padding:
        raise ValueError('invalid WOFF2 padding')
    if is_zipfile(BytesIO(data[offset:compressed_end])):
        raise ValueError('unexpected WOFF2 payload')
    yield data[offset:compressed_end].decode('ascii', 'replace')


def scan_pinned_binary(path, expected):
    data = path.read_bytes()
    if sha256(data).hexdigest() != expected:
        return 'pinned binary digest differs'
    try:
        if path.suffix == '.png':
            texts = list(png_text(data))
        elif path.suffix == '.xlsx':
            texts = list(workbook_text(data))
        elif path.suffix == '.woff2':
            texts = list(woff2_text(data))
        else:
            raise ValueError('unsupported pinned binary')
    except (BadZipFile, ElementTree.ParseError, NotImplementedError, struct.error, zlib.error):
        return 'invalid pinned binary'
    except ValueError as error:
        # Decoder errors can quote data. Report only fixed diagnostic labels.
        if len(error.args) == 1 and error.args[0] in FIXED_BINARY_DIAGNOSTICS:
            return error.args[0]
        return 'invalid pinned binary'
    texts.append(data.decode('ascii', 'replace'))
    if any(pattern.search(text) for text in texts for pattern in PATTERNS):
        return 'looks like a secret (value not shown)'
    return None


def main() -> int:
    bad = []
    scanned = binary_scanned = 0
    for rel in tracked_files():
        path = ROOT / rel
        if path.is_symlink():
            if not allowed_symlink(rel, path):
                bad.append(rel + ': unexpected symlink')
            continue
        if not path.is_file():
            continue
        if (path.suffix in FORBIDDEN_SUFFIXES
                or (path.name in FORBIDDEN_NAMES and rel not in ALLOWED_CONFIGS)
                or (path.suffix == '.env' and not path.name.endswith('.env.example'))):
            bad.append(rel + ': file type that must never be released')
        if rel in PINNED_BINARIES:
            failure = scan_pinned_binary(path, PINNED_BINARIES[rel])
            if failure:
                bad.append(rel + ': ' + failure)
            binary_scanned += 1
            continue
        try:
            text = path.read_text()
        except UnicodeDecodeError:
            bad.append(rel + ': unexpected binary file')
            continue
        if '\0' in text:
            bad.append(rel + ': unexpected binary file')
            continue
        scanned += 1
        if rel in EXEMPT:
            continue
        if any(pattern.search(text) for pattern in PATTERNS):
            bad.append(rel + ': looks like a secret (value not shown)')
    if bad:
        print('FAIL secrets: ' + str(len(bad)) + ' finding(s).')
        for line in bad:
            print('  ' + line)
        return 1
    print(f'PASS secrets: {scanned} text files and {binary_scanned} pinned binaries scanned; '
          'nothing secret-shaped. Review still applies.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
