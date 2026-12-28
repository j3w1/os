#requires -Version 7.2
<# Re-encrypt one backup for `restore --import` on the server: OM Browser's (#137, -Store browser, the default)
   or the Password Manager store's (#149, -Store password-manager).
   The backup comes from your state repository, branch om-browser or om-password-manager (the newest, or -Payload
   NAME), or from a file (-Backup), such as one written by `omctl host browser backup DEST`. Your recovery
   identity stays here: the backup is decrypted with it in memory and re-encrypted at once to the transport
   recipient dev printed (sudo omctl host browser restore --import-prepare, or sudo omctl secrets backup
   restore --import-prepare). Nothing decrypted is written to disk. The new file's SHA-256 is printed for you to
   compare with what dev prints. Plan by default; -Apply writes. #>
[CmdletBinding(DefaultParameterSetName='Repository')]
param(
    [Parameter(Mandatory)][string]$Recipient,
    [Parameter(Mandatory)][string]$Identity,
    [Parameter(Mandatory)][string]$Out,
    [Parameter(ParameterSetName='File',Mandatory)][string]$Backup,
    [Parameter(ParameterSetName='Repository')][string]$Payload='',
    [Parameter(ParameterSetName='Repository',Mandatory)][string]$Repository,
    [Parameter(ParameterSetName='Repository')][string]$Url='',
    [ValidateSet('browser','password-manager',IgnoreCase=$false)][string]$Store='browser',
    [switch]$Apply
)
$ErrorActionPreference='Stop'
# Each store's backups live on their own branch of the state repository, in a folder of the same name.
$Branch='om-browser'
$Payloads='om-browser/payload/'
$Title='OM Browser'
$ImportName='browser-import.age'
$ImportCommand='sudo omctl host browser restore'
if ($Store -ceq 'password-manager') {
    $Branch='om-password-manager'
    $Payloads='om-password-manager/payload/'
    $Title='Password Manager'
    $ImportName='password-manager-import.age'
    $ImportCommand='sudo omctl secrets backup restore'
}
$PayloadName='^\d{8}T\d{6}Z(-\d+)?\.tar\.zst\.age$'
if ($Recipient -cnotmatch '^age1[02-9ac-hj-np-z]{58}$') {throw 'Recipient must be the age1... line restore --import-prepare printed.'}
if ($Payload -and $Payload -cnotmatch $PayloadName) {throw 'Payload must be a backup name restore printed, such as 20261014T120000Z.tar.zst.age.'}
if ($PSCmdlet.ParameterSetName -eq 'Repository') {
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
}
$Age=(Get-Command age -ErrorAction Stop).Source
$Paths=@($Identity,$Out)
if ($Backup) {$Paths+=$Backup}
foreach ($Path in $Paths) {
    if (Test-Path -LiteralPath $Path) {
        if (((Get-Item -LiteralPath $Path -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "Refusing reparse point: $Path"
        }
    }
}
if (-not (Test-Path -LiteralPath $Identity -PathType Leaf)) {throw "Recovery identity file not found: $Identity"}
$IdentityFull=[IO.Path]::GetFullPath($Identity)
$OutFull=[IO.Path]::GetFullPath($Out)
$Part="$OutFull.part"
if ((Test-Path -LiteralPath $OutFull) -or (Test-Path -LiteralPath $Part)) {throw "Out must be a new file: $OutFull or its .part exists."}
if (-not (Test-Path -LiteralPath ([IO.Path]::GetDirectoryName($OutFull)) -PathType Container)) {throw "The folder of $OutFull does not exist."}
if ($OutFull -ieq $IdentityFull) {throw 'Out must not be the identity file.'}
if ($Backup) {
    if (-not (Test-Path -LiteralPath $Backup -PathType Leaf)) {throw "Backup file not found: $Backup"}
    $BackupFull=[IO.Path]::GetFullPath($Backup)
    if ($OutFull -ieq $BackupFull) {throw 'Out must not be the backup itself.'}
    $Head=[byte[]]::new(21)
    $Stream=[IO.File]::OpenRead($BackupFull)
    try {$Read=$Stream.Read($Head,0,21)} finally {$Stream.Dispose()}
    if ($Read -ne 21 -or [Text.Encoding]::ASCII.GetString($Head) -cne 'age-encryption.org/v1') {throw "$BackupFull is not an age file."}
    Write-Host "PLAN: re-encrypt the $Title backup $BackupFull"
} else {
    $Git=(Get-Command git -ErrorAction Stop).Source
    $LfsVersion=& $Git lfs version 2>&1
    if ($LASTEXITCODE -ne 0) {throw "git-lfs is required: $($LfsVersion -join ' ')"}
    Write-Host "PLAN: re-encrypt the $(if ($Payload) {$Payload} else {'newest'}) $Title backup of $Repository ($Branch)"
    Write-Host "  GitHub account: $GitHubUser (from $SettingsPath)"
    Write-Host "  Fresh clone of $Url, branch $Branch only, into a temporary folder (ciphertext only), removed afterwards"
    Write-Host '  Only that backup''s LFS object is fetched, and checked against its pointer and its record'
}
Write-Host "  Decrypted with $IdentityFull in memory, re-encrypted at once to $Recipient"
Write-Host "  Written to $OutFull; the identity itself is never copied or printed"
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

$Work=Join-Path ([IO.Path]::GetTempPath()) ('om-'+$Store+'-export-'+[guid]::NewGuid().ToString('N'))
$Done=$false
$env:GIT_LFS_SKIP_SMUDGE='1'
try {
    if ($Backup) {
        $Source=$BackupFull
        $From="the file $BackupFull"
    } else {
        New-Item -ItemType Directory -Path $Work | Out-Null
        $Clone=Join-Path $Work 'c'
        Invoke-Git @('clone','-q','--no-checkout','--single-branch','--branch',$Branch,'--config','core.autocrlf=false',$Url,$Clone) | Out-Null
        $Commit=(Invoke-Git @('-C',$Clone,'rev-parse','HEAD') | Select-Object -Last 1).Trim()
        $Names=@(Invoke-Git @('-C',$Clone,'ls-tree','--name-only',$Commit,$Payloads) |
            ForEach-Object {($_ -split '/')[-1]} | Where-Object {$_ -cmatch $PayloadName} | Sort-Object)
        if (-not $Names) {throw "$Repository $Branch holds no $Title backup."}
        if (-not $Payload) {$Payload=$Names[-1]}
        elseif ($Names -cnotcontains $Payload) {throw "$Payload is not a backup on $Branch at $Commit."}
        $Rel="$Payloads$Payload"
        $Pointer=Invoke-Git @('-C',$Clone,'cat-file','-p',"${Commit}:$Rel")
        $Oid=($Pointer | Where-Object {$_ -match '^oid sha256:[0-9a-f]{64}$'} | Select-Object -First 1) -replace '^oid sha256:',''
        if (-not $Oid) {throw "$Rel is not an LFS pointer in $Commit."}
        $RecordRel=$Rel -replace '\.tar\.zst\.age$','.json'
        $Record=(Invoke-Git @('-C',$Clone,'cat-file','-p',"${Commit}:$RecordRel") -join "`n") | ConvertFrom-Json -AsHashtable
        if ($Record['sha256'] -cne $Oid) {throw "The record of $Payload names another file than its LFS pointer; nothing was written."}
        Invoke-Git @('-C',$Clone,'lfs','fetch','origin',$Commit,"--include=$Rel") | Out-Null
        $Source=Join-Path $Clone ('.git/lfs/objects/'+$Oid.Substring(0,2)+'/'+$Oid.Substring(2,2)+'/'+$Oid)
        if (-not (Test-Path -LiteralPath $Source -PathType Leaf)) {throw "$Rel was not fetched; nothing was written."}
        $Fetched=(Get-FileHash -LiteralPath $Source -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($Fetched -cne $Oid) {throw "$Rel was not fetched as the published object; nothing was written."}
        $From="$Rel of $Repository $Branch at $Commit (taken $($Record['created_at']))"
    }
    Invoke-Reencrypt $Source $Part
    Move-Item -LiteralPath $Part -Destination $OutFull
    $Digest=(Get-FileHash -LiteralPath $OutFull -Algorithm SHA256).Hash.ToLowerInvariant()
    $Done=$true
    Write-Host "Re-encrypted $From"
    Write-Host "IMPORT SHA-256: $Digest"
    Write-Host "Copy it to the server (scp `"$OutFull`" <server>:Downloads/$ImportName), then run there:"
    Write-Host "  $ImportCommand --import ~/Downloads/$ImportName --target scratch"
    Write-Host 'It prints the same SHA-256; compare them.'
}
finally {
    Remove-Item Env:\GIT_LFS_SKIP_SMUDGE -ErrorAction SilentlyContinue
    if (Test-Path -LiteralPath $Work) {Remove-Item -LiteralPath $Work -Recurse -Force}
    # An incomplete file is never left to be copied: only ciphertext was in it.
    if (-not $Done -and (Test-Path -LiteralPath $Part)) {Remove-Item -LiteralPath $Part -Force}
}
