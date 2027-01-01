#requires -Version 7.2
# Native Windows parsing/availability check. Optional disposable ACL fixtures touch only TEMP.
[CmdletBinding()]
param([switch]$SyntheticNativeInputs)
$ErrorActionPreference='Stop'
if (-not $IsWindows) {throw 'Run this check on Windows with PowerShell 7.2 or newer.'}
$Root=[IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
foreach ($Name in @('Protect-WorkstationSSHRecovery.ps1','Restore-WorkstationSSHRecovery.ps1')) {
    $Tokens=$null;$ParseErrors=$null
    $null=[Management.Automation.Language.Parser]::ParseFile(
        (Join-Path $Root "machines\windows\$Name"),[ref]$Tokens,[ref]$ParseErrors)
    if ($ParseErrors.Count) {throw "PowerShell parsing failed for $Name"}
}
$Python=(Get-Command python -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
& $Python (Join-Path $Root 'tools\workstation-key-recovery.py') --help | Out-Null
if ($LASTEXITCODE -ne 0) {throw 'Python recovery helper did not start.'}
$Protect=Get-Command (Join-Path $Root 'machines\windows\Protect-WorkstationSSHRecovery.ps1')
$Kinds=$Protect.Parameters['SourceKind'].Attributes |
    Where-Object {$_ -is [Management.Automation.ValidateSetAttribute]}
if (($Kinds.ValidValues -join ',') -ne 'user,windows-host') {throw 'Explicit source-kind contract changed.'}

function New-FixtureUserDacl {
    param($SID,[switch]$Broad)
    # A fresh descriptor records only access changes. Do not assign owner/group or audit state.
    $Descriptor=[Security.AccessControl.FileSecurity]::new()
    $Descriptor.SetAccessRuleProtection($true,$false)
    $Descriptor.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
        $SID,'FullControl','Allow'))
    if ($Broad) {
        $Descriptor.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
            [Security.Principal.SecurityIdentifier]::new('S-1-1-0'),'Read','Allow'))
    }
    return $Descriptor
}

if ($SyntheticNativeInputs) {
    # No actual SSH directory, identity, cryptography, services or owner recovery access.
    # File ACLs and the native ctypes boundary run for real; only the origin roots are fixtures.
    $Fixture=Join-Path ([IO.Path]::GetTempPath()) ('om-recovery-fixture-'+[guid]::NewGuid().ToString('N'))
    $UserSID=[Security.Principal.WindowsIdentity]::GetCurrent().User
    $Admins=[Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')
    $System=[Security.Principal.SecurityIdentifier]::new('S-1-5-18')
    $UserFolder=Join-Path $Fixture '.ssh\laptop-2-dev'
    $HostFolder=Join-Path $Fixture 'machine\ssh'
    $null=New-Item -ItemType Directory -Path $UserFolder,$HostFolder
    $UserKey=Join-Path $UserFolder 'id_ed25519'
    $HostKey=Join-Path $HostFolder 'ssh_host_ed25519_key'
    $HostResult='SKIPPED'
    try {
        [IO.File]::WriteAllText($UserKey,'synthetic nonsecret fixture')
        $UserFile=[IO.FileInfo]::new($UserKey)
        $OwnerGroup=[Security.AccessControl.AccessControlSections]::Owner -bor
            [Security.AccessControl.AccessControlSections]::Group
        $OriginalOwnerGroup=[IO.FileSystemAclExtensions]::GetAccessControl(
            $UserFile,$OwnerGroup).GetSecurityDescriptorSddlForm($OwnerGroup)
        $ACL=New-FixtureUserDacl $UserSID
        # Persist this object's modified sections directly. Set-Acl copies All sections first,
        # including SACL; its privilege fallback can still request audit on a protected DACL.
        # WriteDACL/native errors remain terminating; there is no fallback or privilege change.
        [IO.FileSystemAclExtensions]::SetAccessControl($UserFile,$ACL)
        if ([IO.FileSystemAclExtensions]::GetAccessControl(
                $UserFile,$OwnerGroup).GetSecurityDescriptorSddlForm($OwnerGroup) -ne $OriginalOwnerGroup) {
            throw 'Synthetic user DACL setup changed owner/group.'
        }
        $Probe=@'
import base64, importlib.util, pathlib, sys
from unittest import mock
spec = importlib.util.spec_from_file_location('recovery', sys.argv[1])
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)
root = pathlib.Path(sys.argv[2])
native = r.WindowsNative()
assert native.folder('user').is_absolute() and native.folder('windows-host').is_absolute()
user = root / '.ssh' / 'laptop-2-dev' / 'id_ed25519'
host = root / 'machine' / 'ssh' / 'ssh_host_ed25519_key'
with mock.patch.object(r.WindowsNative, 'folder', lambda self, kind: root / 'machine' if kind == 'windows-host' else root):
    assert r.source_path(user, 'user') == user
    assert r.source_path(host, 'windows-host') == host
    if sys.argv[3] != 'broad':
        assert r.read_file(user, private=True) == b'synthetic nonsecret fixture'
    for path, kind in ((host, 'user'), (user, 'windows-host'), (host.parent / 'other_key', 'windows-host')):
        try:
            r.source_path(path, kind)
        except r.Refusal:
            pass
        else:
            raise AssertionError('source escape admitted')
    if sys.argv[3] == 'host':
        assert r.read_file(host, private=True, source_kind='windows-host') == b'synthetic nonsecret fixture'
    elif sys.argv[3] == 'broad':
        try:
            r.read_file(user, private=True)
        except r.Refusal:
            pass
        else:
            raise AssertionError('broad ACL admitted')
    if sys.argv[3] == 'user':
        # Actual native private read, synthetic identity and mocked crypto only.
        # Rewriting the fixture after admission must not change either child input.
        original = user.read_bytes()
        identity = b'AGE-SECRET-KEY-1' + b'Q' * 58 + b'\n'
        recipient, public, fingerprint = 'synthetic public recipient', 'synthetic public key', 'synthetic fingerprint'
        target = {'recipient': recipient}
        payload = r.canonical({'schema': r.PAYLOAD_SCHEMA, 'target': target, 'public_key': public,
            'fingerprint': fingerprint, 'private_key': base64.b64encode(original).decode()})
        inputs, temporary = [], []
        def consume(args, data, keygen=False):
            assert data == identity and str(user) not in args
            inputs.append(keygen)
            if keygen:
                assert args == ['-y']
                user.write_bytes(identity + b'AGE-PLUGIN-SYNTHETIC-1\n' + identity)
                return recipient.encode()
            assert args[:3] == ['--decrypt', '--identity', '-']
            path = pathlib.Path(args[3])
            assert path.read_bytes() == b'synthetic ciphertext only'
            temporary.append(path)
            return payload
        try:
            user.write_bytes(identity)
            with mock.patch.object(r, 'checked_envelope', return_value=({'public_key': public}, b'synthetic ciphertext only')), \
                    mock.patch.object(r, 'private_public', return_value=(public, fingerprint)), \
                    mock.patch.object(r, 'run_age', side_effect=consume):
                result = r.verify_owner(b'synthetic envelope', 'synthetic hash', target, fingerprint, user, True)
            assert result['status'] == 'owner-decryption-verified' and not result['plaintext_written']
            assert inputs == [True, False] and all(not path.exists() for path in temporary)
        finally:
            user.write_bytes(original)
'@
        & $Python -c $Probe (Join-Path $Root 'tools\workstation-key-recovery.py') $Fixture user
        if ($LASTEXITCODE -ne 0) {throw 'Synthetic nested user/native folder/ACL fixture failed.'}
        Write-Host 'PASS synthetic user/native-folder/ACL admission and immutable consumer inputs.'
        $Principal=[Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
        if ($Principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
            [IO.File]::WriteAllText($HostKey,'synthetic nonsecret fixture')
            $HostACL=[Security.AccessControl.FileSecurity]::new()
            $HostACL.SetOwner($Admins)
            $HostACL.SetAccessRuleProtection($true,$false)
            foreach ($SID in @($Admins,$System)) {
                $HostACL.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($SID,'FullControl','Allow'))
            }
            # This elevated-only fixture intentionally changes owner and access, never audit/group.
            [IO.FileSystemAclExtensions]::SetAccessControl([IO.FileInfo]::new($HostKey),$HostACL)
            & $Python -c $Probe (Join-Path $Root 'tools\workstation-key-recovery.py') $Fixture host
            if ($LASTEXITCODE -ne 0) {throw 'Synthetic standard host/native ACL fixture failed.'}
            $HostResult='PASS'
            Write-Host 'PASS synthetic elevated host ACL admission.'
        } else {Write-Host 'SKIP synthetic host ACL fixture: requires an elevated administrator.'}
        $BroadACL=New-FixtureUserDacl $UserSID -Broad
        [IO.FileSystemAclExtensions]::SetAccessControl($UserFile,$BroadACL)
        if ([IO.FileSystemAclExtensions]::GetAccessControl(
                $UserFile,$OwnerGroup).GetSecurityDescriptorSddlForm($OwnerGroup) -ne $OriginalOwnerGroup) {
            throw 'Synthetic broad DACL setup changed owner/group.'
        }
        & $Python -c $Probe (Join-Path $Root 'tools\workstation-key-recovery.py') $Fixture broad
        if ($LASTEXITCODE -ne 0) {throw 'Synthetic broad ACL refusal fixture failed.'}
        Write-Host 'PASS synthetic broad ACL refusal.'
    } finally {
        # Only this invocation's freshly allocated fixture directory is removed.
        if (Test-Path -LiteralPath $Fixture) {Remove-Item -LiteralPath $Fixture -Recurse -Force}
    }
    Write-Host "PASS synthetic fixture run completed; user=PASS; broad-refusal=PASS; host=$HostResult."
}
Write-Host 'PASS Windows entrypoint syntax and Python helper startup; no cryptographic or escrow acceptance claimed.'
