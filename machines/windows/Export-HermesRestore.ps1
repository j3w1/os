#requires -Version 7.2
<# Export one preserved OM Hermes revision for `restore --import` on the server (#62 §0.7).
   Your recovery identity stays here: each encrypted component is decrypted with it in memory and
   re-encrypted at once to the transport recipient dev printed (restore --import-prepare). Nothing
   decrypted is written to disk. EXPORT.json records every file's SHA-256; its own SHA-256 is printed
   for you to compare with what dev prints. Plan by default; -Apply exports.
   -ReadBack proves the newest backup in one go: it exports it, has the server read every file back
   and compare it, removes what it made, and ends with PASSED or FAILED. It restores nothing. #>
[CmdletBinding(DefaultParameterSetName='Export')]
param(
    [Parameter(Mandatory,ParameterSetName='Export')][string]$Revision,
    [Parameter(Mandatory,ParameterSetName='Export')][string]$Recipient,
    [Parameter(Mandatory)][string]$Identity,
    [Parameter(Mandatory,ParameterSetName='Export')][string]$Out,
    [Parameter(Mandatory)][string]$Repository,
    [string]$Url='',
    [Parameter(ParameterSetName='Export')][switch]$Apply,
    [Parameter(ParameterSetName='Export',DontShow)][switch]$OnlyVersion3,
    [Parameter(Mandatory,ParameterSetName='ReadBack')][switch]$ReadBack,
    [Parameter(Mandatory,ParameterSetName='ReadBack')][string]$Server
)
$ErrorActionPreference='Stop'
$OlderForm='The newest backup is in the older form, which this check does not read. Make a new backup first.'

function Stop-Step([string]$Reason) {$script:Why=$Reason;throw $Reason}

function Remove-AnswerQuotes([string]$Value) {
    $Value=$Value.Trim()
    if ($Value.Length -ge 2 -and $Value[0] -in @('"',"'") -and $Value[-1] -eq $Value[0]) {
        return $Value.Substring(1,$Value.Length-2).Trim()
    }
    return $Value
}

function Invoke-Transport([string]$Program,[string[]]$Words,[int]$Seconds) {
    # A child can keep a pipe open after ssh exits. On Windows put a waiting launcher
    # in a private job BEFORE it can start ssh/scp, so even such a child is stoppable.
    $Start=[Diagnostics.ProcessStartInfo]::new($Program)
    $Start.UseShellExecute=$false
    $Start.WorkingDirectory=$PWD.ProviderPath
    $Start.RedirectStandardInput=$Start.RedirectStandardOutput=$Start.RedirectStandardError=$true
    $Start.CreateNoWindow=$true
    $Job=[IntPtr]::Zero
    $Process=$null
    try {
        if ($IsWindows) {
            if (-not ('HermesTransferJob' -as [type])) {
                Add-Type -Name HermesTransferJob -Namespace '' -MemberDefinition @'
[DllImport("kernel32.dll", EntryPoint="CreateJobObjectW")]
public static extern IntPtr CreateJob(IntPtr attributes, IntPtr name);
[DllImport("kernel32.dll")]
public static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
[DllImport("kernel32.dll")]
public static extern bool TerminateJobObject(IntPtr job, uint code);
[DllImport("kernel32.dll")]
public static extern bool CloseHandle(IntPtr handle);
'@
            }
            $Start.FileName=Join-Path $PSHOME 'pwsh.exe'
            foreach ($Option in '-NoLogo','-NoProfile','-NonInteractive','-Command') {$Start.ArgumentList.Add($Option)}
            # No interpolation of paths or remote commands into PowerShell source.
            $Start.ArgumentList.Add(@'
$ErrorActionPreference='Stop'
if ([Console]::ReadLine() -ne 'go') {exit 1}
$request=$env:HERMES_TRANSPORT | ConvertFrom-Json
Remove-Item Env:HERMES_TRANSPORT
$words=$request.words
& $request.program @words
exit $LASTEXITCODE
'@)
            $Start.Environment['HERMES_TRANSPORT']=ConvertTo-Json -Compress -InputObject @{program=$Program;words=$Words}
            $Job=[HermesTransferJob]::CreateJob([IntPtr]::Zero,[IntPtr]::Zero)
            if ($Job -eq [IntPtr]::Zero) {throw 'Could not create the transfer job.'}
        } else {
            foreach ($Word in $Words) {$Start.ArgumentList.Add($Word)}
        }
        $Process=[Diagnostics.Process]::Start($Start)
        if ($IsWindows) {
            if (-not [HermesTransferJob]::AssignProcessToJobObject($Job,$Process.Handle)) {
                $Process.Kill()
                throw 'Could not isolate the transfer.'
            }
            $Process.StandardInput.WriteLine('go')
        }
        $Process.StandardInput.Close()
        $Output=$Process.StandardOutput.ReadToEndAsync()
        # Never forward server errors. Drain both streams concurrently under the same deadline.
        $Discard=$Process.StandardError.BaseStream.CopyToAsync([IO.Stream]::Null)
        $Tasks=[Threading.Tasks.Task[]]@($Output,$Discard,$Process.WaitForExitAsync())
        if (-not [Threading.Tasks.Task]::WaitAll($Tasks, [TimeSpan]::FromSeconds($Seconds))) {
            return @{Code=-1;TimedOut=$true}
        }
        return @{Code=$Process.ExitCode;Text=$Output.Result}
    }
    finally {
        if ($Job -ne [IntPtr]::Zero) {
            [void][HermesTransferJob]::TerminateJobObject($Job,1)
            [void][HermesTransferJob]::CloseHandle($Job)
        }
        if ($Process) {
            try {if (-not $Process.HasExited) {$Process.Kill($true)}}
            finally {$Process.Dispose()}
        }
    }
}

function Invoke-Server([string]$Command,[int]$Seconds=60) {
    $Result=Invoke-Transport $Ssh ($KeepAlive + @('-T',$Server,$Command)) $Seconds
    if ($Result.TimedOut) {Stop-Step "The server connection timed out after $Seconds seconds."}
    if ($Result.Code -eq 255) {Stop-Step 'ssh could not reach the server or log in.'}
    if ($Result.Code -ne 0) {Stop-Step 'The server refused this step. Run it on the server to see why.'}
    # Match native line output. One final newline ends the last line, two leave a blank line.
    if ($Result.Text.Length) {return ($Result.Text -replace '\r?\n\z','') -split '\r?\n'}
}

function Invoke-ReadBack {
    $script:Step='checking what was entered'
    Write-Host 'Checking the answers and the programs on this PC.'
    if ($Repository -notmatch '^j3w1/[A-Za-z0-9][A-Za-z0-9._-]{0,79}$') {Stop-Step 'Repository must be the backup repository, OWNER/REPO.'}
    if ($Server -cnotmatch '^[A-Za-z0-9][A-Za-z0-9._@-]*$') {Stop-Step 'Server must be the name you use with ssh.'}
    if (-not (Test-Path -LiteralPath $Identity -PathType Leaf)) {Stop-Step 'There is no recovery identity file at that path.'}
    # Deadlines below cover direct ssh and scp calls only, not git/git-lfs or any separate ssh process a custom -Url starts.
    $Source=if ($Url) {$Url} else {"https://github.com/$Repository.git"}
    $script:Ssh=(Get-Command ssh -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
    $Scp=(Get-Command scp -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
    $script:Step='finding the newest backup'
    Write-Host 'Finding the newest backup.'
    $Heads=@(& git ls-remote $Source refs/heads/main 2>$null)
    if ($LASTEXITCODE -ne 0 -or $Heads.Count -ne 1 -or $Heads[0] -cnotmatch '^([0-9a-f]{40})\s+refs/heads/main$') {
        Stop-Step 'The backup repository did not name one newest backup on main.'
    }
    $Newest=$Matches[1]
    $script:Step='asking the server for a one-time key'
    Write-Host 'Asking the server for a one-time key.'
    $Keys=@(Invoke-Server 'sudo -n omctl host hermes restore --import-prepare' |
        ForEach-Object {if ($_ -cmatch '^\s*(age1[02-9ac-hj-np-z]{58})\s*$') {$Matches[1]}})
    if ($Keys.Count -ne 1) {Stop-Step 'The server did not give one key.'}
    $script:Step='exporting on this PC'
    Write-Host 'Downloading and preparing the encrypted copy on this PC.'
    try {
        & $PSCommandPath -Revision $Newest -Recipient $Keys[0] -Identity $Identity -Out $Local -Repository $Repository -Url $Source -OnlyVersion3 -Apply 6>$null
    }
    catch {
        if ($_.Exception.Message -ceq $OlderForm) {Stop-Step $OlderForm}
        Stop-Step 'The export did not finish. The same script without -ReadBack shows the details.'
    }
    $Digest=(Get-FileHash -LiteralPath (Join-Path $Local 'EXPORT.json') -Algorithm SHA256).Hash.ToLowerInvariant()
    $Names=@('EXPORT.json')+@(Get-ChildItem -LiteralPath (Join-Path $Local 'payload') -File | ForEach-Object {'payload/'+$_.Name})
    if (@($Names | Where-Object {$_ -cnotmatch '^(EXPORT\.json|payload/[A-Za-z0-9._-]+\.tar\.zst\.age)$'}).Count) {Stop-Step 'The export holds an unexpected file.'}
    $script:Step='copying to the server'
    Write-Host 'Making a folder on the server.'
    $Made=@(Invoke-Server 'umask 077; mktemp -d /tmp/hermes-read-back.XXXXXXXXXX')
    if ($Made.Count -ne 1 -or $Made[0] -cnotmatch '^/tmp/hermes-read-back\.[A-Za-z0-9]{10}$') {Stop-Step 'The server did not make the folder that was asked for.'}
    $script:Folder=$Made[0]
    Write-Host 'Making the folder for the encrypted files.'
    Invoke-Server "mkdir $Folder/payload" | Out-Null
    $script:Below="rmdir $Folder/payload; "
    Push-Location -LiteralPath $Local
    try {
        $Index=0
        foreach ($Name in $Names) {
            $Index++
            $Size=(Get-Item -LiteralPath $Name).Length
            # One minute for setup plus transfer time at 32 KiB/s, per attempt.
            $Seconds=60+[Math]::Ceiling($Size/32KB)
            Write-Host "Copying $Index of $($Names.Count) ($Size bytes)"
            # Track the destination before the first attempt so cleanup includes a partial file.
            $script:Copied+="$Folder/$Name"
            for ($Attempt=1; $Attempt -le 3; $Attempt++) {
                if ($Attempt -gt 1) {Write-Host "Retrying file $Index (attempt $Attempt of 3)."}
                $Result=Invoke-Transport $Scp ($KeepAlive + @('-q',$Name,"${Server}:$Folder/$Name")) $Seconds
                if ($Result.Code -eq 0) {break}
                if ($Result.TimedOut) {Write-Host "File $Index timed out after $Seconds seconds."}
                if ($Attempt -eq 3) {Stop-Step "File $Index could not be copied to the server after 3 attempts."}
                $Delay=if ($Attempt -eq 1) {5} else {15}
                Write-Host "Copy failed. Trying file $Index again in $Delay seconds."
                Start-Sleep -Seconds $Delay
            }
        }
    }
    finally {Pop-Location}
    $script:Step='reading back on the server'
    Write-Host 'The server is comparing the files. This can take several minutes.'
    # Without apply the server reads the copy into a private folder, compares every file and removes the folder.
    $Lines=@(Invoke-Server "sudo -n omctl host hermes restore --import $Folder --target scratch" -Seconds 1800)
    # Whole lines only: a name inside another line can never stand for the server's own record.
    $Read=@($Lines | ForEach-Object {if ($_ -cmatch '^  Export SHA-256 {7}([0-9a-f]{64}) \(compare with what Export-HermesRestore\.ps1 printed\)$') {$Matches[1]}})
    if ($Read.Count -ne 1 -or $Read[0] -cne $Digest) {Stop-Step 'The server read another export than this PC made.'}
    $Counts=@($Lines | ForEach-Object {if ($_ -cmatch '^  Read back {12}([0-9]+) files, [0-9]+ links and [0-9]+ databases, exactly as backed up$') {$Matches[1]}})
    if ($Counts.Count -ne 1) {Stop-Step 'The server did not confirm the comparison.'}
    $script:Files=[long]$Counts[0]
}

if ($ReadBack) {
    $Identity=Remove-AnswerQuotes $Identity
    $Repository=Remove-AnswerQuotes $Repository
    $Server=Remove-AnswerQuotes $Server
    $KeepAlive=@('-o','ServerAliveInterval=15','-o','ServerAliveCountMax=4')
    $Step='';$Why='';$Folder='';$Below='';$Copied=@();$Files=[long]0;$Ssh='';$Ended=$false
    $Local=Join-Path ([IO.Path]::GetTempPath()) ('om-hermes-read-back-'+[guid]::NewGuid().ToString('N'))
    try {Invoke-ReadBack;$Ended=$true}
    catch {
        $Files=0;$Ended=$true
        Write-Host ('Reason: '+$(if ($Why) {$Why} else {'an unexpected '+$_.Exception.GetType().Name+' on this PC.'}))
    }
    finally {
        # Each cleanup stands alone; nested try/finally preserves the final result even if Ctrl+C hits during remote cleanup.
        try {
            if ($Folder) {
                [Console]::WriteLine('Removing the temporary copy on the server.')
                $Gone=$false
                # Only what this run copied, by name; a folder that holds anything else stays.
                try {
                    $Remove="rm -f $($Copied -join ' '); ${Below}rmdir $Folder"
                    $Gone=(Invoke-Transport $Ssh ($KeepAlive + @('-T',$Server,$Remove)) 60).Code -eq 0
                }
                catch {$Gone=$false}
                finally {
                    if (-not $Gone) {
                        [Console]::WriteLine("May still be on the server, encrypted: $Folder. Could not confirm removal. Check the folder before removing it.")
                    }
                }
            }
        }
        finally {
            # Pure .NET here: PowerShell cmdlets throw PipelineStoppedException after Ctrl+C, aborting finally.
            try {
                try {if ([IO.Directory]::Exists($Local)) {[IO.Directory]::Delete($Local,$true)}}
                catch {[Console]::WriteLine("Left on this PC, encrypted: $Local. You can delete it.")}
            }
            finally {
                # After Ctrl+C nothing below runs, and PowerShell itself ends with code 0: print the result here.
                if (-not $Ended -or $Files -le 0) {
                    [Console]::WriteLine("FAILED at: $Step")
                }
                else {
                    [Console]::WriteLine('Nothing was restored. The one-time key on the server ends by itself within 24 hours.')
                    [Console]::WriteLine('PASSED: '+$Files.ToString('N0',[Globalization.CultureInfo]::InvariantCulture)+' files read back and compared')
                }
            }
        }
    }
    if ($Files -le 0) {exit 1}
    exit 0
}
if ($Revision -notmatch '^[0-9a-f]{40}$') {throw 'Revision must be the full 40-character commit id dev printed.'}
if ($Recipient -cnotmatch '^age1[02-9ac-hj-np-z]{58}$') {throw 'Recipient must be the age1... line restore --import-prepare printed.'}
if ($Repository -notmatch '^j3w1/[A-Za-z0-9][A-Za-z0-9._-]{0,79}$') {throw "Unexpected repository: $Repository"}
if (-not $Url) {$Url="https://github.com/$Repository.git"}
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
    if ($Manifest['schema_version'] -notin @(1,2,3)) {throw "Unknown schema_version $($Manifest['schema_version']): update this script from the OS release."}
    if ($OnlyVersion3 -and $Manifest['schema_version'] -ne 3) {throw $OlderForm}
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
    $Export=[ordered]@{kind='ce-hermes-restore-export';schema=1;repo=$Repository;revision=$Revision;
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
