#requires -Version 7.2
<# Encrypt one existing origin SSH key. Offline, plan by default, no key generation or vault access.
   Metadata and Fingerprint come from independently verified owner facts; see docs/secure/SECRETS.md.
   Python 3 with cryptography and age must already be installed. No secret values are arguments. #>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$PrivateKey,
    [Parameter(Mandatory)][string]$Metadata,
    [Parameter(Mandatory)][string]$Fingerprint,
    [Parameter(Mandatory)][string]$Out,
    [ValidateSet('user','windows-host')][string]$SourceKind='user',
    [switch]$Apply
)
$ErrorActionPreference='Stop'
if (-not $IsWindows) {throw 'Run this entrypoint on the origin Windows workstation.'}
$Python=(Get-Command python -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
$Helper=Join-Path $PSScriptRoot '..\..\tools\workstation-key-recovery.py'
$Arguments=@($Helper,'protect','--private-key',$PrivateKey,'--metadata',$Metadata,
             '--fingerprint',$Fingerprint,'--out',$Out,'--source-kind',$SourceKind)
if ($Apply) {$Arguments+='apply'}
& $Python @Arguments
if ($LASTEXITCODE -ne 0) {throw 'Recovery encryption refused; retain partial output and inspect before retry.'}
