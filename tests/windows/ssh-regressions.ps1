#requires -Version 7.2
# Linux/Windows PowerShell behavioral tests. Windows system effects are mocked.
param([string]$Repository=(Split-Path -Parent (Split-Path -Parent $PSScriptRoot)))
$ErrorActionPreference='Stop'
$ProgressPreference='SilentlyContinue'
$script:Passed=0
function Check([bool]$Value,[string]$Message) {if (-not $Value) {throw $Message};$script:Passed++}
function Refuses([scriptblock]$Action,[string]$Pattern) {
    try {& $Action} catch {if ("$_" -notmatch $Pattern) {throw "Wrong refusal ($Pattern): $_"};$script:Passed++;return}
    throw "Expected refusal: $Pattern"
}
# Load only function definitions from the parsed AST, so no platform bypass exists in production.
foreach ($Name in @('Configure-WorkstationSSHClient','Enable-WorkstationSSHServer')) {
    $Tokens=$null;$Errors=$null
    $Ast=[Management.Automation.Language.Parser]::ParseFile((Join-Path $Repository "machines/windows/$Name.ps1"),[ref]$Tokens,[ref]$Errors)
    Check ($Errors.Count -eq 0) "$Name parse failed: $Errors"
    foreach ($Node in $Ast.EndBlock.Statements) {if ($Node -is [Management.Automation.Language.FunctionDefinitionAst]) {. ([scriptblock]::Create($Node.Extent.Text))}}
}
Initialize-ServerRecovery # Compile actual SCM interop; never invoke Windows APIs here.
& {
    function Get-ClientCurrentSid {return $script:DescriptorSid}
    $script:DescriptorSid='S-1-5-21-100-200-300-1001'
    Check ((Get-ClientCreationSddl) -ceq 'O:S-1-5-21-100-200-300-1001D:P(A;;FA;;;S-1-5-21-100-200-300-1001)(A;;FA;;;SY)(A;;FA;;;BA)') 'Wrong protected creation owner/DACL'
    foreach ($Bad in @('', 'unknown', 'S-1-3-0D:(A;;FA;;;WD)', "S-1-5-21-1`n")) {
        $script:DescriptorSid=$Bad
        Refuses {Get-ClientCreationSddl} 'generated-file user SID'
    }
    # Runtime metadata only, no ACL call, token query or Windows file operation.
    $Signature=[type[]]@([IO.FileInfo],[IO.FileMode],[Security.AccessControl.FileSystemRights],
        [IO.FileShare],[int],[IO.FileOptions],[Security.AccessControl.FileSecurity])
    Check ($null -ne [IO.FileSystemAclExtensions].GetMethod('Create',$Signature)) 'Missing documented ACL-aware Create API'
    if (-not $IsWindows) {Refuses {Open-ClientProtectedFile 'unused' 'unused'} 'requires Windows .NET ACL support'}
}
foreach ($Ip in @('198.51.100.10','198.51.100.7')) {Assert-ClientTailnetIp $Ip;Assert-ServerIp $Ip}
foreach ($Ip in @('100.1.2.3','100.128.0.1','192.0.2.59','::','100.064.1.1',"198.51.100.37`n")) {
    Refuses {Assert-ClientTailnetIp $Ip} 'verified';Refuses {Assert-ServerIp $Ip} 'tailnet'
}
foreach ($Source in @('100.64.0.0','198.51.100.38','198.51.100.6','198.51.100.8')) {
    $Ranges=@(Get-ServerOtherSources $Source)
    Check ($Ranges.Count -eq 2) 'Source complement must contain exactly two ranges'
    function Convert-TestIp([string]$Ip) {
        $Parts=$Ip.Split('.')
        return [uint64]$Parts[0]*16777216+[uint64]$Parts[1]*65536+[uint64]$Parts[2]*256+[uint64]$Parts[3]
    }
    $Peer=Convert-TestIp $Source
    $Low=@($Ranges[0].Split('-') | ForEach-Object {Convert-TestIp $_})
    $High=@($Ranges[1].Split('-') | ForEach-Object {Convert-TestIp $_})
    Check ($Low[0] -eq 0 -and $Low[1] -eq $Peer-1 -and $High[0] -eq $Peer+1 -and $High[1] -eq 4294967295) 'Source complement has a gap, overlap, or includes the admitted peer'
}
$script:Spec=@{WorkstationName='TESTSTATION';WindowsUserName='owner';Destination='forge';DestinationUser='j3w1';VerifiedTailnetIp='198.51.100.38';IdentityFile='C:\Users\owner\.ssh\id_dev';ConfigPath='C:\Users\owner\.ssh\config';KnownHostsPath='C:\Users\owner\.ssh\known_hosts';VerifiedHostKeyFingerprint=('SHA256:'+('a'*43))}
$Block=Get-ClientCandidate "# owner comment`r`nHost example`r`n    User someone`r`n" $Spec $false
Check ($Block.Contains("# owner comment`r`nHost example")) 'Unrelated client settings changed'
Check ((Get-ClientCandidate $Block $Spec $false) -ceq $Block) 'Client second apply is not byte-idempotent'
Refuses {Get-ClientCandidate 'Host dev-*' $Spec $false} 'Unmanaged'
Refuses {Get-ClientCandidate 'Host=forge' $Spec $false} 'Unmanaged'
Refuses {Get-ClientCandidate 'Match=exec whoami' $Spec $false} 'Include/Match'
Refuses {Get-ClientCandidate "Match exec whoami`n" $Spec $false} 'Include/Match'
Refuses {Get-ClientCandidate "Include C:/other`n" $Spec $false} 'Include/Match'
Refuses {Get-ClientCandidate ($Block.Replace('Port 22','Port 2222')) $Spec $false} 'differs'
Refuses {Get-ClientCandidate ($Block+"`n# END CE DEVBOX: forge") $Spec $false} 'markers'
$ServerSpec=@{WorkstationName='TESTSTATION';WindowsUserName='owner';VerifiedTailnetIp='198.51.100.41';VerifiedSourceTailnetIp='198.51.100.38';AuthorizedKeysPath='C:\ProgramData\ssh\administrators_authorized_keys'}
$ServerOriginal="# untouched`r`nSubsystem sftp sftp-server.exe`r`nMatch Group administrators`r`n    AuthorizedKeysFile __PROGRAMDATA__/ssh/administrators_authorized_keys`r`n"
$ServerBlock=Get-ServerCandidate $ServerOriginal $ServerSpec.VerifiedTailnetIp
Check ($ServerBlock.EndsWith($ServerOriginal)) 'Unrelated sshd settings changed'
Check ((Get-ServerCandidate $ServerBlock $ServerSpec.VerifiedTailnetIp) -ceq $ServerBlock) 'Server second apply is not byte-idempotent'
foreach ($Bad in @('PasswordAuthentication yes','ListenAddress 0.0.0.0','ListenAddress ::','Port 2222','Include other','Include=other','Match User other`nPasswordAuthentication yes','Match User other`nPasswordAuthentication=yes','ChallengeResponseAuthentication yes')) {
    Refuses {Get-ServerCandidate ($Bad.Replace('`n',"`n")+"`n"+$ServerOriginal) $ServerSpec.VerifiedTailnetIp} 'Conflicting|Conditional|Include|legacy'
}
Refuses {Get-ServerCandidate ($ServerBlock.Replace('PasswordAuthentication no','PasswordAuthentication yes')) $ServerSpec.VerifiedTailnetIp} 'differs'
$Effective=@('port 22','addressfamily inet','listenaddress 198.51.100.41:22','authenticationmethods publickey','pubkeyauthentication yes','passwordauthentication no','kbdinteractiveauthentication no','permitemptypasswords no','hostbasedauthentication no','gssapiauthentication no','allowagentforwarding no','allowtcpforwarding no','x11forwarding no','authorizedkeysfile __PROGRAMDATA__/ssh/administrators_authorized_keys')
$env:ProgramData='C:\ProgramData'
Assert-ServerEffective $Effective $ServerSpec
Refuses {Assert-ServerEffective ($Effective+@('listenaddress 0.0.0.0:22')) $ServerSpec} 'exactly one'
Refuses {Assert-ServerEffective ($Effective -replace 'authenticationmethods publickey','authenticationmethods any') $ServerSpec} 'authenticationmethods'
Refuses {Assert-ServerEffective ($Effective -replace 'passwordauthentication no','passwordauthentication yes') $ServerSpec} 'passwordauthentication'
Check (Test-ServerPort22 @('20-30')) 'Missed TCP port range'
Check (-not (Test-ServerPort22 @('443'))) 'Unrelated port rejected'
Refuses {Test-ServerPort22 @('unknown')} 'classify'

# Verify ACL/reparse rejection at every ancestor using fake provider items.
$RealClientPath=(Get-Command Assert-ClientPath).ScriptBlock
$RealServerPath=(Get-Command Assert-ServerPath).ScriptBlock
# On Linux use the IO full-path spelling with a C: prefix below the current directory.
# Structural path rejection is exercised directly, and ancestor traversal is tested on Windows only.
foreach ($Unsafe in @('\\host\share\config','C:\temp\file:stream','C:\temp\%h','C:\temp\bad"file')) {
    Refuses {& $RealClientPath $Unsafe} 'canonical';Refuses {& $RealServerPath $Unsafe} 'canonical'
}

# Exercise the actual path gate before any read, native key check or config construction.
$env:SystemRoot=[IO.Path]::GetTempPath()
& {
    function Assert-ClientIdentity {}
    function Read-ClientText {throw 'unexpected key read'}
    function Invoke-ClientNative {throw 'unexpected native key check'}
    function Get-ClientCandidate {throw 'unexpected config construction'}
    function Assert-ClientAncestors {throw 'unexpected path traversal'}
    foreach ($Value in @($null,'second')) {
        [Environment]::SetEnvironmentVariable('CE_SSH_TEST_IDENTITY',$Value)
        $Literal=$Spec.Clone();$Literal.IdentityFile='C:\Users\owner\.ssh\id_${CE_SSH_TEST_IDENTITY}'
        foreach ($Apply in @($false,$true)) {
            Refuses {Invoke-WorkstationSSHClient $Literal $Apply $false} 'SSH environment expansion'
        }
    }
    [Environment]::SetEnvironmentVariable('CE_SSH_TEST_IDENTITY',$null)
}

# One state table exercises both ACL predicates, including parent delete-child rights.
# Only Windows identity/provider reads are substituted; the permission logic is production code.
& {
    function Get-ClientCurrentSid {return 'S-1-5-21-100-200-300-1001'}
    $script:AclOwner='S-1-5-32-544';$script:AclRules=@()
    function Get-Acl {
        return [pscustomobject]@{} |
            Add-Member -MemberType ScriptMethod -Name GetOwner -Value {param($Type);return @{Value=$script:AclOwner}} -PassThru |
            Add-Member -MemberType ScriptMethod -Name GetAccessRules -Value {param($Explicit,$Inherited,$Type);return $script:AclRules} -PassThru
    }
    $States=@(
        @{Rights='Read';Public=$true}, @{Rights='ReadAndExecute';Public=$true},
        @{Rights='ReadData';Public=$true}, @{Rights='ReadAttributes';Public=$true},
        @{Rights='ReadExtendedAttributes';Public=$true}, @{Rights='ReadPermissions';Public=$true},
        @{Rights='Synchronize';Public=$true}, @{Rights='Write';Public=$false},
        @{Rights='WriteData';Public=$false}, @{Rights='AppendData';Public=$false},
        @{Rights='WriteAttributes';Public=$false}, @{Rights='WriteExtendedAttributes';Public=$false},
        @{Rights='Delete';Public=$false}, @{Rights='DeleteSubdirectoriesAndFiles';Public=$false},
        @{Rights='ChangePermissions';Public=$false}, @{Rights='TakeOwnership';Public=$false},
        @{Rights='Modify';Public=$false}, @{Rights='FullControl';Public=$false}
    )
    foreach ($State in $States) {
        foreach ($Principal in @('untrusted','S-1-5-18','S-1-5-32-544')) {
            foreach ($Access in @('Allow','Deny')) {
                $Rights=[Security.AccessControl.FileSystemRights]$State.Rights -bor [Security.AccessControl.FileSystemRights]::Synchronize
                $script:AclRules=@(@{IdentityReference=@{Value=$Principal};AccessControlType=$Access;FileSystemRights=$Rights})
                $Safe=$State.Public -or $Principal -ne 'untrusted' -or $Access -eq 'Deny'
                foreach ($AclPath in @('/fixture/ssh','/fixture/ssh/config')) {
                    if ($Safe) {Assert-ClientAcl $AclPath;Assert-ServerAcl $AclPath;$script:Passed+=2}
                    else {Refuses {Assert-ClientAcl $AclPath} 'Unsafe ACL';Refuses {Assert-ServerAcl $AclPath} 'writable ACL'}
                }
                if ($Principal -eq 'untrusted' -and $Access -eq 'Allow') {
                    Refuses {Assert-ClientAcl '/fixture/ssh/id_dev' -Private} 'Unsafe ACL'
                } else {Assert-ClientAcl '/fixture/ssh/id_dev' -Private;$script:Passed++}
            }
        }
    }
    $script:AclRules=@(@{IdentityReference=@{Value='S-1-5-21-100-200-300-1001'};AccessControlType='Allow';FileSystemRights=[Security.AccessControl.FileSystemRights]::FullControl})
    $script:AclOwner='S-1-5-21-100-200-300-1001'
    Assert-ClientAcl '/fixture/ssh/id_dev' -Private
    Refuses {Assert-ServerAcl '/fixture/ssh'} 'Untrusted owner'
    $script:AclOwner='untrusted';$script:AclRules=@()
    Refuses {Assert-ClientAcl '/fixture/ssh'} 'Untrusted owner'
    Refuses {Assert-ServerAcl '/fixture/ssh'} 'Untrusted owner'
    $script:AclOwner='S-1-5-21-100-200-300-1001'
    $script:AclRules=@(@{IdentityReference=@{Value='untrusted'};AccessControlType='Allow';
        FileSystemRights=[Security.AccessControl.FileSystemRights]::FullControl;PropagationFlags=[Security.AccessControl.PropagationFlags]::InheritOnly})
    Assert-ClientAcl '/fixture/ssh';Assert-ClientAcl '/fixture/ssh/id_dev' -Private;$script:Passed+=2
}

& {
    $script:UnsafeParent='/fixture/ssh'
    function Test-Path {return $true}
    function Get-Item {param($LiteralPath,[switch]$Force)
        return @{Attributes=$(if ($LiteralPath -eq $script:UnsafeParent) {[IO.FileAttributes]::ReparsePoint} else {[IO.FileAttributes]::Normal});LinkType=$null;PSIsContainer=($LiteralPath -ne '/fixture/ssh/config')}
    }
    Refuses {Assert-ClientAncestors '/fixture/ssh/config'} 'linked/reparse'
    Refuses {Assert-ServerAncestors '/fixture/ssh/config'} 'linked/reparse'
    $script:UnsafeParent='/fixture/ssh/config'
    Refuses {Assert-ClientAncestors '/fixture/ssh/config'} 'linked/reparse'
    Refuses {Assert-ServerAncestors '/fixture/ssh/config'} 'linked/reparse'
    function Get-Item {param($LiteralPath,[switch]$Force);return @{Attributes=[IO.FileAttributes]::Normal;LinkType=$(if ($LiteralPath -eq '/fixture/ssh/config') {'HardLink'} else {$null});PSIsContainer=($LiteralPath -ne '/fixture/ssh/config')}}
    Refuses {Assert-ClientAncestors '/fixture/ssh/config'} 'linked/reparse'
    Refuses {Assert-ServerAncestors '/fixture/ssh/config'} 'linked/reparse'
    Assert-ClientAncestors '/fixture/ssh/config' -AllowLeafHardLink
    Assert-ServerAncestors '/fixture/ssh/config' -AllowLeafHardLink
}

# One ancestor admission state table, exercised through the actual client entrypoint.
# Only identity, filesystem/security-descriptor providers and content/native ports
# are substituted. RawSecurityDescriptor decoding itself needs native Windows.
& {
    function Assert-ClientIdentity {}
    function Join-Path {param($Path,$ChildPath);return $Path.TrimEnd('/')+'/'+$ChildPath.Replace('\','/')}

    function Get-ClientCurrentSid {return 'S-1-5-21-100-200-300-1001'}
    $env:SystemRoot='C:/servicing'
    function Get-ClientCreationOwnerSid {return 'S-1-5-21-100-200-300-1001'}
    $script:AncestorQueries=@();$script:BoundaryReads=0;$script:BoundaryNative=0;$script:BoundaryCandidates=0
    function Test-Path {param($LiteralPath);return -not ($script:MissingConfig -and $LiteralPath -eq $script:AncestorSpec.ConfigPath)}
    function Get-Item {param($LiteralPath,[switch]$Force)
        return @{Attributes=$(if ($LiteralPath -eq $script:ReparseAt) {[IO.FileAttributes]::ReparsePoint} else {[IO.FileAttributes]::Normal});
            LinkType=$(if ($LiteralPath -like 'C:/servicing/*exe') {'HardLink'} else {$null});
            PSIsContainer=($LiteralPath -notin $script:FixtureLeaves)}
    }
    function Assert-ClientPath {param($Path,[switch]$Missing,[switch]$SystemTool)
        # The local Windows spelling check is covered above; this is its provider port.
        Assert-ClientAncestors $Path -Missing:$Missing -AllowLeafHardLink:$SystemTool
    }
    function Get-Acl {
        return [pscustomobject]@{} |
            Add-Member -MemberType ScriptMethod -Name GetOwner -Value {param($Type);return @{Value='S-1-5-21-100-200-300-1001'}} -PassThru |
            Add-Member -MemberType ScriptMethod -Name GetAccessRules -Value {param($Explicit,$Inherited,$Type);return @()} -PassThru
    }
    function Get-ClientAncestorSecurity {param($Path)
        $script:AncestorQueries+=,$Path
        if ($Path -eq $script:AclAt) {
            if ($script:AncestorState.Unreadable) {throw 'injected descriptor read failure'}
            return $script:DirectorySecurity
        }
        # A normal shared root may create new siblings and carry signed generic
        # inherit-only rights; neither is an effective grant over this directory.
        $Rules=if ($Path -eq 'C:/') {@(
            @{AceType=0;AceFlags=0;AccessMask=4;SecurityIdentifier=@{Value='untrusted'}},
            @{AceType=0;AceFlags=11;AccessMask=-536805376;SecurityIdentifier=@{Value='S-1-5-11'}})} else {@()}
        return @{Owner=@{Value=$(if ($Path -eq 'C:/') {'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'} else {'S-1-5-32-544'})};ControlFlags=4;DiscretionaryAcl=@($Rules)}
    }
    function Read-ClientText {$script:BoundaryReads++;throw 'BOUNDARY_READ_REACHED'}
    function Invoke-ClientNative {$script:BoundaryNative++;throw 'unexpected native key read'}
    function Get-ClientCandidate {$script:BoundaryCandidates++;throw 'unexpected candidate construction'}
    $States=@(
        @{Name='normal-root-profile';Rights='ReadAndExecute';Safe=$true},
        @{Name='servicing-root';Rights='FullControl';At='root';Owner='S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464';Sid='S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464';Safe=$true},
        @{Name='signed-inherit-only';Mask=-536805376;Flags=11;Safe=$true},
        @{Name='root-creation-only';Mask=6;At='root';Safe=$true},
        @{Name='higher-creation-only';Mask=6;Safe=$true},
        @{Name='profile-read-only';Rights='Read';At='profile';Safe=$true},
        @{Name='generic-read-execute';Mask=0xa0000000L;Safe=$true},
        @{Name='inherit-only-full-control';Rights='FullControl';Flags=11;Safe=$true},
        @{Name='creator-owner-inherit-only';Mask=0x10000000;Sid='S-1-3-0';Flags=11;Safe=$true},
        @{Name='deny-only';Rights='FullControl';Type=1;Safe=$true},
        @{Name='empty-dacl';Empty=$true;Safe=$true},
        @{Name='system';Rights='FullControl';Sid='S-1-5-18';Owner='S-1-5-18';Safe=$true},
        @{Name='administrators';Rights='FullControl';Sid='S-1-5-32-544';Safe=$true},
        @{Name='current-owner';Rights='FullControl';Sid='S-1-5-21-100-200-300-1001';Safe=$true},
        @{Name='missing-config';Rights='Read';MissingConfig=$true;Safe=$true},
        @{Name='profile-delete-child';Rights='DeleteSubdirectoriesAndFiles';At='profile'},
        @{Name='higher-delete-child';Rights='DeleteSubdirectoriesAndFiles'},
        @{Name='root-delete-child';Rights='DeleteSubdirectoriesAndFiles';At='root'},
        @{Name='immediate-delete-child';Rights='DeleteSubdirectoriesAndFiles';At='immediate'},
        @{Name='immediate-full-control';Rights='FullControl';At='immediate'},
        @{Name='immediate-create-file';Rights='WriteData';At='immediate'},
        @{Name='immediate-create-directory';Rights='AppendData';At='immediate'},
        @{Name='immediate-inherit-only';Rights='FullControl';Flags=11;At='immediate';Safe=$true},
        @{Name='ancestor-delete';Rights='Delete'},
        @{Name='profile-permission-replacement';Rights='ChangePermissions';At='profile'},
        @{Name='higher-permission-replacement';Rights='ChangePermissions'},
        @{Name='profile-owner-replacement';Rights='TakeOwnership';At='profile'},
        @{Name='higher-owner-replacement';Rights='TakeOwnership'},
        @{Name='profile-full-control';Rights='FullControl';At='profile'},
        @{Name='higher-full-control';Rights='FullControl'},
        @{Name='inherited-effective';Rights='FullControl';Flags=16},
        @{Name='inheritable-effective';Rights='FullControl';Flags=3},
        @{Name='generic-write';Mask=0x40000000},
        @{Name='generic-all';Mask=0x10000000},
        @{Name='metadata-attributes';Rights='WriteAttributes'},
        @{Name='metadata-extended';Rights='WriteExtendedAttributes'},
        @{Name='deny-does-not-certify-effective-access';Rights='FullControl';DenyAlso=$true},
        @{Name='foreign-owner';Rights='Read';Owner='untrusted'},
        @{Name='servicing-owner-does-not-trust-data';Rights='Read';Owner='S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'},
        @{Name='servicing-grant-does-not-trust-data';Rights='FullControl';Sid='S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'},
        @{Name='arbitrary-service-root';Rights='Read';At='root';Owner='S-1-5-80-1-2-3-4-5'},
        @{Name='null-dacl';NullDacl=$true},
        @{Name='absent-dacl';AbsentDacl=$true},
        @{Name='unknown-descriptor';Unreadable=$true},
        @{Name='callback-ace';Rights='Read';Type=9},
        @{Name='unknown-mask';Mask=0x200},
        @{Name='unknown-flags';Rights='Read';Flags=32},
        @{Name='missing-owner';Rights='Read';Owner=''},
        @{Name='missing-sid';Rights='Read';Sid=''},
        @{Name='missing-mask'},
        @{Name='profile-reparse';Rights='Read';At='profile';Reparse=$true}
    )
    $Cases=0
    foreach ($Layout in @('shared','separate')) {
        $script:AncestorSpec=$Spec.Clone()
        if ($Layout -eq 'shared') {
            $AncestorSpec.ConfigPath='C:/fixture/owner/.ssh/config'
            $AncestorSpec.IdentityFile='C:/fixture/owner/.ssh/input/deeper/id_dev'
            $AncestorSpec.KnownHostsPath='C:/fixture/owner/.ssh/pins/known_hosts'
        } else {
            $AncestorSpec.ConfigPath='C:/fixture/configs/owner/ssh/config'
            $AncestorSpec.IdentityFile='C:/fixture/identities/owner/input/deeper/id_dev'
            $AncestorSpec.KnownHostsPath='C:/fixture/pins/owner/ssh/known_hosts'
        }
        $script:FixtureLeaves=@($AncestorSpec.ConfigPath,$AncestorSpec.IdentityFile,($AncestorSpec.IdentityFile+'.pub'),$AncestorSpec.KnownHostsPath,
            'C:/servicing/System32/OpenSSH/ssh.exe','C:/servicing/System32/OpenSSH/ssh-keygen.exe')
        foreach ($Role in @('ConfigPath','IdentityFile','KnownHostsPath')) {
            foreach ($State in $States) {
                $script:AncestorState=$State
                $script:AclAt=Split-Path -Parent (Split-Path -Parent $AncestorSpec[$Role])
                if ($State.At -eq 'root') {$script:AclAt='C:/'}
                if ($State.At -eq 'immediate') {$script:AclAt=Split-Path -Parent $AncestorSpec[$Role]}
                if ($State.At -eq 'profile') {$script:AclAt=if ($Layout -eq 'shared') {'C:/fixture/owner'} else {'C:/fixture/'+@{ConfigPath='configs';IdentityFile='identities';KnownHostsPath='pins'}[$Role]+'/owner'}}
                $Mask=if ($State.ContainsKey('Mask')) {$State.Mask} elseif ($State.Rights) {[long][Security.AccessControl.FileSystemRights]$State.Rights} else {$null}
                $Ace=@{AceType=$(if ($State.ContainsKey('Type')) {$State.Type} else {0});AceFlags=$(if ($State.Flags) {$State.Flags} else {0});
                    AccessMask=$Mask;SecurityIdentifier=@{Value=$(if ($State.ContainsKey('Sid')) {$State.Sid} else {'untrusted'})}}
                $Rules=@($Ace)
                if ($State.DenyAlso) {$Deny=$Ace.Clone();$Deny.AceType=1;$Rules=@($Deny,$Ace)}
                if ($State.Empty) {$Rules=@()}
                if ($State.NullDacl) {$Rules=$null}
                $script:DirectorySecurity=@{Owner=@{Value=$(if ($State.ContainsKey('Owner')) {$State.Owner} else {'S-1-5-21-100-200-300-1001'})};
                    ControlFlags=$(if ($State.AbsentDacl) {0} else {4});DiscretionaryAcl=$Rules}
                $script:ReparseAt=if ($State.Reparse) {$script:AclAt} else {''}
                $script:MissingConfig=[bool]$State.MissingConfig
                $Safe=[bool]$State.Safe
                # A higher pin ancestor can simultaneously be config's immediate
                # parent in the shared layout; the stricter config rule wins.
                if ($State.Name -eq 'higher-creation-only' -and $AclAt -eq (Split-Path -Parent $AncestorSpec.ConfigPath)) {$Safe=$false}
                if ($State.Name -in @('signed-inherit-only','inherit-only-full-control','immediate-inherit-only') -and
                    $AclAt -eq (Split-Path -Parent $AncestorSpec.ConfigPath)) {$Safe=$false}
                foreach ($Apply in @($false,$true)) {
                    $script:AncestorQueries=@();$script:BoundaryReads=0;$script:BoundaryNative=0;$script:BoundaryCandidates=0
                    $Pattern=if ($Safe) {'BOUNDARY_READ_REACHED'} elseif ($State.Reparse) {'linked/reparse'} else {'ancestor'}
                    Refuses {Invoke-WorkstationSSHClient $AncestorSpec $Apply $false} $Pattern
                    Check ($BoundaryReads -eq [int]$Safe -and $BoundaryNative -eq 0 -and $BoundaryCandidates -eq 0) "$Layout/$Role/$($State.Name): consumed input or constructed config before refusal"
                    if (-not $State.Reparse) {Check ($AncestorQueries -contains $AclAt) "$Layout/$Role/$($State.Name): relevant ancestor not queried"}
                    Check (@($AncestorQueries | Where-Object {$_ -like 'C:/servicing*'}).Count -eq 0) 'SystemTool servicing exception leaked into data ACL boundary'
                    $Cases++
                }
            }
        }
    }
    Write-Host "Ancestor boundary states passed: $Cases (mocked descriptors; native effective access unknown)"
}

# Generated files must be admitted before their first write, including in plan.
# Actual file creation/replacement/rollback and ssh -G are exercised. Only the
# Windows identity/path/security/atomic-creation providers and key/pin ports are
# modeled here; these descriptors are not native Windows ACL observations.
& {
    $ArtifactRoot=Join-Path ([IO.Path]::GetTempPath()) ('ce-child-inheritance-'+[guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $ArtifactRoot | Out-Null
    $RealReader=(Get-Command Read-ClientText).ScriptBlock
    $RealCandidate=(Get-Command Get-ClientCandidate).ScriptBlock
    $env:SystemRoot=$ArtifactRoot
    function Assert-ClientIdentity {}
    function Assert-ClientPath {}
    function Get-ClientCurrentSid {return 'S-1-5-21-100-200-300-1001'}
    function Get-ClientCreationOwnerSid {
        if ($script:ChildState.UnreadableCreationOwner) {throw 'injected token owner read failure'}
        if ($script:ChildState.ContainsKey('CreationOwner')) {return $script:ChildState.CreationOwner}
        return 'S-1-5-21-100-200-300-1001'
    }
    function Get-ClientAncestorSecurity {param($Path)
        $script:ChildParentQueries+=,$Path
        if ($Path -eq $script:ChildAclAt) {
            if ($script:ChildState.Unreadable) {throw 'injected unreadable parent'}
            $Rules=$script:ChildAces
            if ($script:ChildUnsafe) {$Rules=@(@{AceType=0;AceFlags=9;AccessMask=0x10000000;SecurityIdentifier=@{Value='fixture-foreign'}})}
            return @{Owner=@{Value=$script:ChildOwner};ControlFlags=$(if ($script:ChildState.AbsentDacl) {0} else {4});DiscretionaryAcl=$Rules}
        }
        return @{Owner=@{Value='S-1-5-21-100-200-300-1001'};ControlFlags=4;DiscretionaryAcl=@()}
    }
    function Get-Acl {param($LiteralPath)
        $script:ChildLeafQueries+=,$LiteralPath
        $Rules=@()
        if ($LiteralPath -eq $script:ChildSpec.ConfigPath -and -not $script:ChildHadConfig -and $script:ChildDescriptors.Count) {
            $script:ChildDescriptors[$LiteralPath]=$script:ExpectedCreationSddl
        }
        # Existing inputs stay independent. A protected explicit descriptor wins
        # before parent inheritance or token-default fallback can participate.
        $Generated=$script:ChildDescriptors.ContainsKey($LiteralPath)
        if ($Generated) {
            Check ($script:ChildDescriptors[$LiteralPath] -ceq $script:ExpectedCreationSddl) 'Unsafe initial descriptor survived creation'
            foreach ($Sid in @('S-1-5-21-100-200-300-1001','S-1-5-18','S-1-5-32-544')) {
                $Rules+=@{IdentityReference=@{Value=$Sid};AccessControlType='Allow';
                    FileSystemRights=[Security.AccessControl.FileSystemRights]::FullControl;PropagationFlags=0;IsInherited=$false}
            }
        }
        $Descriptor=[pscustomobject]@{Rules=$Rules;Owner='S-1-5-21-100-200-300-1001'}
        $Descriptor | Add-Member -MemberType ScriptMethod -Name GetOwner -Value {param($Type);return @{Value=$this.Owner}}
        $Descriptor | Add-Member -MemberType ScriptMethod -Name GetAccessRules -Value {param($Explicit,$Inherited,$Type);return $this.Rules}
        return $Descriptor
    }
    $script:ExpectedCreationSddl='O:S-1-5-21-100-200-300-1001D:P(A;;FA;;;S-1-5-21-100-200-300-1001)(A;;FA;;;SY)(A;;FA;;;BA)'
    function Get-FixtureInitialDacl($Sddl,$ParentAces,$DefaultKind) {
        # Independent new-object selection model (not a native observation).
        # The explicit protected branch precedes all inheritance/token branches.
        if ($Sddl) {
            Check ($Sddl -cmatch '^O:(S-1-[0-9-]+)D:P\(A;;FA;;;\1\)\(A;;FA;;;SY\)\(A;;FA;;;BA\)\z') 'Creation descriptor allowed inheritance or a foreign grant'
            return @{Source='explicit-protected';Aces=@(
                @{Sid=$Matches[1];Mask=0x1f01ff;Type=0},
                @{Sid='S-1-5-18';Mask=0x1f01ff;Type=0},
                @{Sid='S-1-5-32-544';Mask=0x1f01ff;Type=0})}
        }
        $Inherited=@($ParentAces | Where-Object {$_ -and ($_.AceFlags -band 1)})
        if ($Inherited.Count) {return @{Source='parent';Aces=$Inherited}}
        $Sid='fixture-foreign';$Mask=0x1f01ff
        switch ($DefaultKind) {
            'normal-user-system' {return @{Source='token-default';Aces=@(@{Sid='S-1-5-21-100-200-300-1001';Mask=$Mask;Type=0},@{Sid='S-1-5-18';Mask=$Mask;Type=0})}}
            'normal-elevated-admin' {return @{Source='token-default';Aces=@(@{Sid='S-1-5-32-544';Mask=$Mask;Type=0},@{Sid='S-1-5-18';Mask=$Mask;Type=0})}}
            'owner-only' {$Sid='S-1-5-21-100-200-300-1001'}
            'system-only' {$Sid='S-1-5-18'}
            'everyone-generic-all' {$Sid='S-1-1-0';$Mask=0x10000000}
            'users-generic-write' {$Sid='S-1-5-32-545';$Mask=0x40000000}
            'foreign-write-data' {$Mask=2}
            'foreign-append' {$Mask=4}
            'foreign-metadata' {$Mask=0x110}
            'foreign-delete' {$Mask=0x10000}
            'foreign-write-dac' {$Mask=0x40000}
            'foreign-write-owner' {$Mask=0x80000}
            'deny-plus-broad-allow' {return @{Source='token-default';Aces=@(@{Sid=$Sid;Mask=$Mask;Type=1},@{Sid=$Sid;Mask=$Mask;Type=0})}}
            'creator-owner' {$Sid='S-1-3-0'}
            'creator-group' {$Sid='S-1-3-1'}
            'owner-rights' {$Sid='S-1-3-4'}
            'read-execute-only' {$Mask=0xa0000000L}
            'empty' {return @{Source='token-default';Aces=@()}}
            {$_ -in @('null','absent')} {return @{Source='no-dacl';Aces=@(@{Sid='S-1-1-0';Mask=0x1f01ff;Type=0})}}
            {$_ -in @('unreadable','malformed','unknown-ace','unknown-flags')} {return @{Source='unknown';Aces=$null}}
        }
        return @{Source='token-default';Aces=@(@{Sid=$Sid;Mask=$Mask;Type=0})}
    }
    function Open-ClientProtectedFile($Path,$Sddl) {
        $script:ChildCreateAttempts++
        Check ($Sddl -ceq $script:ExpectedCreationSddl) 'Missing complete protected descriptor BEFORE creation'
        $Initial=Get-FixtureInitialDacl $Sddl $script:ChildAces $script:ChildState.DefaultKind
        Check ($Initial.Source -eq 'explicit-protected') 'Creation selected ambient inheritance/default fallback'
        foreach ($Ace in $Initial.Aces) {
            Check ($Ace.Type -eq 0 -and $Ace.Mask -eq 0x1f01ff -and
                $Ace.Sid -in @('S-1-5-21-100-200-300-1001','S-1-5-18','S-1-5-32-544')) 'Initial DACL contained a generic/foreign principal or unexpected access'
        }
        if ($script:ChildState.NoInherit) {
            $DefaultCreated=Get-FixtureInitialDacl '' $script:ChildAces $script:ChildState.DefaultKind
            Check ($DefaultCreated.Source -ne 'parent') 'Non-inheritable parent was mistaken for a child descriptor'
            if ($script:ChildState.DefaultKind -in @('broad-full','null','absent')) {
                Check (@($DefaultCreated.Aces | Where-Object {$_.Sid -in @('fixture-foreign','S-1-1-0') -and $_.Type -eq 0 -and $_.Mask -eq 0x1f01ff}).Count -gt 0) 'Counterexample control did not expose unsafe default creation'
            }
        }
        # This is the only mocked OS creation port. Production uses the documented
        # ACL-aware CreateNew API; all encoding, stream writes/flush/dispose remain real.
        $Diagnostic=$script:ChildInstalledUses -gt 0
        if ($script:ChildState.CreationError -and (-not $script:ChildState.DiagnosticOnly -or $Diagnostic)) {
            throw ('injected protected creation refusal: '+$script:ChildState.CreationError)
        }
        $script:ChildDescriptors[$Path]=$Sddl
        $Stream=[IO.File]::Open($Path,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None)
        Check ($Stream.Length -eq 0) 'Creation port wrote bytes before returning the protected handle'
        if ($script:ChildState.WriteError -and (-not $script:ChildState.DiagnosticOnly -or $Diagnostic)) {
            $Stream=[pscustomobject]@{Inner=$Stream;Fault=$script:ChildState.WriteError}
            $Stream | Add-Member ScriptMethod Write {
                param($Bytes,$Offset,$Count)
                if ($this.Fault -eq 'partial-write') {
                    $this.Inner.Write($Bytes,$Offset,[Math]::Min(20,$Count))
                    throw 'injected protected partial-write failure'
                }
                $this.Inner.Write($Bytes,$Offset,$Count)
            }
            $Stream | Add-Member ScriptMethod Flush {param($Durable);throw 'injected protected flush failure'}
            $Stream | Add-Member ScriptMethod Dispose {$this.Inner.Dispose()}
            $Stream | Add-Member ScriptProperty CanWrite {return $this.Inner.CanWrite}
        }
        $script:ChildCreateStreams+=,$Stream
        return $Stream
    }
    function Read-ClientText($Path) {$script:ChildReads++;return (& $RealReader $Path)}
    function Get-ClientCandidate($Original,$Spec,$Replace) {
        $Text=& $RealCandidate $Original $Spec $Replace
        if ($script:ChildState.Phase -eq 'before-candidate') {$script:ChildUnsafe=$true}
        return $Text
    }
    function Get-ClientPinFingerprint {return $script:ChildSpec.VerifiedHostKeyFingerprint}
    function Invoke-ClientNative($Tool,$Arguments) {
        if ($Arguments[0] -eq '-y') {return $script:ChildPublic}
        if ($Arguments -notcontains '-G') {return ($script:ChildSpec.VerifiedTailnetIp+' '+$script:ChildPublic)}
        $File=$Arguments[1]
        Check ([IO.File]::Exists($File)) 'Generated file did not exist at ssh-G consumption'
        Check ($script:ChildLeafQueries -contains $File) 'Generated file reached ssh-G without leaf admission'
        if ($File -eq $script:ChildSpec.ConfigPath) {
            $script:ChildInstalledUses++
            $Saved=@(Get-ChildItem $script:ChildParent -Filter '*ce-rollback-*')
            Check ($Saved.Count -eq [int]$script:ChildHadConfig) 'Wrong rollback state at installed ssh-G'
            if ($script:ChildHadConfig) {Check ([IO.File]::ReadAllText($Saved[0].FullName) -ceq $script:ChildOriginal) 'Rollback did not retain original bytes'}
            if ($script:ChildState.Phase -eq 'rollback') {$script:ChildUnsafe=$true;throw 'injected installed failure and inherited grant'}
            if ($script:ChildState.Phase -eq 'restore') {throw 'injected installed failure'}
        } else {$script:ChildCandidateUses++}
        # Move carries the descriptor; ReplaceFile keeps the destination ACL.
        # Model this transition only after actual atomic installation is observed.
        if ($File -eq $script:ChildSpec.ConfigPath -and -not $script:ChildHadConfig) {
            $script:ChildDescriptors[$File]=$script:ExpectedCreationSddl
        }
        $Output=@(& ssh @Arguments 2>&1)
        Check ($LASTEXITCODE -eq 0) "Offline generated-file ssh-G failed: $Output"
        if (($script:ChildState.Phase -eq 'before-install' -and $File -ne $script:ChildSpec.ConfigPath) -or
            ($script:ChildState.Phase -eq 'cleanup' -and $File -eq $script:ChildSpec.ConfigPath)) {$script:ChildUnsafe=$true}
        return $Output
    }
    $States=@(
        @{Name='oi-io-full';Mask=0x1f01ff;Flags=9},
        @{Name='oi-ci-io-full';Mask=0x1f01ff;Flags=11},
        @{Name='oi-effective-full';Mask=0x1f01ff;Flags=1},
        @{Name='ci-effective-full';Mask=0x1f01ff;Flags=2},
        @{Name='ci-only-io-full';Mask=0x1f01ff;Flags=10;Safe=$true},
        @{Name='io-no-inheritance';Mask=0x1f01ff;Flags=8;Safe=$true},
        @{Name='oi-io-no-propagate-full';Mask=0x1f01ff;Flags=13},
        @{Name='oi-ci-io-no-propagate-read';Mask=0x120089;Flags=15;Safe=$true},
        @{Name='inherited-oi-io-full';Mask=0x1f01ff;Flags=25},
        @{Name='inherited-oi-ci-io-read';Mask=0x120089;Flags=27;Safe=$true},
        @{Name='inherited-effective-full';Mask=0x1f01ff;Flags=16},
        @{Name='oi-non-io-read';Mask=0x120089;Flags=1;Safe=$true},
        @{Name='oi-ci-io-read';Mask=0x120089;Flags=11;Safe=$true},
        @{Name='oi-io-read-data';Mask=1;Flags=9;Safe=$true},
        @{Name='oi-io-read-ea';Mask=8;Flags=9;Safe=$true},
        @{Name='oi-io-execute';Mask=32;Flags=9;Safe=$true},
        @{Name='oi-io-read-attributes';Mask=128;Flags=9;Safe=$true},
        @{Name='oi-io-read-permissions';Mask=0x20000;Flags=9;Safe=$true},
        @{Name='oi-io-synchronize';Mask=0x100000;Flags=9;Safe=$true},
        @{Name='oi-io-generic-read-execute';Mask=0xa0000000L;Flags=9;Safe=$true},
        @{Name='oi-io-generic-write';Mask=0x40000000;Flags=9},
        @{Name='oi-ci-io-generic-all';Mask=0x10000000;Flags=11},
        @{Name='oi-io-signed-generics';Mask=-536805376;Flags=9},
        @{Name='oi-io-write-data';Mask=2;Flags=9},
        @{Name='oi-io-append-data';Mask=4;Flags=9},
        @{Name='oi-io-write-ea';Mask=16;Flags=9},
        @{Name='oi-io-write-attributes';Mask=256;Flags=9},
        @{Name='oi-io-delete';Mask=0x10000;Flags=9},
        @{Name='oi-io-delete-child';Mask=64;Flags=9},
        @{Name='oi-io-write-dac';Mask=0x40000;Flags=9},
        @{Name='oi-io-write-owner';Mask=0x80000;Flags=9},
        @{Name='ci-io-creation-only';Mask=6;Flags=10;Safe=$true},
        @{Name='higher-creation-only';Mask=6;Flags=0;Higher=$true;Safe=$true},
        @{Name='higher-oi-io-full';Mask=0x1f01ff;Flags=9;Higher=$true;Safe=$true},
        @{Name='higher-oi-ci-io-full';Mask=0x1f01ff;Flags=11;Higher=$true;Safe=$true},
        @{Name='higher-no-propagate-io-full';Mask=0x1f01ff;Flags=15;Higher=$true;Safe=$true},
        @{Name='oi-io-creation-becomes-mutation';Mask=6;Flags=9},
        @{Name='effective-parent-create-file';Mask=2;Flags=0},
        @{Name='effective-parent-create-directory';Mask=4;Flags=0},
        @{Name='oi-io-deny';Mask=0x1f01ff;Flags=9;Type=1;Safe=$true},
        @{Name='oi-io-deny-plus-allow';Mask=0x1f01ff;Flags=9;DenyAlso=$true},
        @{Name='creator-owner-generic';Mask=0x10000000;Flags=9;Sid='S-1-3-0';Safe=$true},
        @{Name='creator-owner-specific';Mask=0x1f01ff;Flags=11;Sid='S-1-3-0';Safe=$true},
        @{Name='creator-owner-admin-default';Mask=0x10000000;Flags=9;Sid='S-1-3-0';CreationOwner='S-1-5-32-544';Safe=$true},
        @{Name='creator-owner-foreign-default';Mask=0x10000000;Flags=9;Sid='S-1-3-0';CreationOwner='fixture-foreign'},
        @{Name='missing-creation-owner';Empty=$true;CreationOwner=''},
        @{Name='unknown-creation-owner';Empty=$true;UnreadableCreationOwner=$true},
        @{Name='creator-group';Mask=0x10000000;Flags=9;Sid='S-1-3-1'},
        @{Name='creator-group-read';Mask=0x80000000L;Flags=9;Sid='S-1-3-1';Safe=$true},
        @{Name='creator-owner-server';Mask=0x10000000;Flags=9;Sid='S-1-3-2'},
        @{Name='owner-rights';Mask=0x10000000;Flags=9;Sid='S-1-3-4'},
        @{Name='current-owner';Mask=0x10000000;Flags=9;Sid='S-1-5-21-100-200-300-1001';Safe=$true},
        @{Name='system';Mask=0x10000000;Flags=9;Sid='S-1-5-18';Safe=$true},
        @{Name='administrators';Mask=0x10000000;Flags=9;Sid='S-1-5-32-544';Safe=$true},
        @{Name='servicing-is-not-file-trust';Mask=0x10000000;Flags=9;Sid='S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'},
        @{Name='foreign-parent-owner';Mask=1;Flags=9;Owner='fixture-foreign'},
        @{Name='unknown-ace';Mask=1;Flags=9;Type=9},
        @{Name='unknown-mask';Mask=0x200;Flags=9},
        @{Name='unknown-flags';Mask=1;Flags=41},
        @{Name='missing-mask';Flags=9},
        @{Name='missing-sid';Mask=1;Flags=9;Sid=''},
        @{Name='null-dacl';NullDacl=$true},
        @{Name='absent-dacl';AbsentDacl=$true},
        @{Name='unreadable-dacl';Unreadable=$true},
        @{Name='empty-dacl';Empty=$true;Safe=$true},
        @{Name='change-before-candidate';Empty=$true;Phase='before-candidate'},
        @{Name='change-before-install';Empty=$true;Phase='before-install'},
        @{Name='change-before-rollback';Empty=$true;Phase='rollback'},
        @{Name='change-before-cleanup';Empty=$true;Phase='cleanup'},
        @{Name='restore-after-failure';Empty=$true;Phase='restore'}
    )
    # These actual token-default states are deliberately never queried by the
    # production explicit-descriptor branch. They model all default-security
    # siblings that a default creator would otherwise select; no real token read.
    $DefaultKinds=@('normal-user-system','normal-elevated-admin','owner-only','system-only',
        'broad-full','everyone-generic-all','users-generic-write','foreign-write-data',
        'foreign-append','foreign-metadata','foreign-delete','foreign-write-dac','foreign-write-owner',
        'deny-plus-broad-allow','creator-owner','creator-group','owner-rights','read-execute-only',
        'empty','null','absent','unreadable','malformed','unknown-ace','unknown-flags')
    foreach ($Default in $DefaultKinds) {
        foreach ($Phase in @('success','restore','rollback','cleanup')) {
            $Row=@{Name=('no-inheritance-default-'+$Default+'-'+$Phase);NoInherit=$true;DefaultKind=$Default}
            if ($Phase -eq 'success') {$Row.Safe=$true} else {$Row.Phase=$Phase}
            $States+=,$Row
        }
    }
    # Partial inheritance can select only a deny, CI-only, IO-without-OI or
    # creator substitution. It cannot widen the explicit protected file DACL.
    foreach ($Flags in @(0,1,2,3,8,9,10,11,13,15,17,25,27,31)) {
        foreach ($Type in @(0,1)) {
            $States+=,@{Name="partial-owner-$Flags-$Type";Mask=0x10000000;Flags=$Flags;Type=$Type;
                Sid=$(if ($Flags -band 8) {'S-1-3-0'} else {'S-1-5-21-100-200-300-1001'});DefaultKind='broad-full';Safe=$true}
        }
    }
    foreach ($Fault in @('runtime-unavailable','unsupported-filesystem','descriptor-unavailable','access-denied','malformed-descriptor')) {
        foreach ($Diagnostic in @($false,$true)) {
            $States+=,@{Name="creation-refusal-$Fault-$Diagnostic";NoInherit=$true;DefaultKind='absent';
                CreationError=$Fault;DiagnosticOnly=$Diagnostic;Phase=$(if ($Diagnostic) {'restore'} else {'create'})}
        }
    }
    foreach ($Fault in @('partial-write','flush')) {
        foreach ($Diagnostic in @($false,$true)) {
            $States+=,@{Name="write-failure-$Fault-$Diagnostic";NoInherit=$true;DefaultKind='broad-full';
                WriteError=$Fault;DiagnosticOnly=$Diagnostic;Phase=$(if ($Diagnostic) {'restore'} else {'write'})}
        }
    }
    $Cases=0
    try {
        foreach ($Layout in @('shared','separate')) {
            $InputParent=Join-Path $ArtifactRoot ('inputs-'+$Layout)
            New-Item -ItemType Directory -Path $InputParent | Out-Null
            foreach ($State in $States) {
                foreach ($HadConfig in @($false,$true)) {
                    foreach ($Apply in @($false,$true)) {
                        $script:ChildState=$State;$script:ChildUnsafe=$false;$script:ChildHadConfig=$HadConfig
                        $script:ChildParent=Join-Path $ArtifactRoot ($Layout+'-'+$State.Name+'-'+$HadConfig+'-'+$Apply)
                        New-Item -ItemType Directory -Path $ChildParent | Out-Null
                        $script:ChildAclAt=if ($State.Higher) {Split-Path -Parent $ChildParent} else {$ChildParent}
                        $script:ChildSpec=$Spec.Clone();$ChildSpec.ConfigPath=Join-Path $ChildParent 'config'
                        $Inputs=if ($Layout -eq 'shared') {$ChildParent} else {$InputParent}
                        $ChildSpec.IdentityFile=Join-Path $Inputs 'id_dev';$ChildSpec.KnownHostsPath=Join-Path $Inputs 'known_hosts'
                        $script:ChildPublic='ssh-ed25519 AAAA synthetic-public-fixture'
                        [IO.File]::WriteAllText($ChildSpec.IdentityFile,'synthetic fixture, never a private key')
                        [IO.File]::WriteAllText(($ChildSpec.IdentityFile+'.pub'),$ChildPublic)
                        [IO.File]::WriteAllText($ChildSpec.KnownHostsPath,($ChildSpec.VerifiedTailnetIp+' '+$ChildPublic))
                        $script:ChildOriginal="# existing protected config`n"
                        if ($HadConfig) {[IO.File]::WriteAllText($ChildSpec.ConfigPath,$ChildOriginal)}
                        $script:ChildOwner=if ($State.ContainsKey('Owner')) {$State.Owner} else {'S-1-5-21-100-200-300-1001'}
                        $Ace=@{AceType=$(if ($State.ContainsKey('Type')) {$State.Type} else {0});AceFlags=$(if ($State.ContainsKey('Flags')) {$State.Flags} else {0});
                            AccessMask=$State.Mask;SecurityIdentifier=@{Value=$(if ($State.ContainsKey('Sid')) {$State.Sid} else {'fixture-foreign'})}}
                        $script:ChildAces=@($Ace)
                        if ($State.DenyAlso) {$Deny=$Ace.Clone();$Deny.AceType=1;$script:ChildAces=@($Deny,$Ace)}
                        if ($State.Empty) {$script:ChildAces=@()}
                        if ($State.NoInherit) {
                            $script:ChildAces=@(
                                @{AceType=0;AceFlags=0;AccessMask=0x1f01ff;SecurityIdentifier=@{Value='S-1-5-21-100-200-300-1001'}},
                                @{AceType=0;AceFlags=0;AccessMask=0x1f01ff;SecurityIdentifier=@{Value='S-1-5-18'}})
                        }
                        if ($State.NullDacl) {$script:ChildAces=$null}
                        $script:ChildParentQueries=@();$script:ChildLeafQueries=@();$script:ChildReads=0
                        $script:ChildCandidateUses=0;$script:ChildInstalledUses=0
                        $script:ChildDescriptors=@{};$script:ChildCreateAttempts=0;$script:ChildCreateStreams=@()
                        $ExpectedFailure= -not $State.Safe -and (-not $State.Phase -or $Apply -or $State.Phase -in @('before-candidate','before-install','create','write'))
                        if ($ExpectedFailure) {
                            $Pattern=if (-not $State.Phase) {'ancestor'} elseif ($State.Phase -eq 'rollback') {'Client rollback failed; retain'} elseif ($State.Phase -eq 'cleanup' -or (-not $Apply -and $State.Phase -eq 'before-install')) {'Client cleanup refused; retain'} else {'Client transaction failed'}
                            Refuses {Invoke-WorkstationSSHClient $ChildSpec $Apply $false 6>$null} $Pattern
                        } else {Invoke-WorkstationSSHClient $ChildSpec $Apply $false 6>$null}
                        $Candidates=@(Get-ChildItem $ChildParent -Filter '*ce-candidate-*')
                        $Rollbacks=@(Get-ChildItem $ChildParent -Filter '*ce-rollback-*')
                        $Installed=$Apply -and ($State.Safe -or $State.Phase -in @('rollback','cleanup'))
                        foreach ($Stream in $script:ChildCreateStreams) {Check (-not $Stream.CanWrite) 'Candidate creation handle was not disposed'}
                        if ($Installed) {Check ([IO.File]::ReadAllText($ChildSpec.ConfigPath) -cne $ChildOriginal) "$($State.Name): installed state missing"}
                        else {
                            Check ([IO.File]::Exists($ChildSpec.ConfigPath) -eq $HadConfig) "$($State.Name): config existence changed"
                            if ($HadConfig) {Check ([IO.File]::ReadAllText($ChildSpec.ConfigPath) -ceq $ChildOriginal) "$($State.Name): original bytes changed"}
                        }
                        if (-not $State.Safe -and -not $State.Phase) {
                            Check ($ChildReads -eq 0 -and $ChildCandidateUses -eq 0 -and $ChildInstalledUses -eq 0) "$($State.Name): unsafe inheritance consumed bytes"
                            Check ($Candidates.Count -eq 0 -and $Rollbacks.Count -eq 0) "$($State.Name): unsafe inheritance created artifacts"
                        } else {
                            $CandidateExpected=[int]($State.Phase -in @('before-install','write') -or ($Apply -and $State.Phase -eq 'restore' -and -not $State.CreationError))
                            $RollbackExpected=[int]($HadConfig -and $Apply -and $State.Phase -in @('rollback','cleanup','restore'))
                            Check ($Candidates.Count -eq $CandidateExpected -and $Rollbacks.Count -eq $RollbackExpected) "$($State.Name): wrong retained artifacts"
                            $UsesExpected=[int]($State.Phase -notin @('before-candidate','create','write'))
                            Check ($ChildCandidateUses -eq $UsesExpected) "$($State.Name): candidate consumption not exercised"
                            Check ($ChildInstalledUses -eq [int]($Apply -and $State.Phase -notin @('before-candidate','before-install','create','write'))) "$($State.Name): wrong installed consumption"
                            if ($Apply -and $State.Phase -eq 'restore') {
                                if ($State.CreationError) {
                                    Check ($Candidates.Count -eq 0 -and $ChildCreateAttempts -eq 2) 'Refused diagnostic creation wrote candidate or retried fallback'
                                } else {Check ($ChildLeafQueries -contains $Candidates[0].FullName) 'Diagnostic candidate lacked leaf admission'}
                                if ($HadConfig) {Check ($ChildLeafQueries -contains $Rollbacks[0].FullName) 'Rollback copied without leaf admission'}
                            }
                            if ($State.WriteError -and (-not $State.DiagnosticOnly -or $Apply)) {
                                $Retained=[IO.File]::ReadAllText($Candidates[0].FullName)
                                $Expected=& $RealCandidate $(if ($HadConfig) {$ChildOriginal} else {''}) $ChildSpec $false
                                Check ($Expected.StartsWith($Retained) -and $Retained.Length -gt 0) 'Write failure did not retain exact diagnostic prefix'
                                Check ($ChildCreateAttempts -eq $(if ($State.DiagnosticOnly) {2} else {1})) 'Write failure retried an unsafe creation fallback'
                            }
                        }
                        if ($State.UnreadableCreationOwner -or ($State.ContainsKey('CreationOwner') -and $State.CreationOwner -notin @('S-1-5-21-100-200-300-1001','S-1-5-18','S-1-5-32-544'))) {
                            Check ($ChildParentQueries.Count -eq 0) "$($State.Name): unknown/foreign creation owner passed admission"
                        } else {Check ($ChildParentQueries -contains $ChildParent) "$($State.Name): generated-file parent not queried"}
                        $Cases++
                    }
                }
            }
        }
        Write-Host "Generated-file inheritance states passed: $Cases (actual files and ssh-G; modeled Windows ACLs)"
        Write-Host 'Protected initial descriptor states passed: explicit protected owner/DACL; ambient token defaults not used; Windows creation API mocked'
    } finally {Remove-Item -LiteralPath $ArtifactRoot -Recurse -Force}
}

# Historical fixture: exact Get-ClientBlock from 88746b119a1889efd832996effa507ae65beabdc.
function Get-FixtureLegacyClientBlock($Spec,[string]$Newline) {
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
        "# END CE DEVBOX: $($Spec.Destination)"
    ) -join $Newline)
}

$Temp=Join-Path ([IO.Path]::GetTempPath()) ('ce-ssh-tests-'+[guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $Temp | Out-Null
try {
    # Client transaction uses real files and real ssh -G; no key generation or network.
    $env:COMPUTERNAME='TESTSTATION';$env:USERNAME='owner';$env:SystemRoot=$Temp
    function Assert-ClientIdentity {}
    function Assert-ClientPath {}
    function Assert-ClientAcl {}
    function Get-ClientCurrentSid {return 'S-1-5-21-100-200-300-1001'}
    function Open-ClientProtectedFile($Path,$Sddl) {
        Check ($Sddl -ceq 'O:S-1-5-21-100-200-300-1001D:P(A;;FA;;;S-1-5-21-100-200-300-1001)(A;;FA;;;SY)(A;;FA;;;BA)') 'Transaction omitted initial protected descriptor'
        return [IO.File]::Open($Path,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None)
    }
    $script:AncestorFaultPhase='';$script:AncestorUnsafe=$false
    function Assert-ClientAncestorAcl {if ($script:AncestorUnsafe) {throw 'injected ancestor ACL change'}}
    $OriginalReader=(Get-Command Read-ClientText).ScriptBlock
    function Read-ClientText($Path) {
        $Text=& $OriginalReader $Path
        if ($Path -eq $Spec.ConfigPath -and $script:AncestorFaultPhase -eq 'before-candidate') {$script:AncestorUnsafe=$true}
        return $Text
    }
    $Spec.IdentityFile=Join-Path $Temp 'id_dev';$Spec.ConfigPath=Join-Path $Temp 'config';$Spec.KnownHostsPath=Join-Path $Temp 'known_hosts'
    $Blob=[Convert]::ToBase64String([byte[]](@(0,0,0,11)+[Text.Encoding]::ASCII.GetBytes('ssh-ed25519')+@(0,0,0,32)+(@(0)*32)))
    $Public='ssh-ed25519 '+$Blob+' fixture'
    $Spec.VerifiedHostKeyFingerprint=Get-ClientPinFingerprint (Get-Command ssh-keygen).Source ($Spec.VerifiedTailnetIp+' '+$Public)
    Check ($Spec.VerifiedHostKeyFingerprint -match '^SHA256:.{43}$') 'Real public-pin fingerprint failed'
    Refuses {Assert-ServerPublicKey (Get-Command ssh-keygen).Source 'ssh-ed25519 invalid'} 'Invalid incoming'
    Check (-not (Test-ServerHasKey ('# '+$Public) $Blob)) 'Comment counted as an authorized key'
    Check (-not (Test-ServerHasKey ('ssh-ed25519 another comment '+$Public) $Blob)) 'Key comment counted as an authorization'
    Check (Test-ServerHasKey ('restrict,command="echo quoted space" '+$Public) $Blob) 'Existing restricted key not recognized'
    [IO.File]::WriteAllText($Spec.IdentityFile,'dummy fixture, never a private key')
    [IO.File]::WriteAllText(($Spec.IdentityFile+'.pub'),$Public)
    [IO.File]::WriteAllText($Spec.KnownHostsPath,($Spec.VerifiedTailnetIp+' '+$Public))
    $script:ActualPin=$Spec.VerifiedHostKeyFingerprint
    function Get-ClientPinFingerprint {return $script:ActualPin}
    $script:ClientFail=$false;$script:DerivedKey=$Public;$script:PinCount=1
    function Invoke-ClientNative($Tool,$Arguments) {
        if ($Arguments[0] -eq '-y') {return $script:DerivedKey}
        if ($Arguments[0] -eq '-F' -and $Arguments -notcontains '-G') {return @((1..$script:PinCount) | ForEach-Object {$Spec.VerifiedTailnetIp+' '+$Public})}
        if ($Arguments[1] -eq $script:Spec.ConfigPath -and $script:AncestorFaultPhase -eq 'rollback') {
            $script:AncestorUnsafe=$true;throw 'injected final ssh-G failure after ancestor change'
        }
        if ($script:ClientFail -and $Arguments[1] -eq $script:Spec.ConfigPath) {throw 'injected final ssh-G failure'}
        $Output=& ssh @Arguments 2>&1
        if ($LASTEXITCODE -ne 0) {throw "Real ssh-G failed: $Output"}
        if (($script:AncestorFaultPhase -eq 'before-install' -and $Arguments[1] -ne $Spec.ConfigPath) -or
            ($script:AncestorFaultPhase -eq 'cleanup' -and $Arguments[1] -eq $Spec.ConfigPath)) {$script:AncestorUnsafe=$true}
        return $Output
    }

    # A changed boundary during planning/acceptance never permits a later
    # candidate/install/rollback/cleanup write. Retain exact on-disk diagnosis.
    $BaseConfigPath=$Spec.ConfigPath
    foreach ($Phase in @('before-candidate','before-install','rollback','cleanup')) {
        $CaseDirectory=Join-Path $Temp ('ancestor-change-'+$Phase)
        New-Item -ItemType Directory -Path $CaseDirectory | Out-Null
        $Spec.ConfigPath=Join-Path $CaseDirectory 'config'
        $Before="# untouched owner config`n"
        [IO.File]::WriteAllText($Spec.ConfigPath,$Before)
        $script:AncestorFaultPhase=$Phase;$script:AncestorUnsafe=$false
        $Pattern=switch ($Phase) {'rollback' {'Client rollback failed; retain'} 'cleanup' {'Client cleanup refused; retain'} default {'transaction failed.*injected ancestor ACL change'}}
        Refuses {Invoke-WorkstationSSHClient $Spec $true $false 6>$null} $Pattern
        $Config=[IO.File]::ReadAllText($Spec.ConfigPath)
        if ($Phase -in @('before-candidate','before-install')) {Check ($Config -ceq $Before) "${Phase}: config changed before admission"}
        else {
            Check ($Config -cne $Before) "${Phase}: installed config state was hidden"
            $Saved=@(Get-ChildItem $CaseDirectory -Filter '*ce-rollback-*')
            Check ($Saved.Count -eq 1 -and [IO.File]::ReadAllText($Saved[0].FullName) -ceq $Before) "${Phase}: missing original rollback diagnosis"
        }
        Check (@(Get-ChildItem $CaseDirectory -Filter '*ce-candidate-*').Count -eq [int]($Phase -eq 'before-install')) "${Phase}: unsafe candidate write or missing retained proposal"
    }
    $Spec.ConfigPath=$BaseConfigPath;$script:AncestorFaultPhase='';$script:AncestorUnsafe=$false

    # One preservation state table: compare whole offline ssh -G policies, not delimiters.
    # Real files/atomic replacement/rollback; identity, ACL, key derivation and pin reads are mocked.
    $Legacy=Get-FixtureLegacyClientBlock $Spec "`n"
    $Current=Get-ClientBlock $Spec "`n"
    $Scoped=Get-ClientBlock $Spec "`n" $Spec.Destination
    $Tail="`n# unmarked option and blank line`n`n    IdentityAgent none`nHost backup`n    HostName backup.example.test`n"
    $Global="# genuine preamble`nUser j3w1`nServerAliveCountMax 6`n`n"
    $BeforeHost="Host before`n    IdentityAgent none`n    ServerAliveInterval 71`n# section before managed block`n`n"
    $AfterHosts="`nHost backup`n    HostName backup.example.test`n    ServerAliveInterval 63`nHost unrelated`n    User other_owner`n"
    $States=@(
        @{Name='insert-empty';Text='';Change='inserted'},
        @{Name='insert-comments';Text="# only comments`n`n";Change='inserted'},
        @{Name='insert-global';Text=("User backup_owner`nServerAliveInterval 60`n"+$AfterHosts);Change='inserted'},
        @{Name='insert-host-specific';Text=($BeforeHost+$AfterHosts);Change='inserted'},
        @{Name='replace-old-trailing-agent-SSHREC-006';Text=($Legacy+$Tail);Replace=$true;Change='replaced';ManagedAgent=$true},
        @{Name='replace-old-global-before';Text=($Global+$Legacy+$Tail);Replace=$true;Change='replaced';ManagedAgent=$true;CRLF=$true},
        @{Name='replace-old-host-before';Text=($BeforeHost+$Legacy+$Tail);Replace=$true;Change='replaced';ManagedAgent=$true},
        @{Name='replace-old-explicit-global-after';Text=($Legacy+"`nHost *`n    IdentityAgent none`n"+$AfterHosts);Replace=$true;Change='replaced';ManagedAgent=$true},
        @{Name='replace-old-comments-after';Text=($Legacy+"`n# trailing comment`n`n"+$AfterHosts);Replace=$true;Change='replaced'},
        @{Name='replace-old-comments-inside';Text=($Legacy.Replace('    Port 22',"# owner note in managed section`n`n    Port 22")+$Tail);Replace=$true;Change='replaced';ManagedAgent=$true},
        @{Name='replace-old-options-before-and-after';Text=($BeforeHost+$Legacy+"`n    ServerAliveCountMax 6`n"+$Tail+$AfterHosts);Replace=$true;Change='replaced';ManagedAgent=$true;CRLF=$true},
        @{Name='unchanged-current-trailing-global';Text=($Current+$Tail);Change='unchanged';ManagedAgent=$true},
        @{Name='unchanged-current-global-before';Text=($Global+$Current+$Tail);Change='unchanged';ManagedAgent=$true;CRLF=$true},
        @{Name='unchanged-current-host-before';Text=($BeforeHost+$Current+$Tail);Change='unchanged';ManagedAgent=$true},
        @{Name='replace-current-drift';Text=($BeforeHost+$Current.Replace('Port 22','Port 2222')+$Tail);Replace=$true;Change='replaced';ManagedAgent=$true},
        @{Name='unchanged-destination-reset';Text=($Scoped+$Tail);Change='unchanged';ManagedAgent=$true;CRLF=$true},
        @{Name='replace-destination-reset-drift';Text=($Scoped.Replace('Port 22','Port 2222')+$Tail);Replace=$true;Change='replaced';ManagedAgent=$true},
        @{Name='replace-equals-quoted-reset';Text=($Current.Replace('Host *','hOsT = "*" # reset')+$Tail);Replace=$true;Change='replaced';ManagedAgent=$true},
        @{Name='replace-commented-empty-reset';Text=($Current.Replace('Host *',"# reset scope`nHost *`n`n# still empty")+$Tail);Replace=$true;Change='replaced';ManagedAgent=$true;CRLF=$true},
        @{Name='refuse-old-without-review';Text=($Legacy+$Tail);Refusal='differs';BeforeCandidate=$true},
        @{Name='refuse-current-drift-without-review';Text=($Current.Replace('Port 22','Port 2222')+$Tail);Refusal='differs';BeforeCandidate=$true},
        @{Name='refuse-global-inside-markers';Text=($Current.Replace('Host *',"Host *`n    IdentityAgent none")+$AfterHosts);Replace=$true;Refusal='Cannot preserve unrelated SSH scope.*line 32: IdentityAgent';BeforeCandidate=$true},
        @{Name='refuse-preamble-inside-markers';Text=($Legacy.Replace("Host $($Spec.Destination)","IdentityAgent none`nHost $($Spec.Destination)")+$AfterHosts);Replace=$true;Refusal='Cannot preserve unrelated SSH scope.*line 2: IdentityAgent';BeforeCandidate=$true},
        @{Name='refuse-other-host-inside-markers';Text=($Legacy.Replace("Host $($Spec.Destination)",'Host backup')+$AfterHosts);Replace=$true;Refusal='Cannot preserve unrelated SSH scope.*line 2';BeforeCandidate=$true},
        @{Name='refuse-initial-wildcard-inside-markers';Text=($Legacy.Replace("Host $($Spec.Destination)",'Host *')+$AfterHosts);Replace=$true;Refusal='Cannot preserve unrelated SSH scope.*line 2';BeforeCandidate=$true},
        @{Name='refuse-conflicting-global-before';Text=("Port 2222`n"+$Legacy+$Tail);Replace=$true;Refusal='Unsafe effective port'},
        @{Name='refuse-additive-global-after';Text=($Current+"`n    IdentityFile /fixture/unrelated_identity`n"+$AfterHosts);Refusal='identityfile'},
        @{Name='rollback-insertion';Text=($Global+$AfterHosts);Failure=$true;Refusal='transaction failed'},
        @{Name='rollback-old-replacement';Text=($Legacy+$Tail);Replace=$true;Failure=$true;Refusal='transaction failed'},
        @{Name='rollback-current-replacement';Text=($Current.Replace('Port 22','Port 2222')+$Tail);Replace=$true;Failure=$true;Refusal='transaction failed'}
    )
    $BaseConfigPath=$Spec.ConfigPath
    $StateRoot=Join-Path $Temp 'scope-states'
    New-Item -ItemType Directory -Path $StateRoot | Out-Null
    function Get-FixtureClientPolicy([string]$HostName) {
        $Policy=@(& ssh -F $Spec.ConfigPath -G $HostName 2>$null)
        Check ($LASTEXITCODE -eq 0) "Offline ssh-G failed for $HostName"
        return $Policy -join "`n"
    }
    foreach ($State in $States) {
        $CaseDirectory=Join-Path $StateRoot $State.Name
        New-Item -ItemType Directory -Path $CaseDirectory | Out-Null
        $Spec.ConfigPath=Join-Path $CaseDirectory 'config'
        $Text=$State.Text
        if ($State.CRLF) {$Text=$Text.Replace("`n","`r`n")}
        [IO.File]::WriteAllText($Spec.ConfigPath,$Text)
        $Policies=@{}
        foreach ($HostName in @('backup','before','unrelated','unlisted.example.test',$Spec.Destination)) {
            $Policies[$HostName]=Get-FixtureClientPolicy $HostName
        }
        $script:ClientFail=[bool]$State.Failure
        if ($State.Refusal) {
            foreach ($Apply in @($false,$true)) {
                # A post-install failure is injected only by apply; its plan must succeed.
                if ($State.Failure -and -not $Apply) {Invoke-WorkstationSSHClient $Spec $false ([bool]$State.Replace) 6>$null}
                else {Refuses {Invoke-WorkstationSSHClient $Spec $Apply ([bool]$State.Replace) 6>$null} $State.Refusal}
                Check ([IO.File]::ReadAllText($Spec.ConfigPath) -ceq $Text) "$($State.Name): refusal/rollback changed config bytes"
                foreach ($HostName in $Policies.Keys) {
                    Check ((Get-FixtureClientPolicy $HostName) -ceq $Policies[$HostName]) "$($State.Name): refusal/rollback changed $HostName policy"
                }
            }
            if ($State.BeforeCandidate) {
                Check (@(Get-ChildItem $CaseDirectory -Filter '*ce-*').Count -eq 0) "$($State.Name): scope/review refusal wrote artifacts"
            } elseif ($State.Failure) {
                Check (@(Get-ChildItem $CaseDirectory -Filter '*ce-rollback-*').Count -eq 1) "$($State.Name): missing rollback diagnostics"
                Check (@(Get-ChildItem $CaseDirectory -Filter '*ce-candidate-*').Count -eq 1) "$($State.Name): missing failed proposal"
            } else {
                Check (@(Get-ChildItem $CaseDirectory -Filter '*ce-candidate-*').Count -eq 2) "$($State.Name): missing refused plan/apply proposals"
            }
        } else {
            Invoke-WorkstationSSHClient $Spec $false ([bool]$State.Replace) 6>$null
            Check ([IO.File]::ReadAllText($Spec.ConfigPath) -ceq $Text) "$($State.Name): plan changed bytes"
            Invoke-WorkstationSSHClient $Spec $true ([bool]$State.Replace) 6>$null
            $Applied=[IO.File]::ReadAllText($Spec.ConfigPath)
            Check (($Applied -ceq $Text) -eq ($State.Change -eq 'unchanged')) "$($State.Name): wrong inserted/replaced/unchanged result"
            if ($State.Change -eq 'inserted') {
                Check ($Applied.EndsWith($Text)) "$($State.Name): changed original comments/options"
            } else {
                $Begin='# BEGIN CE DEVBOX: '+$Spec.Destination
                $End='# END CE DEVBOX: '+$Spec.Destination
                $Prefix=$Text.Substring(0,$Text.IndexOf($Begin))
                $Suffix=$Text.Substring($Text.IndexOf($End)+$End.Length)
                Check ($Applied.StartsWith($Prefix) -and $Applied.EndsWith($Suffix)) "$($State.Name): changed unmarked comments/options"
            }
            foreach ($HostName in @('backup','before','unrelated','unlisted.example.test')) {
                Check ((Get-FixtureClientPolicy $HostName) -ceq $Policies[$HostName]) "$($State.Name): changed unrelated $HostName policy"
            }
            $Managed=Get-FixtureClientPolicy $Spec.Destination
            Assert-ClientEffective ($Managed -split "`n") $Spec
            if ($State.ManagedAgent) {Check (($Managed -split "`n") -contains 'identityagent none') "$($State.Name): lost trailing managed agent option"}
            Invoke-WorkstationSSHClient $Spec $true $false 6>$null
            Check ([IO.File]::ReadAllText($Spec.ConfigPath) -ceq $Applied) "$($State.Name): repeated apply changed bytes"
            Check (@(Get-ChildItem $CaseDirectory -Filter '*ce-*').Count -eq 0) "$($State.Name): successful apply left artifacts"
        }
        Write-Host "Scope preservation state passed: $($State.Name)"
    }
    $Spec.ConfigPath=$BaseConfigPath
    $script:ClientFail=$false

    $Original="# preserve global defaults`nUser backup_owner`nServerAliveInterval 60`nHost unrelated`n    HostName backup.example.test`n"
    [IO.File]::WriteAllText($Spec.ConfigPath,$Original)
    $UnrelatedBefore=@(& ssh -F $Spec.ConfigPath -G unrelated 2>$null)
    Check ($LASTEXITCODE -eq 0 -and $UnrelatedBefore -contains 'user backup_owner' -and $UnrelatedBefore -contains 'serveraliveinterval 60') 'Original global defaults not established'
    Invoke-WorkstationSSHClient $Spec $false $false
    Check ([IO.File]::ReadAllText($Spec.ConfigPath) -ceq $Original) 'Plan changed client config'
    Invoke-WorkstationSSHClient $Spec $true $false
    $Once=[IO.File]::ReadAllText($Spec.ConfigPath)
    $UnrelatedAfter=@(& ssh -F $Spec.ConfigPath -G unrelated 2>$null)
    Check ($LASTEXITCODE -eq 0 -and ($UnrelatedBefore -join "`n") -ceq ($UnrelatedAfter -join "`n")) 'Unrelated effective ssh-G policy changed'
    Assert-ClientEffective (Invoke-ClientNative '' @('-F',$Spec.ConfigPath,'-G',$Spec.Destination)) $Spec
    Invoke-WorkstationSSHClient $Spec $true $false
    Check ([IO.File]::ReadAllText($Spec.ConfigPath) -ceq $Once) 'Client file changed on second apply'
    Check (@(Get-ChildItem $Temp -Filter '*ce-*').Count -eq 0) 'Client success left rollback artifacts'
    $script:DerivedKey='ssh-ed25519 different'
    Refuses {Invoke-WorkstationSSHClient $Spec $true $false} 'do not match'
    $script:DerivedKey=$Public;$script:PinCount=2
    Refuses {Invoke-WorkstationSSHClient $Spec $true $false} 'exactly one'
    $script:PinCount=1;$script:ActualPin=('SHA256:'+('b'*43))
    Refuses {Invoke-WorkstationSSHClient $Spec $true $false} 'independently verified fingerprint'
    $script:ActualPin=$Spec.VerifiedHostKeyFingerprint
    [IO.File]::WriteAllText($Spec.ConfigPath,($Original+"Host *`n    IdentityFile /tmp/other_identity`n"))
    Refuses {Invoke-WorkstationSSHClient $Spec $true $false} 'identityfile'
    [IO.File]::WriteAllText($Spec.ConfigPath,$Original)
    $script:ClientFail=$true
    Refuses {Invoke-WorkstationSSHClient $Spec $true $false} 'transaction failed'
    Check ([IO.File]::ReadAllText($Spec.ConfigPath) -ceq $Original) 'Client rollback did not restore original'
    Check (@(Get-ChildItem $Temp -Filter '*ce-rollback-*').Count -eq 1) 'Missing client failure diagnostics'
    Check (@(Get-ChildItem $Temp -Filter '*ce-candidate-*').Count -ge 1) 'Missing failed client proposal'
    $script:ClientFail=$false

    # Windows firewall/filter cmdlets are mocked, including effective policy drift.
    $script:Rules=@();$script:FirewallEnabled='True'
    function Get-NetFirewallProfile {return @(1..3 | ForEach-Object {@{Enabled=$script:FirewallEnabled;DefaultInboundAction='Block';AllowInboundRules='True';AllowLocalFirewallRules='True'}})}
    function Get-NetFirewallRule {param($PolicyStore,$Name,$ErrorAction);if ($Name) {return @($script:Rules | Where-Object Name -eq $Name)};return $script:Rules}
    function Get-NetFirewallPortFilter {param([Parameter(ValueFromPipeline)]$InputObject);process {return $InputObject.Port}}
    function Get-NetFirewallAddressFilter {param([Parameter(ValueFromPipeline)]$InputObject);process {return $InputObject.Address}}
    function Get-NetFirewallApplicationFilter {param([Parameter(ValueFromPipeline)]$InputObject);process {return $InputObject.App}}
    function Get-NetFirewallServiceFilter {param([Parameter(ValueFromPipeline)]$InputObject);process {return $InputObject.Service}}
    $DefaultSecurity=[pscustomobject]@{OverrideBlockRules=$false;Authentication='NotRequired';Encryption='NotRequired';CimInstanceProperties=@{LocalUsers=@{Value=$null};RemoteUsers=@{Value=$null};RemoteMachines=@{Value=$null}}}
    function Get-NetFirewallSecurityFilter {param([Parameter(ValueFromPipeline)]$InputObject);process {
        if ($script:Fault -eq 'blockread' -and $InputObject.Name -eq 'CE-Workstation-SSH-Other-Sources') {throw 'injected blockread failure'}
        if ($InputObject.PSObject.Properties['Security']) {return $InputObject.Security};return $DefaultSecurity
    }}
    function Get-NetFirewallInterfaceFilter {param([Parameter(ValueFromPipeline)]$InputObject);process {
        if ($InputObject.PSObject.Properties['Interface']) {return $InputObject.Interface};return @{InterfaceAlias='Any'}
    }}
    function Get-NetFirewallInterfaceTypeFilter {param([Parameter(ValueFromPipeline)]$InputObject);process {return @{InterfaceType='Any'}}}
    $Sshd=Join-Path $Temp 'System32/OpenSSH/sshd.exe'
    $Rule=[pscustomobject]@{Name='CE-Workstation-SSH';DisplayName='managed';Enabled='True';Direction='Inbound';Action='Allow';Profile='Any';EdgeTraversalPolicy='Block';Port=@{Protocol='TCP';LocalPort=@('22');RemotePort='Any';DynamicTransport='Any'};Address=@{LocalAddress=@($ServerSpec.VerifiedTailnetIp);RemoteAddress=@($ServerSpec.VerifiedSourceTailnetIp)};App=@{Program=$Sshd};Service=@{Service='sshd'}}
    $script:Rules=@($Rule)
    Check ((Get-ServerFirewall $ServerSpec $Sshd).Managed.Count -eq 1) 'Valid firewall scope rejected'
    $Rule.Address.RemoteAddress='100.64.0.0/10'
    Refuses {Get-ServerFirewall $ServerSpec $Sshd} 'exact'
    $Rule.Address.RemoteAddress=$ServerSpec.VerifiedSourceTailnetIp
    $script:FirewallEnabled='False'
    Refuses {Get-ServerFirewall $ServerSpec $Sshd} 'profile'
    $script:FirewallEnabled='True'
    $Rule.Name='Unrelated broad SSH';$Rule.App.Program='Any'
    Check ((Get-ServerFirewall $ServerSpec $Sshd).CoveredAllows.Count -eq 1) 'Ordinary foreign allow must be preserved under the required source block'
    $Rule | Add-Member -NotePropertyName Security -NotePropertyValue @{OverrideBlockRules=$true}
    Refuses {Get-ServerFirewall $ServerSpec $Sshd} 'Unrelated inbound bypass'
    $Rule.Security=@{}
    Refuses {Get-ServerFirewall $ServerSpec $Sshd} 'Unrelated inbound bypass'
    $Rule.Security=$DefaultSecurity
    $Rule.Name='CE-Workstation-SSH';$Rule.App.Program=$Sshd
    # Supported Windows system-root forms must never hide a broader foreign allow.
    $WindowsSshd='C:\Windows\System32\OpenSSH\sshd.exe'
    foreach ($Program in @($WindowsSshd,'c:\WINDOWS\system32\openssh\SSHD.EXE','C:/Windows/System32/OpenSSH/sshd.exe','%SystemRoot%\System32\OpenSSH\sshd.exe','%windir%\System32\OpenSSH\sshd.exe','%sYsTeMrOoT%/system32/openssh/SSHD.exe')) {
        $Rule.App.Program=$Program
        Check ((Get-ServerFirewall $ServerSpec $WindowsSshd).Managed.Count -eq 1) "Equivalent managed program rejected: $Program"
        $Rule.Name='Foreign SSH';$Rule.Address.RemoteAddress='Any'
        Check ((Get-ServerFirewall $ServerSpec $WindowsSshd).CoveredAllows.Count -eq 1) 'Foreign ordinary allow not covered by the required source block'
        Check ($Rule.Enabled -eq 'True') 'Classifier changed a foreign rule'
        $Rule.Name='OpenSSH-Server-In-TCP'
        Check ((Get-ServerFirewall $ServerSpec $WindowsSshd).Disable.Count -eq 1) 'Equivalent built-in program not classified'
        $Rule.Name='CE-Workstation-SSH';$Rule.Address.RemoteAddress=$ServerSpec.VerifiedSourceTailnetIp
    }
    $Rule.Name='Foreign ambiguous';$Rule.Address.RemoteAddress='Any'
    foreach ($Program in @('%UNKNOWN_ROOT%\System32\OpenSSH\sshd.exe','sshd.exe','C:\Windows\System32\OpenSSH\..\OpenSSH\sshd.exe','C:\WINDOWS\SYSTEM~1\OpenSSH\sshd.exe','C:\Windows\*\sshd.exe','"C:\Windows\System32\OpenSSH\sshd.exe"','\\?\C:\Windows\System32\OpenSSH\sshd.exe','C:\Windows\System32\OpenSSH\sshd.exe ')) {
        $Rule.App.Program=$Program
        Refuses {Get-ServerFirewall $ServerSpec $WindowsSshd} 'classify firewall program'
    }
    foreach ($Program in @('System','sYsTeM','C:\Other\sshd.exe','C:\Windows\System32\other.exe','%SystemRoot%\System32\other.exe','%windir%\System32\other.exe')) {
        $Rule.App.Program=$Program
        $Classified=Get-ServerFirewall $ServerSpec $WindowsSshd
        Check ($Classified.Managed.Count -eq 0 -and $Classified.Disable.Count -eq 0 -and $Rule.Enabled -eq 'True') "Safely unrelated program changed/rejected: $Program"
    }
    $Rule.App.Program='System';$Rule.Port.LocalPort='IPHTTPSIn';$Rule.Service.Service='Any'
    $Classified=Get-ServerFirewall $ServerSpec $WindowsSshd
    Check ($Classified.Managed.Count -eq 0 -and $Classified.Disable.Count -eq 0 -and $Rule.Enabled -eq 'True') 'Unrelated System IPHTTPS rule changed or rejected'
    $Rule.App.Program='Any'
    Refuses {Get-ServerFirewall $ServerSpec $WindowsSshd} 'Cannot classify inbound TCP port filter'
    $Rule.Port.LocalPort='RPC'
    foreach ($Program in @('C:/WINDOWS/system32/spoolsvworker.exe','%SystemRoot%\System32\spoolsvworker.exe')) {
        $Rule.App.Program=$Program
        $Classified=Get-ServerFirewall $ServerSpec $WindowsSshd
        Check ($Classified.Managed.Count -eq 0 -and $Classified.Disable.Count -eq 0 -and $Rule.Enabled -eq 'True') 'Different RPC application changed or rejected'
    }
    foreach ($Program in @('Any',$WindowsSshd,'%windir%\System32\OpenSSH\sshd.exe')) {
        $Rule.App.Program=$Program
        Refuses {Get-ServerFirewall $ServerSpec $WindowsSshd} 'Cannot classify inbound TCP port filter'
    }
    $Rule.App.Program='%UNKNOWN_ROOT%\sshd.exe'
    Refuses {Get-ServerFirewall $ServerSpec $WindowsSshd} 'classify firewall program'
    $Rule.App.Program='Any'
    $PackageSid='S-1-15-2-283421221-3183566570-1718213290-751554359-3541592344-2312209569-3374928651'
    $Rule.App.Package=$PackageSid;$Rule.Port.LocalPort='Any'
    $Classified=Get-ServerFirewall $ServerSpec $WindowsSshd
    Check ($Classified.Managed.Count -eq 0 -and $Classified.Disable.Count -eq 0 -and $Rule.Enabled -eq 'True') 'Package-scoped Windows app rule changed or treated as native sshd'
    foreach ($BadPackage in @('unknown','S-1-15-2-1','S-1-15-2-4294967296-1-2-3-4-5-6')) {
        $Rule.App.Package=$BadPackage
        Refuses {Get-ServerFirewall $ServerSpec $WindowsSshd} 'package selector'
    }
    $Rule.App.Remove('Package');$Rule.Name='CE-Workstation-SSH';$Rule.App.Program=$WindowsSshd;$Rule.Port.LocalPort='22';$Rule.Address.RemoteAddress=$ServerSpec.VerifiedSourceTailnetIp;$Rule.Service.Service='sshd'
    Check ((Get-ServerFirewall $ServerSpec $WindowsSshd).Managed.Count -eq 1) 'Unpackaged managed sshd rule rejected'
    $Rule.App.Package=$PackageSid
    Refuses {Get-ServerFirewall $ServerSpec $WindowsSshd} 'exact'
    $Rule.App.Remove('Package');$Rule.Name='Foreign ambiguous'
    $Rule | Add-Member -NotePropertyName PackageFamilyName -NotePropertyValue $null
    $Rule.App.Program='Any';$Rule.Service.Service='Any';$Rule.PackageFamilyName='Microsoft.Win32WebViewHost_cw5n1h2txyewy'
    $Classified=Get-ServerFirewall $ServerSpec $WindowsSshd
    Check ($Classified.Managed.Count -eq 0 -and $Classified.Disable.Count -eq 0 -and $Rule.Enabled -eq 'True') 'Package-family Windows app rule changed or treated as native sshd'
    $Rule.PackageFamilyName='Microsoft.Win32WebViewHost_CW5N1H2TXYEWY'
    Check ((Get-ServerFirewall $ServerSpec $WindowsSshd).Disable.Count -eq 0) 'Case-insensitive package family rejected'
    foreach ($BadFamily in @('*','unknown','Microsoft.*_cw5n1h2txyewy','Microsoft.App_INVALID')) {
        $Rule.PackageFamilyName=$BadFamily
        Refuses {Get-ServerFirewall $ServerSpec $WindowsSshd} 'package family selector'
    }
    $Rule.PackageFamilyName='Any';$Rule.Name='CE-Workstation-SSH';$Rule.App.Program=$WindowsSshd;$Rule.Service.Service='sshd'
    Check ((Get-ServerFirewall $ServerSpec $WindowsSshd).Managed.Count -eq 1) 'Unconstrained managed package family rejected'
    $Rule.PackageFamilyName='Microsoft.Win32WebViewHost_cw5n1h2txyewy'
    Refuses {Get-ServerFirewall $ServerSpec $WindowsSshd} 'exact'
    $Rule.PackageFamilyName=$null;$Rule.Name='Foreign ambiguous'
    $Rule.App.Program='Any';$Rule.Service.Service='Any';$Rule.Address.RemoteAddress=@('239.255.255.254')
    $Classified=Get-ServerFirewall $ServerSpec $WindowsSshd
    Check ($Classified.Managed.Count -eq 0 -and $Classified.Disable.Count -eq 0 -and $Rule.Enabled -eq 'True') 'Multicast-only source rule changed or treated as unicast SSH'
    foreach ($Case in @(@{Remote=@('239.255.255.254','Any')},@{Remote=@('239.255.255.254','198.51.100.38')},@{Remote=@('unknown')},@{Remote=@('224.0.0.0/4')})) {
        $Rule.Address.RemoteAddress=$Case.Remote
        Check ((Get-ServerFirewall $ServerSpec $WindowsSshd).CoveredAllows.Count -eq 1) 'Non-multicast ordinary allow must require the source block'
    }
    $Rule.Address.RemoteAddress=$ServerSpec.VerifiedSourceTailnetIp
    $Rule.Service.Service='sshd'
    $Rule.App.Program='%UNKNOWN_ROOT%\sshd.exe';$Rule.Port.LocalPort='443'
    Check ((Get-ServerFirewall $ServerSpec $WindowsSshd).Disable.Count -eq 0) 'Unrelated port was not excluded'
    $Rule.Port.LocalPort='22';$Rule.Service.Service='other-service'
    Check ((Get-ServerFirewall $ServerSpec $WindowsSshd).Disable.Count -eq 0) 'Unrelated service was not excluded'
    $PeerBlock=[pscustomobject]@{Name='CE-Workstation-SSH-Other-Sources';Enabled='True';Direction='Inbound';Action='Block';Profile='Any';EdgeTraversalPolicy='Block';Port=@{Protocol='TCP';LocalPort=@('22');RemotePort='Any';DynamicTransport='Any'};Address=@{LocalAddress=$ServerSpec.VerifiedTailnetIp;RemoteAddress=@(Get-ServerOtherSources $ServerSpec.VerifiedSourceTailnetIp)};App=@{Program='Any'};Service=@{Service='Any'};Security=$DefaultSecurity;Interface=@{InterfaceAlias='Any'}}
    Assert-ServerPeerBlock $PeerBlock $ServerSpec
    $Rule.Name='CE-Workstation-SSH';$Rule.App.Program=$WindowsSshd;$Rule.Service.Service='sshd'
    foreach ($Transport in @('Any',0)) {
        $PeerBlock.Port.DynamicTransport=$Transport;$Rule.Port.DynamicTransport=$Transport
        Assert-ServerPeerBlock $PeerBlock $ServerSpec
        Assert-ServerFirewallRule $Rule $ServerSpec $WindowsSshd
    }
    foreach ($Transport in @('ProximityApps','ProximitySharing','WifiDirectPrinting','WifiDirectDisplay','WifiDirectDevices',1,2,3,4,5,'unknown','',$null,$false,@('Any','ProximityApps'))) {
        $PeerBlock.Port.DynamicTransport=$Transport;$Rule.Port.DynamicTransport=$Transport
        Refuses {Assert-ServerPeerBlock $PeerBlock $ServerSpec} 'unrestricted DynamicTransport'
        Refuses {Assert-ServerFirewallRule $Rule $ServerSpec $WindowsSshd} 'unrestricted DynamicTransport'
    }
    $NonScalar=[pscustomobject]@{}
    $NonScalar | Add-Member -MemberType ScriptMethod -Name ToString -Value {throw 'Non-scalar must not be converted'} -Force
    foreach ($Case in @(@{Value=@('Any')},@{Value=@(0)},@{Value=$NonScalar},@{Value=@{name='Any'}})) {
        $PeerBlock.Port.DynamicTransport=$Case.Value;$Rule.Port.DynamicTransport=$Case.Value
        Refuses {Assert-ServerPeerBlock $PeerBlock $ServerSpec} 'scalar unrestricted DynamicTransport'
        Refuses {Assert-ServerFirewallRule $Rule $ServerSpec $WindowsSshd} 'scalar unrestricted DynamicTransport'
    }
    $PeerBlock.Port.Remove('DynamicTransport');$Rule.Port.Remove('DynamicTransport')
    Refuses {Assert-ServerPeerBlock $PeerBlock $ServerSpec} 'unrestricted DynamicTransport'
    Refuses {Assert-ServerFirewallRule $Rule $ServerSpec $WindowsSshd} 'unrestricted DynamicTransport'
    $PeerBlock.Port.DynamicTransport='Any';$Rule.Port.DynamicTransport='Any'
    $script:Rules=@($PeerBlock,$PeerBlock)
    Refuses {Get-ServerFirewall $ServerSpec $WindowsSshd} 'Duplicate managed'
    $PeerBlock.Address.RemoteAddress=@('0.0.0.0-255.255.255.255')
    Refuses {Assert-ServerPeerBlock $PeerBlock $ServerSpec} 'source block'
    $PeerBlock.Address.RemoteAddress=@(Get-ServerOtherSources $ServerSpec.VerifiedSourceTailnetIp)
    $PeerBlock.App.Program=$WindowsSshd
    Refuses {Assert-ServerPeerBlock $PeerBlock $ServerSpec} 'source block'
    $PeerBlock.App.Program='Any';$PeerBlock.Interface.InterfaceAlias='Tailscale'
    Refuses {Assert-ServerPeerBlock $PeerBlock $ServerSpec} 'source block'
    $PeerBlock.Interface.InterfaceAlias='Any';$PeerBlock.Security.CimInstanceProperties.RemoteUsers.Value='restricted'
    Refuses {Assert-ServerPeerBlock $PeerBlock $ServerSpec} 'security principal'
    $PeerBlock.Security.CimInstanceProperties.RemoteUsers.Value=$null
    $PeerBlock.Security.Authentication='Required'
    Refuses {Assert-ServerPeerBlock $PeerBlock $ServerSpec} 'source block'
    $PeerBlock.Security.Authentication='NotRequired'
    $PeerBlock.Security.CimInstanceProperties.Remove('RemoteUsers')
    Refuses {Assert-ServerPeerBlock $PeerBlock $ServerSpec} 'security principal'
    $PeerBlock.Security.CimInstanceProperties.RemoteUsers=@{Value=$null}
    $PeerBlock | Add-Member -NotePropertyName Platforms -NotePropertyValue @('6.1')
    Refuses {Assert-ServerPeerBlock $PeerBlock $ServerSpec} 'platform constraint'
    $PeerBlock.Platforms=@()
    $PeerBlock.Address=[pscustomobject]@{LocalAddress=$ServerSpec.VerifiedTailnetIp;RemoteAddress=@(Get-ServerOtherSources $ServerSpec.VerifiedSourceTailnetIp);IsNegated=$true}
    Refuses {Assert-ServerPeerBlock $PeerBlock $ServerSpec} 'negated or unknown filter'
    $PeerBlock.Address.IsNegated=$false
    Assert-ServerPeerBlock $PeerBlock $ServerSpec
    $script:Rules=@($Rule)
    $Rule.Name='CE-Workstation-SSH';$Rule.App.Program=$Sshd;$Rule.Service.Service='sshd';$Rule.Address.RemoteAddress=$ServerSpec.VerifiedSourceTailnetIp
    $script:Listeners=@(@{LocalAddress=$ServerSpec.VerifiedTailnetIp;OwningProcess=42})
    function Get-CimInstance {return @{State='Running';ProcessId=42}}
    function Get-NetTCPConnection {return $script:Listeners}
    Assert-ServerListeners $ServerSpec
    foreach ($BadListener in @(@{LocalAddress='0.0.0.0';OwningProcess=42},@{LocalAddress='::';OwningProcess=42},@{LocalAddress=$ServerSpec.VerifiedTailnetIp;OwningProcess=99})) {
        $script:Listeners=@($BadListener);Refuses {Assert-ServerListeners $ServerSpec} 'exclusively'
    }

    # Full server transaction with real files, injected faults and mocked Windows effects.
    function Assert-ServerIdentity {}
    function Assert-ServerPath {}
    function Assert-ServerAcl {}
    function Assert-ServerPublicKey {}
    function Set-ServerKeyAcl {}
    function Test-ServerKeyAcl {return $true}
    function Get-Acl {return @{Sddl='fixture acl'}}
    function Set-Acl {}
    function Get-Command {return @{Source='tailscale.exe'}}
    function Get-ServerRecovery {return $script:Recovery}
    function Set-ServerRecovery($State) {$script:Recovery=$State;if ($script:Fault -eq 'recovery' -and $State.Reset -eq 86400) {throw 'injected recovery after-write failure'}}
    $script:Recovery=[CE.RecoveryState]::new();$script:Recovery.Reset=123;$script:Recovery.Types=@(0);$script:Recovery.Delays=@(0)
    $script:Dependencies=@('ExistingDependency');$script:Start=3;$script:Delayed=0;$script:Running=$false;$script:Restarts=0;$script:Fault=''
    function Get-Service {
        return [pscustomobject]@{ServicesDependedOn=@($script:Dependencies | ForEach-Object {@{Name=$_}})} | Add-Member -MemberType ScriptMethod -Name WaitForStatus -Value {} -PassThru
    }
    function Get-ItemProperty {return @{Start=$script:Start;DelayedAutoStart=$script:Delayed}}
    function Get-CimInstance {param($ClassName,$Filter)
        if ($Filter -like '*Tailscale*') {return @{State='Running';StartMode='Auto'}}
        return @{State=$(if ($script:Running) {'Running'} else {'Stopped'});ProcessId=42;PathName=$Sshd;StartName='LocalSystem'}
    }
    function Invoke-ServerNative($Tool,$Arguments) {
        if ($Arguments[0] -eq 'ip') {return $ServerSpec.VerifiedTailnetIp}
        if ($Arguments[0] -eq 'config') {
            $script:Dependencies=if ($Arguments[3] -eq '/') {@()} else {@($Arguments[3] -split '/')}
            $script:Start=switch ($Arguments[5]) {'delayed-auto' {2} 'auto' {2} 'demand' {3} 'disabled' {4}}
            $script:Delayed=if ($Arguments[5] -eq 'delayed-auto') {1} else {0}
            if ($script:Fault -eq 'startup' -and $Arguments[5] -eq 'delayed-auto') {throw 'injected startup after-write failure'}
        }
    }
    function Assert-ServerConfig {if ($script:Fault -eq 'candidate') {throw 'injected candidate rejection'}}
    function Assert-ServerListeners {if ($script:Fault -in @('listener','rollback')) {throw 'injected listener rejection'}}
    function Restart-Service {$script:Running=$true;$script:Restarts++}
    function Stop-Service {$script:Running=$false}
    function Start-Service {if ($script:Fault -eq 'rollback') {throw 'injected original restart failure'};$script:Running=$true}
    function Disable-NetFirewallRule {param($Name);foreach ($R in $script:Rules) {if ($R.Name -eq $Name) {$R.Enabled='False'}}}
    function Enable-NetFirewallRule {param($Name);foreach ($R in $script:Rules) {if ($R.Name -eq $Name) {$R.Enabled='True'}}}
    function Remove-NetFirewallRule {param($Name);$script:Rules=@($script:Rules | Where-Object Name -ne $Name)}
    function New-NetFirewallRule {
        param($Name,$DisplayName,$Direction,$Enabled,$Profile,$Action,$EdgeTraversalPolicy,$Protocol,$DynamicTarget,$LocalPort,$RemotePort,$LocalAddress,$RemoteAddress,$Program,$Service)
        $script:Rules+=,[pscustomobject]@{Name=$Name;DisplayName=$DisplayName;Direction=$Direction;Enabled="$Enabled";Profile=$Profile;Action=$Action;EdgeTraversalPolicy=$EdgeTraversalPolicy;Port=@{Protocol=$Protocol;LocalPort=@("$LocalPort");RemotePort=$RemotePort;DynamicTransport=$DynamicTarget};Address=@{LocalAddress=@($LocalAddress);RemoteAddress=@($RemoteAddress)};App=@{Program=$Program};Service=@{Service=$Service}}
        if ($script:Fault -eq 'firewall' -or ($script:Fault -eq 'allow' -and $Action -eq 'Allow')) {throw "injected $($script:Fault) create-after-write failure"}
    }
    $env:ProgramData=$Temp
    New-Item -ItemType Directory -Path (Join-Path $Temp 'ssh') | Out-Null
    $ServerSpec.SshdConfigPath=Join-Path $Temp 'ssh/sshd_config';$ServerSpec.AuthorizedKeysPath=Join-Path $Temp 'ssh/administrators_authorized_keys';$ServerSpec.PublicKey=$Public
    [IO.File]::WriteAllText($ServerSpec.SshdConfigPath,$ServerOriginal)
    $OldKeys="# preserved keys`n"
    [IO.File]::WriteAllText($ServerSpec.AuthorizedKeysPath,$OldKeys)
    $LegacyRule=[pscustomobject]@{Name='OpenSSH-Server-In-TCP';DisplayName='OpenSSH';Enabled='True';Direction='Inbound';Action='Allow';Port=@{Protocol='TCP';LocalPort='22'};App=@{Program='Any'};Service=@{Service='Any'}}
    $Provider4=[pscustomobject]@{Name='Provider4';DisplayName='Tailscale-In';Enabled='True';Direction='Inbound';Action='Allow';Port=@{Protocol='Any';LocalPort='Any'};Address=@{LocalAddress=$ServerSpec.VerifiedTailnetIp;RemoteAddress='Any'};App=@{Program='Any'};Service=@{Service='Any'}}
    $Provider6=[pscustomobject]@{Name='Provider6';DisplayName='Tailscale-In';Enabled='True';Direction='Inbound';Action='Allow';Port=@{Protocol='Any';LocalPort='Any'};Address=@{LocalAddress='fd7a:115c:a1e0::1234';RemoteAddress='Any'};App=@{Program='Any'};Service=@{Service='Any'}}
    $ProviderBefore=@($Provider4,$Provider6) | ConvertTo-Json -Depth 6 -Compress
    foreach ($Fault in @('candidate','firewall','allow','startup','recovery','blockread','listener')) {
        $script:Fault=$Fault;$script:Rules=@($LegacyRule,$Provider4,$Provider6);$LegacyRule.Enabled='True'
        $RestartsBefore=$script:Restarts
        Refuses {Invoke-WorkstationSSHServer $ServerSpec $true} ('injected '+$Fault)
        Check ([IO.File]::ReadAllText($ServerSpec.SshdConfigPath) -ceq $ServerOriginal) "Config not restored after $Fault"
        Check ([IO.File]::ReadAllText($ServerSpec.AuthorizedKeysPath) -ceq $OldKeys) "Keys not restored after $Fault"
        Check ($LegacyRule.Enabled -eq 'True') "Firewall not restored after $Fault"
        Check (@($script:Rules | Where-Object Name -like 'CE-Workstation-SSH*').Count -eq 0) "New allow/block rule retained after rollback: $Fault"
        Check ((@($Provider4,$Provider6) | ConvertTo-Json -Depth 6 -Compress) -ceq $ProviderBefore) "Provider rules changed after $Fault"
        if ($Fault -eq 'blockread') {Check ($script:Restarts -eq $RestartsBefore) 'sshd started before successful block readback'}
        Check (($script:Dependencies -join '/') -eq 'ExistingDependency') "Dependencies not restored after $Fault"
        Check ($script:Start -eq 3 -and $script:Recovery.Reset -eq 123) "Startup/recovery not restored after $Fault"
    }
    Check (@(Get-ChildItem (Join-Path $Temp 'ssh') -Force -Filter '.ce-ssh-transaction-*').Count -eq 7) 'Missing server diagnostic journals'
    $script:Fault='rollback';$script:Rules=@($LegacyRule,$Provider4,$Provider6);$script:Running=$true
    Refuses {Invoke-WorkstationSSHServer $ServerSpec $true} 'rollback=failed'
    $Journals=@(Get-ChildItem (Join-Path $Temp 'ssh') -Force -Filter '.ce-ssh-transaction-*' | ForEach-Object {Get-Content (Join-Path $_.FullName 'journal.json') -Raw | ConvertFrom-Json})
    Check (@($Journals | Where-Object rollback -eq 'failed').Count -eq 1) 'Rollback failure was not retained in the journal'
    $script:Fault='';$script:Rules=@($LegacyRule,$Provider4,$Provider6)
    $script:Running=$true # Also prove restoration of an initially running service.
    Invoke-WorkstationSSHServer $ServerSpec $true
    $ServerOnce=[IO.File]::ReadAllText($ServerSpec.SshdConfigPath);$KeyOnce=[IO.File]::ReadAllText($ServerSpec.AuthorizedKeysPath);$RestartCount=$script:Restarts
    Invoke-WorkstationSSHServer $ServerSpec $true
    Check ([IO.File]::ReadAllText($ServerSpec.SshdConfigPath) -ceq $ServerOnce) 'Server second apply changed config'
    Check ([IO.File]::ReadAllText($ServerSpec.AuthorizedKeysPath) -ceq $KeyOnce) 'Server second apply duplicated key'
    Check ($script:Restarts -eq $RestartCount) 'Server second apply restarted service'
    Check ($script:Dependencies -contains 'ExistingDependency' -and $script:Dependencies -contains 'Tailscale') 'Existing service dependency lost'
    Check ($LegacyRule.Enabled -eq 'False') 'Broad built-in firewall remained enabled'
    Check ((Get-ServerFirewall $ServerSpec $Sshd).PeerBlock.Count -eq 1) 'Required complement block not retained'
    Check ((@($Provider4,$Provider6) | ConvertTo-Json -Depth 6 -Compress) -ceq $ProviderBefore) 'Successful apply/reapply changed provider rules'
    $ExistingBlock=@($script:Rules | Where-Object Name -eq 'CE-Workstation-SSH-Other-Sources')[0]
    $ExistingBlockBefore=$ExistingBlock | ConvertTo-Json -Depth 6 -Compress
    $script:Rules=@($LegacyRule,$Provider4,$Provider6,$ExistingBlock);$LegacyRule.Enabled='True';$script:Fault='allow'
    Refuses {Invoke-WorkstationSSHServer $ServerSpec $true} 'injected allow'
    Check ((Get-ServerFirewall $ServerSpec $Sshd).PeerBlock.Count -eq 1) 'Rollback removed a pre-existing source block'
    Check (($ExistingBlock | ConvertTo-Json -Depth 6 -Compress) -ceq $ExistingBlockBefore) 'Rollback changed a pre-existing source block'
    Write-Output "PASS $script:Passed PowerShell checks (mocked Windows; real ssh -G; no native/reboot acceptance)"
} finally {Remove-Item -LiteralPath $Temp -Recurse -Force}
