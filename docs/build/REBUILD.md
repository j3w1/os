# Rebuild a development host from nothing

Replace `YOUR_MACHINE_NAME` in commands with the `machine_name` from your deployment settings.

This guide takes an empty ESXi virtual machine to a working development host. Each command says
which machine and shell it runs in. A capitalised word such as `COMMIT` or `PROJECT` is yours to
fill in; runnable commands never use angle brackets.

- **Already have a working machine?** Do not reinstall it; use [MAINTAIN.md](../run/MAINTAIN.md).
- **Gateway.** This release requires gateway settings. Public preview use is optional.
- **Where am I?** Once the kit is installed, `omctl host rebuild status` reads which stages
  are done and prints the next command. Run it after each step.
- A rebuild cannot restore secrets, private keys, sessions or project data by itself. Verify a recovery path before starting.

Every install stage verifies the release against its `SHA256SUMS` before it runs. **An error
means stop and look**: never run the next stage to see whether the problem clears.

## The short version

```bash
archinstall                                                 # on the Arch ISO (step 2)
# Copy, fill in and validate settings.toml as shown in step 4 before running install.sh.
sudo bash /root/om-bootstrap/os/install.sh dev preflight         # the right machine? (step 4)
sudo bash /root/om-bootstrap/os/install.sh dev home /dev/sdb     # format /home, then reboot (step 5)
(cd / && sudo bash /root/om-bootstrap/os/install.sh dev foundation --yes)  # packages, kit, tools, Orca (step 6)
sudo omctl link access dev plan                          # key-only SSH, firewall (step 7)
omctl host rebuild status                                # what is left, at any point
```

`foundation` is the last `install.sh` stage. Everything after it, including every later release,
is a `omctl` command.

## 1. Before you start

1. Make sure you can reach the ESXi console independently of the VM you are building.
2. Keep each workstation's SSH key for dev separate from its key for edge. Never copy private keys or
   Tailscale state between machines. Keep the existing router and VPN policy.
3. Download the release on your workstation. Take the full id of the newest merge commit on `main` from GitHub
   (the pull request page shows it) and open this address in a browser signed in to GitHub:

   ```text
   https://github.com/j3w1/os/archive/COMMIT.tar.gz
   ```

   It saves as `os-COMMIT.tar.gz` in your workstation's `Downloads`. Keep the commit id: steps 4
   and 9 use it. Unpack the archive to use the Windows scripts from your workstation.

   ```powershell
   $Commit = 'COMMIT'
   $Downloads = Join-Path $env:USERPROFILE 'Downloads'
   tar -xzf (Join-Path $Downloads "os-$Commit.tar.gz") -C $Downloads
   Set-Location (Join-Path $Downloads "os-$Commit")
   ```

4. Create the VM as [ESXI-ARCH.md](ESXI-ARCH.md#create-the-vms) describes. Match the CPU count
   to `dev_vcpu` and reserve all guest memory. For example, a tested machine had 24 vCPU, 64 GiB
   of memory, an 80 GiB system disk and a 620 GiB data disk for `/home`, both thin on `example-ds`.

## 2. Install Arch Linux

1. Follow the [installation checklist](ESXI-ARCH.md#archinstall) and check the target disk and administrator account independently. Until step 2b unlocks custom owner identities, this release requires the built-in owner identity in `kit/lib/om_settings.py` (`owner_name`, `linux_user`, `home`, and `github_user`); creating a different Linux user will fail settings validation in step 4.
2. On the **VM console**, as the configured owner user, turn on the services, join the tailnet and read the host key:

   ```bash
   sudo systemctl enable --now NetworkManager vmtoolsd sshd tailscaled
   sudo timedatectl set-ntp true
   sudo tailscale up --hostname=YOUR_MACHINE_NAME --accept-dns=false --accept-routes=false --ssh=false
   tailscale ip -4
   sudo ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
   ```

   Finish the Tailscale login in the browser it names; remove the old node with that name from the
   Tailscale admin console first, or Tailscale will append a suffix to the new name. Write down the new
   tailnet address and the host key fingerprint; never reuse the old ones.
3. Reserve the configured `dev_lan` address for the VM's network card on the router. Leave the guest itself on DHCP.

<a id="3-let-laptop-1-in-with-its-own-key"></a>

## 3. Let registered workstations in with their own keys

From **a registered workstation**, in PowerShell 7 and the
unpacked release folder from step 1. Repeat this enrollment for each registered workstation;
keep an existing destination key deliberately rather than overwriting it. The old section
anchor remains available. In the SSH examples below, `alex` is an example login; replace it with the machine's actual Linux login (the built-in owner login until step 2b unlocks custom owner identities).

1. Create this workstation's dev key only if it has none, and make the first,
   fingerprint-checked login:

   ```powershell
   $DevTs = Read-Host 'New development host tailnet IPv4'
   $Key = Join-Path $env:USERPROFILE '.ssh\id_ed25519_dev_os'
   New-Item -ItemType Directory -Force (Split-Path $Key) | Out-Null
   if (Test-Path -LiteralPath $Key) { throw 'Key exists. Reuse it deliberately; do not overwrite it.' }
   ssh-keygen -t ed25519 -a 100 -f $Key -C "$env:COMPUTERNAME -> development host"
   ssh-add $Key
   ssh -o HostKeyAlgorithms=ssh-ed25519 -o StrictHostKeyChecking=ask "alex@$DevTs"
   ```

   Answer `yes` only if the fingerprint matches the console's. Use the install password for
   this bootstrap login, then `exit`. Once key-only policy is active, enroll another
   workstation's **public key** through the console or an already trusted SSH session;
   do not turn password authentication back on or copy a private key between workstations.

2. Authorize the public key and prove key-only login. With the bootstrap connection available:

   ```powershell
   Get-Content -LiteralPath "$Key.pub" |
       ssh "alex@$DevTs" 'umask 077; mkdir -p ~/.ssh; cat >> ~/.ssh/authorized_keys; chmod 700 ~/.ssh; chmod 600 ~/.ssh/authorized_keys'
   ssh -o PasswordAuthentication=no -o KbdInteractiveAuthentication=no -i $Key "alex@$DevTs" 'hostname; id'
   ```

3. Inspect and retain the independently verified Ed25519 pin, then configure this destination
   with [the generic workstation client](../run/SSH.md#workstation-ssh-client-any-registered-workstation).
   Set `WorkstationName = $env:COMPUTERNAME`, `Destination = 'YOUR_MACHINE_NAME'`,
   `DestinationUser = 'alex'`, and the actual `$Key` path; an existing key may have a different
   filename. Apply only when its plan and safety checks pass. Finally, from a real terminal:

   ```powershell
   ssh -G YOUR_MACHINE_NAME
   ssh -t YOUR_MACHINE_NAME true
   ```

Use the same per-workstation enrollment for edge. Each workstation uses its own keys, and every host pin is checked
independently ([SSH.md](../run/SSH.md#workstation-enrollment)).

## 4. Copy the kit onto the machine and check it

Use the archive from step 1 to bootstrap a fresh VM without signing into GitHub.

1. In **workstation PowerShell**:

   ```powershell
   $Commit = 'COMMIT'
   $Archive = Join-Path $env:USERPROFILE "Downloads\os-$Commit.tar.gz"
   Get-FileHash -LiteralPath $Archive -Algorithm SHA256
   scp $Archive YOUR_MACHINE_NAME:/tmp/os-source.tar.gz
   ```

   Keep the SHA-256 printed on the workstation for the next step.

2. **SSH into dev**. Replace `WORKSTATION_SHA256` with those 64 digits. This must start
   with a fresh directory. If it exists or any step fails, stop and inspect the failure.

   ```bash
   sudo mkdir -m 0700 /root/om-bootstrap &&
   sudo install -m 0600 /tmp/os-source.tar.gz /root/om-bootstrap/source.tar.gz &&
   printf '%s  /root/om-bootstrap/source.tar.gz\n' WORKSTATION_SHA256 | sudo sha256sum --strict -c - &&
   sudo mkdir -m 0700 /root/om-bootstrap/os &&
   sudo tar -xzf /root/om-bootstrap/source.tar.gz -C /root/om-bootstrap/os --strip-components=1 &&
   sudo python3 -IB /root/om-bootstrap/os/tools/verify-release.py
   ```

   Expect `/root/om-bootstrap/source.tar.gz: OK` followed by `PASS release manifest`.
   Only then copy the settings template.

   ```bash
   sudo install -m 0644 /root/om-bootstrap/os/settings.example.toml /root/om-bootstrap/settings.toml
   sudoedit /root/om-bootstrap/settings.toml
   ```

   Fill in the actual deployment values, including the owner account, machine name, home device
   and gateway. Set `gateway.enabled = true` and supply its host and LAN address. Until step 2b
   unlocks custom owner identities, `om_settings.py check` requires `owner_name`, `linux_user`,
   `home`, `github_user`, and `gateway.enabled = true` to match the built-in values in
   `kit/lib/om_settings.py`. Choose `owner_name` and `github_user` before the first use. Changing
   either later does not lose data, but older board steps, waiting notes and open jobs under the
   old name are no longer recognised as yours; for `github_user` also sign in again and run the
   admin setup. Check the file against the machine, put it in place with root ownership and mode
   0644, then run the preflight:

   ```bash
   sudo python3 /root/om-bootstrap/os/kit/lib/om_settings.py check /root/om-bootstrap/settings.toml --machine --strict-perms
   sudo install -D -o root -g root -m 0644 /root/om-bootstrap/settings.toml /etc/om/settings.toml
   sudo bash /root/om-bootstrap/os/install.sh dev preflight
   ```

   `verify-release.py` refuses any file that does not match, or that the release does not list.
   The preflight may report `/home` as pending; that is expected. Fix a wrong hostname, address,
   clock or DNS before going on.

3. If DNS is unhealthy, repair it before anything is installed:

   ```bash
   sudo python3 /root/om-bootstrap/os/kit/bin/omctl link dns check
   sudo python3 /root/om-bootstrap/os/kit/bin/omctl link dns fix-dns          # plan
   sudo python3 /root/om-bootstrap/os/kit/bin/omctl link dns fix-dns apply    # asks APPLY-DNS
   ```

   It changes only the NetworkManager DNS settings of the default-route interface (`--device NAME`
   if it asks) and restores them if the change fails.

## 5. Prepare the 620 GiB /home disk

Nothing else may be running. Foundation requires a dedicated ext4 mount at `/home`. When preparing
a new data disk for that mount, the installer accepts only a blank disk of exactly 620 GiB.
This example uses `/dev/sdb`. Use the actual device name throughout, including in the confirmation.

1. Find the empty disk by its size, then format and mount it:

   ```bash
   lsblk -o NAME,SIZE,FSTYPE,MOUNTPOINTS,MODEL
   sudo wipefs -n /dev/sdb
   sudo bash /root/om-bootstrap/os/install.sh dev home /dev/sdb
   ```

   For `/dev/sdb` the confirmation is exactly `FORMAT /dev/sdb 620GiB`. Anything else cancels.
   A wrong size, a disk with data on it or an unexpected `/home` stops the script.

2. Open a **new** workstation session before closing the old one, and check the mount:

   ```powershell
   ssh YOUR_MACHINE_NAME 'hostname; findmnt /home; df -h /home; ls -ld "$HOME/.ssh"'
   ```

   `/home` must come from the new disk's first partition (`/dev/sdb1` in this example).

3. Reboot dev, reconnect and check again. The old home stays as a rollback copy until step 6.

## 6. Foundation: packages, the kit, the tools and Orca

1. On **dev**, start from `/` so Python cannot import modules from the login directory.

   ```bash
   (cd / && sudo bash /root/om-bootstrap/os/install.sh dev foundation --yes)
   ```

   `--yes` answers `INSTALL` and `PACKAGES`, so the full `pacman -Syu` runs unattended; a package
   conflict still stops it, and a generated file that differs still asks `REPLACE`. Leave `--yes`
   out to read each prompt yourself.

   Foundation installs the system packages, the kit and the `omctl` command, the generated
   configuration, the developer tools at the versions pinned in `kit/templates/toolchain.json`,
   and Orca (configured, not started). It also builds OM Hermes, which stays stopped until step 9.
   Every download is checked against a reviewed pin, lock or digest
   ([SOURCES.md](../reference/SOURCES.md#installed-third-party-code)). It logs in to nothing, starts no
   database and publishes nothing.

   It ends with one of two lines:
   - `Foundation complete: every declared component is installed`.
   - `Foundation INCOMPLETE`, with what is missing and why (exit 1). Fix the reason, then run
     `sudo omctl host update apply --missing`, which installs only what is absent.

2. Load the new environment and finish the home move:

   ```bash
   . /etc/profile.d/om.sh
   omctl host context
   sudo omctl host disk status
   sudo omctl host disk finalize apply
   omctl link dns check
   omctl projects check
   systemctl --failed --no-pager
   ```

   The finaliser removes `/root/home-before-data-disk` only after a new boot, with the data disk
   mounted and the authorised keys copied. If the configured `home` is outside `/home`, the
   finaliser refuses and leaves `/root/home-before-data-disk` in place because it only retires
   backups from a `/home` data-disk move. If foundation installed a new kernel,
   `omctl host update status` reports a pending reboot; the reboot in step 7 takes care of it.

## 7. Key-only SSH and the firewall

1. From a **fresh workstation session**, prove key login and passwordless sudo:

   ```powershell
   ssh -o PasswordAuthentication=no -o KbdInteractiveAuthentication=no YOUR_MACHINE_NAME 'hostname; sudo -n id'
   ```

2. In the **dev owner shell**, with the ESXi console at hand:

   ```bash
   sudo omctl link access dev plan
   sudo omctl link access dev apply   # asks APPLY-ACCESS; arms a five-minute rollback
   ```

3. In a **new workstation window**, the first command must work and the second must fail:

   ```powershell
   ssh YOUR_MACHINE_NAME 'hostname; sudo -n id'
   ssh -o PreferredAuthentications=password -o PubkeyAuthentication=no YOUR_MACHINE_NAME
   ```

4. In a fresh SSH shell, paste the exact commit line the apply step printed; never type the code
   yourself. Then reboot dev and check again.

Only the kit's own firewall table is managed; Tailscale's tables are left alone. SSH and Orca are
reachable only over the tailnet, and preview ports 20000–20999 accept only the configured gateway.

## 8. Log in to the providers

Follow [PROVIDERS.md](../agents/PROVIDERS.md) from the dev owner shell, one provider at a time.
Use your own Git author name in place of `alex`.

```bash
omctl auth check
omctl auth heal                    # read-only plan
omctl auth heal apply              # one provider at a time; approve device codes on your workstation
omctl auth login neon-context --org-id ORG_ID apply    # your Neon organisation id
omctl auth login neon-wrappers apply
omctl auth check --json            # the final live identity of every provider
omctl host check --auth
git config --global user.name 'alex'
git config --global user.email 'YOUR_ACTUAL_COMMIT_EMAIL'
```

Required: GitHub (the configured GitHub account), Codex (ChatGPT subscription), Vercel, DigitalOcean (`example`
context) and the Neon account. Claude and Junie each have their own section in
[PROVIDERS.md](../agents/PROVIDERS.md). A file being present never means a provider is ready. No login runs inside Orca or
a sandbox, and no API key replaces a subscription login.

## 9. Repositories, a worker test and Orca

1. Clone every registered repository, this kit included, install the release from its checkout,
   and prove the worker sandbox:

   ```bash
   omctl projects clone --all                   # plan: every project whose folder is empty
   omctl projects clone --all apply
   python3 ~/dev/os/tools/verify-release.py
   sudo omctl host update apply --commit COMMIT # main's full id: step 1's, unless main moved
   sudo omctl host update integrity
   sudo rm -rf /root/om-bootstrap                   # only now: ~/dev/os replaces it
   omctl agents test example.com apply
   omctl agents run apply example.com bash
   ```

   From now on releases come from `~/dev/os` ([MAINTAIN.md](../run/MAINTAIN.md)). In the
   nested shell, `omctl agents status` shows the worker and `exit` returns to the owner shell.
   The test checks concrete boundaries; it does not prove protection against a hostile user.

2. Start Orca, pair the registered workstations and phone ([ORCA.md](../agents/ORCA.md)), then give Orca the projects and skills:

   ```bash
   sudo omctl host orca start apply
   omctl host orca pair desktop                 # paste the offer into your workstation's Orca
   omctl host orca repos apply                  # every cloned project, with its ~/worktrees base
   omctl host orca skills apply
   ```

   Never register the gateway as an Orca SSH host and never install Node on it.

3. Check Orca's own default worktree folder. When it is not `~/worktrees`, the command fails and names
   the one step in Orca Settings on a paired device; do that step and continue:

   ```bash
   sudo omctl projects orca-default ~/worktrees
   ```

4. Start OM Hermes and restore its memory and history from the state repository
   ([HERMES.md](../agents/HERMES.md#set-it-up)):

   ```bash
   sudo omctl host hermes start apply
   sudo omctl host hermes recover apply        # first run: creates the deploy key and prints the gh steps
   sudo omctl host hermes recover apply        # then: restores the latest preserved state
   ```

   Its Codex sign-in and Telegram bot token are never preserved; redo them as [HERMES.md](../agents/HERMES.md#set-it-up) describes.

## 10. Gateway access

Use [restricted gateway access](../run/SSH.md#create-dev--edge-access) if you will serve temporary previews.
The settings file requires gateway values even when you use only the private tailnet viewer.

## 11. Previews

Read [PREVIEWS.md](../run/PREVIEWS.md). Plan before applying and verify from outside the host.
## 12. Acceptance and a snapshot

1. Check the whole machine:

   ```bash
   omctl net status
   sudo omctl host update integrity
   omctl projects check --deep
   omctl host check --full --edge --auth
   omctl agents test example.com apply
   omctl preview list
   omctl host rebuild status
   ```

2. Finish the host checks in [ESXI-ARCH.md](ESXI-ARCH.md#host-and-benchmark-checks): memory
   reservation, ballooning and swapping, datastore space, time, autostart and the benchmarks.
3. Keep evidence under `~/.local/state/om/reports`, not in a repository.
4. Drain jobs, shut dev down cleanly and take a disk-only snapshot without memory
   ([ESXI-ARCH.md](ESXI-ARCH.md#baseline-snapshot)). Check reboot and clients, then delete the
   snapshot within the short validation window.

Record real machine acceptance separately from mocked checks.

## 13. The OS administrator

Foundation installs the administrator and starts none of it. One setup, from your own SSH login on
dev, makes OM Hermes your administrator once its Telegram settings are in place
([HERMES.md](../agents/HERMES.md#set-it-up), step 5) and no Hermes chat is open:

```bash
sudo omctl host hermes telegram apply      # the bot token, at a hidden prompt; skip if docs/agents/HERMES.md stored it
sudo omctl host admin setup apply
```

Run each without `apply` first to read its plan. Setup takes your GitHub login and numeric id from
your own `gh` login, moves the bot token into the relay's root-only custody, starts the relay, the
executor sockets and Hermes in relay mode, runs the boundary probe and turns on monitoring. There is
no separate activation step. What Hermes then does for you is in [ROLES.md](../agents/ROLES.md),
and its operations in [ADMIN.md](../run/ADMIN.md).

From here, follow the machine at the configured `web_address` or with
`omctl net status`, and install releases with [MAINTAIN.md](../run/MAINTAIN.md).
