#!/usr/bin/env python3
"""Offline SSH escrow preparation and owner-device decryption verification.

No network, credential discovery, key generation, key installation or plaintext export.
The metadata file is input to validate, never evidence of owner authentication.
"""
import argparse
import base64
import binascii
import hashlib
import json
import os
import pathlib
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid

MAX_FILE = 65536
MAX_PRIVATE = 16384
META_SCHEMA = 'ce-workstation-ssh-recovery-target/v1'
ENVELOPE_SCHEMA = 'ce-workstation-ssh-recovery/v1'
PAYLOAD_SCHEMA = 'ce-workstation-ssh-recovery-private/v1'
META_FIELDS = {'schema', 'endpoint', 'organization_id', 'project_id', 'project_name',
               'environment', 'path', 'key', 'recipient', 'origin', 'purpose'}
ENVELOPE_FIELDS = {'schema', 'target', 'public_key', 'fingerprint', 'ciphertext',
                   'ciphertext_sha256', 'ciphertext_bytes'}
SYSTEM_SID = 'S-1-5-18'
ADMIN_SID = 'S-1-5-32-544'
SOURCE_KINDS = ('user', 'windows-host')


class Refusal(Exception):
    """Only fixed, nonsecret explanations may leave this module."""


def require(condition, message):
    if not condition:
        raise Refusal(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('ascii')


def pairs(items):
    result = {}
    for key, value in items:
        require(key not in result, 'Duplicate JSON field.')
        result[key] = value
    return result


def decode_json(data):
    require(len(data) <= MAX_FILE, 'JSON exceeds the recovery limit.')
    try:
        return json.loads(data.decode('utf-8'), object_pairs_hook=pairs)
    except (ValueError, UnicodeError, RecursionError):
        raise Refusal('Invalid recovery JSON.') from None


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def target_metadata(value):
    require(isinstance(value, dict) and set(value) == META_FIELDS, 'Unexpected target fields.')
    require(value['schema'] == META_SCHEMA, 'Unknown target schema.')
    require(value['endpoint'] in ('https://app.infisical.com', 'https://us.infisical.com',
                                  'https://eu.infisical.com'), 'Unreviewed Infisical endpoint.')
    for name in ('organization_id', 'project_id'):
        require(matches(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', value[name]),
                'An exact organization and project UUID is required.')
    require(value['project_name'] == 'owner-recovery', 'Only owner-recovery is supported.')
    require(matches(r'[a-z][a-z0-9_-]{0,31}', value['environment']), 'Invalid exact environment.')
    require(matches(r'/(?:[A-Za-z0-9_-]{1,64}(?:/[A-Za-z0-9_-]{1,64}){0,19})?', value['path']),
            'Invalid exact recovery folder.')
    require(matches(r'[A-Z_][A-Z0-9_]{0,254}', value['key']), 'Invalid exact recovery key name.')
    require(matches(r'age1[02-9ac-hj-np-z]{58}', value['recipient']), 'One native age recipient is required.')
    require(matches(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', value['origin']),
            'Origin must be one lowercase hostname label.')
    require(matches(r'[A-Za-z0-9][A-Za-z0-9 ._:-]{0,119}', value['purpose']), 'Invalid public purpose.')
    return value


def safe_path(value):
    path = pathlib.Path(os.path.abspath(value))
    for part in reversed((path, *path.parents)):
        try:
            info = part.lstat()
        except FileNotFoundError:
            require(part == path, 'Output parent must already exist.')
            continue
        require(not stat.S_ISLNK(info.st_mode) and not
                (getattr(info, 'st_file_attributes', 0) & 0x400), 'Links and reparse points are refused.')
        if part != path:
            require(stat.S_ISDIR(info.st_mode), 'Invalid parent folder.')
    return path


def windows():
    return os.name == 'nt'


def private_acl(owner, entries, user_sid, kind):
    """Admit only understood allow ACEs to the exact private-key principals."""
    require(kind in SOURCE_KINDS, 'Unknown SSH source kind.')
    allowed = {SYSTEM_SID, ADMIN_SID}
    owners = allowed if kind == 'windows-host' else {user_sid}
    if kind != 'windows-host':
        allowed = allowed | {user_sid}
    require(owner in owners and entries, 'Private input has an untrusted owner or empty DACL.')
    for ace_type, flags, mask, sid in entries:
        # INHERIT_ONLY is not an effective file grant. Unknown/conditional ACEs fail closed.
        require(ace_type == 0 and not (flags & ~0x13) and not (flags & 0x08)
                and mask != 0 and sid in allowed, 'Private input has an unsupported or broad DACL.')


class WindowsNative:
    """Read-only Win32 facts; no environment roots, shell, ACL changes or privilege enabling."""

    def __init__(self):
        require(windows(), 'Native Windows source facts are unavailable.')
        import ctypes
        from ctypes import wintypes as w
        self.ct = ctypes
        self.w = w
        # System DLL lookup only, independent of the working directory and PATH.
        self.kernel = ctypes.WinDLL('kernel32', use_last_error=True, winmode=0x800)
        self.adv = ctypes.WinDLL('advapi32', use_last_error=True, winmode=0x800)
        self.shell = ctypes.WinDLL('shell32', use_last_error=True, winmode=0x800)
        self.ole = ctypes.WinDLL('ole32', use_last_error=True, winmode=0x800)
        ptr = ctypes.c_void_p
        out = ctypes.POINTER(ptr)
        self._bind(self.kernel, 'GetCurrentProcess', [], w.HANDLE)
        self._bind(self.kernel, 'CloseHandle', [w.HANDLE], w.BOOL)
        self._bind(self.kernel, 'LocalFree', [ptr], ptr)
        self._bind(self.kernel, 'CreateFileW', [w.LPCWSTR, w.DWORD, w.DWORD, ptr,
                   w.DWORD, w.DWORD, w.HANDLE], w.HANDLE)
        self._bind(self.kernel, 'GetFinalPathNameByHandleW', [w.HANDLE, w.LPWSTR, w.DWORD, w.DWORD], w.DWORD)
        self._bind(self.adv, 'OpenProcessToken', [w.HANDLE, w.DWORD, out], w.BOOL)
        self._bind(self.adv, 'GetTokenInformation', [w.HANDLE, w.DWORD, ptr, w.DWORD,
                   ctypes.POINTER(w.DWORD)], w.BOOL)
        self._bind(self.adv, 'ConvertSidToStringSidW', [ptr, out], w.BOOL)
        self._bind(self.adv, 'ConvertStringSidToSidW', [w.LPCWSTR, out], w.BOOL)
        self._bind(self.adv, 'CheckTokenMembership', [w.HANDLE, ptr, ctypes.POINTER(w.BOOL)], w.BOOL)
        self._bind(self.adv, 'GetSecurityInfo', [w.HANDLE, w.DWORD, w.DWORD,
                   out, out, out, out, out], w.DWORD)
        self._bind(self.adv, 'GetAclInformation', [ptr, ptr, w.DWORD, w.DWORD], w.BOOL)
        self._bind(self.adv, 'GetAce', [ptr, w.DWORD, out], w.BOOL)
        self._bind(self.shell, 'SHGetKnownFolderPath', [ptr, w.DWORD, w.HANDLE, out], ctypes.c_long)
        self._bind(self.ole, 'CoTaskMemFree', [ptr], None)

    @staticmethod
    def _bind(dll, name, args, result):
        function = getattr(dll, name)
        function.argtypes, function.restype = args, result

    def sid(self, value):
        text = self.ct.c_void_p()
        require(value and self.adv.ConvertSidToStringSidW(value, self.ct.byref(text)),
                'Native Windows SID is unavailable.')
        try:
            return self.ct.wstring_at(text)
        finally:
            self.kernel.LocalFree(text)

    def token(self):
        token = self.w.HANDLE()
        require(self.adv.OpenProcessToken(self.kernel.GetCurrentProcess(), 8, self.ct.byref(token)),
                'Native Windows caller is unavailable.')
        try:
            size = self.w.DWORD()
            self.adv.GetTokenInformation(token, 1, None, 0, self.ct.byref(size))
            require(0 < size.value <= 65536, 'Native Windows caller is unavailable.')
            data = self.ct.create_string_buffer(size.value)
            require(self.adv.GetTokenInformation(token, 1, data, size, self.ct.byref(size)),
                    'Native Windows caller is unavailable.')
            user_sid = self.sid(self.ct.cast(data, self.ct.POINTER(self.ct.c_void_p))[0])
            elevated = self.w.DWORD()
            require(self.adv.GetTokenInformation(token, 20, self.ct.byref(elevated),
                    self.ct.sizeof(elevated), self.ct.byref(size)), 'Native Windows elevation is unavailable.')
            admin_sid, member = self.ct.c_void_p(), self.w.BOOL()
            require(self.adv.ConvertStringSidToSidW(ADMIN_SID, self.ct.byref(admin_sid)),
                    'Native administrator SID is unavailable.')
            try:
                require(self.adv.CheckTokenMembership(None, admin_sid, self.ct.byref(member)),
                        'Native administrator membership is unavailable.')
                return user_sid, elevated.value == 1 and bool(member.value)
            finally:
                self.kernel.LocalFree(admin_sid)
        finally:
            self.kernel.CloseHandle(token)

    def folder(self, kind):
        # FOLDERID_Profile is resolved for the process token, not USERPROFILE/HOME;
        # FOLDERID_ProgramData is resolved by Shell, not a ProgramData environment override.
        identifier = ('62ab5d82-fdc1-4dc3-a9dd-070d1d495d97' if kind == 'windows-host'
                      else '5e6c858f-0e22-4760-9afe-ea3317b67173')
        guid = (self.ct.c_ubyte * 16).from_buffer_copy(uuid.UUID(identifier).bytes_le)
        result = self.ct.c_void_p()
        try:
            require(self.shell.SHGetKnownFolderPath(self.ct.byref(guid), 0, None,
                    self.ct.byref(result)) == 0 and result.value, 'Native Windows SSH root is unavailable.')
            path = pathlib.Path(self.ct.wstring_at(result))
            require(path.is_absolute() and matches(r'[A-Za-z]:', path.drive),
                    'Native Windows SSH root must be on a local drive.')
            return path
        finally:
            self.ole.CoTaskMemFree(result)

    def acl(self, handle, kind):
        owner, dacl, descriptor = (self.ct.c_void_p() for _ in range(3))
        require(self.adv.GetSecurityInfo(handle, 1, 5, self.ct.byref(owner), None,
                self.ct.byref(dacl), None, self.ct.byref(descriptor)) == 0,
                'Private input security descriptor is unavailable.')
        try:
            require(dacl.value, 'Private input has a null DACL.')
            info = (self.w.DWORD * 3)()
            require(self.adv.GetAclInformation(dacl, info, self.ct.sizeof(info), 2)
                    and 0 < info[0] <= 64, 'Private input DACL is unavailable or unsupported.')
            entries = []
            for index in range(info[0]):
                ace = self.ct.c_void_p()
                require(self.adv.GetAce(dacl, index, self.ct.byref(ace)), 'Private input ACE is unavailable.')
                header = self.ct.string_at(ace, 4)
                require(header[0] == 0 and int.from_bytes(header[2:4], 'little') >= 16,
                        'Private input has an unsupported ACE.')
                mask = int.from_bytes(self.ct.string_at(ace.value + 4, 4), 'little')
                entries.append((header[0], header[1], mask, self.sid(ace.value + 8)))
            user_sid, elevated = self.token()
            require(kind != 'windows-host' or elevated, 'Windows host recovery requires an elevated administrator.')
            private_acl(self.sid(owner), entries, user_sid, kind)
        finally:
            self.kernel.LocalFree(descriptor)

    def open_private(self, path, kind):
        import msvcrt
        # No write/delete sharing while ACLs, final path and bytes are read from this handle.
        handle = self.kernel.CreateFileW(str(path), 0x80020000, 1, None, 3, 0x00200000, None)
        require(handle not in (None, self.ct.c_void_p(-1).value), 'Private input cannot be opened safely.')
        try:
            final = self.ct.create_unicode_buffer(32768)
            size = self.kernel.GetFinalPathNameByHandleW(handle, final, len(final), 0)
            require(0 < size < len(final) and final.value.startswith('\\\\?\\')
                    and pathlib.Path(final.value[4:]) == path, 'Private input final path changed or is not local.')
            self.acl(handle, kind)
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
            handle = None  # ownership transferred to the CRT descriptor
            return fd
        finally:
            if handle is not None:
                self.kernel.CloseHandle(handle)


def source_path(value, kind):
    require(kind in SOURCE_KINDS, 'Unknown SSH source kind.')
    raw = os.fspath(value)
    require(isinstance(raw, str) and not any(part in ('.', '..') for part in re.split(r'[/\\]', raw)),
            'Source traversal is refused.')
    path = pathlib.Path(raw)
    require(path.is_absolute(), 'An absolute origin SSH path is required.')
    # The native folder is required to be on a local drive. Containment/equality below
    # therefore also rejects UNC and device paths, in addition to ADS and DOS aliases.
    for part in path.parts[1:]:
        require(':' not in part and not part.endswith((' ', '.')) and not
                re.fullmatch(r'(?i:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?', part),
                'Ambiguous source path is refused.')
    if kind == 'windows-host':
        require(windows(), 'Windows host recovery is unavailable on this platform.')
        root = safe_path(WindowsNative().folder(kind) / 'ssh')
        require(path == root / 'ssh_host_ed25519_key', 'Only the native standard Ed25519 host key is supported.')
    else:
        home = WindowsNative().folder(kind) if windows() else pathlib.Path.home()
        root = safe_path(home / '.ssh')
        try:
            relative = path.relative_to(root)
        except ValueError:
            raise Refusal('Private input must remain inside the origin user SSH folder.') from None
        require(1 <= len(relative.parts) <= 5 and all(matches(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', part)
                for part in relative.parts[:-1]) and matches(r'id_ed25519(?:_[A-Za-z0-9_-]+)?', path.name),
                'Private input must be a named Ed25519 identity within four real SSH subfolders.')
    return safe_path(path)


def read_file(value, limit=MAX_FILE, private=False, source_kind='user'):
    path = safe_path(value)
    fd = (WindowsNative().open_private(path, source_kind) if private and windows() else
          os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)))
    with os.fdopen(fd, 'rb') as source:
        info = os.fstat(source.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not
                (getattr(info, 'st_file_attributes', 0) & 0x400), 'A single regular file without reparse points is required.')
        if private and not windows():
            require(info.st_uid == os.getuid() and not (info.st_mode & 0o077),
                    'Private input must be owned by this user with no group or other access.')
        data = source.read(limit + 1)
    require(0 < len(data) <= limit, 'Input is empty or exceeds the recovery limit.')
    return data


def new_file(value, data):
    require(len(data) <= MAX_FILE, 'Output exceeds the recovery limit.')
    path = safe_path(value)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
                 | getattr(os, 'O_BINARY', 0), 0o600)
    # Retain an incomplete output on I/O failure: no overwriting, deletion or automatic replay.
    with os.fdopen(fd, 'wb') as output:
        output.write(data)
        output.flush()
        os.fsync(output.fileno())


def unbase64(value):
    require(isinstance(value, str) and len(value) <= MAX_FILE, 'Invalid base64 field.')
    try:
        result = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        raise Refusal('Invalid base64 field.') from None
    require(base64.b64encode(result).decode('ascii') == value, 'Noncanonical base64 field.')
    return result


def public_metadata(public):
    require(matches(r'ssh-ed25519 [A-Za-z0-9+/]+={0,2}', public), 'Only Ed25519 SSH identities are supported.')
    wire = unbase64(public.split(' ')[1])
    require(len(wire) == 51 and wire[:19] == b'\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20',
            'Invalid Ed25519 public key.')
    return 'SHA256:' + base64.b64encode(hashlib.sha256(wire).digest()).decode('ascii').rstrip('=')


def private_public(data):
    try:
        from cryptography.exceptions import UnsupportedAlgorithm
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    except ImportError:
        raise Refusal('Python cryptography is required; this helper installs nothing.') from None
    try:
        key = serialization.load_ssh_private_key(data, password=None)
        require(isinstance(key, Ed25519PrivateKey), 'Only Ed25519 SSH identities are supported.')
        public = key.public_key().public_bytes(serialization.Encoding.OpenSSH,
                                               serialization.PublicFormat.OpenSSH).decode('ascii')
    except (ValueError, TypeError, NotImplementedError, UnsupportedAlgorithm):
        raise Refusal('Private key is invalid or passphrase-protected; no password prompt or fallback is supported.') from None
    return public, public_metadata(public)


def run_age(arguments, data, keygen=False):
    executable = shutil.which('age-keygen' if keygen else 'age')
    require(executable is not None, 'age and age-keygen are required; this helper installs nothing.')
    # Native X25519 recipients/identities only; no plugins, shell or ambient token propagation.
    env = {k: os.environ[k] for k in ('SystemRoot', 'WINDIR', 'TEMP', 'TMP') if k in os.environ}
    try:
        result = subprocess.run([executable, *arguments], input=data, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=30, check=False, env=env)
    except (OSError, subprocess.SubprocessError):
        raise Refusal('age did not complete; no child diagnostics are disclosed.') from None
    require(result.returncode == 0, 'age refused the operation; no child diagnostics are disclosed.')
    require(0 < len(result.stdout) <= MAX_FILE, 'Unexpected age output size.')
    return result.stdout


def decrypt_age(ciphertext, identity):
    # age permits only one stdin purpose. Keep the admitted identity in stdin and
    # stage only bounded ciphertext in a fresh exclusive file, never a private key.
    require(isinstance(ciphertext, bytes) and 0 < len(ciphertext) <= MAX_FILE,
            'Unexpected ciphertext input size.')
    source = tempfile.NamedTemporaryFile(mode='w+b', prefix='ce-ssh-recovery-', suffix='.age', delete=False)
    info, failure = None, None
    try:
        info = os.fstat(source.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_ino != 0,
                'Temporary ciphertext file identity is unavailable.')
        source.write(ciphertext)
        source.flush()
        os.fsync(source.fileno())
        return run_age(['--decrypt', '--identity', '-', source.name], identity)
    except (Refusal, OSError) as error:
        failure = error
        raise
    finally:
        # Close before unlink for Windows. Delete only this invocation's same
        # regular file; changed/linked/missing paths stay untouched for inspection.
        # No recursive cleanup or caller-selected deletion path is used.
        try:
            source.close()
            require(info is not None and info.st_ino != 0, 'Temporary ciphertext file identity is unavailable.')
            current = safe_path(source.name).lstat()
            require(stat.S_ISREG(current.st_mode) and current.st_nlink == 1
                    and (current.st_dev, current.st_ino) == (info.st_dev, info.st_ino),
                    'Temporary ciphertext file changed.')
            os.unlink(source.name)
        except (OSError, Refusal):
            message = 'Temporary ciphertext cleanup failed; retain the temporary input and inspect before retry.'
            if isinstance(failure, Refusal):
                message = str(failure) + ' ' + message
            raise Refusal(message) from None


def checked_envelope(data, expected_sha256, expected_target, expected_fingerprint):
    require(matches(r'[0-9a-f]{64}', expected_sha256) and digest(data) == expected_sha256,
            'Envelope does not match the independently retained SHA-256.')
    envelope = decode_json(data)
    require(isinstance(envelope, dict) and set(envelope) == ENVELOPE_FIELDS, 'Unexpected envelope fields.')
    require(envelope['schema'] == ENVELOPE_SCHEMA, 'Unknown envelope schema.')
    require(target_metadata(envelope['target']) == target_metadata(expected_target), 'Target metadata changed.')
    require(matches(r'SHA256:[A-Za-z0-9+/]{43}', expected_fingerprint), 'An independent SSH fingerprint is required.')
    require(envelope['fingerprint'] == expected_fingerprint == public_metadata(envelope['public_key']),
            'Public fingerprint does not match the independently retained identity.')
    ciphertext = unbase64(envelope['ciphertext'])
    require(ciphertext.startswith(b'age-encryption.org/v1\n'), 'Expected a binary age v1 payload.')
    header = ciphertext.split(b'\n--- ', 1)[0].split(b'\n')
    require(len(header) == 3 and re.fullmatch(rb'-> X25519 [A-Za-z0-9+/]{43}', header[1])
            and re.fullmatch(rb'[A-Za-z0-9+/]{43}', header[2]),
            'Exactly one native X25519 recipient stanza is required.')
    require(type(envelope['ciphertext_bytes']) is int and envelope['ciphertext_bytes'] == len(ciphertext)
            and envelope['ciphertext_sha256'] == digest(ciphertext), 'Encrypted payload integrity mismatch.')
    return envelope, ciphertext


def protect(private_path, target, expected_fingerprint, output, apply=False, source_kind='user'):
    target_metadata(target)
    require(platform.node().lower() == target['origin'], 'Target origin does not match this workstation.')
    path = source_path(private_path, source_kind)
    require(not safe_path(output).exists(), 'Output already exists; no overwrite is supported.')
    public, fingerprint = private_public(read_file(path, MAX_PRIVATE, private=True, source_kind=source_kind))
    require(fingerprint == expected_fingerprint, 'Source key does not match the independently retained fingerprint.')
    if not apply:
        return {'status': 'plan', 'fingerprint': fingerprint, 'target': target, 'network': 'none'}
    # Re-read once for the payload and prove it is still the same key before encryption.
    require(source_path(private_path, source_kind) == path, 'Source location changed.')
    private = read_file(path, MAX_PRIVATE, private=True, source_kind=source_kind)
    require(private_public(private) == (public, fingerprint), 'Source identity changed.')
    payload = canonical({'schema': PAYLOAD_SCHEMA, 'target': target, 'public_key': public,
                         'fingerprint': fingerprint, 'private_key': base64.b64encode(private).decode('ascii')})
    ciphertext = run_age(['--encrypt', '--recipient', target['recipient']], payload)
    envelope = canonical({'schema': ENVELOPE_SCHEMA, 'target': target, 'public_key': public,
                          'fingerprint': fingerprint, 'ciphertext': base64.b64encode(ciphertext).decode('ascii'),
                          'ciphertext_sha256': digest(ciphertext), 'ciphertext_bytes': len(ciphertext)})
    checked_envelope(envelope, digest(envelope), target, fingerprint)
    new_file(output, envelope)
    return {'status': 'encrypted-local-only', 'envelope_sha256': digest(envelope), 'fingerprint': fingerprint,
            'ciphertext_sha256': digest(ciphertext), 'escrow_acceptance': 'NOT_TESTED'}


def prepare_deposit(data, expected_sha256, target, fingerprint, output, apply=False):
    checked_envelope(data, expected_sha256, target, fingerprint)
    require(not safe_path(output).exists(), 'Output already exists; no overwrite is supported.')
    result = {'status': 'plan', 'method': 'POST',
              'url': target['endpoint'] + '/api/v4/secrets/' + target['key'],
              'authentication': 'independent-owner-session-required', 'network': 'none'}
    if apply:
        request = dict(result, body={'projectId': target['project_id'], 'environment': target['environment'],
                                    'secretPath': target['path'], 'type': 'shared',
                                    'skipMultilineEncoding': True, 'secretValue': data.decode('utf-8')})
        new_file(output, canonical(request))
        result['status'] = 'request-prepared-not-submitted'
    return result


def verify_owner(data, expected_sha256, target, fingerprint, identity_path, apply=False):
    # CLI and callable boundary both refuse recovery identities on dev's Linux host.
    require(platform.system() == 'Windows', 'Decryption verification runs only on an independent owner Windows device.')
    envelope, ciphertext = checked_envelope(data, expected_sha256, target, fingerprint)
    if not apply:
        return {'status': 'plan', 'fingerprint': fingerprint, 'decryption': 'NOT_TESTED', 'network': 'none'}
    identity = read_file(identity_path, 4096, private=True)
    try:
        lines = [line for line in identity.decode('ascii').splitlines() if line and not line.startswith('#')]
    except UnicodeError:
        raise Refusal('A native age identity file is required.') from None
    require(len(lines) == 1 and matches(r'AGE-SECRET-KEY-1[02-9AC-HJ-NP-Z]{58}', lines[0]),
            'Exactly one native age identity is required; plugins and identity bundles are refused.')
    # Both consumers receive exactly the same immutable bytes admitted above.
    # Neither child can reopen the mutable identity pathname or discover a bundle.
    recipient = run_age(['-y'], identity, keygen=True)
    require(recipient.decode('ascii').strip() == target['recipient'],
            'Owner identity does not derive the independently verified recipient.')
    plaintext = decrypt_age(ciphertext, identity)
    payload = decode_json(plaintext)
    require(isinstance(payload, dict) and set(payload) == {'schema', 'target', 'public_key', 'fingerprint', 'private_key'}
            and payload['schema'] == PAYLOAD_SCHEMA, 'Unexpected decrypted payload fields.')
    require(payload['target'] == target and payload['public_key'] == envelope['public_key']
            and payload['fingerprint'] == fingerprint, 'Authenticated recovery metadata changed.')
    private = unbase64(payload['private_key'])
    require(len(private) <= MAX_PRIVATE and private_public(private) == (envelope['public_key'], fingerprint),
            'Decrypted key does not reproduce the independently retained public fingerprint.')
    return {'status': 'owner-decryption-verified', 'envelope_sha256': expected_sha256,
            'fingerprint': fingerprint, 'plaintext_written': False,
            'escrow_acceptance': 'requires-independent-Infisical-object-and-readback-evidence'}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=('protect', 'inspect', 'prepare-deposit', 'verify-owner'))
    parser.add_argument('--metadata', required=True, help='Exact owner-verified nonsecret target JSON; never credentials')
    parser.add_argument('--fingerprint', required=True, help='Independently retained SHA256 SSH public fingerprint')
    parser.add_argument('--private-key', help='Protect only: absolute existing origin SSH private-key path')
    parser.add_argument('--source-kind', choices=SOURCE_KINDS, default=None,
                        help='Protect only: user (default), or explicit windows-host standard machine key')
    parser.add_argument('--envelope', help='Encrypted envelope file; never a plaintext key')
    parser.add_argument('--sha256', help='Independently retained whole-envelope SHA-256')
    parser.add_argument('--identity', help='Verify only: recovery identity path on independent owner Windows device')
    parser.add_argument('--out', help='New output file; parent must exist; no overwrite')
    parser.add_argument('action', nargs='?', choices=('apply',), help='Otherwise plan/inspect only; no network operation exists')
    args = parser.parse_args(argv)
    apply = args.action == 'apply'
    try:
        if os.name != 'nt':
            import resource
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        target = target_metadata(decode_json(read_file(args.metadata)))
        if args.operation == 'protect':
            require(args.private_key and args.out and not any((args.envelope, args.identity, args.sha256)),
                    'Protect requires only private-key and out in addition to public metadata.')
            result = protect(args.private_key, target, args.fingerprint, args.out, apply, args.source_kind or 'user')
        else:
            require(args.envelope and args.sha256 and not args.private_key and args.source_kind is None,
                    'An envelope and independent SHA-256 are required.')
            data = read_file(args.envelope)
            if args.operation == 'inspect':
                require(not args.identity and not args.out, 'Inspect accepts no identity or output.')
                checked_envelope(data, args.sha256, target, args.fingerprint)
                result = {'status': 'ciphertext-integrity-verified', 'decryption': 'NOT_TESTED',
                          'escrow_acceptance': 'NOT_TESTED', 'envelope_sha256': args.sha256}
            elif args.operation == 'prepare-deposit':
                require(args.out and not args.identity, 'Prepare-deposit requires out and accepts no identity.')
                result = prepare_deposit(data, args.sha256, target, args.fingerprint, args.out, apply)
            else:
                require(args.identity and not args.out, 'Verify-owner requires an identity path and accepts no output.')
                result = verify_owner(data, args.sha256, target, args.fingerprint, args.identity, apply)
        print(json.dumps(result, sort_keys=True))
        return 0
    except Refusal as error:
        print(json.dumps({'status': 'refused', 'reason': str(error)}), file=sys.stderr)
    except (OSError, ValueError, TypeError, KeyError):
        print(json.dumps({'status': 'refused', 'reason': 'Recovery input or output failed; retain any partial output and inspect before retry.'}), file=sys.stderr)
    return 3


if __name__ == '__main__':
    raise SystemExit(main())
