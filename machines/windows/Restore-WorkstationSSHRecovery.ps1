#requires -Version 7.2
<# Verify only: decrypt in memory on an independent owner Windows device and derive its SSH public
   fingerprint. Writes no plaintext, installs no key, and retrieves nothing from Infisical.
   Identity must already be on this owner device; it must never be copied to dev. #>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Envelope,
    [Parameter(Mandatory)][string]$Metadata,
    [Parameter(Mandatory)][string]$Fingerprint,
    [Parameter(Mandatory)][string]$SHA256,
    [Parameter(Mandatory)][string]$Identity,
    [switch]$Apply
)
$ErrorActionPreference='Stop'
if (-not $IsWindows) {throw 'Recovery verification requires an independent owner Windows device.'}
$Python=(Get-Command python -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
$Helper=Join-Path $PSScriptRoot '..\..\tools\workstation-key-recovery.py'
$Arguments=@($Helper,'verify-owner','--envelope',$Envelope,'--metadata',$Metadata,
             '--fingerprint',$Fingerprint,'--sha256',$SHA256,'--identity',$Identity)
if ($Apply) {$Arguments+='apply'}
& $Python @Arguments
if ($LASTEXITCODE -ne 0) {throw 'Recovery verification refused; no key was installed or exported.'}
