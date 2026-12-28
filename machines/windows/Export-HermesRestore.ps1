#requires -Version 7.2
<# Export one preserved OM Hermes revision for `restore --import` on the server (#62 §0.7).
   Your recovery identity stays here: each encrypted component is decrypted with it in memory and
   re-encrypted at once to the transport recipient dev printed (restore --import-prepare). Nothing
   decrypted is written to disk. EXPORT.json records every file's SHA-256; its own SHA-256 is printed
   for you to compare with what dev prints. Plan by default; -Apply exports. #>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Revision,
    [Parameter(Mandatory)][string]$Recipient,
    [Parameter(Mandatory)][string]$Identity,
    [Parameter(Mandatory)][string]$Out,
    [Parameter(Mandatory)][string]$Repository,
    [string]$Url='',
    [switch]$Apply
)
$ErrorActionPreference='Stop'
if ($Revision -notmatch '^[0-9a-f]{40}$') {throw 'Revision must be the full 40-character commit id dev printed.'}
if ($Recipient -cnotmatch '^age1[02-9ac-hj-np-z]{58}$') {throw 'Recipient must be the age1... line restore --import-prepare printed.'}
$SetupHint = 'New-Item -ItemType Directory -Force "$env:USERPROFILE\.config\om" | Out-Null; [IO.File]::WriteAllText("$env:USERPROFILE\.config\om\settings.toml", ''github_user = "YOUR_GITHUB_USER"'')'
if ([string]::IsNullOrWhiteSpace($env:USERPROFILE)) {
    Write-Host $SetupHint
    throw "Missing settings file (%USERPROFILE%\.config\om\settings.toml). Create it once with the command above."
}
$SettingsPath = Join-Path (Join-Path (Join-Path $env:USERPROFILE '.config') 'om') 'settings.toml'
if (-not (Test-Path -LiteralPath $SettingsPath -PathType Leaf)) {
    Write-Host $SetupHint
    throw "Missing settings file ($SettingsPath). Create it once with the command above."
}
if (((Get-Item -LiteralPath $SettingsPath -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
    throw "Refusing reparse point: $SettingsPath"
}
$GitHubUser = $null
try {
    $SettingsLines = [IO.File]::ReadAllLines($SettingsPath, [Text.UTF8Encoding]::new($false, $true))
} catch [Text.DecoderFallbackException] {
    Write-Host $SetupHint
    throw "Invalid settings.toml ($SettingsPath): must be valid UTF-8. Set it once with the command above."
}
foreach ($RawLine in $SettingsLines) {
    $Line = $RawLine.Trim()
    if (-not $Line -or $Line.StartsWith('#')) { continue }
    if ($Line -cmatch '^github_user\s*=\s*(?:"([^"\\]+)"|''([^'']+)'')\s*(?:#.*)?\z') {
        if ($null -ne $GitHubUser) {
            Write-Host $SetupHint
            throw "Invalid settings.toml ($SettingsPath): duplicate github_user. Set it once with the command above."
        }
        $GitHubUser = if ($Matches[1]) { $Matches[1] } else { $Matches[2] }
    } else {
        Write-Host $SetupHint
        throw "Invalid settings.toml ($SettingsPath): only github_user is allowed. Set it once with the command above."
    }
}
if (-not $GitHubUser -or $GitHubUser -cnotmatch '^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?\z') {
    Write-Host $SetupHint
    throw "Invalid settings.toml ($SettingsPath): github_user must be a valid GitHub username. Set it once with the command above."
}
if ($Repository -cnotmatch '^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?/[A-Za-z0-9][A-Za-z0-9._-]{0,79}\z' -or $Repository -like '*..*') {
    throw "Unexpected repository: $Repository"
}
$RepoOwner = ($Repository -split '/', 2)[0]
if ($RepoOwner -ine $GitHubUser) {
    throw "Repository $Repository does not match configured github_user $GitHubUser (from $SettingsPath)."
}
if (-not $Url) {
    $Url = "https://github.com/$Repository.git"
} else {
    $AllowedUrls = @(
        "https://github.com/$Repository.git",
        "https://github.com/$Repository",
        "git@github.com:$Repository.git",
        "git@github.com:$Repository",
        "ssh://git@github.com/$Repository.git",
        "ssh://git@github.com/$Repository"
    )
    if ($AllowedUrls -cnotcontains $Url) {
        throw "Unexpected URL for ${Repository}: $Url"
    }
}
$Git=(Get-Command git -ErrorAction Stop).Source
$Age=(Get-Command age -ErrorAction Stop).Source
foreach ($Path in @($Identity,$Out)) {
    if (Test-Path -LiteralPath $Path) {
        if (((Get-Item -LiteralPath $Path -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "Refusing reparse point: $Path"
        }
    }
}
if (-not (Test-Path -LiteralPath $Identity -PathType Leaf)) {throw "Recovery identity file not found: $Identity"}
if ((Test-Path -LiteralPath $Out) -and @(Get-ChildItem -LiteralPath $Out -Force).Count -gt 0) {
    throw "Out must be a new or empty folder: $Out"
}
$IdentityFull=[IO.Path]::GetFullPath($Identity)
$OutFull=[IO.Path]::GetFullPath($Out)
if ($IdentityFull.StartsWith($OutFull.TrimEnd('\')+'\',[StringComparison]::OrdinalIgnoreCase)) {
    throw 'The identity must not live inside the export folder; the folder is copied to dev.'
}
$LfsVersion=& $Git lfs version 2>&1
if ($LASTEXITCODE -ne 0) {throw "git-lfs is required: $($LfsVersion -join ' ')"}

Write-Host "PLAN: export $Repository $Revision"
Write-Host "  GitHub account: $GitHubUser (from $SettingsPath)"
Write-Host "  Fresh clone of $Url into a temporary folder (ciphertext only), removed afterwards"
Write-Host "  Each payload component: decrypted with $IdentityFull in memory, re-encrypted to $Recipient"
Write-Host "  Written to $OutFull with EXPORT.json; the identity itself is never copied or printed"
if (-not $Apply) {Write-Host 'No changes made. Rerun with -Apply after reviewing the plan.';return}

function Invoke-Git([string[]]$Arguments) {
    $Output=& $Git -c core.autocrlf=false -c core.safecrlf=false @Arguments 2>&1
    if ($LASTEXITCODE -ne 0) {throw "git $($Arguments[0]) failed: $(($Output | Select-Object -Last 3) -join ' ')"}
    return $Output
}

function Invoke-Reencrypt([string]$Source,[string]$Target) {
    # Process to process: the plaintext lives only in the pipe between the two age processes.
    $Dec=[Diagnostics.ProcessStartInfo]::new($Age)
    foreach ($A in @('--decrypt','--identity',$IdentityFull,$Source)) {$Dec.ArgumentList.Add($A)}
    $Dec.UseShellExecute=$false;$Dec.RedirectStandardOutput=$true;$Dec.RedirectStandardError=$true
    $Enc=[Diagnostics.ProcessStartInfo]::new($Age)
    foreach ($A in @('--encrypt','--recipient',$Recipient,'--output',$Target)) {$Enc.ArgumentList.Add($A)}
    $Enc.UseShellExecute=$false;$Enc.RedirectStandardInput=$true;$Enc.RedirectStandardError=$true
    $D=[Diagnostics.Process]::Start($Dec)
    $E=[Diagnostics.Process]::Start($Enc)
    $DErr=$D.StandardError.ReadToEndAsync()
    $EErr=$E.StandardError.ReadToEndAsync()
    try {$D.StandardOutput.BaseStream.CopyTo($E.StandardInput.BaseStream)}
    finally {$E.StandardInput.Close()}
    $D.WaitForExit();$E.WaitForExit()
    if ($D.ExitCode -ne 0) {throw "age could not decrypt $Source with your identity: $($DErr.Result.Trim())"}
    if ($E.ExitCode -ne 0) {throw "age could not encrypt to the transport recipient: $($EErr.Result.Trim())"}
}

$Work=Join-Path ([IO.Path]::GetTempPath()) ('om-hermes-export-'+[guid]::NewGuid().ToString('N'))
$Clone=Join-Path $Work 'c'
$CreatedOut=-not (Test-Path -LiteralPath $OutFull)
$Done=$false
$env:GIT_LFS_SKIP_SMUDGE='1'
try {
    New-Item -ItemType Directory -Path $Work | Out-Null
    Invoke-Git @('clone','-q','--no-checkout','--config','core.autocrlf=false',$Url,$Clone) | Out-Null
    Invoke-Git @('-C',$Clone,'checkout','-q',$Revision) | Out-Null
    $Head=(Invoke-Git @('-C',$Clone,'rev-parse','HEAD') | Select-Object -Last 1).Trim()
    if ($Head -cne $Revision) {throw "The clone is at $Head, not $Revision."}
    Invoke-Git @('-C',$Clone,'lfs','fetch','origin',$Revision) | Out-Null
    Invoke-Git @('-C',$Clone,'lfs','checkout') | Out-Null
    $ManifestPath=Join-Path $Clone 'manifest.json'
    if (-not (Test-Path -LiteralPath $ManifestPath -PathType Leaf)) {throw "$Revision holds no manifest.json: not an OM Hermes preservation."}
    $ManifestBytes=[IO.File]::ReadAllBytes($ManifestPath)
    $Manifest=[Text.UTF8Encoding]::new($false,$true).GetString($ManifestBytes) | ConvertFrom-Json -AsHashtable
    if ($Manifest['schema_version'] -notin @(1,2)) {throw "Unknown schema_version $($Manifest['schema_version']): update this script from the OS release."}
    $Sha=[Security.Cryptography.SHA256]::Create()
    $ManifestSha=([BitConverter]::ToString($Sha.ComputeHash($ManifestBytes)) -replace '-','').ToLowerInvariant()
    if ($CreatedOut) {New-Item -ItemType Directory -Path $OutFull | Out-Null}
    New-Item -ItemType Directory -Path (Join-Path $OutFull 'payload') | Out-Null
    $Files=[ordered]@{}
    foreach ($Name in ($Manifest['components'].Keys | Sort-Object)) {
        $Rel=[string]$Manifest['components'][$Name]['file']
        if ($Rel -cnotmatch '^payload/[A-Za-z0-9._-]+\.tar\.zst\.age$') {throw "Component $Name names an unexpected file: $Rel"}
        $Source=Join-Path $Clone $Rel
        $Pointer=Invoke-Git @('-C',$Clone,'cat-file','-p',"${Revision}:$Rel")
        $Oid=($Pointer | Where-Object {$_ -match '^oid sha256:[0-9a-f]{64}$'} | Select-Object -First 1) -replace '^oid sha256:',''
        if (-not $Oid) {throw "$Rel is not an LFS pointer in $Revision."}
        $Fetched=(Get-FileHash -LiteralPath $Source -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($Fetched -cne $Oid) {throw "$Rel was not fetched as the published object; nothing was exported."}
        $Target=Join-Path $OutFull ($Rel -replace '/','\')
        Invoke-Reencrypt $Source $Target
        $Files[$Rel]=[ordered]@{sha256=(Get-FileHash -LiteralPath $Target -Algorithm SHA256).Hash.ToLowerInvariant();
            bytes=(Get-Item -LiteralPath $Target).Length}
        Write-Host "  re-encrypted $Rel"
    }
    $Export=[ordered]@{kind='om-hermes-restore-export';schema=1;repo=$Repository;revision=$Revision;
        recipient=$Recipient;manifest_sha256=$ManifestSha;files=$Files;
        exported_at=(Get-Date).ToUniversalTime().ToString('o')}
    $ExportPath=Join-Path $OutFull 'EXPORT.json'
    [IO.File]::WriteAllText($ExportPath,($Export | ConvertTo-Json -Depth 5)+"`n",[Text.UTF8Encoding]::new($false))
    $Digest=(Get-FileHash -LiteralPath $ExportPath -Algorithm SHA256).Hash.ToLowerInvariant()
    $Done=$true
    Write-Host "EXPORT SHA-256: $Digest"
    Write-Host "Copy $OutFull to the server (scp -r `"$OutFull`" <server>:hermes-export), then run there:"
    Write-Host '  sudo omctl host hermes restore --import ~/hermes-export --target scratch apply'
    Write-Host 'It prints the same SHA-256 before it imports; compare them.'
}
finally {
    Remove-Item Env:\GIT_LFS_SKIP_SMUDGE -ErrorAction SilentlyContinue
    if (Test-Path -LiteralPath $Work) {Remove-Item -LiteralPath $Work -Recurse -Force}
    if (-not $Done -and (Test-Path -LiteralPath $OutFull)) {
        # An incomplete export is never left to be copied: only ciphertext was in it.
        if ($CreatedOut) {Remove-Item -LiteralPath $OutFull -Recurse -Force}
        else {Get-ChildItem -LiteralPath $OutFull -Force | Remove-Item -Recurse -Force}
    }
}
