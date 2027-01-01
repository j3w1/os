# SSH access between workstations, dev and edge

Every path between the machines has its own key, and every host key is pinned before first use.
This page is the one place the SSH settings are written down. Why the keys are kept separate, and
what being on the tailnet does not grant, is in [SECURITY.md](../secure/SECURITY.md).

## Workstation enrollment

Use any registered workstation, never a machine-specific
administration route. Check the registered names in `om_core.WORKSTATIONS`.
Verify each workstation and destination separately. Registration alone grants no access.

| Workstation | Owner destinations | Identity on each destination |
|---|---|---|
| First workstation | `machine_name` | `j3w1` with its own key |
| Second workstation | `machine_name` | `j3w1` with a separate key |
| Additional registered workstation | `machine_name` | `j3w1` with a separate key |

1. Keep existing key pairs and aliases. Create a dedicated Ed25519 pair on the originating
   workstation only when that destination has none; never copy another workstation's private
   key or reuse dev's edge automation identity. Retain the private key there and save its value
   through the existing authorized `owner-recovery` SSH environment `/ssh/` workflow below.
2. Independently verify the destination's current tailnet address and Ed25519 host fingerprint
   from its console or an already trusted SSH session. Inspect the workstation's existing pins;
   do not disable host-key checking or append a conflicting pin.
3. Enroll **only the public key**, preserving all existing authorized-key lines, through the
   destination console or an already trusted SSH session as `j3w1`. This is the same bootstrap
   path as [REBUILD.md](../build/REBUILD.md#3-let-laptop-1-in-with-its-own-key). Use a distinct workstation
   owner entry that permits a PTY. Never remove `restrict` or `from` from dev's separate key.
   `omctl link access` changes SSH/firewall policy; do not apply it merely to append a key.
4. Use the generic client below once per destination, with `DestinationUser = 'j3w1'`, the
   verified address/pin and that workstation's matching private key. Retain legacy filenames;
   their names do not establish ownership. If a safety check refuses a path or ACL, preserve
   the files and report that exact failure; do not weaken a check or change profile permissions
   to obtain a passing result.
5. Check the resolved destination and verify interactive access from each workstation independently.
   Keep existing access until the new session works. Mocks do not establish a live login.

The server policy stays key-only `j3w1` over the tailnet.

## The keys

| Key | Path |
|---|---|
| Workstation | Its own key for the development host, verified independently |
| Gateway client | A dedicated forced-command identity for the optional gateway |
| Development host | A separate identity per enrolled workstation |
| dev `/etc/om/hermes/deploy_key` (root-only) | OM Hermes preservation → GitHub `j3w1/private-state` only, as a deploy key |

`ssh om-hermes` is not a key or a login: it is an alias on your workstation that uses that workstation's own dev key and
runs `omctl host hermes chat` ([HERMES.md](../agents/HERMES.md#set-it-up)).

A key's comment does not prove where it is used. Before retiring a key, compare its fingerprint
with the authorised keys, SSH configs, agents and provider registrations.

<a id="workstation-ssh-settings"></a>

<a id="workstation-ssh-client-laptop-1-or-laptop-2"></a>

## Workstation SSH client (any registered workstation)

The generic names describe their jobs: `Configure-WorkstationSSHClient.ps1` configures one
Windows client destination and `Enable-WorkstationSSHServer.ps1` configures incoming Windows SSH.
Use the generic entrypoint for each destination. Keep existing keys, aliases and files.
Each workstation uses its own key for each destination. Never copy a workstation's private keys to another workstation.
For the migration, retain private keys on their originating machines and store their actual values
in the existing `owner-recovery` SSH-key environment under `/ssh/`, using an authorized owner
identity without broadening machine grants. No additional age encryption or recovery tooling is
required. Verify the saved keys privately; storage is independent of starting and testing SSH.
These scripts generate no keys.

Use **PowerShell 7.2 or newer on the named workstation**, as its named Windows user. Resolve the
current addresses from independently trusted Tailscale records and the destination host key from
its console or an already trusted connection. A tailnet address is not a host identity.

The dedicated private key, matching single-line Ed25519 `.pub`, config parent directory and
`known_hosts` must already exist. Put exactly one verified Ed25519 host pin for the destination
address in that file before apply. To inspect a *candidate* host key without trusting it:

```powershell
$DevTs = Read-Host 'Verified dev tailnet IPv4'
$DevPin = Read-Host 'Ed25519 SHA256 fingerprint read independently on dev'
$Scan = @(ssh-keyscan -t ed25519 $DevTs 2>$null | Where-Object { $_ -and -not $_.StartsWith('#') })
if ($LASTEXITCODE -ne 0 -or $Scan.Count -ne 1) { throw 'No unique host key candidate' }
$Fingerprint = $Scan[0] | ssh-keygen -lf - -E sha256
if ($LASTEXITCODE -ne 0 -or ($Fingerprint -split '\s+')[1] -cne $DevPin) { throw 'Host key does not match the independent fingerprint' }
$Scan[0] # only now is this a verified known_hosts line
```

Use an editor to add that verified line to the intended local `known_hosts`, preserving all other
entries. Inspect an existing pin first with `ssh-keygen -F $DevTs -f $KnownHosts`; resolve conflicting
or duplicate pins deliberately. Never append an unverified `ssh-keyscan` result.

In the unpacked reviewed release folder, still in **PowerShell 7**:

```powershell
$Client = @{
    WorkstationName = $env:COMPUTERNAME       # the registered workstation, for example laptop-1 or laptop-2
    WindowsUserName = $env:USERNAME          # the current local Windows account
    Destination = 'YOUR_MACHINE_NAME'
    DestinationUser = 'j3w1'
    VerifiedTailnetIp = $DevTs
    IdentityFile = (Read-Host 'Existing dedicated private-key path for this destination')
    ConfigPath = (Join-Path $env:USERPROFILE '.ssh\config')
    KnownHostsPath = (Join-Path $env:USERPROFILE '.ssh\known_hosts')
    VerifiedHostKeyFingerprint = $DevPin
}
& .\machines\windows\Configure-WorkstationSSHClient.ps1 @Client          # review
& .\machines\windows\Configure-WorkstationSSHClient.ps1 @Client -Apply   # apply
ssh -F $Client.ConfigPath -G YOUR_MACHINE_NAME
ssh -F $Client.ConfigPath -o BatchMode=yes YOUR_MACHINE_NAME 'hostname; id'
```

Run once per destination with its own alias, verified address, user, key and fingerprint.
The generic client refuses unsafe ACLs, linked/reparse input paths, unmanaged aliases/patterns,
Include/Match directives, mismatched key sidecars and missing, duplicate or different host pins.
System executables may have normal Windows servicing hardlinks; config/key/known-hosts inputs may not.
A changed marked block requires review and `-ReplaceManagedBlock`. Fresh insertion ends with
`Host *`, preserving the original global preamble. Replacement preserves the existing exit scope:
older blocks that ended inside the destination retain that scope, so unmarked trailing options
such as `IdentityAgent none` stay host-specific; blocks with an empty `Host *` reset retain global
scope. Comments, blank lines and unrelated text stay intact. Following options remain scoped until
the next [Host directive](https://man.openbsd.org/ssh_config#Host). Blocks with shared options inside
the markers or other Host patterns refuse before mutation, with a block line and reason. Review
those options manually and place shared defaults outside the markers under an explicit `Host *`
before retrying. Incompatible additive options still refuse effective validation before replacement.
Public config/host-pin files may grant read-only access; untrusted
write, delete (including directory delete-child), ownership or permission changes refuse admission.
Private keys refuse any applicable untrusted allow entry.

Before any sidecar/key read or config operation, the client checks ownership and raw DACLs on
**every ancestor up to the volume root**, separately for config, private key, public sidecar and
known-host paths. Immediate parents retain the stricter no-untrusted-write check, including when
config does not exist yet. Owners remain limited to the current user, SYSTEM and Administrators,
with one explicit ancestor-only exception: the volume root may be owned/managed by the fixed
Windows [TrustedInstaller servicing SID](https://learn.microsoft.com/en-us/archive/msdn-magazine/2008/november/access-control-understanding-windows-file-and-registry-permissions).
That exception never trusts a profile, input, immediate parent or arbitrary service account;
system-tool servicing hardlinks retain their separate, executable-only allowance.
On higher ancestors, creating new sibling files/directories alone is allowed. Deleting an existing
directory, deleting its children, changing permissions or taking ownership is refused: Windows can
authorize [rename/delete through the parent](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-deletefilew)
even when the child denies deletion. [Creation rights](https://learn.microsoft.com/en-us/windows/win32/fileio/file-access-rights-constants)
alone do not grant that replacement authority. Metadata writes and generic write/all grants are
also conservatively refused. Existing reparse/link checks still cover the whole path.

The guard accepts only readable, present, non-null DACLs with supported simple allow/deny ACEs
and known rights/flags. It checks explicit and inherited applicable grants;
[inherit-only ACEs](https://learn.microsoft.com/en-us/windows/win32/secauthz/ace-inheritance-rules)
do not apply to their containing directory. For the **immediate config parent**, a separate
generated-file check also examines every object-inheritable allow, including inherit-only ACEs:
these would become effective under default file creation. Container-inherit alone does not reach
a file; no-propagate still reaches its immediate child. This conservative parent bound is retained
even with the protected creation descriptor below. Foreign file write/append, metadata,
delete, permission/ownership and generic write/all grants refuse **before initial creation**,
in plan and apply. Read/execute-only inheritance is allowed. Directory creation-only rights stay
allowed on higher ancestors, but those same bits inherited by a file become write/append rights
and refuse. The token's default owner must be readable and one of the current user, SYSTEM or
Administrators before creation; the parent bound trusts CREATOR_OWNER only through that verified
owner. CREATOR_GROUP and other principals receive no such trust. The TrustedInstaller exception
never applies to generated files.

**Initial file permissions are explicit.** Before writing an initial or diagnostic candidate,
the helper derives the current user's SID and constructs a descriptor with that explicit owner
and a protected, non-null DACL granting FullControl only to that user, SYSTEM and Administrators.
The Windows .NET 6+ [ACL-aware file creation API](https://learn.microsoft.com/en-us/dotnet/api/system.io.filesystemaclextensions.create)
receives this descriptor with `CreateNew` and `FileShare.None` in the creation call. It refuses an
existing path. Encoding happens before creation; the returned handle owns all writes and is
disposed even after write/flush failure. An incomplete candidate stays for diagnosis.

The complete initial-permissions rule is a readable safe ancestor chain **and** that explicit,
protected descriptor at creation. Windows' [new-object DACL algorithm](https://learn.microsoft.com/en-us/windows/win32/secauthz/dacl-for-a-new-object)
then excludes parent ACE merging, token-default DACL fallback and the final no-DACL fallback.
This covers parents with no inheritable ACEs as well as OI/CI/IO/NP, deny-only and partial
inheritance; CREATOR_OWNER, CREATOR_GROUP and owner-rights ACEs cannot enter the new file.
The token's default DACL may be safe, broad, empty, null, absent or unavailable without affecting
that explicit branch. The helper neither queries nor changes it, and the default-owner check
alone would not establish its safety. There is no default-creation or write-then-repair fallback.

Creation requires PowerShell 7.2+ for Windows on .NET 6+ and a local fixed NTFS/ReFS volume. Unsupported
runtime/filesystem, invalid SID/descriptor, denied creation or unavailable volume facts fail
before writing candidate bytes; a stream failure can retain an empty or partial safely created
file. No token privilege, impersonation or profile permission change is attempted. Mocked tests
exercise the descriptor request, derivation model and real stream lifecycle; actual Windows
descriptor application, current-token facts and runtime acceptance remain native checks.

The generated-file parent check runs again before candidate creation, installation, diagnostic
candidate recreation, rollback and successful cleanup. Candidates receive a leaf ACL check before
`ssh -G` and installation, installed configs before final `ssh -G`, and rollback copies before
restoration. These readbacks complement the pre-creation admission: checking only after writing
would leave an unsafe writable interval. Moving a newly created candidate to a missing config
keeps its protected descriptor; replacing an existing config retains its separately admitted
destination permissions and still requires readback. In general,
[rename/move does not assign a new default descriptor](https://learn.microsoft.com/en-us/windows/win32/fileio/file-security-and-access-rights).
Higher ancestors are evaluated for directory safety, separately from this immediate-parent file
inheritance check; inherit-only grants there are not blindly rejected.

The guard never subtracts denies from unsafe allows:
[native effective access](https://learn.microsoft.com/en-us/windows/win32/secauthz/how-dacls-control-access-to-an-object)
also depends on token memberships, privileges and ACE order. This conservative admission check
may refuse a grant that Windows would deny; unsupported or unreadable facts also refuse, naming
the ancestor. It does not impersonate accounts, calculate their effective rights, pin directories
against privileged concurrent changes, or rewrite ACLs. Inspect that exact ancestor and its
ownership/inheritance with the administrator before retrying; restricting `.ssh` inheritance alone
does not protect a mutable profile above it. Do not automatically edit broad profile/root ACLs or
add a trust override to pass. A functional SSH connection proves neither profile-wide immutability
nor the trust/effective rights of another workstation account. Those remain native acceptance facts.

Literal paths reject `%` tokens and `${...}`
environment expansion before key reads; `ssh -G` alone does not prove the eventual identity path.
On apply it validates `ssh -G` before and after atomic replacement: exactly one expected identity
and known-hosts file, no proxy or additional certificate, and the following effective baseline:

```sshconfig
    IdentitiesOnly yes
    PreferredAuthentications publickey
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    HostKeyAlgorithms ssh-ed25519
    StrictHostKeyChecking yes
    ForwardAgent no
    ConnectTimeout 10
    ConnectionAttempts 3
    ServerAliveInterval 20
    ServerAliveCountMax 6
```

The file explicitly uses the verified address as `HostKeyAlias`, disables DNS host-key trust,
key updates and other host-key sources, and uses the supplied `known_hosts` file. A successful
second apply changes no bytes. A failed apply restores the previous config where installed while
the ancestor boundary still passes, and retains `.om-candidate-*` / `.om-rollback-*` where present
for diagnosis. If the boundary changes, candidate creation, replacement, rollback and cleanup
refuse further writes; inspect the named paths and retained original before retrying.
Each alias has its own transaction. A changed destination never replaces another workstation’s key.

Windows OpenSSH has no client connection sharing: do not add `ControlMaster`, `ControlPersist`
or `ControlPath` ([Win32 OpenSSH scope](https://github.com/PowerShell/Win32-OpenSSH/wiki/Project-Scope)).
The timeouts retry failures and end dead sessions; they do not select a Tailscale path.

**The tailnet path to dev.** Forward WAN UDP `41641` only to `<dev_lan>:41641`, where
tailscaled listens and the OS firewall lets it in. `omctl link status --probe` tests the direct
path on demand. Never forward TCP 22, turn on Tailscale SSH, advertise routes or an exit node, or
add a VPN exception for 41641.

<a id="create-dev--edge-access"></a>
## Restricted gateway access

Use a separate restricted account and key. Configure the gateway address, dedicated user and
IdentityFile under `Host gateway` in the protected `/etc/ce-edge/client.conf`. Pin the host key
after verifying its fingerprint independently. The owner’s known-hosts file must also contain
the verified key for the gateway address. A changed key is a reason to stop and verify the
destination before proceeding.

The gateway enforces a forced command, disables forwarding and restricts sudo to the gateway RPC.
The connection carries a single JSON request and response. A general interactive login is not a
fallback for route operations. The operator handles account enrollment, route grants and server
maintenance.

**Narrow exception for governed gateway releases (`edge.release.install` and `edge.release.undo`).**
By explicit owner approval, those two fixed administrator operations alone may use the owner's
existing gateway SSH identity (`gateway-owner-key` in the secrets catalog) and `sudo -n` against
the same pinned gateway address and pinned `ssh-ed25519` host key, with per-operation owner
confirmation. No new account, SSH key, or sudo rule is created; `gateway-key` remains strictly
forced-command for `edge.health` and `edge.preview.*`, and neither release operation accepts free
commands, paths, or hosts.
## Create dev → workstation access

Keep each existing workstation-to-dev and dev-to-workstation identity. Give each additional workstation
its own identity. Preserve it in the existing `owner-recovery/ssh` location through the authorized owner
identity; vault readiness does not gate SSH setup or testing. Trusted-owner Orca may use configured
owner identities; explicitly confined workers still have `~/.ssh` hidden. Tailscale SSH stays off.

On the **Windows workstation, elevated PowerShell 7**, OpenSSH Server must already be installed
and have its host keys and default `C:\ProgramData\ssh\sshd_config`. Installation and initial host-key
creation are separate owner-authorized prerequisites: this script does neither, and never starts an
unconfigured server. To inspect/install the optional Windows capability use the native commands:

```powershell
Get-WindowsCapability -Online -Name 'OpenSSH.Server~~~~0.0.1.0'
# Only when installation is needed and authorized:
Add-WindowsCapability -Online -Name 'OpenSSH.Server~~~~0.0.1.0'
```

Complete any requested restart before configuration. If the config is missing, inspect the installed
`$env:SystemRoot\System32\OpenSSH\sshd_config_default` and create the default config deliberately.
Do not replace an existing config or regenerate existing host keys. Keep an independent local
administrator session available for rollback.

The target must be an enabled local administrator. Standard/domain accounts, alternate service
executables/config paths, security settings under `Match`, and `Include` require manual review.
Existing unrelated settings and all existing administrator keys stay in place. The script does not
change group membership or `AllowUsers`. The firewall admits **only the supplied dev address**, so
include any additional authorized callers in a separately reviewed policy rather than broadening it.

```powershell
$Server = @{
    WorkstationName = $env:COMPUTERNAME       # the registered workstation
    WindowsUserName = $env:USERNAME         # verify the intended local administrator
    VerifiedTailnetIp = (Read-Host 'Verified workstation tailnet IPv4')
    VerifiedSourceTailnetIp = (Read-Host 'Verified development host tailnet IPv4')
    PublicKey = (Read-Host 'Existing dev-to-this-workstation Ed25519 PUBLIC key line')
    SshdConfigPath = (Join-Path $env:ProgramData 'ssh\sshd_config')
    AuthorizedKeysPath = (Join-Path $env:ProgramData 'ssh\administrators_authorized_keys')
}
& .\machines\windows\Enable-WorkstationSSHServer.ps1 @Server          # review
& .\machines\windows\Enable-WorkstationSSHServer.ps1 @Server -Apply   # apply
```

It refuses conflicting directives or firewall rules, validates `sshd -t` and `sshd -T -C` for the
named user, requires `AuthenticationMethods publickey`, disables password/interactive/hostbased/GSSAPI
authentication and forwarding, and accepts exactly one listener at the verified IPv4 on TCP/22 owned
by sshd. Every effective firewall profile must be enabled with inbound blocking. The managed allow
must have the exact local/source addresses, port, program and service. A second owned rule,
`CE-Workstation-SSH-Other-Sources`, blocks TCP/22 at that local IPv4 from every IPv4 source except
the supplied dev address. It applies to any program/service at this exclusive SSH port, with no
interface, package or security-principal restriction. The exact complementary ranges and effective
filters are verified before starting sshd and on reapply. This preserves Tailscale's broad provider
allows and unrelated services: [explicit blocks take precedence over ordinary allows](https://learn.microsoft.com/en-us/windows/security/operating-system-security/network-security/windows-firewall/rules).
An overlapping authenticated bypass allow (or unknown override state) refuses before mutation;
such rules can [override blocks](https://learn.microsoft.com/en-us/powershell/module/netsecurity/new-netfirewallrule#-overrideblockrules).
Existing broad built-in OpenSSH/legacy workstation rules are disabled; other ordinary allows remain
unchanged behind the required source block. Both owned rules participate in rollback, and a
malformed existing owned rule refuses rather than being overwritten.
Both owned rules also require scalar unrestricted `DynamicTransport` (`Any`/`0` in the effective port
filter); arrays, non-scalar objects, proximity/Wi-Fi Direct, missing and unknown values refuse. Creation explicitly
requests `-DynamicTarget Any`, and before/after-start and unchanged-reapply checks read it back.
Program matching recognizes case/slash variants and `%SystemRoot%` / `%windir%` against the validated system
sshd path. Ambiguous program paths refuse classification; safely unrelated rules are left alone.

The transaction preserves all service dependencies while adding Tailscale, sets delayed automatic
startup and three restart attempts after 15, 30 and 60 seconds followed by no further retry,
with a one-day failure-count reset, and verifies those settings. An explicit final no-action entry
is required because [Windows repeats the last recovery action](https://learn.microsoft.com/en-us/windows/win32/api/winsvc/ns-winsvc-service_failure_actionsw).
Existing custom reboot/command recovery policies require manual review and are never overwritten. Config, public keys, ACLs,
firewall changes, dependencies, startup and recovery are restored after a failed apply; rollback
failure is reported explicitly. Failures retain a protected `.om-ssh-transaction-*` directory under
`C:\ProgramData\ssh` with `journal.json`, proposed files and originals for diagnosis. Inspect that exact journal
and any `rollback=failed` before retry. Successful transactions remove only their own rollback
material; an unchanged second apply does not restart sshd. No discretionary backups are made.

Before dev connects, read the workstation's Ed25519 host fingerprint **on the workstation**:

```powershell
ssh-keygen -lf (Join-Path $env:ProgramData 'ssh\ssh_host_ed25519_key.pub') -E sha256
```

On dev, collect a candidate with `ssh-keyscan -t ed25519 WORKSTATION_TAILNET_IP`, verify its
fingerprint against that independent reading, and only then place its line in `~/.ssh/known_hosts`.
Never add an unverified key or accept a changed one merely because the address is in the tailnet.
Add a separate dev alias for the new workstation and keep the existing aliases. In this example, use
the workstation’s configured name in place of `WORKSTATION_NAME`:

```sshconfig
Host WORKSTATION_NAME
    HostName WORKSTATION_TAILNET_IP
    User VERIFIED_WINDOWS_USER
    IdentityFile ~/.ssh/id_ed25519_example_client
    IdentitiesOnly yes
    PreferredAuthentications publickey
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    HostKeyAlgorithms ssh-ed25519
    StrictHostKeyChecking yes
    ForwardAgent no
    ServerAliveInterval 30
    ServerAliveCountMax 3
```

### Native acceptance still required

Linux/static and mocked PowerShell checks do not establish Windows ACL behavior, Windows OpenSSH,
firewall/SCM integration, either SSH direction or post-reboot access. On **each** workstation retain
native evidence of effective `ssh -G`, key fingerprints (never private keys), `sshd -T -C`, the exact
active firewall filters, listener owner/address, dependencies and recovery, successful second apply,
and successful workstation → dev and dev → workstation commands. For each workstation, `ssh WORKSTATION_NAME 'hostname'`
must report its configured name. Reboot the workstation only when authorized, then repeat those checks
after reconnecting without any manual service start. Keep access to the other workstations open
until that succeeds. A powered-off/asleep or disconnected laptop is unreachable; never weaken
host pins or authentication to diagnose it.

Portable regression command (requires PowerShell and OpenSSH on PATH):

```bash
pwsh -NoProfile -File tests/windows/ssh-regressions.ps1
OM_PWSH=/absolute/path/to/pwsh python3 tools/run-tests.py --only test_windows
```

## Common mistakes

- Linux commands run after `ssh HOST`, not at your workstation's `PS C:\...>` prompt. `$env:USERPROFILE` is
  PowerShell; `$HOME` is the Linux shell.
- A `.pub`, `authorized_keys` or `known_hosts` file is data. A "Permission denied" from typing its
  path is never fixed by making it executable.
- SSH setting names are not case-sensitive (user names are), so `sshd -T` output may not match a
  case-sensitive search. Use `omctl host check`, and never change SSH policy to satisfy a text
  match.
