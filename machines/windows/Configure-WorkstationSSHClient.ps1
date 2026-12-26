#requires -Version 7.2
<# Configure one workstation -> destination alias; never generate or copy keys.
   The independently checked fingerprint must already be pinned in KnownHostsPath.
   Plan by default. An apply validates ssh -G before and after atomic replacement. #>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$WorkstationName,
    [Parameter(Mandatory)][string]$WindowsUserName,
    [Parameter(Mandatory)][string]$Destination,
    [Parameter(Mandatory)][string]$DestinationUser,
    [Parameter(Mandatory)][string]$VerifiedTailnetIp,
    [Parameter(Mandatory)][string]$IdentityFile,
    [Parameter(Mandatory)][string]$ConfigPath,
    [Parameter(Mandatory)][string]$KnownHostsPath,
    [Parameter(Mandatory)][string]$VerifiedHostKeyFingerprint,
    [switch]$ReplaceManagedBlock,
    [switch]$Apply
)
$ErrorActionPreference='Stop'

function Assert-ClientTailnetIp([string]$Value) {
    $Ip=$null
    if (-not [Net.IPAddress]::TryParse($Value,[ref]$Ip) -or
        $Ip.AddressFamily -ne [Net.Sockets.AddressFamily]::InterNetwork -or
        $Ip.ToString() -cne $Value -or $Ip.GetAddressBytes()[0] -ne 100 -or
        $Ip.GetAddressBytes()[1] -lt 64 -or $Ip.GetAddressBytes()[1] -gt 127) {
        throw "Expected a verified 100.64.0.0/10 IPv4 address: $Value"
    }
}
function Assert-ClientPath([string]$Path,[switch]$Missing,[switch]$SystemTool) {
    # ssh -G does not expand IdentityFile environment variables; connection-time SSH does.
    if ($Path.Contains('${')) {throw "Literal paths must not contain SSH environment expansion: $Path"}
    if ($Path -notmatch '^[A-Za-z]:[\\/]' -or $Path -match '["%\r\n]' -or
        $Path.Substring(2).Contains(':') -or [IO.Path]::GetFullPath($Path) -cne $Path) {
        throw "Use a canonical absolute local Windows path, without SSH tokens: $Path"
    }
    Assert-ClientAncestors $Path -Missing:$Missing -AllowLeafHardLink:$SystemTool
}
function Assert-ClientAncestors([string]$Path,[switch]$Missing,[switch]$AllowLeafHardLink) {
    $Cursor=$Path
    $First=$true
    while ($Cursor) {
        if (Test-Path -LiteralPath $Cursor) {
            $Item=Get-Item -LiteralPath $Cursor -Force
            if (($Item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0 -or
                ($Item.LinkType -and -not ($First -and $AllowLeafHardLink -and $Item.LinkType -eq 'HardLink'))) {
                throw "Refusing linked/reparse state: $Cursor"
            }
            if ($First -and $Item.PSIsContainer) {throw "Expected a regular file: $Cursor"}
            if (-not $First -and -not $Item.PSIsContainer) {throw "Expected a directory: $Cursor"}
        } elseif (-not ($First -and $Missing)) {throw "Required path is missing: $Cursor"}
        $First=$false
        $Cursor=Split-Path -Parent $Cursor
    }
}
function Get-ClientCurrentSid {
    $Identity=[Security.Principal.WindowsIdentity]::GetCurrent()
    try {return $Identity.User.Value} finally {$Identity.Dispose()}
}
function Get-ClientCreationOwnerSid {
    $Identity=[Security.Principal.WindowsIdentity]::GetCurrent()
    try {return $Identity.Owner.Value} finally {$Identity.Dispose()}
}
function Get-ClientCreationSddl {
    $Sid=Get-ClientCurrentSid
    if ($Sid -notmatch '^S-1-[0-9]+(?:-[0-9]+){1,15}\z') {throw 'Cannot establish generated-file user SID.'}
    # Explicit owner and a protected, non-null DACL: no parent ACEs, generic
    # creator substitutions, token default DACL or no-DACL fallback can enter.
    return "O:${Sid}D:P(A;;FA;;;${Sid})(A;;FA;;;SY)(A;;FA;;;BA)"
}
function Open-ClientProtectedFile([string]$Path,[string]$Sddl) {
    # Windows .NET 6+ supplies this ACL-aware Create overload. It passes the
    # descriptor in SECURITY_ATTRIBUTES to CreateFile, before any file exists.
    # Never substitute default File.Open/WriteAllText or a post-create ACL fix.
    if (-not $IsWindows) {throw 'Protected candidate creation requires Windows .NET ACL support.'}
    $Drive=[IO.DriveInfo]::new([IO.Path]::GetPathRoot($Path))
    if ($Drive.DriveType -ne [IO.DriveType]::Fixed -or $Drive.DriveFormat -notin @('NTFS','ReFS')) {
        throw 'Protected candidate creation requires a local fixed NTFS/ReFS volume.'
    }
    $Security=[Security.AccessControl.FileSecurity]::new()
    $Security.SetSecurityDescriptorSddlForm($Sddl)
    if (-not $Security.AreAccessRulesProtected) {throw 'Generated-file DACL must be protected.'}
    # CreateNew refuses even an empty pre-existing path; FileShare.None and the
    # runtime-owned handle keep writes on this created file until disposal.
    return [IO.FileSystemAclExtensions]::Create([IO.FileInfo]::new($Path),[IO.FileMode]::CreateNew,
        [Security.AccessControl.FileSystemRights]::Write,[IO.FileShare]::None,4096,[IO.FileOptions]::None,$Security)
}
function Write-ClientCandidate([string]$Path,[string]$Text) {
    $Sddl=Get-ClientCreationSddl
    $Bytes=[Text.UTF8Encoding]::new($false,$true).GetBytes($Text)
    $Stream=$null
    try {
        $Stream=Open-ClientProtectedFile $Path $Sddl
        $Stream.Write($Bytes,0,$Bytes.Length)
        $Stream.Flush($true)
    } finally {if ($null -ne $Stream) {$Stream.Dispose()}}
}
function Get-ClientAncestorSecurity([string]$Path) {
    # Read the raw DACL too: GetAccessRules alone cannot establish that a null
    # DACL or an unsupported/callback ACE was not omitted by the projection.
    $Acl=Get-Acl -LiteralPath $Path -ErrorAction Stop
    return [Security.AccessControl.RawSecurityDescriptor]::new($Acl.GetSecurityDescriptorBinaryForm(),0)
}
function Assert-ClientAncestorAcl([string]$Path,[switch]$GeneratedFile) {
    $Allowed=@((Get-ClientCurrentSid),'S-1-5-18','S-1-5-32-544')
    $ImmediateParent=Split-Path -Parent $Path
    if ($GeneratedFile) {
        try {$CreationOwner=Get-ClientCreationOwnerSid}
        catch {throw "Cannot establish generated-file owner for ancestor: $ImmediateParent; $_"}
        if (-not $CreationOwner -or $CreationOwner -notin $Allowed) {throw "Untrusted generated-file owner for ancestor: $ImmediateParent"}
    }
    $Cursor=$ImmediateParent
    while ($Cursor) {
        # Windows can own the volume root through its fixed servicing identity.
        # This exception is root-only, never a profile/input owner or an override.
        $DirectoryAllowed=$Allowed
        if ($Cursor -ne $ImmediateParent -and $Cursor -match '^[A-Za-z]:[\\/]$') {
            $DirectoryAllowed+= 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'
        }
        try {$Security=Get-ClientAncestorSecurity $Cursor}
        catch {throw "Cannot establish ancestor ACL: $Cursor; $_"}
        if (-not $Security.Owner.Value -or $Security.Owner.Value -notin $DirectoryAllowed) {
            throw "Untrusted ancestor owner: $Cursor"
        }
        if (($Security.ControlFlags -band [Security.AccessControl.ControlFlags]::DiscretionaryAclPresent) -eq 0 -or
            $null -eq $Security.DiscretionaryAcl) {throw "Missing/null ancestor DACL: $Cursor"}
        foreach ($Ace in $Security.DiscretionaryAcl) {
            if ($null -eq $Ace -or $Ace.AceType -notin @([Security.AccessControl.AceType]::AccessAllowed,[Security.AccessControl.AceType]::AccessDenied) -or
                -not $Ace.SecurityIdentifier.Value -or $null -eq $Ace.AccessMask -or $null -eq $Ace.AceFlags) {
                throw "Unsupported ancestor ACE: $Cursor"
            }
            $Mask=[long]$Ace.AccessMask -band 0xffffffffL
            # File-specific/standard rights and the four generic access bits.
            if (($Mask -band (-bnot 0xf01f01ffL)) -or ([int]$Ace.AceFlags -band (-bnot 0x1f))) {
                throw "Unsupported ancestor rights/flags: $Cursor"
            }
            # Retain the conservative parent bound: default creation would make
            # OI grants effective even with IO/NP on this directory. The protected
            # explicit creator above avoids that inheritance altogether. A token
            # default owner is a separate fact, never proof of its default DACL.
            # Only CREATOR_OWNER gets the verified default-owner trust here.
            if ($GeneratedFile -and $Cursor -eq $ImmediateParent -and
                ($Ace.AceFlags -band [Security.AccessControl.AceFlags]::ObjectInherit) -and
                $Ace.AceType -eq [Security.AccessControl.AceType]::AccessAllowed -and
                $Ace.SecurityIdentifier.Value -notin $Allowed -and
                $Ace.SecurityIdentifier.Value -ne 'S-1-3-0') {
                # GENERIC_WRITE/ALL map to file mutation rights; GENERIC_READ/
                # EXECUTE map only to read/execute, READ_CONTROL and SYNCHRONIZE.
                $FileUnsafe=[long]([Security.AccessControl.FileSystemRights]::Write -bor
                    [Security.AccessControl.FileSystemRights]::Delete -bor
                    [Security.AccessControl.FileSystemRights]::DeleteSubdirectoriesAndFiles -bor
                    [Security.AccessControl.FileSystemRights]::ChangePermissions -bor
                    [Security.AccessControl.FileSystemRights]::TakeOwnership) -bor 0x50000000L
                if ($Mask -band $FileUnsafe) {throw "Unsafe generated-file inheritance from ancestor: $Cursor"}
            }
            if (($Ace.AceFlags -band [Security.AccessControl.AceFlags]::InheritOnly) -or
                $Ace.AceType -eq [Security.AccessControl.AceType]::AccessDenied -or
                $Ace.SecurityIdentifier.Value -in $DirectoryAllowed) {continue}
            # Directory AddFile/AddSubdirectory alone cannot replace an existing
            # child. DELETE on any directory or DELETE_CHILD on its parent can;
            # WRITE_DAC/WRITE_OWNER can grant those rights. Metadata writes and
            # GENERIC_WRITE/ALL are conservatively refused as well.
            $Unsafe=[long]([Security.AccessControl.FileSystemRights]::Delete -bor
                [Security.AccessControl.FileSystemRights]::DeleteSubdirectoriesAndFiles -bor
                [Security.AccessControl.FileSystemRights]::ChangePermissions -bor
                [Security.AccessControl.FileSystemRights]::TakeOwnership -bor
                [Security.AccessControl.FileSystemRights]::WriteAttributes -bor
                [Security.AccessControl.FileSystemRights]::WriteExtendedAttributes) -bor 0x50000000L
            # New candidates/configs must not race a foreign creator in their
            # immediate parent, including on every later transaction recheck.
            if ($Cursor -eq $ImmediateParent) {$Unsafe=$Unsafe -bor [long][Security.AccessControl.FileSystemRights]::Write}
            if ($Mask -band $Unsafe) {throw "Unsafe ancestor ACL: $Cursor"}
        }
        $Cursor=Split-Path -Parent $Cursor
    }
}
function Assert-ClientAcl([string]$Path,[switch]$Private) {
    $Sid=Get-ClientCurrentSid
    $Allowed=@($Sid,'S-1-5-18','S-1-5-32-544')
    $Acl=Get-Acl -LiteralPath $Path
    if ($Acl.GetOwner([Security.Principal.SecurityIdentifier]).Value -notin $Allowed) {
        throw "Untrusted owner: $Path"
    }
    foreach ($Rule in $Acl.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier])) {
        if (($Rule.PropagationFlags -band [Security.AccessControl.PropagationFlags]::InheritOnly) -or
            $Rule.AccessControlType -ne 'Allow' -or $Rule.IdentityReference.Value -in $Allowed) {continue}
        $Unsafe=[Security.AccessControl.FileSystemRights]::Write -bor
            [Security.AccessControl.FileSystemRights]::Delete -bor
            [Security.AccessControl.FileSystemRights]::DeleteSubdirectoriesAndFiles -bor
            [Security.AccessControl.FileSystemRights]::ChangePermissions -bor
            [Security.AccessControl.FileSystemRights]::TakeOwnership
        if ($Private -or ($Rule.FileSystemRights -band $Unsafe)) {throw "Unsafe ACL: $Path"}
    }
}
function Read-ClientText([string]$Path) {
    $Bytes=[IO.File]::ReadAllBytes($Path)
    if ($Bytes -contains 0 -or ($Bytes.Length -ge 3 -and $Bytes[0] -eq 239 -and $Bytes[1] -eq 187 -and $Bytes[2] -eq 191)) {
        throw "Expected plain UTF-8 without BOM: $Path"
    }
    return [Text.UTF8Encoding]::new($false,$true).GetString($Bytes)
}
function Invoke-ClientNative([string]$Tool,[string[]]$Arguments) {
    $Output=& $Tool @Arguments 2>&1
    if ($LASTEXITCODE -ne 0) {throw "$Tool failed (exit $LASTEXITCODE): $($Output -join '; ')"}
    return @($Output | ForEach-Object {"$_"})
}
function Get-ClientPinFingerprint([string]$Tool,[string]$Pin) {
    $Output=$Pin | & $Tool -lf - -E sha256 2>&1
    if ($LASTEXITCODE -ne 0 -or @($Output).Count -ne 1) {throw 'Cannot fingerprint the selected host pin.'}
    return ("$Output" -split '\s+')[1]
}
function Get-ClientBlock($Spec,[string]$Newline,[string]$ExitScope='*') {
    return (@(
        "# BEGIN CE DEVBOX: $($Spec.Destination)", "Host $($Spec.Destination)",
        "    HostName $($Spec.VerifiedTailnetIp)", "    User $($Spec.DestinationUser)", '    Port 22',
        ('    IdentityFile "'+$Spec.IdentityFile.Replace('\','/')+'"'),
        ('    UserKnownHostsFile "'+$Spec.KnownHostsPath.Replace('\','/')+'"'),
        '    GlobalKnownHostsFile none', '    KnownHostsCommand none',
        '    CertificateFile none',
        "    HostKeyAlias $($Spec.VerifiedTailnetIp)", '    CheckHostIP yes',
        '    IdentitiesOnly yes', '    PreferredAuthentications publickey',
        '    PasswordAuthentication no', '    KbdInteractiveAuthentication no',
        '    HostKeyAlgorithms ssh-ed25519', '    StrictHostKeyChecking yes',
        '    VerifyHostKeyDNS no', '    UpdateHostKeys no', '    ForwardAgent no',
        '    ProxyCommand none', '    ProxyJump none', '    CanonicalizeHostname no',
        '    PermitLocalCommand no', '    RemoteCommand none',
        '    ConnectTimeout 10', '    ConnectionAttempts 3',
        '    ServerAliveInterval 20', '    ServerAliveCountMax 6',
        # Fresh insertion restores global scope; replacement retains the old exit scope.
        "Host $ExitScope",
        "# END CE DEVBOX: $($Spec.Destination)"
    ) -join $Newline)
}
function Get-ClientCandidate([string]$Original,$Spec,[bool]$Replace) {
    # ssh -G can execute Match exec; never evaluate an unbounded include or command.
    if ($Original -match '(?im)^\s*(Include|Match)(?:\s|=)') {throw 'Resolve Include/Match manually before using the managed client workflow.'}
    $Newline=if ($Original.Contains("`r`n")) {"`r`n"} else {"`n"}
    $Begin='# BEGIN CE DEVBOX: '+$Spec.Destination
    $End='# END CE DEVBOX: '+$Spec.Destination
    $B=([regex]::Matches($Original,[regex]::Escape($Begin))).Count
    $E=([regex]::Matches($Original,[regex]::Escape($End))).Count
    if ($B -gt 1 -or $E -gt 1 -or $B -ne $E) {throw 'Duplicate or incomplete managed markers.'}
    $Pattern='(?ms)^'+[regex]::Escape($Begin)+'\r?\n.*?^'+[regex]::Escape($End)+'(?=\r?$)'
    $Found=[regex]::Match($Original,$Pattern)
    if ($B -and -not $Found.Success) {throw 'Malformed managed block.'}
    $ExitScope='*'
    if ($Found.Success) {
        # Preservation predicate: removed options belong only to this destination, and
        # unmarked trailing options keep their original Host scope. A wildcard reset
        # may end a block, but options under it cannot be silently discarded on upgrade.
        $ExitScope=$null
        $LineNumber=0
        foreach ($Line in ($Found.Value -split '\r?\n')) {
            $LineNumber++
            if ($Line -match '^\s*(#|$)') {continue}
            if ($Line -match '^\s*Host(?:\s*=\s*|\s+)(.+)$') {
                $HostScope=$Matches[1].Trim()
                if ($HostScope -match '^(?:"([^"\s#]+)"|([^"\s#]+))\s*(?:#.*)?$') {
                    $HostScope=$Matches[1]+$Matches[2]
                    if ($HostScope -ceq $Spec.Destination -or ($ExitScope -and $HostScope -ceq '*')) {
                        $ExitScope=$HostScope
                        continue
                    }
                }
                throw "Cannot preserve unrelated SSH scope at managed block line ${LineNumber}: expected only Host $($Spec.Destination) and an empty Host * reset; resolve the block manually before replacement."
            }
            if ($ExitScope -cne $Spec.Destination) {
                $Keyword=($Line.Trim() -split '[\s=]',2)[0]
                throw "Cannot preserve unrelated SSH scope at managed block line ${LineNumber}: $Keyword is outside Host $($Spec.Destination); move shared options outside the markers under an explicit Host * before replacement."
            }
        }
        if (-not $ExitScope) {throw 'Cannot preserve unrelated SSH scope: managed block has no destination Host section; resolve it manually before replacement.'}
    }
    $Block=Get-ClientBlock $Spec $Newline $ExitScope
    $Other=if ($Found.Success) {$Original.Remove($Found.Index,$Found.Length)} else {$Original}
    foreach ($Line in ($Other -split '\r?\n')) {
        if ($Line -match '^\s*Host(?:\s*=\s*|\s+)(.+)$') {
            foreach ($Token in (($Matches[1] -replace '#.*$','' -replace '"','') -split '\s+')) {
                if ($Token -and $Token -ne '*' -and $Token -notlike '!*' -and $Spec.Destination -like $Token) {
                    throw "Unmanaged Host pattern conflicts with $($Spec.Destination): $Token"
                }
            }
        }
    }
    if ($Found.Success) {
        if ($Found.Value -cne $Block -and -not $Replace) {throw 'Managed block differs; review and use -ReplaceManagedBlock.'}
        return $Original.Substring(0,$Found.Index)+$Block+$Original.Substring($Found.Index+$Found.Length)
    }
    return $Block+$Newline+$Newline+$Original
}
function Assert-ClientEffective([string[]]$Lines,$Spec) {
    $Options=@{}
    foreach ($Line in $Lines) {
        if ($Line -match '^(\S+)\s+(.+)$') {
            $Key=$Matches[1].ToLowerInvariant()
            if (-not $Options.ContainsKey($Key)) {$Options[$Key]=@()}
            $Options[$Key]+=$Matches[2]
        }
    }
    $Expected=@{hostname=$Spec.VerifiedTailnetIp;user=$Spec.DestinationUser;port='22';
        hostkeyalias=$Spec.VerifiedTailnetIp;identitiesonly='yes';preferredauthentications='publickey';
        passwordauthentication='no';kbdinteractiveauthentication='no';hostkeyalgorithms='ssh-ed25519';
        forwardagent='no';checkhostip='yes';verifyhostkeydns='false';updatehostkeys='false';
        canonicalizehostname='false';permitlocalcommand='no';connecttimeout='10';connectionattempts='3';
        serveraliveinterval='20';serveralivecountmax='6'}
    foreach ($Key in $Expected.Keys) {
        if (-not $Options.ContainsKey($Key) -or @($Options[$Key]).Count -ne 1 -or $Options[$Key][0] -cne $Expected[$Key]) {throw "Unsafe effective $Key for $($Spec.Destination)."}
    }
    if (@($Options['stricthostkeychecking']).Count -ne 1 -or $Options['stricthostkeychecking'][0] -notin @('yes','true')) {throw 'Host-key checking is not strict.'}
    foreach ($Key in @('proxycommand','proxyjump','knownhostscommand','remotecommand')) {
        if ($Options.ContainsKey($Key) -and ($Options[$Key].Count -ne 1 -or $Options[$Key][0] -ne 'none')) {throw "Unsafe effective $Key."}
    }
    foreach ($Key in @('localforward','remoteforward','dynamicforward')) {
        if ($Options.ContainsKey($Key)) {throw "Unmanaged effective $Key."}
    }
    foreach ($Pair in @(@('identityfile',$Spec.IdentityFile),@('userknownhostsfile',$Spec.KnownHostsPath),@('globalknownhostsfile','none'))) {
        $Values=@($Options[$Pair[0]])
        if ($Values.Count -ne 1 -or $Values[0].Trim('"').Replace('\','/') -cne $Pair[1].Replace('\','/')) {throw "Unexpected effective $($Pair[0])."}
    }
    if (-not $Options.ContainsKey('certificatefile') -or $Options['certificatefile'].Count -ne 1 -or $Options['certificatefile'][0] -ne 'none') {throw 'Unmanaged client certificate.'}
}
function Assert-ClientIdentity($Spec) {
    $Current=[Security.Principal.WindowsIdentity]::GetCurrent().Name.Split('\')[-1]
    if ($Spec.WorkstationName -ine [Environment]::MachineName -or $Spec.WindowsUserName -ine $Current) {throw 'Workstation/user does not match the current Windows session.'}
}
function Invoke-WorkstationSSHClient($Spec,[bool]$Apply,[bool]$Replace) {
    Assert-ClientIdentity $Spec
    foreach ($Name in @($Spec.WorkstationName,$Spec.WindowsUserName,$Spec.Destination,$Spec.DestinationUser)) {
        if ($Name -notmatch '^[A-Za-z0-9][A-Za-z0-9_.-]*$') {throw "Unsafe name: $Name"}
    }
    Assert-ClientTailnetIp $Spec.VerifiedTailnetIp
    if ($Spec.VerifiedHostKeyFingerprint -notmatch '^SHA256:[A-Za-z0-9+/]{43}$') {throw 'Supply the independently verified Ed25519 SHA256 fingerprint.'}
    $Ssh=Join-Path $env:SystemRoot 'System32\OpenSSH\ssh.exe'
    $Keygen=Join-Path $env:SystemRoot 'System32\OpenSSH\ssh-keygen.exe'
    foreach ($Path in @($Spec.IdentityFile,($Spec.IdentityFile+'.pub'),$Spec.KnownHostsPath)) {Assert-ClientPath $Path}
    # Windows servicing hardlinks are normal for system binaries; inputs remain strict.
    foreach ($Path in @($Ssh,$Keygen)) {Assert-ClientPath $Path -SystemTool}
    Assert-ClientPath $Spec.ConfigPath -Missing
    $Paths=@($Spec.ConfigPath,$Spec.IdentityFile,($Spec.IdentityFile+'.pub'),$Spec.KnownHostsPath)
    if (@($Paths | Sort-Object -Unique).Count -ne $Paths.Count) {throw 'Config, key, sidecar and known_hosts must be different files.'}
    foreach ($Path in $Paths) {
        Assert-ClientAncestorAcl $Path -GeneratedFile:($Path -eq $Spec.ConfigPath)
        Assert-ClientAcl (Split-Path -Parent $Path)
        if (Test-Path -LiteralPath $Path) {Assert-ClientAcl $Path -Private:($Path -eq $Spec.IdentityFile)}
    }
    $Public=(Read-ClientText ($Spec.IdentityFile+'.pub')).Trim()
    if ($Public -notmatch '^ssh-ed25519 [A-Za-z0-9+/]+={0,2}( [^\r\n]+)?$') {throw 'Expected exactly one Ed25519 public sidecar.'}
    $Derived=@(Invoke-ClientNative $Keygen @('-y','-f',$Spec.IdentityFile))
    if ($Derived.Count -ne 1 -or (($Derived[0] -split ' ')[0..1] -join ' ') -cne (($Public -split ' ')[0..1] -join ' ')) {throw 'Private key and public sidecar do not match.'}
    $Pins=@(Invoke-ClientNative $Keygen @('-F',$Spec.VerifiedTailnetIp,'-f',$Spec.KnownHostsPath) | Where-Object {$_ -and -not $_.StartsWith('#')})
    if ($Pins.Count -ne 1 -or $Pins[0] -notmatch '^\S+ ssh-ed25519 [A-Za-z0-9+/]+={0,2}( .*)?$') {throw 'Require exactly one existing Ed25519 host-key pin; resolve missing/conflicting pins independently.'}
    # Fingerprint the selected pin through stdin; never trust an unrelated row in the file.
    if ((Get-ClientPinFingerprint $Keygen $Pins[0]) -cne $Spec.VerifiedHostKeyFingerprint) {throw 'Pinned host key differs from the independently verified fingerprint.'}
    $Original=if (Test-Path -LiteralPath $Spec.ConfigPath) {Read-ClientText $Spec.ConfigPath} else {''}
    $Proposed=Get-ClientCandidate $Original $Spec $Replace
    Write-Host "PLAN: $($Spec.WorkstationName) -> $($Spec.Destination) ($($Spec.VerifiedTailnetIp)), $($Spec.ConfigPath)"
    Write-Host $Proposed
    $Candidate=$Spec.ConfigPath+'.ce-candidate-'+[guid]::NewGuid().ToString('N')
    $Rollback=$Spec.ConfigPath+'.ce-rollback-'+[guid]::NewGuid().ToString('N')
    $HadConfig=Test-Path -LiteralPath $Spec.ConfigPath
    $Installed=$false
    $Success=$false
    try {
        Assert-ClientAncestorAcl $Spec.ConfigPath -GeneratedFile
        Write-ClientCandidate $Candidate $Proposed
        Assert-ClientAcl $Candidate
        Assert-ClientEffective (Invoke-ClientNative $Ssh @('-F',$Candidate,'-G',$Spec.Destination)) $Spec
        if (-not $Apply) {$Success=$true;Write-Host 'Plan only; candidate effective policy verified.';return}
        if ($Original -ceq $Proposed) {$Success=$true;Write-Host 'Unchanged; effective policy verified.';return}
        Assert-ClientPath $Spec.ConfigPath -Missing
        Assert-ClientAncestorAcl $Spec.ConfigPath -GeneratedFile
        Assert-ClientAcl $Candidate
        if ($HadConfig) {Assert-ClientAcl $Spec.ConfigPath}
        if ($HadConfig -and (Read-ClientText $Spec.ConfigPath) -cne $Original) {throw 'Config changed during planning.'}
        if (-not $HadConfig -and (Test-Path -LiteralPath $Spec.ConfigPath)) {throw 'Config appeared during planning.'}
        if ($HadConfig) {[IO.File]::Replace($Candidate,$Spec.ConfigPath,$Rollback)}
        else {[IO.File]::Move($Candidate,$Spec.ConfigPath)}
        $Installed=$true
        Assert-ClientAcl $Spec.ConfigPath
        Assert-ClientEffective (Invoke-ClientNative $Ssh @('-F',$Spec.ConfigPath,'-G',$Spec.Destination)) $Spec
        $Success=$true
        Write-Host 'Applied; effective policy verified.'
    } catch {
        $Failure=$_
        $DiagnosticFailure=''
        if ($Installed -and -not (Test-Path -LiteralPath $Candidate)) {
            try {
                Assert-ClientAncestorAcl $Spec.ConfigPath -GeneratedFile
                Write-ClientCandidate $Candidate $Proposed
                Assert-ClientAcl $Candidate
            }
            catch {$DiagnosticFailure="Candidate could not be retained: $_"}
        }
        if ($Installed) {
            try {
                Assert-ClientPath $Spec.ConfigPath -Missing
                Assert-ClientAncestorAcl $Spec.ConfigPath -GeneratedFile
                if ($HadConfig) {Assert-ClientAcl $Rollback;Assert-ClientAcl $Spec.ConfigPath;[IO.File]::Copy($Rollback,$Spec.ConfigPath,$true)}
                else {Remove-Item -LiteralPath $Spec.ConfigPath -Force}
            } catch {throw "Client rollback failed; retain $Rollback and ${Candidate}: $_; original error: $Failure"}
        }
        throw "Client transaction failed; original restored where installed; inspect candidate $Candidate and rollback $Rollback where present: $Failure $DiagnosticFailure"
    }
    # Success only: failed candidates and rollback copies remain for diagnosis.
    finally {
        if ($Success) {
            try {Assert-ClientAncestorAcl $Spec.ConfigPath -GeneratedFile}
            catch {throw "Client cleanup refused; retain $Candidate and ${Rollback} where present: $_"}
            if (Test-Path -LiteralPath $Candidate) {Remove-Item -LiteralPath $Candidate -Force}
            if (Test-Path -LiteralPath $Rollback) {Remove-Item -LiteralPath $Rollback -Force}
        }
    }
}

Invoke-WorkstationSSHClient $PSBoundParameters ([bool]$Apply) ([bool]$ReplaceManagedBlock)
