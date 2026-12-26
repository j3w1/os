#requires -Version 7.2
<# Key-only Windows OpenSSH for an explicitly named local administrator.
   Requires an installed server and an already enrolled Tailscale service.
   Plan by default. Config, public keys, firewall and startup use one rollback journal.
   Does not generate keys, install capabilities or change unrelated SSH settings. #>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$WorkstationName,
    [Parameter(Mandatory)][string]$WindowsUserName,
    [Parameter(Mandatory)][string]$VerifiedTailnetIp,
    [Parameter(Mandatory)][string]$VerifiedSourceTailnetIp,
    [Parameter(Mandatory)][string]$PublicKey,
    [Parameter(Mandatory)][string]$SshdConfigPath,
    [Parameter(Mandatory)][string]$AuthorizedKeysPath,
    [switch]$Apply
)
$ErrorActionPreference='Stop'

function Assert-ServerIp([string]$Value) {
    $Ip=$null
    if (-not [Net.IPAddress]::TryParse($Value,[ref]$Ip) -or $Ip.ToString() -cne $Value -or
        $Ip.AddressFamily -ne [Net.Sockets.AddressFamily]::InterNetwork -or
        $Ip.GetAddressBytes()[0] -ne 100 -or $Ip.GetAddressBytes()[1] -lt 64 -or $Ip.GetAddressBytes()[1] -gt 127) {throw "Not a canonical tailnet IPv4: $Value"}
}
function Assert-ServerPath([string]$Path,[switch]$Missing,[switch]$SystemTool) {
    if ($Path -notmatch '^[A-Za-z]:[\\/]' -or $Path -match '["%\r\n]' -or $Path.Substring(2).Contains(':') -or
        [IO.Path]::GetFullPath($Path) -cne $Path) {throw "Expected a canonical absolute local Windows path: $Path"}
    Assert-ServerAncestors $Path -Missing:$Missing -AllowLeafHardLink:$SystemTool
}
function Assert-ServerAncestors([string]$Path,[switch]$Missing,[switch]$AllowLeafHardLink) {
    $Cursor=$Path;$First=$true
    while ($Cursor) {
        if (Test-Path -LiteralPath $Cursor) {
            $Item=Get-Item -LiteralPath $Cursor -Force
            if (($Item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0 -or
                ($Item.LinkType -and -not ($First -and $AllowLeafHardLink -and $Item.LinkType -eq 'HardLink'))) {throw "Refusing linked/reparse state: $Cursor"}
            if ($First -and $Item.PSIsContainer) {throw "Expected a regular file: $Cursor"}
            if (-not $First -and -not $Item.PSIsContainer) {throw "Expected a directory: $Cursor"}
        } elseif (-not ($First -and $Missing)) {throw "Missing path: $Cursor"}
        $First=$false;$Cursor=Split-Path -Parent $Cursor
    }
}
function Assert-ServerAcl([string]$Path) {
    $Acl=Get-Acl -LiteralPath $Path
    $Allowed=@('S-1-5-18','S-1-5-32-544')
    if ($Acl.GetOwner([Security.Principal.SecurityIdentifier]).Value -notin $Allowed) {throw "Untrusted owner: $Path"}
    foreach ($Rule in $Acl.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier])) {
        if ($Rule.AccessControlType -eq 'Allow' -and $Rule.IdentityReference.Value -notin $Allowed -and
            ($Rule.FileSystemRights -band ([Security.AccessControl.FileSystemRights]::Write -bor
            [Security.AccessControl.FileSystemRights]::Delete -bor
            [Security.AccessControl.FileSystemRights]::DeleteSubdirectoriesAndFiles -bor
            [Security.AccessControl.FileSystemRights]::ChangePermissions -bor
            [Security.AccessControl.FileSystemRights]::TakeOwnership))) {throw "Untrusted writable ACL: $Path"}
    }
}
function Set-ServerKeyAcl([string]$Path,[switch]$Directory) {
    $Acl=if ($Directory) {[Security.AccessControl.DirectorySecurity]::new()} else {[Security.AccessControl.FileSecurity]::new()}
    $Acl.SetOwner([Security.Principal.SecurityIdentifier]::new('S-1-5-32-544'))
    $Acl.SetAccessRuleProtection($true,$false)
    foreach ($Sid in @('S-1-5-18','S-1-5-32-544')) {
        $Rule=if ($Directory) {
            [Security.AccessControl.FileSystemAccessRule]::new([Security.Principal.SecurityIdentifier]::new($Sid),'FullControl','ContainerInherit,ObjectInherit','None','Allow')
        } else {[Security.AccessControl.FileSystemAccessRule]::new([Security.Principal.SecurityIdentifier]::new($Sid),'FullControl','Allow')}
        $Acl.AddAccessRule($Rule)
    }
    Set-Acl -LiteralPath $Path -AclObject $Acl
}
function Test-ServerKeyAcl([string]$Path) {
    $Acl=Get-Acl -LiteralPath $Path
    $Rules=@($Acl.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier]))
    return ($Acl.AreAccessRulesProtected -and $Acl.GetOwner([Security.Principal.SecurityIdentifier]).Value -in @('S-1-5-18','S-1-5-32-544') -and
        $Rules.Count -eq 2 -and @($Rules | Where-Object {$_.AccessControlType -ne 'Allow' -or $_.IdentityReference.Value -notin @('S-1-5-18','S-1-5-32-544') -or $_.FileSystemRights -ne [Security.AccessControl.FileSystemRights]::FullControl}).Count -eq 0 -and
        @($Rules.IdentityReference.Value | Sort-Object -Unique).Count -eq 2)
}
function Read-ServerText([string]$Path) {
    $Bytes=[IO.File]::ReadAllBytes($Path)
    if ($Bytes -contains 0 -or ($Bytes.Length -ge 3 -and $Bytes[0] -eq 239 -and $Bytes[1] -eq 187 -and $Bytes[2] -eq 191)) {throw "Expected UTF-8 without BOM: $Path"}
    return [Text.UTF8Encoding]::new($false,$true).GetString($Bytes)
}
function Invoke-ServerNative([string]$Tool,[string[]]$Arguments) {
    $Output=& $Tool @Arguments 2>&1
    if ($LASTEXITCODE -ne 0) {throw "$Tool failed (exit $LASTEXITCODE): $($Output -join '; ')"}
    return @($Output | ForEach-Object {"$_"})
}
function Assert-ServerPublicKey([string]$Keygen,[string]$PublicKey) {
    $Output=$PublicKey | & $Keygen -lf - -E sha256 2>&1
    if ($LASTEXITCODE -ne 0 -or @($Output).Count -ne 1) {throw 'Invalid incoming Ed25519 public key.'}
}
function Get-ServerCandidate([string]$Original,[string]$Ip,[string]$WorkstationName) {
    $N=if ($Original.Contains("`r`n")) {"`r`n"} else {"`n"}
    $Desired=[ordered]@{Port='22';AddressFamily='inet';ListenAddress=$Ip;AuthenticationMethods='publickey';
        PubkeyAuthentication='yes';PasswordAuthentication='no';KbdInteractiveAuthentication='no';
        PermitEmptyPasswords='no';HostbasedAuthentication='no';GSSAPIAuthentication='no';
        AllowAgentForwarding='no';AllowTcpForwarding='no';X11Forwarding='no'}
    $Begin='# BEGIN CE WORKSTATION SSH';$End='# END CE WORKSTATION SSH'
    $Pattern='(?ms)^'+[regex]::Escape($Begin)+'\r?\n.*?^'+[regex]::Escape($End)+'(?:\r?\n)?'
    if (([regex]::Matches($Original,[regex]::Escape($Begin))).Count -gt 1 -or
        ([regex]::Matches($Original,[regex]::Escape($End))).Count -gt 1) {throw 'Duplicate managed server block.'}
    $Match=[regex]::Match($Original,$Pattern)
    if (($Original.Contains($Begin) -or $Original.Contains($End)) -and -not $Match.Success) {throw 'Incomplete managed server block.'}
    $Rest=if ($Match.Success) {$Original.Remove($Match.Index,$Match.Length)} else {$Original}
    $Legacy='# Managed by Enable-WorkstationSSHServer; edit deliberately, directives above this block win.'
    if ($Rest.Contains($Legacy)) {
        $Old=$Legacy+$N+"ListenAddress $Ip"+$N+'PasswordAuthentication no'+$N+'PubkeyAuthentication yes'+$N+'KbdInteractiveAuthentication no'
        if (([regex]::Matches($Rest,[regex]::Escape($Legacy))).Count -ne 1 -or -not $Rest.Contains($Old)) {throw "Edited legacy block for $WorkstationName; resolve it manually."}
        $Rest=$Rest.Replace($Old,'')
    }
    $Have=@{};$InMatch=$false
    foreach ($Line in ($Rest -split '\r?\n')) {
        $Clean=($Line -replace '\s+#.*$','').Trim()
        if (-not $Clean -or $Clean.StartsWith('#')) {continue}
        if ($Clean -notmatch '^([A-Za-z][A-Za-z0-9]*)(?:\s*=\s*|\s+)(.+)$') {throw "Unrecognized sshd directive: $Line"}
        $Key=$Matches[1];$Value=$Matches[2].Trim()
        if ($Key -ieq 'Include') {throw 'Resolve sshd Include manually; its policy is outside this transaction.'}
        if ($Key -ieq 'Match') {$InMatch=$true;continue}
        if ($Desired.Contains($Key)) {
            if ($InMatch) {throw "Conditional security directive is not admitted: $Line"}
            if ($Value -ine $Desired[$Key] -or $Have.ContainsKey($Key)) {throw "Conflicting/duplicate sshd directive: $Line"}
            $Have[$Key]=$true
        }
        # Neither aliases nor alternate authentication mechanisms may evade key-only policy.
        if ($Key -in @('ChallengeResponseAuthentication','KerberosAuthentication')) {throw "Resolve legacy authentication directive manually: $Line"}
    }
    $Lines=@($Begin)+@($Desired.Keys | Where-Object {-not $Have.ContainsKey($_)} | ForEach-Object {"$_ $($Desired[$_])"})+@($End)
    $Block=($Lines -join $N)+$N
    if ($Match.Success -and $Match.Value -cne $Block) {throw 'Managed server block differs; inspect it manually.'}
    return $Block+$Rest
}
function Assert-ServerEffective([string[]]$Lines,$Spec) {
    $Options=@{}
    foreach ($Line in $Lines) {
        if ($Line -match '^(\S+)\s+(.+)$') {
            $Key=$Matches[1].ToLowerInvariant()
            if (-not $Options.ContainsKey($Key)) {$Options[$Key]=@()}
            $Options[$Key]+=$Matches[2]
        }
    }
    $Expected=@{port='22';addressfamily='inet';authenticationmethods='publickey';pubkeyauthentication='yes';
        passwordauthentication='no';kbdinteractiveauthentication='no';permitemptypasswords='no';
        hostbasedauthentication='no';gssapiauthentication='no';allowagentforwarding='no';allowtcpforwarding='no';x11forwarding='no'}
    foreach ($Key in $Expected.Keys) {
        if (-not $Options.ContainsKey($Key) -or @($Options[$Key]).Count -ne 1 -or $Options[$Key][0] -cne $Expected[$Key]) {throw "Unsafe effective sshd $Key."}
    }
    if (@($Options['listenaddress']).Count -ne 1 -or $Options['listenaddress'][0] -cne ($Spec.VerifiedTailnetIp+':22')) {throw 'sshd must have exactly one tailnet listener.'}
    $Auth=$Options['authorizedkeysfile']
    $Path=$Spec.AuthorizedKeysPath.Replace('\','/').ToLowerInvariant()
    if (@($Auth).Count -ne 1 -or $Auth[0].Trim('"').Replace('\','/').Replace('__PROGRAMDATA__',$env:ProgramData.Replace('\','/')).ToLowerInvariant() -cne $Path) {throw 'Effective authorized keys file differs from the explicit administrator key path.'}
}
function Assert-ServerConfig([string]$File,$Spec,[string]$Sshd) {
    Invoke-ServerNative $Sshd @('-t','-f',$File) | Out-Null
    # Validate the admitted login context; textual rejection above covers conditional security overrides.
    $Context="user=$($Spec.WindowsUserName.ToLowerInvariant()),host=$($Spec.WorkstationName),addr=$($Spec.VerifiedSourceTailnetIp),laddr=$($Spec.VerifiedTailnetIp),lport=22"
    Assert-ServerEffective (Invoke-ServerNative $Sshd @('-T','-f',$File,'-C',$Context)) $Spec
}
function Test-ServerPort22($Ports) {
    foreach ($Port in @($Ports)) {
        if ($Port -eq 'Any' -or $Port -eq '22') {return $true}
        if ($Port -match '^(\d+)-(\d+)$' -and [int]$Matches[1] -le 22 -and [int]$Matches[2] -ge 22) {return $true}
        if ($Port -notmatch '^\d+(-\d+)?$') {throw "Cannot classify inbound TCP port filter: $Port"}
    }
    return $false
}
function Test-ServerFirewallProgram([string]$Program,[string]$Sshd) {
    if ($Program -ieq 'Any') {return $true}
    # Windows reserves System for kernel/system traffic, not the sshd executable.
    if ($Program -ieq 'System') {return $false}
    $Target=$Sshd.Replace('/','\')
    $Expanded=$Program.Replace('/','\')
    # Resolve only known Windows-root variables against the already validated system sshd.
    if ($Expanded -match '^(?i)%(SystemRoot|windir)%\\') {
        $Suffix='\System32\OpenSSH\sshd.exe'
        if (-not $Target.EndsWith($Suffix,[StringComparison]::OrdinalIgnoreCase)) {throw 'Cannot resolve firewall program against the trusted system sshd.'}
        $Root=$Target.Substring(0,$Target.Length-$Suffix.Length)
        $Expanded=$Root+$Expanded.Substring($Expanded.IndexOf('%',1)+1)
    }
    if ($Expanded -ieq $Target) {return $true}
    # Unknown variables, relative/short/device paths, wildcards and alternate lexical
    # spellings may still name sshd. Only an unambiguous different local path is unrelated.
    if ($Expanded -notmatch '^[A-Za-z]:\\' -or $Expanded.Substring(2) -match '[<>:"|?*%~\x00-\x1f]' -or
        $Expanded.Contains('${') -or @($Expanded.Substring(3).Split('\') | Where-Object { -not $_ -or $_ -match '[ .]$' }).Count) {
        throw "Cannot classify firewall program path safely: $Program"
    }
    return $false
}
function Test-ServerFirewallPackage([string]$Package,$Rule) {
    $FamilyName=''
    if ($null -ne $Rule) {
        $Family=$Rule.PSObject.Properties['PackageFamilyName']
        if ($null -ne $Family) {$FamilyName=[string]$Family.Value}
    }
    if ($FamilyName -and $FamilyName -ine 'Any') {
        if ($FamilyName -match '^[A-Za-z0-9][A-Za-z0-9.-]{2,49}_[0-9a-hjkmnp-tv-z]{13}$') {return $false}
        throw "Cannot classify firewall package family selector: $FamilyName"
    }
    if (-not $Package -or $Package -ieq 'Any') {return $true}
    # A specific Windows Store package SID cannot select the standard native sshd.
    if ($Package -match '^S-1-15-2-((?:0|[1-9][0-9]*)(?:-(?:0|[1-9][0-9]*)){6})$') {
        foreach ($Part in $Matches[1].Split('-')) {
            [uint32]$Number=0
            if (-not [uint32]::TryParse($Part,[ref]$Number)) {throw "Cannot classify firewall package selector: $Package"}
        }
        return $false
    }
    throw "Cannot classify firewall package selector: $Package"
}
function Test-ServerMulticastOnly($Addresses) {
    $Values=@($Addresses)
    if (-not $Values.Count) {return $false}
    foreach ($Value in $Values) {
        $Ip=$null
        # Recognize only canonical IPv4 multicast literals, never ranges/keywords.
        if (-not [Net.IPAddress]::TryParse([string]$Value,[ref]$Ip) -or
            $Ip.ToString() -cne [string]$Value -or
            $Ip.AddressFamily -ne [Net.Sockets.AddressFamily]::InterNetwork) {return $false}
        $First=$Ip.GetAddressBytes()[0]
        if ($First -lt 224 -or $First -gt 239) {return $false}
    }
    return $true
}
function Get-ServerOtherSources([string]$Source) {
    Assert-ServerIp $Source
    $Bytes=[Net.IPAddress]::Parse($Source).GetAddressBytes()
    [uint64]$Number=[uint64]$Bytes[0]*16777216+[uint64]$Bytes[1]*65536+[uint64]$Bytes[2]*256+$Bytes[3]
    $Before=(@(24,16,8,0 | ForEach-Object { (($Number-1) -shr $_) -band 255 }) -join '.')
    $After=(@(24,16,8,0 | ForEach-Object { (($Number+1) -shr $_) -band 255 }) -join '.')
    return @("0.0.0.0-$Before","$After-255.255.255.255")
}
function Assert-ServerDynamicTransport($Port) {
    # DynamicTarget is the cmdlet parameter/alias; DynamicTransport is the CIM property.
    # Admit only native integral/enum scalars or their string representation, before conversion.
    $Transport=$Port.DynamicTransport
    $Kind=if ($null -eq $Transport) {[TypeCode]::Empty} else {[Type]::GetTypeCode($Transport.GetType())}
    if ($Kind -notin @([TypeCode]::String,[TypeCode]::Byte,[TypeCode]::SByte,[TypeCode]::Int16,[TypeCode]::UInt16,
            [TypeCode]::Int32,[TypeCode]::UInt32,[TypeCode]::Int64,[TypeCode]::UInt64) -or
        "$Transport" -notin @('Any','0')) {
        throw 'Owned SSH firewall rule requires scalar unrestricted DynamicTransport (Any/0).'
    }
}
function Assert-ServerPeerBlock($Rule,$Spec) {
    $Port=$Rule | Get-NetFirewallPortFilter;$Address=$Rule | Get-NetFirewallAddressFilter
    Assert-ServerDynamicTransport $Port
    $App=$Rule | Get-NetFirewallApplicationFilter;$Service=$Rule | Get-NetFirewallServiceFilter
    $Security=$Rule | Get-NetFirewallSecurityFilter
    $Interface=$Rule | Get-NetFirewallInterfaceFilter;$Type=$Rule | Get-NetFirewallInterfaceTypeFilter
    $Expected=@(Get-ServerOtherSources $Spec.VerifiedSourceTailnetIp | Sort-Object)
    if ($Rule.Enabled -ne 'True' -or $Rule.Direction -ne 'Inbound' -or $Rule.Action -ne 'Block' -or
        "$($Rule.Profile)" -ne 'Any' -or "$($Rule.EdgeTraversalPolicy)" -ne 'Block' -or
        "$($Port.Protocol)" -notin @('TCP','6') -or @($Port.LocalPort).Count -ne 1 -or "$($Port.LocalPort)" -ne '22' -or
        "$($Port.RemotePort)" -ne 'Any' -or @($Address.LocalAddress).Count -ne 1 -or "$($Address.LocalAddress)" -ne $Spec.VerifiedTailnetIp -or
        @($Address.RemoteAddress).Count -ne 2 -or ((@($Address.RemoteAddress | Sort-Object) -join '|') -cne ($Expected -join '|')) -or
        $App.Program -ne 'Any' -or $Service.Service -ne 'Any' -or -not (Test-ServerFirewallPackage $App.Package $Rule) -or
        "$($Security.OverrideBlockRules)" -cne 'False' -or "$($Security.Authentication)" -notin @('NotRequired','0') -or
        "$($Security.Encryption)" -notin @('NotRequired','0') -or
        @($Interface.InterfaceAlias).Count -ne 1 -or "$($Interface.InterfaceAlias)" -ne 'Any' -or "$($Type.InterfaceType)" -ne 'Any') {
        throw 'Managed SSH source block differs from the exact IPv4 source complement and TCP/22 scope.'
    }
    foreach ($Name in @('Owner','PolicyAppId','Platforms')) {
        $Property=$Rule.PSObject.Properties[$Name]
        if ($null -ne $Property -and $Property.Value) {throw 'Managed SSH source block has an extra owner/application/platform constraint.'}
    }
    foreach ($Filter in @($Port,$Address,$App,$Service,$Security,$Interface,$Type)) {
        $Property=$Filter.PSObject.Properties['IsNegated']
        if ($null -ne $Property -and $null -ne $Property.Value -and "$($Property.Value)" -cne 'False') {
            throw 'Managed SSH source block has a negated or unknown filter.'
        }
    }
    # These are the native MSFT_NetFirewallSecurityFilter CIM properties.
    foreach ($Name in @('LocalUsers','RemoteUsers','RemoteMachines')) {
        $Property=$Security.CimInstanceProperties[$Name]
        if ($null -eq $Property -or ($Property.Value -and $Property.Value -ne 'Any')) {
            throw 'Managed SSH source block has an unknown or restricted security principal filter.'
        }
    }
}
function Get-ServerFirewall($Spec,[string]$Sshd) {
    $Profiles=@(Get-NetFirewallProfile -PolicyStore ActiveStore)
    if ($Profiles.Count -ne 3) {throw 'Require all three effective Windows firewall profiles.'}
    foreach ($Profile in $Profiles) {
        if ($Profile.Enabled -ne 'True' -or $Profile.DefaultInboundAction -ne 'Block' -or
            $Profile.AllowInboundRules -eq 'False' -or $Profile.AllowLocalFirewallRules -eq 'False') {
            throw 'Every effective Windows firewall profile must be enabled, inbound-blocking, and admit local inbound rules.'
        }
    }
    $Managed=@();$PeerBlock=@();$Disable=@();$Conflicts=@();$CoveredAllows=@()
    foreach ($Rule in @(Get-NetFirewallRule -PolicyStore ActiveStore)) {
        if ($Rule.Name -eq 'CE-Workstation-SSH') {$Managed+=,$Rule;continue}
        if ($Rule.Name -eq 'CE-Workstation-SSH-Other-Sources') {$PeerBlock+=,$Rule;continue}
        if ($Rule.Enabled -ne 'True' -or $Rule.Direction -ne 'Inbound' -or $Rule.Action -ne 'Allow') {continue}
        $Port=$Rule | Get-NetFirewallPortFilter
        if ($Port.Protocol -notin @('TCP','6','Any','256')) {continue}
        $App=$Rule | Get-NetFirewallApplicationFilter
        $Service=$Rule | Get-NetFirewallServiceFilter
        if ($Service.Service -notin @('Any','sshd')) {continue}
        # Exclude the known System application before its unrelated port keywords.
        if ($App.Program -ieq 'System') {continue}
        if (-not (Test-ServerFirewallPackage $App.Package $Rule)) {continue}
        try {$Port22=Test-ServerPort22 $Port.LocalPort}
        catch {
            # An unknown port keyword cannot matter for a proven different executable.
            # Keep numeric unrelated ports independent of ambiguous program paths.
            if (Test-ServerFirewallProgram $App.Program $Sshd) {throw}
            continue
        }
        if (-not $Port22) {continue}
        if (-not (Test-ServerFirewallProgram $App.Program $Sshd)) {continue}
        $Address=$Rule | Get-NetFirewallAddressFilter
        # TCP discards multicast sources (RFC 9293 3.9.2.3; RFC 1112 7.2).
        if (Test-ServerMulticastOnly $Address.RemoteAddress) {continue}
        if ($Rule.Name -eq 'OpenSSH-Server-In-TCP' -or $Rule.DisplayName -eq "CE $($Spec.WorkstationName) sshd (tailnet only)") {$Disable+=,$Rule}
        else {
            # Explicit blocks override ordinary allows, but not authenticated bypass rules.
            $Security=$Rule | Get-NetFirewallSecurityFilter
            if ("$($Security.OverrideBlockRules)" -cne 'False') {$Conflicts+=,$Rule.Name}
            else {$CoveredAllows+=,$Rule}
        }
    }
    if ($Conflicts.Count) {throw "Unrelated inbound bypass rules can admit sshd TCP/22: $($Conflicts -join ', '); resolve manually."}
    if ($Managed.Count -gt 1 -or $PeerBlock.Count -gt 1) {throw 'Duplicate managed firewall rules.'}
    if ($Managed.Count) {Assert-ServerFirewallRule $Managed[0] $Spec $Sshd}
    if ($PeerBlock.Count) {Assert-ServerPeerBlock $PeerBlock[0] $Spec}
    return @{Managed=$Managed;PeerBlock=$PeerBlock;Disable=$Disable;CoveredAllows=$CoveredAllows}
}
function Assert-ServerFirewallRule($Rule,$Spec,[string]$Sshd) {
    $Port=$Rule | Get-NetFirewallPortFilter;$Address=$Rule | Get-NetFirewallAddressFilter
    Assert-ServerDynamicTransport $Port
    $App=$Rule | Get-NetFirewallApplicationFilter;$Service=$Rule | Get-NetFirewallServiceFilter
    if ($Rule.Enabled -ne 'True' -or $Rule.Direction -ne 'Inbound' -or $Rule.Action -ne 'Allow' -or
        "$($Rule.Profile)" -ne 'Any' -or "$($Rule.EdgeTraversalPolicy)" -ne 'Block' -or
        "$($Port.Protocol)" -notin @('TCP','6') -or @($Port.LocalPort).Count -ne 1 -or "$($Port.LocalPort)" -ne '22' -or
        "$($Port.RemotePort)" -ne 'Any' -or @($Address.LocalAddress).Count -ne 1 -or "$($Address.LocalAddress)" -ne $Spec.VerifiedTailnetIp -or
        @($Address.RemoteAddress).Count -ne 1 -or "$($Address.RemoteAddress)" -ne $Spec.VerifiedSourceTailnetIp -or
        $App.Program -eq 'Any' -or -not (Test-ServerFirewallProgram $App.Program $Sshd) -or
        $Service.Service -ne 'sshd' -or -not (Test-ServerFirewallPackage $App.Package $Rule)) {throw 'Managed firewall rule differs from the exact local/source/program/service scope.'}
}
function Assert-ServerListeners($Spec) {
    $Service=Get-CimInstance Win32_Service -Filter "Name='sshd'"
    $Listeners=@(Get-NetTCPConnection -LocalPort 22 -State Listen -ErrorAction SilentlyContinue)
    if ($Service.State -ne 'Running' -or $Service.ProcessId -le 0 -or $Listeners.Count -ne 1 -or
        $Listeners[0].LocalAddress -cne $Spec.VerifiedTailnetIp -or $Listeners[0].OwningProcess -ne $Service.ProcessId) {
        throw 'TCP/22 must belong exclusively to sshd at the verified tailnet IPv4; wildcard/foreign/absent listeners refuse acceptance.'
    }
}
function Initialize-ServerRecovery {
    if ('CE.WorkstationRecovery' -as [type]) {return}
    # SCM's native API preserves arbitrary existing recovery actions for exact rollback.
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
namespace CE {
 public class RecoveryState { public uint Reset; public string Reboot; public string Command; public int[] Types; public int[] Delays; public bool NonCrash; }
 public static class WorkstationRecovery {
  [StructLayout(LayoutKind.Sequential)] struct Actions { public uint Reset; public IntPtr Reboot,Command; public uint Count; public IntPtr Items; }
  [DllImport("advapi32.dll",CharSet=CharSet.Unicode,SetLastError=true)] static extern IntPtr OpenSCManager(string machine,string db,uint access);
  [DllImport("advapi32.dll",CharSet=CharSet.Unicode,SetLastError=true)] static extern IntPtr OpenService(IntPtr scm,string name,uint access);
  [DllImport("advapi32.dll",CharSet=CharSet.Unicode,SetLastError=true)] static extern bool QueryServiceConfig2(IntPtr svc,uint level,IntPtr buffer,uint size,out uint needed);
  [DllImport("advapi32.dll",CharSet=CharSet.Unicode,SetLastError=true)] static extern bool ChangeServiceConfig2(IntPtr svc,uint level,IntPtr buffer);
  [DllImport("advapi32.dll")] static extern bool CloseServiceHandle(IntPtr h);
  static void Check(bool ok) { if(!ok) throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error()); }
  public static RecoveryState Read() {
   IntPtr scm=OpenSCManager(null,null,1),svc=IntPtr.Zero,p=IntPtr.Zero;
   try { Check(scm!=IntPtr.Zero); svc=OpenService(scm,"sshd",1); Check(svc!=IntPtr.Zero);
    uint needed; QueryServiceConfig2(svc,2,IntPtr.Zero,0,out needed); p=Marshal.AllocHGlobal((int)needed); Check(QueryServiceConfig2(svc,2,p,needed,out needed));
    Actions a=Marshal.PtrToStructure<Actions>(p); var s=new RecoveryState { Reset=a.Reset,Reboot=Marshal.PtrToStringUni(a.Reboot),Command=Marshal.PtrToStringUni(a.Command),Types=new int[a.Count],Delays=new int[a.Count] };
    for(int i=0;i<a.Count;i++){ s.Types[i]=Marshal.ReadInt32(a.Items,i*8);s.Delays[i]=Marshal.ReadInt32(a.Items,i*8+4); }
    Marshal.FreeHGlobal(p);p=Marshal.AllocHGlobal(4);Check(QueryServiceConfig2(svc,4,p,4,out needed));s.NonCrash=Marshal.ReadInt32(p)!=0;return s;
   } finally {if(p!=IntPtr.Zero)Marshal.FreeHGlobal(p);if(svc!=IntPtr.Zero)CloseServiceHandle(svc);if(scm!=IntPtr.Zero)CloseServiceHandle(scm);}
  }
  public static void Write(RecoveryState s) {
   IntPtr scm=OpenSCManager(null,null,1),svc=IntPtr.Zero,p=IntPtr.Zero,items=IntPtr.Zero,reboot=IntPtr.Zero,command=IntPtr.Zero;
   try {Check(scm!=IntPtr.Zero);svc=OpenService(scm,"sshd",2|16|32);Check(svc!=IntPtr.Zero);
    items=Marshal.AllocHGlobal(Math.Max(1,s.Types.Length*8));for(int i=0;i<s.Types.Length;i++){Marshal.WriteInt32(items,i*8,s.Types[i]);Marshal.WriteInt32(items,i*8+4,s.Delays[i]);}
    reboot=Marshal.StringToHGlobalUni(s.Reboot??"");command=Marshal.StringToHGlobalUni(s.Command??"");
    var a=new Actions{Reset=s.Reset,Reboot=reboot,Command=command,Count=(uint)s.Types.Length,Items=items};p=Marshal.AllocHGlobal(Marshal.SizeOf<Actions>());Marshal.StructureToPtr(a,p,false);Check(ChangeServiceConfig2(svc,2,p));
    Marshal.FreeHGlobal(p);p=Marshal.AllocHGlobal(4);Marshal.WriteInt32(p,s.NonCrash?1:0);Check(ChangeServiceConfig2(svc,4,p));
   } finally {foreach(var ptr in new[]{p,items,reboot,command})if(ptr!=IntPtr.Zero)Marshal.FreeHGlobal(ptr);if(svc!=IntPtr.Zero)CloseServiceHandle(svc);if(scm!=IntPtr.Zero)CloseServiceHandle(scm);}
  }
 }
}
'@
}
function Get-ServerRecovery {Initialize-ServerRecovery;return [CE.WorkstationRecovery]::Read()}
function Set-ServerRecovery($State) {Initialize-ServerRecovery;[CE.WorkstationRecovery]::Write($State)}
function Test-ServerRecovery($State) {
    return ($State.Reset -eq 86400 -and $State.NonCrash -and "$($State.Types -join ',')" -eq '1,1,1,0' -and
        "$($State.Delays -join ',')" -eq '15000,30000,60000,0' -and -not $State.Command -and -not $State.Reboot)
}
function Test-ServerSameRecovery($Before,$After) {
    foreach ($Property in @('Reset','Reboot','Command','NonCrash')) {
        if ("$($Before.$Property)" -cne "$($After.$Property)") {return $false}
    }
    return (($Before.Types -join ',') -ceq ($After.Types -join ',') -and ($Before.Delays -join ',') -ceq ($After.Delays -join ','))
}
function Test-ServerHasKey([string]$Keys,[string]$Identity) {
    foreach ($Line in ($Keys -split '\r?\n')) {
        $Clean=$Line.Trim()
        if ($Clean.StartsWith('#')) {continue}
        # One optional authorized_keys options field, allowing quoted spaces/escaped quotes.
        if ($Clean -match ('^(?:(?:[^\s"\r\n]|"(?:[^"\\]|\\.)*")+\s+)?ssh-ed25519 '+[regex]::Escape($Identity)+'(?:\s|$)')) {return $true}
    }
    return $false
}
function Save-ServerJournal([string]$Directory,$Journal) {
    [IO.File]::WriteAllText((Join-Path $Directory 'journal.json'),($Journal | ConvertTo-Json -Depth 8),[Text.UTF8Encoding]::new($false))
}
function Assert-ServerIdentity($Spec) {
    $Principal=[Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
    if (-not $Principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {throw 'Run in elevated PowerShell.'}
    if ($Spec.WorkstationName -ine [Environment]::MachineName -or $Spec.WorkstationName -notmatch '^[A-Za-z0-9][A-Za-z0-9-]*$' -or
        $Spec.WindowsUserName -notmatch '^[A-Za-z0-9][A-Za-z0-9_.-]*$') {throw 'Explicit workstation/local user is invalid or does not match this machine.'}
    $User=Get-LocalUser -Name $Spec.WindowsUserName
    if (-not $User.Enabled -or $User.SID.Value -notin @(Get-LocalGroupMember -SID 'S-1-5-32-544' | ForEach-Object {$_.SID.Value})) {throw 'The explicit user must be an enabled local administrator; no group membership is changed.'}
}
function Invoke-WorkstationSSHServer($Spec,[bool]$Apply) {
    Assert-ServerIdentity $Spec
    Assert-ServerIp $Spec.VerifiedTailnetIp;Assert-ServerIp $Spec.VerifiedSourceTailnetIp
    if ($Spec.VerifiedTailnetIp -eq $Spec.VerifiedSourceTailnetIp) {throw 'Source and workstation addresses must differ.'}
    if ($Spec.PublicKey -notmatch '^ssh-ed25519 [A-Za-z0-9+/]+={0,2}( [^\r\n]+)?$') {throw 'PublicKey must be one Ed25519 public key line.'}
    $Sshd=Join-Path $env:SystemRoot 'System32\OpenSSH\sshd.exe'
    $Keygen=Join-Path $env:SystemRoot 'System32\OpenSSH\ssh-keygen.exe'
    $Sc=Join-Path $env:SystemRoot 'System32\sc.exe'
    $ExpectedConfig=Join-Path $env:ProgramData 'ssh\sshd_config'
    $ExpectedKeys=Join-Path $env:ProgramData 'ssh\administrators_authorized_keys'
    if ($Spec.SshdConfigPath -ine $ExpectedConfig -or $Spec.AuthorizedKeysPath -ine $ExpectedKeys) {throw 'Supply the actual Windows default sshd config and administrator key paths; alternate service/config routes require manual review.'}
    foreach ($Path in @($Sshd,$Keygen,$Sc)) {Assert-ServerPath $Path -SystemTool}
    Assert-ServerPath $Spec.SshdConfigPath
    Assert-ServerPublicKey $Keygen $Spec.PublicKey
    Assert-ServerPath $Spec.AuthorizedKeysPath -Missing
    Assert-ServerAcl (Split-Path -Parent $Spec.SshdConfigPath);Assert-ServerAcl $Spec.SshdConfigPath
    if (Test-Path -LiteralPath $Spec.AuthorizedKeysPath) {Assert-ServerAcl $Spec.AuthorizedKeysPath}
    $Ts=Get-Command tailscale -CommandType Application -ErrorAction Stop
    Assert-ServerPath $Ts.Source -SystemTool
    $TsRaw=@(Invoke-ServerNative $Ts.Source @('ip','-4'))
    if ($TsRaw.Count -ne 1 -or $TsRaw[0].Trim() -cne $Spec.VerifiedTailnetIp) {throw 'Verified address differs from this live Tailscale node.'}
    $TailService=Get-CimInstance Win32_Service -Filter "Name='Tailscale'"
    if ($TailService.State -ne 'Running' -or $TailService.StartMode -ne 'Auto') {throw 'Tailscale must already be running with automatic startup.'}
    $Service=Get-CimInstance Win32_Service -Filter "Name='sshd'"
    # Reject a service wrapper, alternate -f config or injected arguments.
    if ($Service.PathName.Trim('"') -ine $Sshd -or $Service.StartName -notin @('LocalSystem','NT AUTHORITY\SYSTEM')) {throw 'sshd must use the standard executable/default config as LocalSystem.'}
    $Original=Read-ServerText $Spec.SshdConfigPath
    $Proposed=Get-ServerCandidate $Original $Spec.VerifiedTailnetIp $Spec.WorkstationName
    $HadKeys=Test-Path -LiteralPath $Spec.AuthorizedKeysPath
    $Keys=if ($HadKeys) {Read-ServerText $Spec.AuthorizedKeysPath} else {''}
    $Identity=($Spec.PublicKey -split ' ')[1]
    $HaveKey=Test-ServerHasKey $Keys $Identity
    $ProposedKeys=if ($HaveKey) {$Keys} else {$Keys+$(if ($Keys -and -not $Keys.EndsWith("`n")) {"`r`n"} else {''})+$Spec.PublicKey+"`r`n"}
    $Firewall=Get-ServerFirewall $Spec $Sshd
    $Dependencies=@((Get-Service sshd).ServicesDependedOn | ForEach-Object Name)
    $DesiredDependencies=@(@($Dependencies)+@('Tailscale') | Sort-Object -Unique)
    $Registry=Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Services\sshd'
    if ($Registry.Start -notin @(2,3,4)) {throw 'sshd has an unsupported startup mode; resolve it before planning a transaction.'}
    $Recovery=Get-ServerRecovery
    if ($Recovery.Command -or $Recovery.Reboot -or @($Recovery.Types | Where-Object {$_ -notin @(0,1)}).Count) {throw 'Custom reboot/command recovery policy needs manual review; it is not overwritten.'}
    $DesiredRecovery=[CE.RecoveryState]::new();$DesiredRecovery.Reset=86400;$DesiredRecovery.NonCrash=$true
    # SCM repeats its last action, so an explicit final NONE bounds the retries.
    $DesiredRecovery.Types=@(1,1,1,0);$DesiredRecovery.Delays=@(15000,30000,60000,0)
    Write-Host "PLAN: $($Spec.WorkstationName)/$($Spec.WindowsUserName), sshd at $($Spec.VerifiedTailnetIp):22 from $($Spec.VerifiedSourceTailnetIp) only; preserve existing keys and dependencies."
    Write-Host "PLAN firewall: exact dev allow and TCP/22 source block $((Get-ServerOtherSources $Spec.VerifiedSourceTailnetIp) -join ', '); preserve $($Firewall.CoveredAllows.Count) ordinary foreign allows."
    if (-not $Apply) {return}
    $Transaction=Join-Path (Split-Path -Parent $Spec.SshdConfigPath) ('.ce-ssh-transaction-'+[guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $Transaction | Out-Null
    Set-ServerKeyAcl $Transaction -Directory
    $Journal=[ordered]@{workstation=$Spec.WorkstationName;user=$Spec.WindowsUserName;verifiedTailnetIp=$Spec.VerifiedTailnetIp;verifiedSourceTailnetIp=$Spec.VerifiedSourceTailnetIp;configPath=$Spec.SshdConfigPath;authorizedKeysPath=$Spec.AuthorizedKeysPath;phase='preflight';rollback='not-needed';failures=@();dependencies=$Dependencies;start=$Registry.Start;delayed=$Registry.DelayedAutoStart;recovery=$Recovery}
    $Candidate=Join-Path $Transaction 'sshd_config.candidate'
    $KeyCandidate=Join-Path $Transaction 'authorized_keys.candidate'
    $ConfigAcl=Get-Acl -LiteralPath $Spec.SshdConfigPath
    $KeyAcl=if ($HadKeys) {Get-Acl -LiteralPath $Spec.AuthorizedKeysPath} else {$null}
    $Changed=$false;$NewRule=$false;$NewPeerBlock=$false;$Disabled=@();$Success=$false
    try {
        [IO.File]::WriteAllText($Candidate,$Proposed,[Text.UTF8Encoding]::new($false))
        [IO.File]::WriteAllText($KeyCandidate,$ProposedKeys,[Text.UTF8Encoding]::new($false))
        Set-ServerKeyAcl $KeyCandidate
        Save-ServerJournal $Transaction $Journal
        [IO.File]::Copy($Candidate,(Join-Path $Transaction 'sshd_config.proposed'))
        [IO.File]::Copy($KeyCandidate,(Join-Path $Transaction 'authorized_keys.proposed'))
        Assert-ServerConfig $Candidate $Spec $Sshd
        Invoke-ServerNative $Keygen @('-lf',$KeyCandidate,'-E','sha256') | Out-Null
        if ($Original -ceq $Proposed -and $Keys -ceq $ProposedKeys -and $HadKeys -and (Test-ServerKeyAcl $Spec.AuthorizedKeysPath) -and
            $Firewall.Managed.Count -eq 1 -and $Firewall.PeerBlock.Count -eq 1 -and $Firewall.Disable.Count -eq 0 -and $Dependencies -contains 'Tailscale' -and
            $Registry.Start -eq 2 -and $Registry.DelayedAutoStart -eq 1 -and (Test-ServerRecovery $Recovery)) {
            Assert-ServerListeners $Spec;$Success=$true;Write-Host 'Unchanged; effective policy, firewall and listener verified.';return
        }
        # Persist rollback material before the first live change. It contains no private keys.
        [IO.File]::WriteAllBytes((Join-Path $Transaction 'sshd_config.original'),[IO.File]::ReadAllBytes($Spec.SshdConfigPath))
        $Journal.configAcl=$ConfigAcl.Sddl;$Journal.hadKeys=$HadKeys;$Journal.keyAcl=if ($HadKeys) {$KeyAcl.Sddl} else {$null}
        if ($HadKeys) {[IO.File]::WriteAllBytes((Join-Path $Transaction 'authorized_keys.original'),[IO.File]::ReadAllBytes($Spec.AuthorizedKeysPath))}
        $Journal.disabledRules=@($Firewall.Disable | ForEach-Object Name);$Journal.hadManagedRule=($Firewall.Managed.Count -eq 1);$Journal.hadPeerBlock=($Firewall.PeerBlock.Count -eq 1);$Journal.wasRunning=($Service.State -eq 'Running')
        $Journal.phase='apply';Save-ServerJournal $Transaction $Journal
        foreach ($Path in @($Spec.SshdConfigPath,$Spec.AuthorizedKeysPath)) {Assert-ServerPath $Path -Missing}
        if ((Read-ServerText $Spec.SshdConfigPath) -cne $Original -or ($HadKeys -and (Read-ServerText $Spec.AuthorizedKeysPath) -cne $Keys) -or
            (-not $HadKeys -and (Test-Path -LiteralPath $Spec.AuthorizedKeysPath))) {throw 'SSH files changed during planning.'}
        $Changed=$true
        if (-not $Firewall.PeerBlock.Count) {
            # Protect the exclusive SSH port before installing/restarting its new policy.
            $NewPeerBlock=$true
            New-NetFirewallRule -Name 'CE-Workstation-SSH-Other-Sources' -DisplayName "CE $($Spec.WorkstationName) SSH other sources" -Direction Inbound -Enabled True -Profile Any -Action Block -EdgeTraversalPolicy Block -Protocol TCP -DynamicTarget Any -LocalPort 22 -RemotePort Any -LocalAddress $Spec.VerifiedTailnetIp -RemoteAddress (Get-ServerOtherSources $Spec.VerifiedSourceTailnetIp) -Program Any -Service Any | Out-Null
        }
        [IO.File]::Replace($Candidate,$Spec.SshdConfigPath,[NullString]::Value)
        if ($HadKeys) {[IO.File]::Replace($KeyCandidate,$Spec.AuthorizedKeysPath,[NullString]::Value)} else {[IO.File]::Move($KeyCandidate,$Spec.AuthorizedKeysPath)}
        Set-ServerKeyAcl $Spec.AuthorizedKeysPath
        foreach ($Rule in $Firewall.Disable) {$Disabled+=,$Rule;Disable-NetFirewallRule -Name $Rule.Name | Out-Null}
        if (-not $Firewall.Managed.Count) {
            # Record intent before the create so a partially applied failure is also removed.
            $NewRule=$true
            New-NetFirewallRule -Name 'CE-Workstation-SSH' -DisplayName "CE $($Spec.WorkstationName) sshd (tailnet only)" -Direction Inbound -Enabled True -Profile Any -Action Allow -EdgeTraversalPolicy Block -Protocol TCP -DynamicTarget Any -LocalPort 22 -RemotePort Any -LocalAddress $Spec.VerifiedTailnetIp -RemoteAddress $Spec.VerifiedSourceTailnetIp -Program $Sshd -Service sshd | Out-Null
        }
        Invoke-ServerNative $Sc @('config','sshd','depend=',($DesiredDependencies -join '/'),'start=','delayed-auto') | Out-Null
        Set-ServerRecovery $DesiredRecovery
        $Journal.phase='verify';Save-ServerJournal $Transaction $Journal
        Assert-ServerConfig $Spec.SshdConfigPath $Spec $Sshd
        if (-not (Test-ServerKeyAcl $Spec.AuthorizedKeysPath)) {throw 'Administrator key ACL verification failed.'}
        $BeforeStartFirewall=Get-ServerFirewall $Spec $Sshd
        if ($BeforeStartFirewall.Managed.Count -ne 1 -or $BeforeStartFirewall.PeerBlock.Count -ne 1 -or $BeforeStartFirewall.Disable.Count) {throw 'Effective source allow/block pair is required before starting sshd.'}
        Restart-Service sshd
        (Get-Service sshd).WaitForStatus('Running',[TimeSpan]::FromSeconds(30))
        Assert-ServerListeners $Spec
        $EffectiveFirewall=Get-ServerFirewall $Spec $Sshd
        if ($EffectiveFirewall.Managed.Count -ne 1 -or $EffectiveFirewall.PeerBlock.Count -ne 1 -or $EffectiveFirewall.Disable.Count) {throw 'Effective firewall is not the exact admitted allow/block scope.'}
        $AfterDependencies=@((Get-Service sshd).ServicesDependedOn | ForEach-Object Name | Sort-Object -Unique)
        $AfterRegistry=Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Services\sshd'
        if (($AfterDependencies -join '/') -ine ($DesiredDependencies -join '/') -or $AfterRegistry.Start -ne 2 -or $AfterRegistry.DelayedAutoStart -ne 1 -or -not (Test-ServerRecovery (Get-ServerRecovery))) {throw 'Startup/dependency/recovery verification failed.'}
        $Success=$true;Write-Host 'Applied; key-only effective policy, exclusive tailnet listener and exact source firewall verified. Native login and post-reboot tests remain required.'
    } catch {
        $Failure=$_;$Journal.failures+=,"$Failure";$Journal.phase='failed'
        if ($Changed) {
            $RollbackErrors=@()
            # Stop the new policy first. Every restoration is attempted even if another fails.
            try {Stop-Service sshd -ErrorAction Stop} catch {$RollbackErrors+=,"stop: $_"}
            foreach ($Restore in @(
                {Assert-ServerPath $Spec.SshdConfigPath;[IO.File]::Copy((Join-Path $Transaction 'sshd_config.original'),$Spec.SshdConfigPath,$true);Set-Acl -LiteralPath $Spec.SshdConfigPath -AclObject $ConfigAcl},
                {Assert-ServerPath $Spec.AuthorizedKeysPath -Missing;if ($HadKeys) {[IO.File]::Copy((Join-Path $Transaction 'authorized_keys.original'),$Spec.AuthorizedKeysPath,$true);Set-Acl -LiteralPath $Spec.AuthorizedKeysPath -AclObject $KeyAcl} elseif (Test-Path -LiteralPath $Spec.AuthorizedKeysPath) {Remove-Item -LiteralPath $Spec.AuthorizedKeysPath -Force}},
                {if ($NewRule -and (Get-NetFirewallRule -Name 'CE-Workstation-SSH' -ErrorAction SilentlyContinue)) {Remove-NetFirewallRule -Name 'CE-Workstation-SSH'}},
                {if ($NewPeerBlock -and (Get-NetFirewallRule -Name 'CE-Workstation-SSH-Other-Sources' -ErrorAction SilentlyContinue)) {Remove-NetFirewallRule -Name 'CE-Workstation-SSH-Other-Sources'}},
                {foreach ($Rule in $Disabled) {Enable-NetFirewallRule -Name $Rule.Name | Out-Null}},
                {Invoke-ServerNative $Sc @('config','sshd','depend=',$(if ($Dependencies.Count) {$Dependencies -join '/'} else {'/'}),'start=',$(switch ($Registry.Start) {2 {if ($Registry.DelayedAutoStart -eq 1) {'delayed-auto'} else {'auto'}} 3 {'demand'} 4 {'disabled'} default {throw 'Unrestorable sshd startup mode.'}})) | Out-Null},
                {Set-ServerRecovery $Recovery}
            )) {try {& $Restore} catch {$RollbackErrors+=,"$_"}}
            if ($Service.State -eq 'Running') {try {Start-Service sshd} catch {$RollbackErrors+=,"restart original: $_"}}
            try {
                if ((Read-ServerText $Spec.SshdConfigPath) -cne $Original -or
                    ($HadKeys -and (Read-ServerText $Spec.AuthorizedKeysPath) -cne $Keys) -or
                    (-not $HadKeys -and (Test-Path -LiteralPath $Spec.AuthorizedKeysPath))) {throw 'Restored files differ.'}
                if ((Get-Acl -LiteralPath $Spec.SshdConfigPath).Sddl -cne $ConfigAcl.Sddl -or
                    ($HadKeys -and (Get-Acl -LiteralPath $Spec.AuthorizedKeysPath).Sddl -cne $KeyAcl.Sddl)) {throw 'Restored ACLs differ.'}
                $RestoredDependencies=@((Get-Service sshd).ServicesDependedOn | ForEach-Object Name | Sort-Object -Unique)
                $RestoredRegistry=Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Services\sshd'
                if (($RestoredDependencies -join '/') -ine (($Dependencies | Sort-Object -Unique) -join '/') -or
                    $RestoredRegistry.Start -ne $Registry.Start -or ($Registry.Start -eq 2 -and [bool]$RestoredRegistry.DelayedAutoStart -ne [bool]$Registry.DelayedAutoStart) -or
                    -not (Test-ServerSameRecovery $Recovery (Get-ServerRecovery))) {throw 'Restored startup/recovery differs.'}
                foreach ($Rule in $Disabled) {if ((Get-NetFirewallRule -Name $Rule.Name).Enabled -ne 'True') {throw 'Restored firewall rule is not enabled.'}}
                if ($NewRule -and (Get-NetFirewallRule -Name 'CE-Workstation-SSH' -ErrorAction SilentlyContinue)) {throw 'New firewall rule remains.'}
                if ($NewPeerBlock -and (Get-NetFirewallRule -Name 'CE-Workstation-SSH-Other-Sources' -ErrorAction SilentlyContinue)) {throw 'New source block remains.'}
                if ($Service.State -eq 'Running') {(Get-Service sshd).WaitForStatus('Running',[TimeSpan]::FromSeconds(30))}
                if ((Get-CimInstance Win32_Service -Filter "Name='sshd'").State -ne $Service.State) {throw 'Restored service state differs.'}
            } catch {$RollbackErrors+=,"rollback verification: $_"}
            $Journal.rollback=if ($RollbackErrors.Count) {'failed'} else {'restored'};$Journal.failures+=$RollbackErrors
        }
        Save-ServerJournal $Transaction $Journal
        throw "SSH transaction failed; rollback=$($Journal.rollback); inspect $Transaction before retry: $Failure"
    } finally {
        if ($Success) {Remove-Item -LiteralPath $Transaction -Recurse -Force}
    }
}

Invoke-WorkstationSSHServer $PSBoundParameters ([bool]$Apply)
