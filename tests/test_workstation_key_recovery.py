"""Mocked recovery boundaries; opt-in crypto uses disposable fixtures, never host identities."""
import support
import base64
import copy
import ctypes
import importlib.util
import io
import json
import os
import pathlib
import stat
import shutil
import subprocess
import tempfile
import types
import unittest
from unittest import mock
import ce_hermes_paths as hp

ROOT = pathlib.Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('workstation_recovery', ROOT / 'tools/workstation-key-recovery.py')
recovery = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(recovery)
REAL_RUN_AGE = recovery.run_age


def metadata():
    return {'schema': recovery.META_SCHEMA, 'endpoint': 'https://app.infisical.com',
            'organization_id': '11111111-1111-1111-1111-111111111111',
            'project_id': '22222222-2222-2222-2222-222222222222', 'project_name': 'owner-recovery',
            'environment': 'dev', 'path': '/synthetic-fixture', 'key': 'SYNTHETIC_RECOVERY',
            'recipient': 'age1' + 'q' * 58, 'origin': 'laptop-2', 'purpose': 'Synthetic fixture only'}


PUBLIC = 'ssh-ed25519 ' + base64.b64encode(b'\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20' + bytes(range(32))).decode()
FINGERPRINT = recovery.public_metadata(PUBLIC)
CIPHERTEXT = b'age-encryption.org/v1\n-> X25519 ' + b'A' * 43 + b'\n' + b'B' * 43 + b'\n--- mock\nfixture'


def envelope(target=None, ciphertext=CIPHERTEXT):
    return recovery.canonical({'schema': recovery.ENVELOPE_SCHEMA, 'target': target or metadata(),
                               'public_key': PUBLIC, 'fingerprint': FINGERPRINT,
                               'ciphertext': base64.b64encode(ciphertext).decode(),
                               'ciphertext_sha256': recovery.digest(ciphertext), 'ciphertext_bytes': len(ciphertext)})


class RecoveryPowerShellTests(unittest.TestCase):
    """Portable PowerShell behavior with dummy applications and descriptor test doubles.

    Only selected AST nodes run; no wrapper, native ACL API or recovery input runs here.
    The Windows harness separately exercises actual ACL persistence and admission.
    """
    def run_powershell(self, script, **environment):
        pwsh = os.environ.get('CE_PWSH') or shutil.which('pwsh')
        if not pwsh:
            self.skipTest('pwsh unavailable; set CE_PWSH for portable recovery behavior checks')
        result = subprocess.run([pwsh, '-NoLogo', '-NoProfile', '-NonInteractive', '-Command', script],
                                env=dict(os.environ, **environment), capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_python_resolution_uses_one_application_in_path_order_and_refuses_missing(self):
        sources = ['machines/windows/Protect-WorkstationSSHRecovery.ps1',
                   'machines/windows/Restore-WorkstationSSHRecovery.ps1',
                   'tests/windows-recovery/Test-RecoverySyntax.ps1']
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            folders = [root / name for name in ('first application', 'second application', 'empty')]
            for folder in folders:
                folder.mkdir()
            filename = 'python.exe' if os.name == 'nt' else 'python'
            for folder in folders[:2]:
                application = folder / filename
                application.write_text('dummy application; must never execute\n')
                application.chmod(0o700)
            self.run_powershell(r'''
$ErrorActionPreference='Stop'
$Sources=ConvertFrom-Json $env:CE_RECOVERY_TEST_SOURCES
$Folders=ConvertFrom-Json $env:CE_RECOVERY_TEST_FOLDERS
$Separator=[IO.Path]::PathSeparator
$Name=if ($IsWindows) {'python.exe'} else {'python'}
# Aliases/functions must not replace the Application lookup.
function python {throw 'A function is not an Application.'}
foreach ($Source in $Sources) {
    $Tokens=$null;$Errors=$null
    $AST=[Management.Automation.Language.Parser]::ParseFile($Source,[ref]$Tokens,[ref]$Errors)
    if ($Errors.Count) {throw "Parse errors in $Source"}
    $Assignments=@($AST.FindAll({param($Node)
        $Node -is [Management.Automation.Language.AssignmentStatementAst] -and
        $Node.Left -is [Management.Automation.Language.VariableExpressionAst] -and
        $Node.Left.VariablePath.UserPath -eq 'Python'
    },$true))
    if ($Assignments.Count -ne 1) {throw 'Expected one Python selection assignment.'}
    $Selection=[scriptblock]::Create($Assignments[0].Extent.Text)
    foreach ($Order in @(@(0),@(0,1),@(1,0))) {
        $Env:PATH=($Order | ForEach-Object {$Folders[$_]}) -join $Separator
        $Python=$null
        . $Selection
        $Expected=Join-Path $Folders[$Order[0]] $Name
        if ($Python -isnot [string] -or $Python -ne $Expected) {
            throw "Expected exactly the first Application for $Source."
        }
    }
    $Env:PATH=$Folders[2]
    $Python=$null;$Refused=$false
    try {. $Selection} catch [Management.Automation.CommandNotFoundException] {$Refused=$true}
    if (-not $Refused -or $null -ne $Python) {throw 'Missing Application did not fail closed.'}
}
''', CE_RECOVERY_TEST_SOURCES=json.dumps([str(ROOT / source) for source in sources]),
                CE_RECOVERY_TEST_FOLDERS=json.dumps([str(folder) for folder in folders]))

    def test_user_fixture_descriptors_change_only_access_in_private_and_broad_cases(self):
        self.run_powershell(r'''
$ErrorActionPreference='Stop'
class FixtureSID {
    [string]$Value
    FixtureSID([string]$Value) {$this.Value=$Value}
}
class FixtureAccessRule {
    [object]$IdentityReference
    [string]$Rights
    [string]$AccessControlType
    FixtureAccessRule([object]$SID,[string]$Rights,[string]$Kind) {
        $this.IdentityReference=$SID;$this.Rights=$Rights;$this.AccessControlType=$Kind
    }
}
class FixtureFileSecurity {
    [Collections.Generic.HashSet[string]]$Changed=[Collections.Generic.HashSet[string]]::new()
    [Collections.Generic.List[object]]$Rules=[Collections.Generic.List[object]]::new()
    [bool]$Protected
    [bool]$PreserveInheritance
    [void]SetAccessRuleProtection([bool]$Protect,[bool]$Preserve) {
        $this.Protected=$Protect;$this.PreserveInheritance=$Preserve
        $null=$this.Changed.Add('Access')
    }
    [void]AddAccessRule([object]$Rule) {$this.Rules.Add($Rule);$null=$this.Changed.Add('Access')}
    [void]SetOwner([object]$SID) {$null=$this.Changed.Add('Owner')}
    [void]SetGroup([object]$SID) {$null=$this.Changed.Add('Group')}
    [void]AddAuditRule([object]$Rule) {$null=$this.Changed.Add('Audit')}
    [void]SetAuditRuleProtection([bool]$Protect,[bool]$Preserve) {$null=$this.Changed.Add('Audit')}
}
$Tokens=$null;$Errors=$null
$AST=[Management.Automation.Language.Parser]::ParseFile(
    $env:CE_RECOVERY_TEST_HARNESS,[ref]$Tokens,[ref]$Errors)
if ($Errors.Count) {throw 'Harness parse errors.'}
$Functions=@($AST.FindAll({param($Node)
    $Node -is [Management.Automation.Language.FunctionDefinitionAst] -and
    $Node.Name -eq 'New-FixtureUserDacl'
},$true))
if ($Functions.Count -ne 1) {throw 'Expected the fixture descriptor builder.'}
$Function=$Functions[0]
$Text=$Function.Extent.Text
# Replace only native type expressions in this one function, leaving its statements intact.
# These doubles record requested sections; they do not claim Windows persistence semantics.
$Types=@{
    'Security.AccessControl.FileSecurity'='FixtureFileSecurity'
    'Security.AccessControl.FileSystemAccessRule'='FixtureAccessRule'
    'Security.Principal.SecurityIdentifier'='FixtureSID'
}
foreach ($Node in ($Function.FindAll({param($Node)
        $Node -is [Management.Automation.Language.TypeExpressionAst]
    },$true) | Sort-Object {$_.Extent.StartOffset} -Descending)) {
    if (-not $Types.ContainsKey($Node.TypeName.FullName)) {throw 'Unexpected native type in builder.'}
    $Start=$Node.Extent.StartOffset-$Function.Extent.StartOffset
    $Text=$Text.Remove($Start,$Node.Extent.EndOffset-$Node.Extent.StartOffset).Insert(
        $Start,'['+$Types[$Node.TypeName.FullName]+']')
}
. ([scriptblock]::Create($Text))
$SID=[FixtureSID]::new('synthetic-user')
foreach ($Broad in @($false,$true)) {
    $Descriptor=New-FixtureUserDacl $SID -Broad:$Broad
    if ($Descriptor -isnot [FixtureFileSecurity] -or $Descriptor.Changed.Count -ne 1 -or
            -not $Descriptor.Changed.Contains('Access') -or -not $Descriptor.Protected -or
            $Descriptor.PreserveInheritance) {throw 'Fixture changed more than a protected DACL.'}
    $ExpectedCount=if ($Broad) {2} else {1}
    if ($Descriptor.Rules.Count -ne $ExpectedCount) {throw 'Unexpected access rule count.'}
    $UserRule=$Descriptor.Rules[0]
    if ($UserRule.IdentityReference -ne $SID -or $UserRule.Rights -ne 'FullControl' -or
            $UserRule.AccessControlType -ne 'Allow') {throw 'User access changed.'}
    if ($Broad) {
        $BroadRule=$Descriptor.Rules[1]
        if ($BroadRule.IdentityReference.Value -ne 'S-1-1-0' -or $BroadRule.Rights -ne 'Read' -or
                $BroadRule.AccessControlType -ne 'Allow') {throw 'Broad refusal fixture is not broad.'}
    }
}
''', CE_RECOVERY_TEST_HARNESS=str(ROOT / 'tests/windows-recovery/Test-RecoverySyntax.ps1'))


class RecoveryMetadataTests(unittest.TestCase):
    def test_exact_metadata_only(self):
        for field, value in [('endpoint', 'https://unreviewed.example'), ('project_name', 'providers'),
                             ('path', '/ssh/../other'), ('environment', ''), ('origin', 'unknown host'),
                             ('key', 'KEY?overwrite=true'), ('recipient', 'ssh-ed25519 public'),
                             ('organization_id', None)]:
            with self.subTest(field=field):
                target = metadata()
                target[field] = value
                with self.assertRaises(recovery.Refusal):
                    recovery.target_metadata(target)
        target = metadata()
        target['token'] = 'synthetic nonsecret marker'
        with self.assertRaises(recovery.Refusal):
            recovery.target_metadata(target)

    def test_origin_accepts_one_hostname_label(self):
        target = dict(metadata(), origin='desk-7')
        self.assertEqual(recovery.target_metadata(target)['origin'], 'desk-7')
        for origin in ('desk 7', 'desk/7', 'desk.lab', '', '-desk', 'desk-', 'a' * 64):
            with self.subTest(origin=origin):
                with self.assertRaisesRegex(recovery.Refusal, 'Origin must be one lowercase hostname label'):
                    recovery.target_metadata(dict(target, origin=origin))

    def test_duplicate_and_oversized_json_refused(self):
        for data in (b'{"schema":1,"schema":2}', b'x' * (recovery.MAX_FILE + 1), b'\xff'):
            with self.assertRaises(recovery.Refusal):
                recovery.decode_json(data)

    def test_inspect_requires_independent_envelope_hash_and_fingerprint(self):
        data = envelope()
        recovery.checked_envelope(data, recovery.digest(data), metadata(), FINGERPRINT)
        for digest, fingerprint in [('0' * 64, FINGERPRINT), (recovery.digest(data), 'SHA256:' + 'A' * 43)]:
            with self.assertRaises(recovery.Refusal):
                recovery.checked_envelope(data, digest, metadata(), fingerprint)

    def test_target_substitution_refused_even_with_recomputed_hash(self):
        target = metadata()
        target['key'] = 'OTHER_UNUSED_KEY'
        data = envelope(target)
        with self.assertRaises(recovery.Refusal):
            recovery.checked_envelope(data, recovery.digest(data), metadata(), FINGERPRINT)

    def test_ciphertext_digest_and_length_are_both_checked(self):
        for field, value in [('ciphertext_sha256', '0' * 64), ('ciphertext_bytes', True),
                             ('ciphertext_bytes', 0), ('ciphertext', 'not-base64')]:
            item = json.loads(envelope())
            item[field] = value
            data = recovery.canonical(item)
            with self.subTest(field=field), self.assertRaises(recovery.Refusal):
                recovery.checked_envelope(data, recovery.digest(data), metadata(), FINGERPRINT)

    def test_extra_recipients_and_plugin_headers_are_refused(self):
        for cipher in (CIPHERTEXT.replace(b'\n---', b'\n-> X25519 other\nbody\n---'),
                       CIPHERTEXT.replace(b'X25519', b'plugin'), b'not encrypted'):
            data = envelope(ciphertext=cipher)
            with self.assertRaises(recovery.Refusal):
                recovery.checked_envelope(data, recovery.digest(data), metadata(), FINGERPRINT)

    def test_added_plaintext_field_refused(self):
        item = json.loads(envelope())
        item['private_key'] = 'synthetic nonsecret marker'
        data = recovery.canonical(item)
        with self.assertRaises(recovery.Refusal):
            recovery.checked_envelope(data, recovery.digest(data), metadata(), FINGERPRINT)

    def test_public_key_wire_format_checked(self):
        with self.assertRaises(recovery.Refusal):
            recovery.public_metadata('ssh-ed25519 YWJj')


class RecoveryFileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = pathlib.Path(self.temp.name)
        self.ssh = self.home / '.ssh'
        self.ssh.mkdir()
        self.private = self.ssh / 'id_ed25519_fixture'
        self.private.write_bytes(b'synthetic nonsecret private input\n')
        self.private.chmod(0o600)
        self.out = self.home / 'encrypted.json'
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(pathlib.Path, 'home', return_value=self.home).start()
        mock.patch.object(recovery.platform, 'node', return_value='laptop-2').start()
        self.parse = mock.patch.object(recovery, 'private_public', return_value=(PUBLIC, FINGERPRINT)).start()
        self.age = mock.patch.object(recovery, 'run_age', return_value=CIPHERTEXT).start()

    def test_plan_does_not_encrypt_write_or_contact_any_service(self):
        result = recovery.protect(self.private, metadata(), FINGERPRINT, self.out)
        self.assertEqual(result['status'], 'plan')
        self.age.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_encryption_binds_metadata_inside_and_outside_ciphertext(self):
        result = recovery.protect(self.private, metadata(), FINGERPRINT, self.out, True)
        data = self.out.read_bytes()
        self.assertNotIn(self.private.read_bytes().strip(), data)
        self.assertEqual(result['envelope_sha256'], recovery.digest(data))
        payload = recovery.decode_json(self.age.call_args.args[1])
        self.assertEqual(payload['target'], metadata())
        self.assertEqual(base64.b64decode(payload['private_key']), self.private.read_bytes())
        self.assertEqual(self.age.call_args.args[0], ['--encrypt', '--recipient', metadata()['recipient']])

    def test_existing_nested_user_identity_keeps_its_origin_and_envelope_format(self):
        folder = self.ssh / 'laptop-2-dev'
        folder.mkdir()
        private = folder / 'id_ed25519'
        private.write_bytes(self.private.read_bytes())
        private.chmod(0o600)
        before = private.read_bytes()
        result = recovery.protect(private, metadata(), FINGERPRINT, self.out, True)
        self.assertEqual(private.read_bytes(), before)
        self.assertEqual(set(folder.iterdir()), {private})
        parsed, _ = recovery.checked_envelope(self.out.read_bytes(), result['envelope_sha256'],
                                              metadata(), FINGERPRINT)
        self.assertEqual(set(parsed), recovery.ENVELOPE_FIELDS)

    def test_nested_source_boundary_rejects_siblings_traversal_aliases_and_excess_depth(self):
        for relative in ('.ssh-sibling/id_ed25519', '.ssh/laptop-2-dev/../id_ed25519_fixture',
                         '.ssh/./id_ed25519_fixture', '.ssh/a/b/c/d/e/id_ed25519',
                         '.ssh/a.b/id_ed25519', '.ssh/laptop-2-dev/other_private',
                         '.ssh/laptop-2-dev/id_rsa', '.ssh/NUL/id_ed25519',
                         '.ssh/laptop-2-dev/id_ed25519:stream', '.ssh/laptop-2-dev /id_ed25519'):
            # Keep raw spelling for traversal; Path would discard the dot component.
            with self.subTest(relative=relative), self.assertRaises(recovery.Refusal):
                recovery.protect(str(self.home) + '/' + relative, metadata(), FINGERPRINT, self.out, True)
        self.age.assert_not_called()
        self.parse.assert_not_called()

    def test_four_descendant_folders_allowed_but_missing_parents_and_links_refused(self):
        folder = self.ssh / 'a' / 'b' / 'c' / 'd'
        folder.mkdir(parents=True)
        key = folder / 'id_ed25519_fixture'
        key.write_bytes(self.private.read_bytes())
        key.chmod(0o600)
        self.assertEqual(recovery.protect(key, metadata(), FINGERPRINT, self.out)['status'], 'plan')
        link = self.ssh / 'redirect'
        link.symlink_to(folder, target_is_directory=True)
        for source in (link / key.name, self.ssh / 'missing' / key.name):
            with self.subTest(source=source), self.assertRaises(recovery.Refusal):
                recovery.protect(source, metadata(), FINGERPRINT, self.out, True)
        os.link(key, folder / 'second-name')
        with self.assertRaises(recovery.Refusal):
            recovery.protect(key, metadata(), FINGERPRINT, self.out, True)
        self.age.assert_not_called()

    def test_reparse_attributes_on_any_source_component_refused(self):
        real_lstat = pathlib.Path.lstat

        def reparse(path):
            if path == self.ssh:
                return mock.Mock(st_mode=stat.S_IFDIR | 0o700, st_file_attributes=0x400)
            return real_lstat(path)

        with mock.patch.object(pathlib.Path, 'lstat', reparse), self.assertRaises(recovery.Refusal):
            recovery.protect(self.private, metadata(), FINGERPRINT, self.out, True)
        self.age.assert_not_called()

    def test_windows_host_requires_explicit_kind_native_root_and_platform(self):
        root = self.home / 'native-program-data'
        folder = root / 'ssh'
        folder.mkdir(parents=True)
        key = folder / 'ssh_host_ed25519_key'
        key.write_bytes(self.private.read_bytes())
        key.chmod(0o600)
        with mock.patch.object(recovery, 'WindowsNative') as native:
            native.return_value.folder.return_value = root
            native.return_value.open_private.side_effect = lambda path, kind: os.open(path, os.O_RDONLY)
            with mock.patch.object(recovery, 'windows', return_value=False), self.assertRaises(recovery.Refusal):
                recovery.protect(key, metadata(), FINGERPRINT, self.out, True, 'windows-host')
            native.assert_not_called()
            with mock.patch.object(recovery, 'windows', return_value=True), \
                    mock.patch.dict(os.environ, {'ProgramData': str(self.home / 'forged'),
                                                 'USERPROFILE': str(self.home / 'forged')}):
                for source, kind in ((key, 'user'), (folder / 'id_ed25519', 'windows-host'),
                                     (root / 'other' / key.name, 'windows-host'),
                                     (folder / 'nested' / key.name, 'windows-host'),
                                     (self.home / 'forged' / 'ssh' / key.name, 'windows-host')):
                    with self.subTest(source=source, kind=kind), self.assertRaises(recovery.Refusal):
                        recovery.protect(source, metadata(), FINGERPRINT, self.out, True, kind)
                result = recovery.protect(key, metadata(), FINGERPRINT, self.out, True, 'windows-host')
                self.assertEqual(result['status'], 'encrypted-local-only')
                native.return_value.open_private.assert_called_with(key, 'windows-host')
                self.assertEqual(native.return_value.open_private.call_count, 2)
                self.assertEqual(key.read_bytes(), self.private.read_bytes())

    def test_windows_user_root_comes_from_native_profile_not_home_environment(self):
        with mock.patch.object(recovery, 'windows', return_value=True), \
                mock.patch.object(recovery, 'WindowsNative') as native, \
                mock.patch.dict(os.environ, {'HOME': str(self.home / 'forged'),
                                             'USERPROFILE': str(self.home / 'forged')}):
            native.return_value.folder.return_value = self.home
            self.assertEqual(recovery.source_path(self.private, 'user'), self.private)
            native.return_value.folder.assert_called_once_with('user')
            native.return_value.folder.side_effect = recovery.Refusal('Native root unavailable.')
            with self.assertRaises(recovery.Refusal):
                recovery.protect(self.private, metadata(), FINGERPRINT, self.out, True)
        self.age.assert_not_called()

    def test_windows_acl_owner_and_each_ace_are_required_before_private_read(self):
        user = 'S-1-5-21-111-222-333-1001'
        allowed = [(0, 0, 0x1f01ff, sid) for sid in (user, recovery.SYSTEM_SID, recovery.ADMIN_SID)]
        recovery.private_acl(user, allowed, user, 'user')
        for owner in (recovery.SYSTEM_SID, recovery.ADMIN_SID):
            recovery.private_acl(owner, allowed[1:], user, 'windows-host')
        for owner, entries, kind in ((recovery.SYSTEM_SID, allowed, 'user'),
                (user, allowed, 'windows-host'), (recovery.SYSTEM_SID, allowed, 'windows-host'),
                (user, [], 'user'), (user, [(0, 0, 1, 'S-1-1-0')], 'user'),
                (user, [(1, 0, 1, user)], 'user'), (user, [(9, 0, 1, user)], 'user'),
                (user, [(0, 8, 1, user)], 'user'), (user, [(0, 0, 0, user)], 'user')):
            with self.subTest(owner=owner, entries=entries, kind=kind), self.assertRaises(recovery.Refusal):
                recovery.private_acl(owner, entries, user, kind)
        with mock.patch.object(recovery, 'windows', return_value=True), \
                mock.patch.object(recovery, 'WindowsNative') as native:
            native.return_value.folder.return_value = self.home
            native.return_value.open_private.side_effect = recovery.Refusal('Broad native ACL refused.')
            with self.assertRaises(recovery.Refusal):
                recovery.protect(self.private, metadata(), FINGERPRINT, self.out, True)
        self.parse.assert_not_called()
        self.age.assert_not_called()

    def test_native_handle_acl_checks_elevation_and_rejects_unknown_security_facts(self):
        native = object.__new__(recovery.WindowsNative)
        native.ct = ctypes
        native.w = types.SimpleNamespace(DWORD=ctypes.c_uint32)
        native.kernel = mock.Mock()
        native.adv = mock.Mock()
        native.token = mock.Mock(return_value=('S-1-5-21-123', True))
        native.sid = lambda pointer: recovery.SYSTEM_SID
        ace = ctypes.create_string_buffer(bytes([0, 0, 20, 0]) + (0x1f01ff).to_bytes(4, 'little') + bytes(12))

        def security(handle, kind, fields, owner, group, dacl, sacl, descriptor):
            owner._obj.value, dacl._obj.value, descriptor._obj.value = 10, 20, 30
            return 0

        def acl_info(dacl, info, size, kind):
            info[0] = 1
            return 1

        def get_ace(dacl, index, result):
            result._obj.value = ctypes.addressof(ace)
            return 1

        native.adv.GetSecurityInfo.side_effect = security
        native.adv.GetAclInformation.side_effect = acl_info
        native.adv.GetAce.side_effect = get_ace
        native.acl(99, 'windows-host')
        self.assertEqual(native.kernel.LocalFree.call_args.args[0].value, 30)
        native.token.return_value = ('S-1-5-21-123', False)
        with self.assertRaisesRegex(recovery.Refusal, 'elevated'):
            native.acl(99, 'windows-host')
        native.token.return_value = ('S-1-5-21-123', True)
        for function in ('GetSecurityInfo', 'GetAclInformation', 'GetAce'):
            port = getattr(native.adv, function)
            original = port.side_effect
            port.side_effect = None
            port.return_value = 5 if function == 'GetSecurityInfo' else 0
            with self.subTest(function=function), self.assertRaises(recovery.Refusal):
                native.acl(99, 'windows-host')
            port.side_effect = original
        ace[0] = 9
        with self.assertRaisesRegex(recovery.Refusal, 'unsupported ACE'):
            native.acl(99, 'windows-host')

    def test_native_known_folder_query_uses_fixed_ids_without_environment_or_fallback(self):
        native = object.__new__(recovery.WindowsNative)
        native.ct, native.shell, native.ole = ctypes, mock.Mock(), mock.Mock()
        text = ctypes.create_unicode_buffer('C:\\TrustedNativeRoot')
        queried = []

        def folder(guid, flags, token, result):
            queried.append((ctypes.string_at(guid, 16), flags, token))
            result._obj.value = ctypes.addressof(text)
            return 0

        native.shell.SHGetKnownFolderPath.side_effect = folder
        with mock.patch.object(recovery.pathlib, 'Path', pathlib.PureWindowsPath), \
                mock.patch.dict(os.environ, {'ProgramData': 'D:\\forged', 'USERPROFILE': 'D:\\forged'}):
            self.assertEqual(str(native.folder('windows-host')), 'C:\\TrustedNativeRoot')
            self.assertEqual(str(native.folder('user')), 'C:\\TrustedNativeRoot')
            self.assertEqual(queried, [(recovery.uuid.UUID(identifier).bytes_le, 0, None) for identifier in
                ('62ab5d82-fdc1-4dc3-a9dd-070d1d495d97', '5e6c858f-0e22-4760-9afe-ea3317b67173')])
            native.shell.SHGetKnownFolderPath.side_effect = None
            native.shell.SHGetKnownFolderPath.return_value = -1
            with self.assertRaises(recovery.Refusal):
                native.folder('windows-host')

    def test_native_known_folder_allocation_freed_once_on_success_and_each_failure(self):
        native = object.__new__(recovery.WindowsNative)
        native.ct, native.shell, native.ole = ctypes, mock.Mock(), mock.Mock()
        for hresult, text in ((0, 'C:\\TrustedNativeRoot'), (-1, 'C:\\FailedAllocatedRoot'),
                              (0, 'relative'), (-1, None), (0, None)):
            allocation = ctypes.create_unicode_buffer(text) if text else None
            pointer = ctypes.addressof(allocation) if allocation is not None else None

            def folder(guid, flags, token, result):
                result._obj.value = pointer
                return hresult

            native.shell.SHGetKnownFolderPath.side_effect = folder
            native.ole.CoTaskMemFree.reset_mock()
            with self.subTest(hresult=hresult, text=text), \
                    mock.patch.object(recovery.pathlib, 'Path', pathlib.PureWindowsPath):
                if hresult == 0 and text == 'C:\\TrustedNativeRoot':
                    self.assertEqual(str(native.folder('user')), text)
                else:
                    with self.assertRaises(recovery.Refusal):
                        native.folder('user')
                native.ole.CoTaskMemFree.assert_called_once()
                self.assertEqual(native.ole.CoTaskMemFree.call_args.args[0].value, pointer)

    def test_native_private_handle_checks_final_path_before_acl_or_read_and_never_shares_writes(self):
        native = object.__new__(recovery.WindowsNative)
        native.ct, native.kernel, native.acl = ctypes, mock.Mock(), mock.Mock()
        native.kernel.CreateFileW.return_value = 99
        crt = types.SimpleNamespace(open_osfhandle=mock.Mock())

        def final_path(handle, buffer, size, flags):
            buffer.value = '\\\\?\\' + str(self.private)
            return len(buffer.value)

        native.kernel.GetFinalPathNameByHandleW.side_effect = final_path
        with mock.patch.dict('sys.modules', {'msvcrt': crt}), \
                mock.patch.object(recovery.os, 'O_BINARY', 0, create=True):
            crt.open_osfhandle.side_effect = lambda handle, flags: os.open(self.private, os.O_RDONLY)
            with os.fdopen(native.open_private(self.private, 'user'), 'rb') as source:
                self.assertEqual(source.read(), self.private.read_bytes())
            self.assertEqual(native.kernel.CreateFileW.call_args.args[2], 1)  # FILE_SHARE_READ only
            native.kernel.CloseHandle.assert_not_called()  # CRT owns the successful handle
            native.acl.assert_called_once_with(99, 'user')
            native.acl.reset_mock()
            crt.open_osfhandle.reset_mock()
            native.kernel.GetFinalPathNameByHandleW.side_effect = lambda *args: 0
            with self.assertRaises(recovery.Refusal):
                native.open_private(self.private, 'user')
            native.kernel.CloseHandle.assert_called_once_with(99)
            native.acl.assert_not_called()
            crt.open_osfhandle.assert_not_called()
            for redirect in ('\\\\?\\' + str(self.home / 'outside'), str(self.private)):
                def changed_path(handle, buffer, size, flags):
                    buffer.value = redirect
                    return len(redirect)
                native.kernel.GetFinalPathNameByHandleW.side_effect = changed_path
                with self.subTest(redirect=redirect), self.assertRaises(recovery.Refusal):
                    native.open_private(self.private, 'user')
            native.acl.assert_not_called()
            crt.open_osfhandle.assert_not_called()
            native.kernel.GetFinalPathNameByHandleW.side_effect = final_path
            native.acl.side_effect = recovery.Refusal('Invalid ACL.')
            with self.assertRaises(recovery.Refusal):
                native.open_private(self.private, 'user')
            crt.open_osfhandle.assert_not_called()
            self.assertEqual(native.kernel.CloseHandle.call_count, 4)

    def test_host_opt_in_cannot_be_used_for_inspection_or_bypass_origin_fingerprint_or_output(self):
        meta = self.home / 'metadata.json'
        meta.write_bytes(recovery.canonical(metadata()))
        self.out.write_bytes(envelope())
        with mock.patch('sys.stderr', io.StringIO()):
            status = recovery.main(['inspect', '--metadata', str(meta), '--fingerprint', FINGERPRINT,
                    '--envelope', str(self.out), '--sha256', recovery.digest(envelope()),
                    '--source-kind', 'windows-host'])
        self.assertEqual(status, 3)
        with mock.patch.object(recovery, 'source_path', return_value=self.private):
            for target, fingerprint, output in ((dict(metadata(), origin='laptop-1'), FINGERPRINT, self.home / 'new'),
                    (metadata(), 'SHA256:' + 'A' * 43, self.home / 'new'), (metadata(), FINGERPRINT, self.out)):
                with self.subTest(target=target, output=output), self.assertRaises(recovery.Refusal):
                    recovery.protect(self.private, target, fingerprint, output, True, 'windows-host')
        self.age.assert_not_called()

    def test_existing_output_and_dangling_links_are_not_overwritten(self):
        self.out.write_bytes(b'keep me')
        with self.assertRaises(recovery.Refusal):
            recovery.protect(self.private, metadata(), FINGERPRINT, self.out, True)
        self.assertEqual(self.out.read_bytes(), b'keep me')
        self.age.assert_not_called()
        link = self.home / 'dangling'
        link.symlink_to(self.home / 'absent')
        with self.assertRaises(recovery.Refusal):
            recovery.new_file(link, b'ciphertext')

    def test_identity_outside_origin_ssh_or_other_origin_is_refused(self):
        outside = self.home / self.private.name
        outside.write_bytes(b'synthetic')
        with self.assertRaises(recovery.Refusal):
            recovery.protect(outside, metadata(), FINGERPRINT, self.out, True)
        target = metadata()
        target['origin'] = 'laptop-1'
        with self.assertRaises(recovery.Refusal):
            recovery.protect(self.private, target, FINGERPRINT, self.out, True)
        self.age.assert_not_called()

    def test_private_permissions_hardlinks_and_parent_symlinks_refused(self):
        self.private.chmod(0o644)
        with self.assertRaises(recovery.Refusal):
            recovery.read_file(self.private, private=True)
        self.private.chmod(0o600)
        os.link(self.private, self.ssh / 'hardlink')
        with self.assertRaises(recovery.Refusal):
            recovery.read_file(self.private, private=True)
        link = self.home / 'linked-ssh'
        link.symlink_to(self.ssh, target_is_directory=True)
        with self.assertRaises(recovery.Refusal):
            recovery.read_file(link / self.private.name)

    def test_fingerprint_mismatch_and_source_change_stop_before_encrypt(self):
        with self.assertRaises(recovery.Refusal):
            recovery.protect(self.private, metadata(), 'SHA256:' + 'A' * 43, self.out, True)
        self.parse.side_effect = [(PUBLIC, FINGERPRINT), (PUBLIC, 'changed')]
        with self.assertRaises(recovery.Refusal):
            recovery.protect(self.private, metadata(), FINGERPRINT, self.out, True)
        self.age.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_failed_encryption_leaves_no_output_and_never_changes_origin(self):
        before = self.private.read_bytes()
        self.age.side_effect = recovery.Refusal('age refused the operation.')
        with self.assertRaises(recovery.Refusal):
            recovery.protect(self.private, metadata(), FINGERPRINT, self.out, True)
        self.assertFalse(self.out.exists())
        self.assertEqual(self.private.read_bytes(), before)

    def test_incomplete_write_retained_and_retry_refused(self):
        with mock.patch.object(recovery.os, 'fsync', side_effect=OSError('synthetic failure')):
            with self.assertRaises(OSError):
                recovery.new_file(self.out, b'ciphertext retained')
        self.assertEqual(self.out.read_bytes(), b'ciphertext retained')
        with self.assertRaises(FileExistsError):
            recovery.new_file(self.out, b'new ciphertext')

    def test_deposit_is_post_request_preparation_only_and_never_upserts(self):
        data = envelope()
        args = (data, recovery.digest(data), metadata(), FINGERPRINT, self.out)
        plan = recovery.prepare_deposit(*args)
        self.assertFalse(self.out.exists())
        self.assertEqual(plan['network'], 'none')
        result = recovery.prepare_deposit(*args, apply=True)
        request = json.loads(self.out.read_bytes())
        self.assertEqual(result['status'], 'request-prepared-not-submitted')
        self.assertEqual(request['method'], 'POST')
        self.assertEqual(request['body']['secretValue'].encode(), data)
        self.assertEqual(request['body']['projectId'], metadata()['project_id'])
        self.assertNotIn('Authorization', request)
        with self.assertRaises(recovery.Refusal):
            recovery.prepare_deposit(*args, apply=True)
        self.age.assert_not_called()

    def test_linux_owner_verify_refuses_before_reading_identity(self):
        with mock.patch.object(recovery.platform, 'system', return_value='Linux'), \
                mock.patch.object(recovery, 'read_file') as reader:
            with self.assertRaises(recovery.Refusal):
                recovery.verify_owner(envelope(), recovery.digest(envelope()), metadata(), FINGERPRINT,
                                      '/must-not-be-opened', True)
            reader.assert_not_called()
        self.age.assert_not_called()

    def test_windows_plan_does_not_open_or_decrypt_identity(self):
        with mock.patch.object(recovery.platform, 'system', return_value='Windows'), \
                mock.patch.object(recovery, 'read_file') as reader:
            result = recovery.verify_owner(envelope(), recovery.digest(envelope()), metadata(), FINGERPRINT,
                                           '/must-not-be-opened')
            self.assertEqual(result['decryption'], 'NOT_TESTED')
            reader.assert_not_called()
        self.age.assert_not_called()

    def test_owner_consumers_use_only_guarded_bytes_despite_path_or_acl_changes(self):
        # Synthetic native read/ACL admission; real child argv/stdin/ciphertext
        # are checked separately in the opt-in disposable crypto fixture below.
        admitted = b'# synthetic comment\n' + b'AGE-SECRET-KEY-1' + b'Q' * 58 + b'\n'
        payload = recovery.canonical({'schema': recovery.PAYLOAD_SCHEMA, 'target': metadata(),
            'public_key': PUBLIC, 'fingerprint': FINGERPRINT,
            'private_key': base64.b64encode(self.private.read_bytes()).decode()})
        for boundary in ('before-keygen', 'before-decrypt'):
            for change in ('replacement', 'broad-acl', 'second-identity', 'plugin'):
                self.age.reset_mock()
                reader = mock.Mock(return_value=admitted)
                inputs = []
                temporary = []

                def consume(args, data, keygen=False):
                    inputs.append(data)
                    if (keygen and boundary == 'before-keygen') or (not keygen and boundary == 'before-decrypt'):
                        # A reopened native read would reject or supply unadmitted bytes.
                        if change == 'broad-acl':
                            reader.side_effect = recovery.Refusal('Broad native ACL refused.')
                        else:
                            reader.return_value = {'replacement': b'unadmitted replacement',
                                'second-identity': admitted + admitted,
                                'plugin': admitted + b'AGE-PLUGIN-SYNTHETIC-1\n'}[change]
                    self.assertIs(data, admitted)
                    if keygen:
                        self.assertEqual(args, ['-y'])
                        return metadata()['recipient'].encode() + b'\n'
                    self.assertEqual(args[:3], ['--decrypt', '--identity', '-'])
                    path = pathlib.Path(args[3])
                    self.assertEqual(path.read_bytes(), CIPHERTEXT)
                    self.assertNotIn(admitted, path.read_bytes())
                    temporary.append(path)
                    return payload

                self.age.side_effect = consume
                with self.subTest(boundary=boundary, change=change), \
                        mock.patch.object(recovery.platform, 'system', return_value='Windows'), \
                        mock.patch.object(recovery, 'read_file', reader):
                    result = recovery.verify_owner(envelope(), recovery.digest(envelope()), metadata(),
                                                   FINGERPRINT, '/synthetic-owner-identity', True)
                    self.assertEqual(result['status'], 'owner-decryption-verified')
                    reader.assert_called_once_with('/synthetic-owner-identity', 4096, private=True)
                    self.assertEqual(len(inputs), 2)
                    self.assertTrue(all(not path.exists() for path in temporary))

    def test_owner_bundle_plugin_oversized_and_broad_input_refused_before_children(self):
        admitted = b'AGE-SECRET-KEY-1' + b'Q' * 58 + b'\n'
        identity = self.home / 'owner.identity'
        for data, mode in ((admitted + admitted, 0o600),
                (admitted + b'AGE-PLUGIN-SYNTHETIC-1\n', 0o600), (b'x' * 4097, 0o600),
                (admitted, 0o644), (b'\xff', 0o600)):
            identity.write_bytes(data)
            identity.chmod(mode)
            with self.subTest(mode=mode, size=len(data)), \
                    mock.patch.object(recovery.platform, 'system', return_value='Windows'), \
                    self.assertRaises(recovery.Refusal):
                recovery.verify_owner(envelope(), recovery.digest(envelope()), metadata(),
                                      FINGERPRINT, identity, True)
        self.age.assert_not_called()

    def test_ciphertext_temporary_cleanup_on_child_timeout_refusal_and_write_failure(self):
        for failure in ('child-refusal', 'child-timeout', 'write-failure'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory, \
                    mock.patch.object(recovery.tempfile, 'tempdir', directory), \
                    mock.patch.object(recovery.os, 'fsync') as sync:
                if failure == 'write-failure':
                    sync.side_effect = OSError('synthetic write failure')
                    self.age.reset_mock()
                    error = OSError
                else:
                    # Exercise sanitized timeout/refusal through the real wrapper.
                    self.age.side_effect = REAL_RUN_AGE
                    error = recovery.Refusal
                with mock.patch.object(recovery.shutil, 'which', return_value='/synthetic/age'), \
                        mock.patch.object(recovery.subprocess, 'run') as child:
                    if failure == 'child-timeout':
                        child.side_effect = subprocess.TimeoutExpired('age', 30, stderr=b'private marker')
                    else:
                        child.return_value = subprocess.CompletedProcess([], 1, b'private marker', b'private marker')
                    with self.assertRaises(error) as caught:
                        recovery.decrypt_age(CIPHERTEXT, b'synthetic identity stdin')
                    self.assertNotIn('private marker', str(caught.exception))
                    if failure == 'write-failure':
                        self.age.assert_not_called()
                    self.assertEqual(list(pathlib.Path(directory).iterdir()), [])

    def test_ciphertext_cleanup_retains_changed_file_and_child_failure(self):
        for change in ('replacement', 'hardlink', 'symlink'):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory, \
                    mock.patch.object(recovery.tempfile, 'tempdir', directory):
                root = pathlib.Path(directory)
                unrelated = root / 'unrelated'
                unrelated.write_bytes(b'keep this unrelated fixture')
                paths = []

                def replace(args, data, keygen=False):
                    path = pathlib.Path(args[-1])
                    original = path.with_suffix('.retained')
                    path.rename(original)
                    if change == 'symlink':
                        path.symlink_to(unrelated)
                    elif change == 'hardlink':
                        os.link(unrelated, path)
                    else:
                        path.write_bytes(b'keep this replacement fixture')
                    paths.extend((path, original))
                    raise recovery.Refusal('age refused the operation; no child diagnostics are disclosed.')

                self.age.side_effect = replace
                with self.assertRaisesRegex(recovery.Refusal, 'age refused.*cleanup failed'):
                    recovery.decrypt_age(CIPHERTEXT, b'synthetic identity stdin')
                self.assertEqual(unrelated.read_bytes(), b'keep this unrelated fixture')
                self.assertTrue(all(path.exists() for path in paths))
                self.assertEqual(paths[1].read_bytes(), CIPHERTEXT)

    def test_ciphertext_cleanup_failure_cannot_report_success_or_delete_another_path(self):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(recovery.tempfile, 'tempdir', directory), \
                mock.patch.object(recovery.os, 'unlink', side_effect=PermissionError('synthetic cleanup failure')):
            self.age.return_value = b'synthetic decrypted payload'
            with self.assertRaisesRegex(recovery.Refusal, 'cleanup failed'):
                recovery.decrypt_age(CIPHERTEXT, b'synthetic identity stdin')
            retained = list(pathlib.Path(directory).iterdir())
            self.assertEqual(len(retained), 1)
            self.assertEqual(retained[0].read_bytes(), CIPHERTEXT)

    def test_temporary_identity_or_close_failure_retains_ciphertext_and_never_reports_success(self):
        factory = recovery.tempfile.NamedTemporaryFile
        for failure in ('fstat', 'zero-inode', 'close'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory, \
                    mock.patch.object(recovery.tempfile, 'tempdir', directory):
                sources = []

                def create(**kwargs):
                    source = factory(**kwargs)
                    sources.append(source)
                    if failure == 'close':
                        close = source.close
                        def failed_close():
                            close()
                            raise OSError('synthetic close failure')
                        source.close = failed_close
                    return source

                inspect = os.fstat
                if failure == 'fstat':
                    inspect = mock.Mock(side_effect=OSError('synthetic stat failure'))
                elif failure == 'zero-inode':
                    inspect = lambda fd: types.SimpleNamespace(st_mode=stat.S_IFREG, st_nlink=1, st_ino=0, st_dev=0)
                with mock.patch.object(recovery.tempfile, 'NamedTemporaryFile', side_effect=create), \
                        mock.patch.object(recovery.os, 'fstat', side_effect=inspect):
                    self.age.return_value = b'synthetic decrypted payload'
                    with self.assertRaisesRegex(recovery.Refusal, 'cleanup failed'):
                        recovery.decrypt_age(CIPHERTEXT, b'synthetic identity stdin')
                self.assertTrue(all(source.file.closed for source in sources))
                retained = list(pathlib.Path(directory).iterdir())
                self.assertEqual(len(retained), 1)
                self.assertEqual(retained[0].read_bytes(), CIPHERTEXT if failure == 'close' else b'')

    def test_ciphertext_limit_refuses_before_allocation_or_child_use(self):
        with mock.patch.object(recovery.tempfile, 'NamedTemporaryFile') as temporary:
            for ciphertext in (b'', b'x' * (recovery.MAX_FILE + 1), 'not bytes'):
                with self.subTest(size=len(ciphertext)), self.assertRaises(recovery.Refusal):
                    recovery.decrypt_age(ciphertext, b'synthetic identity stdin')
            temporary.assert_not_called()
            self.age.assert_not_called()

    def test_no_child_diagnostics_or_plaintext_disclosed(self):
        # Exercise the real subprocess wrapper while keeping the child mocked.
        with mock.patch.object(recovery.shutil, 'which', return_value='/synthetic/age'), \
                mock.patch.object(recovery.subprocess, 'run', return_value=subprocess.CompletedProcess(
                    [], 1, b'synthetic private marker', b'synthetic token marker')):
            with self.assertRaisesRegex(recovery.Refusal, 'no child diagnostics') as error:
                REAL_RUN_AGE(['--encrypt'], b'synthetic input')
            self.assertNotIn('marker', str(error.exception))

    def test_child_receives_identity_only_on_stdin_and_no_ambient_credentials(self):
        with mock.patch.object(recovery.shutil, 'which', return_value='/synthetic/age'), \
                mock.patch.dict(os.environ, {'SYNTHETIC_CREDENTIAL': 'private marker',
                                            'AGE_PLUGIN_PATH': '/synthetic/plugin'}), \
                mock.patch.object(recovery.subprocess, 'run', return_value=subprocess.CompletedProcess(
                    [], 0, b'synthetic output', b'')) as child:
            REAL_RUN_AGE(['--decrypt', '--identity', '-', '/synthetic/ciphertext.age'], b'synthetic identity stdin')
            self.assertEqual(child.call_args.kwargs['input'], b'synthetic identity stdin')
            self.assertEqual(child.call_args.args[0],
                             ['/synthetic/age', '--decrypt', '--identity', '-', '/synthetic/ciphertext.age'])
            self.assertNotIn('SYNTHETIC_CREDENTIAL', child.call_args.kwargs['env'])
            self.assertNotIn('AGE_PLUGIN_PATH', child.call_args.kwargs['env'])
            self.assertEqual(set(child.call_args.kwargs['env']) - {'SystemRoot', 'WINDIR', 'TEMP', 'TMP'}, set())

    def test_cli_reports_inspect_without_claiming_decryption_or_escrow(self):
        meta = self.home / 'metadata.json'
        meta.write_bytes(recovery.canonical(metadata()))
        self.out.write_bytes(envelope())
        output = io.StringIO()
        with mock.patch('sys.stdout', output):
            status = recovery.main(['inspect', '--metadata', str(meta), '--fingerprint', FINGERPRINT,
                                    '--envelope', str(self.out), '--sha256', recovery.digest(envelope())])
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(output.getvalue())['escrow_acceptance'], 'NOT_TESTED')


@unittest.skipUnless(os.environ.get('CE_RECOVERY_CRYPTO_FIXTURES') == '1',
                     'opt-in disposable crypto fixtures; no Windows or live escrow proof')
class RecoveryCryptoFixtureTests(unittest.TestCase):
    def test_real_consumers_remain_bound_to_admitted_identity_at_both_use_boundaries(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        # Private fixture values remain in this disposable origin or child pipes;
        # assertions deliberately record neither bytes nor value-derived digests.
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            (root / '.ssh').mkdir()
            private = root / '.ssh' / 'id_ed25519_fixture'
            private.write_bytes(Ed25519PrivateKey.generate().private_bytes(serialization.Encoding.PEM,
                serialization.PrivateFormat.OpenSSH, serialization.NoEncryption()))
            private.chmod(0o600)
            keygen = hp.classic_age_keygen()
            admitted = subprocess.run(keygen, check=True, capture_output=True).stdout
            other = subprocess.run(keygen, check=True, capture_output=True).stdout
            recipient = subprocess.run(['age-keygen', '-y'], input=admitted, check=True,
                                       capture_output=True).stdout.decode().strip()
            target = dict(metadata(), recipient=recipient)
            public, fingerprint = recovery.private_public(private.read_bytes())
            output, identity = root / 'encrypted.json', root / 'owner.identity'
            with mock.patch.object(pathlib.Path, 'home', return_value=root), \
                    mock.patch.object(recovery.platform, 'node', return_value='laptop-2'):
                encrypted = recovery.protect(private, target, fingerprint, output, True)
            envelope_data = output.read_bytes()
            _, ciphertext = recovery.checked_envelope(envelope_data, encrypted['envelope_sha256'], target, fingerprint)
            for boundary in ('before-keygen', 'before-decrypt'):
                for change in ('replacement', 'permissions', 'second-identity', 'plugin'):
                    identity.write_bytes(admitted)
                    identity.chmod(0o600)
                    inputs, temporaries = [], []

                    def consume(args, data, keygen=False):
                        # Inspect inputs of the real age/age-keygen invocation.
                        inputs.append(keygen)
                        self.assertTrue(data == admitted, 'Child input differs from the admitted identity.')
                        self.assertTrue(str(identity) not in args, 'Mutable identity path reached a consumer.')
                        if (keygen and boundary == 'before-keygen') or (not keygen and boundary == 'before-decrypt'):
                            if change == 'replacement':
                                replacement = root / 'replacement.identity'
                                replacement.write_bytes(other)
                                replacement.chmod(0o600)
                                os.replace(replacement, identity)
                            elif change == 'permissions':
                                identity.chmod(0o644)
                            elif change == 'second-identity':
                                identity.write_bytes(admitted + other)
                            else:
                                identity.write_bytes(admitted + b'AGE-PLUGIN-SYNTHETIC-1\n')
                        if keygen:
                            self.assertEqual(args, ['-y'])
                        else:
                            self.assertEqual(args[:3], ['--decrypt', '--identity', '-'])
                            path = pathlib.Path(args[3])
                            self.assertTrue(path.read_bytes() == ciphertext, 'Temporary input is not exact ciphertext.')
                            temporaries.append(path)
                        return REAL_RUN_AGE(args, data, keygen)

                    with self.subTest(boundary=boundary, change=change), \
                            mock.patch.object(recovery.platform, 'system', return_value='Windows'), \
                            mock.patch.object(recovery, 'run_age', side_effect=consume):
                        result = recovery.verify_owner(envelope_data, encrypted['envelope_sha256'], target,
                                                       fingerprint, identity, True)
                        self.assertEqual(inputs, [True, False])
                        self.assertEqual(result['status'], 'owner-decryption-verified')
                        self.assertFalse(result['plaintext_written'])
                        self.assertTrue(all(not path.exists() for path in temporaries))
                        if change == 'permissions':
                            with self.assertRaises(recovery.Refusal):
                                recovery.read_file(identity, 4096, private=True)
                        else:
                            self.assertTrue(identity.read_bytes() != admitted, 'Mutation fixture did not change the path.')
            self.assertEqual(set(root.iterdir()), {root / '.ssh', identity, output})
            self.assertEqual(public, recovery.private_public(private.read_bytes())[0])

    def test_real_age_and_private_to_public_with_disposable_synthetic_keys(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        self.assertIsNotNone(shutil.which('age'))
        self.assertIsNotNone(shutil.which('age-keygen'))
        self.assertIsNotNone(shutil.which('ssh-keygen'))
        with tempfile.TemporaryDirectory() as directory:
            home = pathlib.Path(directory)
            ssh = home / '.ssh'
            ssh.mkdir()
            private = ssh / 'id_ed25519_fixture'
            private.write_bytes(Ed25519PrivateKey.generate().private_bytes(serialization.Encoding.PEM,
                                serialization.PrivateFormat.OpenSSH, serialization.NoEncryption()))
            private.chmod(0o600)
            identity = home / 'owner-fixture.identity'
            keygen = hp.classic_age_keygen()
            subprocess.run([*keygen, '-o', str(identity)], check=True, capture_output=True)
            recipient = subprocess.run(['age-keygen', '-y', str(identity)], check=True,
                                       capture_output=True, text=True).stdout.strip()
            target = metadata()
            target['recipient'] = recipient
            public, fingerprint = recovery.private_public(private.read_bytes())
            independently_derived = subprocess.run(['ssh-keygen', '-y', '-f', str(private)], check=True,
                                                   capture_output=True, text=True).stdout.strip()
            public_path = home / 'fixture.pub'
            public_path.write_text(independently_derived + '\n')
            independent_fingerprint = subprocess.run(['ssh-keygen', '-l', '-E', 'sha256', '-f', str(public_path)],
                                                     check=True, capture_output=True, text=True).stdout.split()[1]
            self.assertEqual((public, fingerprint), (independently_derived, independent_fingerprint))
            output = home / 'encrypted.json'
            with mock.patch.object(pathlib.Path, 'home', return_value=home), \
                    mock.patch.object(recovery.platform, 'node', return_value='laptop-2'):
                result = recovery.protect(private, target, fingerprint, output, True)
            data = output.read_bytes()
            with mock.patch.object(recovery.platform, 'system', return_value='Windows'):
                proof = recovery.verify_owner(data, result['envelope_sha256'], target, fingerprint, identity, True)
                self.assertFalse(proof['plaintext_written'])
                self.assertEqual(proof['fingerprint'], fingerprint)
                damaged = json.loads(data)
                ciphertext = bytearray(base64.b64decode(damaged['ciphertext']))
                ciphertext[-1] ^= 1
                damaged['ciphertext'] = base64.b64encode(ciphertext).decode()
                damaged['ciphertext_sha256'] = recovery.digest(ciphertext)
                corrupted = recovery.canonical(damaged)
                with self.assertRaisesRegex(recovery.Refusal, 'age refused'):
                    recovery.verify_owner(corrupted, recovery.digest(corrupted), target, fingerprint, identity, True)
                wrong_target = copy.deepcopy(target)
                subprocess.run([*keygen, '-o', str(home / 'other.identity')], check=True, capture_output=True)
                with self.assertRaisesRegex(recovery.Refusal, 'does not derive'):
                    recovery.verify_owner(data, result['envelope_sha256'], wrong_target, fingerprint,
                                          home / 'other.identity', True)
            self.assertEqual(set(home.iterdir()), {ssh, identity, output, public_path, home / 'other.identity'})
            self.assertEqual(public, recovery.private_public(private.read_bytes())[0])


if __name__ == '__main__':
    unittest.main()
