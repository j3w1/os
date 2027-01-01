# Keep it current

How to install a new release of this kit, update the machine underneath it, and repair the
`omctl` command. To build a machine from nothing, use [REBUILD.md](../build/REBUILD.md).

## See where the machine stands

```bash
omctl host update status          # what is installed, what is waiting, what needs attention
sudo omctl host update integrity  # are the installed files exactly what the release shipped?
```

`update status` exits 1 when something needs attention: a release or Orca settings waiting, tools
newer than the pins, or a new kernel waiting for a reboot. The last two are your decisions, and it
labels them so. Add `--json` for the machine-readable form.

On installed OS, `omctl host update status` compares the installed version and commit with
the newest published release on GitHub, including pre-releases. If the lookup fails, status
shows **not checked**. A matching version with a different commit requires investigation.
The Workboard reads the release list from the background GitHub cache.
It marks a pre-release separately from Latest and uses the installed receipt for the current
version. A commit on `main` is **merged**. It becomes **released** on this host when the
installed commit contains it. If local history cannot prove containment, the board reports
the comparison as not checked. A stale list cannot establish current publication status.

Live tailnet link latency on the System page (for configured workstations, the phone, and
`ce-edge`) is sampled inside the existing `om-comms.service` collector over Tailscale's
observation-only LocalAPI (`/localapi/v0/status` and `/localapi/v0/ping`), pushed over the private
`/run/om-admin/om/link-latency.sock` subscription to `/api/om/comms/stream?scope=links`. The root
socket admits only the OM Browser controller (verified owner UID, exact systemd unified cgroup,
normal `NoNewPrivileges=1`, pinned by `om_peer`), so non-viewer local connections trigger zero probes.
Sampling runs in one 2 s in-memory batch (150-sample ring, 30 s backoff for non-responding peers) while
a System latency stream or an authenticated Phone picture WebSocket is connected. It stops after the
last viewer disconnects, writes no per-tick disk history, and reports unavailable if `tailscaled`
refuses or is offline.

## The confirmation words

Risky steps stop and ask you to type a word. A wrong word, an empty answer or no terminal cancels
the step and changes nothing.

| Word | Asked before |
|---|---|
| `PULL` | moving the checkout forward to the newest reviewed commit |
| `INSTALL` | replacing the installed kit (the old copy is kept for rollback) |
| the full commit id | root installs a commit on dev, unless `--commit` names it without `--tag` |
| `PACKAGES` | an Arch package transaction |
| `REPLACE` | overwriting or removing a hand-edited generated file (read the difference first; may also be given by j3w1's verified tap on a `dev.config.replace` confirmation card bound to the exact diff digest delivered via `owner.file.send`, never by an agent) |
| `DRAINED` | stopping Orca (`DRAINED` may also be given by j3w1's own verified tap on a drain confirmation card (`dev.orca.maintain` with `drain:true`) that lists every live session; never by an agent). Once Orca runs under `KillMode=process`, live terminals and agents keep running across an Orca-only stop or update; before that first restart (old `KillMode=mixed`) and on a reboot, every live terminal and agent ends |

`--yes` answers `INSTALL` and `PACKAGES` for unattended runs, and pacman then takes its own
default answers. `--activate` answers `DRAINED` for `--orca` or `--all`, when you have drained Orca
yourself. Nothing answers `REPLACE` in advance.

Governed maintenance uses [OS's existing drain gate](ADMIN.md#orca-maintenance), with
[Director safe-point coordination](../agents/ROLES.md#who-acts). These operations never answer the
interactive confirmation words for an agent.

Confirmation words `REPLACE` and `DRAINED` come from j3w1, typed at a terminal or by his verified card tap;
never by an agent.
`REPLACE` is asked when a managed file was edited by hand — either typed after reading the difference at a
terminal, or given by j3w1's verified tap on a `dev.config.replace` confirmation card that summarizes each
supported hand-edited managed file (generated kit files, `/etc/shells`, `/etc/php/conf.d/60-om.ini`,
managed Hermes files, Orca unit and retired Orca drop-ins, and retired ledger entries) with action, line
count, and disclosed live effects, displays the exact diff SHA-256, and replies directly to the full
byte-exact diff attached via `owner.file.send` (a changed diff, an unsupported drifted path such as a
non-symlink command alias, or a tap outside the conservative 15-minute window fails closed).
`DRAINED` is asked before Orca stops — either typed (or pre-answered with
`--activate`) at an owner SSH terminal, or given by j3w1's verified tap on a `dev.orca.maintain` (`restart`
or `update` with `drain:true`) confirmation card that lists every live session by plain name and count and
binds their complete local and cgroup-reconciled session identity and label digest. Once Orca runs under
`KillMode=process`, an Orca-only stop or update keeps live agents running; before that first restart (while
Orca still runs under `KillMode=mixed`) and on a reboot, live sessions end. While a drain card is
out (or preparing to stop), OS holds new Pod dispatches and governed session starts,
finishes all blocking prep before the final complete fresh local census immediately before the stop, and
refuses any mismatch, unlisted background activity, incomplete census, or tap outside the conservative
15-minute window; because Orca has no native admission freeze for direct local panes,
a terminal opened in the last moment before an old-mode stop may also end. A drain never parks,
retires or edits a role record or receipt, so any seat that did end becomes owed and #684 resumes it in its same
session. The current recovery reader records ended terminal handles as manual holds once Orca is ready.

OS uses Pod's owner-side soft drain with a reason naming the card and a TTL matching its remaining
lifetime. Pod 0.23.25 and later honor these holds for follow-ups. Older versions allow follow-ups through,
so the final census also checks for sessions they start.
The `om-drained` owner fence requires Pod 0.23.26 or later. Older versions can clear an owned hold.
OS preserves independent provider holds and lets the TTL expire when ownership is unclear. A provider that
quota or j3w1 already holds counts as held: the card goes out, OS drains only the others, and the last step
before the stop refuses if that hold ended meanwhile.

## Install a release on dev

The installer requires a valid `/etc/om/settings.toml` and checks it before applying a release.

### Check an OS release

Use the OS command from an owner SSH session. The first command checks the newest
published release, including pre-releases. The second checks a particular tag.

```bash
omctl host update apply --check-only
omctl host update apply --check-only --tag v0.6.630
```

The check prints the tag, commit, Git tree and both SHA-256 digests. For offline repair,
save the verified tag, reviewed full commit and **Archive SHA-256** on a trusted device
separate from the archive. The check deletes its temporary copy. It never installs a
release or prepares a persistent copy for installation.
A tag on its own cannot install a release.

### First switch and manual upgrades

For the supervised switch and later manual upgrades, use a separately verified archive.
Ensure no other update runs during the entire manual procedure.
Before executing anything in it, verify its digest and GitHub build proof for the reviewed
tag and exact commit. Have the operator prepare the root-owned copy and record described
below. Never use a writable checkout or run a plain installed updater for this switch.

Use `NEW` below as a placeholder for the absolute path
`/var/lib/om/release-src/<first 12 commit digits>-<numeric suffix>/tree`.
Root must own the protected base, containing folder, tree and sibling `source.json`.
None may be writable by group or others. The existing record uses these fields.

- `schema_version` is 1. `commit` is the full reviewed commit. `source_tree` is the full
  Git tree ID from the verified archive. They must match `commit` and `tree` in `RELEASE.json`.
- `path` names that exact absolute tree directory. Keep `subject`, `origin`, `checkout`
  and `files` from the protected copy preparation, with `state` set to `verified` and
  `reason` set to null after verification.
- The release version comes from `VERSION` and must match `RELEASE.json`. Do not add
  a version field to `source.json`.

From the owner's SSH login, substitute the verified protected tree path for `NEW`. Check the
settings against the machine before applying the release. The check applies no settings.

```bash
sudo python3 -I -B NEW/kit/lib/om_settings.py check /etc/om/settings.toml --machine --strict-perms
sudo python3 -I -B NEW/kit/bin/omctl host update apply --no-pull
```

This local handover needs no Git fetch or GitHub download. Use a fresh protected copy
and its own record for each version, including an upgrade from 0.6.630 to 0.6.631.
Afterward, check `sudo omctl host update integrity` and confirm the installed
`release.json` names the intended version, commit, tree and manifest digest.

### Move the installed layout

This one-time transition requires the owner's approval **on the day of installation**.
Use the exact published release that passed the offline rehearsal. Do not run the
move from a checkout, the installed kit or a folder that the move will rename.
Keep a tested independent console available. Keep the original SSH session open.
Save handovers for all seats. Complete the approved shutdown of Orca and all jobs
first. Keep every other update and configuration writer stopped until verification.
Nobody changes system files, SSH, sudo or units during the move.

Before the move, check the following conditions. A refusal names the affected
file, unit or permission bucket. Keep the existing setup intact while you
resolve it.

- Check `tailscale serve status --json` before shutdown. A proxy to the old
  browser UI socket on any port blocks the move, as does an unreadable Serve
  configuration. The mover never changes Serve. If the old unnamed viewer
  owns the mapping, use `sudo omctl host browser viewer disable apply` on
  the old installation before the move. Verify unrelated mappings remain
  intact. Keep the unnamed viewer disabled until the move is accepted
  or the return is complete. Only then use the installed version’s
  `sudo omctl host browser viewer enable apply` to restore it.
  A private name’s TCP forward and a gateway door are separate configurations.
- Keep project names and settings filenames intact. The mover locates each
  record by its directory move and checks the project in each lead record.
- Claude browser permission rules in allow, ask or deny prevent this move.
  The mover does not translate rules. Do not delete them to get past the check.
  Rules added after the move stay as written on return. Review their scope
  before using the browser again.
- The three Neon launchers must match a supported writer if they use the old
  library. Resolve an unrecognized launcher with its owner.
- Every parent must be a real directory owned by root or the recorded owner
  of that tree. System paths require root. Group and other writes are forbidden
  except on the exact refresh, browser runtime, X11 and phone data directories
  with their configured owners, groups and modes. Never replace a missing shared
  parent with a guessed directory or a link. If return reports an unsafe parent,
  keep the original login open, restore that directory and repeat `--back`.
  Keep the journal, archive and saved copies in place.
- Check the installer staging names before shutdown, including `.omctl.new`,
  `.om-sudoers-check`, the engine stage and link, configuration staging files
  and both layouts' Hermes skin, script and environment staging files. An
  occupied name, even a dangling link, blocks the move. Preserve interrupted
  writes. The mover checks again before access, installation and Hermes setup.
  For a conflict before shutdown, “Nothing was changed. Do not start line 1.
  Send this line to the OS lead.” If the first move command refuses before
  access after shutdown, start Orca again and tell the OS lead.
- Before shutdown, check that the installed file inventory lists both
  `/etc/hermes/config.yaml` and `/etc/hermes/.env` if either exists. Verify
  both fingerprints. The mover refuses a missing partner, an unrecorded file
  or changed contents before access. A machine without either file can proceed.
  On a saved launch the files must still match both inventories.
- Check the Hermes workspace’s `AGENTS.md` entry without following it. The
  mover carries the two known absolute links to `/etc/om/AGENTS.md`, including
  the obsolete link to `/etc/ce-devbox/AGENTS.md`, even if the build is deferred.
  A personal file or another link stays untouched. This does not make Hermes
  load instructions outside its workspace. After undo compare the original
  entry type, target and ownership, even when the original link was broken.
- When the browser engine changes, the installer keeps the new version and
  the previous one. Before it prunes any older directory, the mover checks
  the completion marker and derives the directory name from the package and
  lock files without following links. An unproved directory blocks the move.
  The selected and requested versions need the same proof. If present,
  `current` must be the installer's link to a single sibling version.
  Undo leaves the new engine selected and does not recover pruned versions.
- An existing browser download folder requires a committed activation record,
  both matching service drop-ins and the active managed mount. An ordinary
  folder or interrupted migration blocks the move. Keep the files intact.
  **Before shutdown, after the move and after undo**, run
  `sudo omctl host browser status --json` on the server before resuming work.
  Check `download_cap.ok` and `activated` are true, `state` is `ok` and
  `loop_discard_max_bytes` is present and zero. Check `mountpoint` against
  the owner's `Downloads/ce-browser` before and on return, or
  `Downloads/om-browser` after the move. The privileged check verifies the
  exact `downloads.img` backing file for that layout, offset zero,
  2,000,000,000 bytes, ext4, `rw,nodev,nosuid,noexec` and nodiscard.
  Compare `backing_file` with `image_path`. Missing proof blocks acceptance.
  A memory mount in rehearsal cannot prove the backing file or browser startup.
- Planning and the checks before access and shutdown read the marked
  Chromium profile’s `Default/Preferences`. A missing file is fine when the
  browser never ran (no `Preferences`, no `Last Version`, no marker and no
  rollback copy). Forward checks refuse a `Preferences` file or written result
  above 1 MiB, a download or Save As folder string that is not in plain normal
  form, an unsafe or unreadable file, or a missing, invalid, oversized
  (> 4096 characters) or `restore_generation`-bearing profile marker. With
  Chromium stopped, the mover updates the download and Save As folders when
  they point to the old browser download root or below it. Undo maps every
  current normal-form value at or below `Downloads/om-browser` back to
  `Downloads/ce-browser`, including a newly selected subfolder or a field
  that already named the new location before the move. That field can differ
  from its original value because undo removes the new folder. Other choices
  and unrelated browser changes stay intact. If an odd folder or unreadable
  settings appear on return, the mover leaves them alone and names the file
  (and odd field) to check. A changed data root or an open writer still blocks
  an unsafe return. After the move and after undo, verify an ordinary download
  and a Save As in the actual mounted directory. A successful save alone can
  hide a file written outside the capped mount. Keep profile contents out of
  reports.
- **No package updates from start until acceptance.** Run no package update
  (system, OS or manual) from before line 1 until the move is accepted.
  Compare the installed Chromium version (`/usr/lib/chromium/chromium --version`)
  against the profile’s `Last Version` before starting the move and again
  before acceptance. Stop the browser (`sudo omctl host browser stop apply`)
  and quiesce its session writers before the move, verify inactivity, and copy
  the whole stopped browser folder (`~/.local/share/ce-browser`) with owners,
  modes and timestamps preserved into a root-only mode `0700` sibling
  `/var/lib/os-move/browser-before-<date and time of the copy>` beside
  `/var/lib/os-move/tree`. Compare the copy’s directory tree, metadata and
  regular-file SHA-256 digests against the stopped source before starting
  line 1, and retain it until acceptance and recovery sign-off. Forward
  refuses at planning, right before shutdown and right after shutdown (before
  the first rename, triggering automatic undo) if installed Chromium differs
  from `Last Version`, `Last Version` is missing or unreadable on a populated
  profile, any `.partial` entry sits in `rollback/`, or the marker is invalid,
  carries `restore_generation` or exceeds 4096 characters. A manual `--back`
  after a completed forward move refuses before any change (leaving `move.json`
  byte for byte unchanged) on a version mismatch, missing or unreadable
  `Last Version`, or `.partial` entry in `rollback/`. Right before starting
  services in either direction, any mismatch is reported plainly with
  `/var/lib/os-move/browser-before-*` and one next step — leave the browser
  off (`sudo omctl host browser stop apply`) and mail the lead — repeated in
  the summary at the end. Because the browser is stopped before the move, the
  first start afterwards is by hand (`sudo omctl host browser start apply`)
  only after rechecking the Chromium version comparison, rollback folder,
  marker, download mount and absence of pre-start warnings.
- Leave `/etc/ssh/.os-move-sshd_config` free. The mover reserves it exclusively
  for each validation. An unrelated unit that the installer would retire
  blocks the move, including a disabled one. Check the operator's inventory
  before starting. The mover checks again before installation.

1. Follow the archive and build proof checks above. On a protected filesystem,
   prepare the verified tree at `/var/lib/os-move/tree`. Its parent must be root-owned
   mode 0700. Prepare the sibling `source.json` described above using the actual tree
   path and the verified `manifest_digest` of `SHA256SUMS`. Check root ownership and
   contents before executing anything. Confirm the installed release has a clean
   integrity report, the independent backup has been read back, and there are no open
   protected cards (`omctl tasks needs-you`) and no open or unknown admin operation
   (`sudo omctl host admin ops`) before starting. Pre-move finished operation results
   remain in `/var/lib/private/ce-govx` (not moved; finished operations keep their
   recorded state without needing that folder) and are removed only during
   post-acceptance cleanup, not by the mover.
2. From the owner's original SSH session, run the move command below. Review the
   commit against the approval. The move records its plan, saves the original SSH
   configuration, reads every SSH drop-in and checks the complete candidate with
   `sshd -t -f` and `sshd -T -f` before publishing it. Wait for the service log to
   confirm the access step finished before opening the second connection.

```bash
sudo python3 -IB /var/lib/os-move/tree/tools/move-layout.py
```

3. From a second, newly authenticated SSH connection without multiplexing, run the
   access-proof command below. It proves the login and sudo before retiring either original
   policy. The mover checks the proven SSH inputs again before removing old files
   and publishing the wildcard. If it names a login conflict, keep the working
   session open. A new include link or an unsafe main file blocks return before
   displacement. Have a person resolve the named conflict and repeat `--back`.
   A changed or removed unmanaged regular include stays as found. Check the
   notice and the SSH validation result. If a person edited the protected
   `sshd_config`, return preserves the edit under `/var/lib/os-move` in a
   root-only copy named by digest, reports its path and the original mode,
   and restores the original configuration. The saved edit is inactive.

   Both directions check for unexpected slice members and queued jobs at
   preflight, before stopping services and before stopping the empty slices. Each
   check names blockers and allows up to 100 seconds for them to finish.
   That wait also covers old Hermes builds, boundary probes and snapshots
   outside the slices. The boundary probe normally finishes well inside the
   wait. The mover never stops these old helpers. If one is still busy, wait
   for it and any automatic return to finish before following the retry
   instructions below. A failed or incomplete read stops the attempt.

   Before stopping timers and paths, the mover blocks new starts of both layouts'
   triggers. Existing sweeps can still use their sockets. After the first sweep
   check it blocks service and socket starts, including accepted request
   instances and Orca. These temporary systemd conditions persist through a
   reboot. They leave SSH, sudo, networking, necessary mounts and the recovery
   commands independent. Do not remove them, restart services or launch jobs
   by hand. The mover records their names before arming them and removes only
   its own files when the selected layout is ready to start.

   A running monitor has up to 300 seconds to finish. The two projections and
   comms can end with their timers. After stopping sockets, the mover allows
   accepted requests up to 100 seconds together, checks scheduled jobs again
   for up to 300 seconds and stops triggers again. Before service shutdown the
   forward move allows known open operations up to 100 seconds. Unknown or
   unreadable records block it immediately. On return, operation records alone
   trigger warnings. A live request, active writer or queued start can still
   block unsafe changes. The mover checks services again to catch a late start,
   including a phone connection during login. The original activity list is for
   restart. Activation requested by the installer is deferred until release.

   **Let each wait finish. Do not interrupt the program because it appears idle.**
   The waits in forward shutdown add up to 16 minutes 40 seconds, or 18 minutes
   20 seconds including preflight. On manual return the waits can add up to
   20 minutes 5 seconds, including both preflight checks and up to 105 seconds
   for Hermes installation units. Allow up to 15 additional seconds in either
   direction for the final scheduled-job readback. Commands, reads, backup, installation and
   recovery take additional time. These totals exclude any wait before a retry.

   After stopping services, the downloads mount and empty slices, the forward
   move checks for open operations once more and verifies the backup (measuring
   its duration separately —
   including the full stopped Hermes state in `/var/lib/os-move/before.tar`, which requires
   free space on `/var` and stays untouched until the undo of the rename is closed and
   `/var/lib/os-move` is removed after a clean readback; five exact heavy subtrees that come
   back by renaming — rollback snapshots, tool installers, Orca update staging, the phone
   image store, and old browser rollback versions — are listed with their sizes before the
   stop and left out of the tar copy), renames the layout, moves the old phone image store
   aside to `/home/om-phone/.os-before-phone-store` (removed only together with
   `/usr/local/lib/.os-before-move` and `/opt/.os-before-hermes` after the rename is
   accepted; the phone loads its pinned-digest image on first start while keeping existing
   Android data and ADB keys), installs the verified release and starts services.
   Unit-derived Watch alert keys (`dev/failed-unit:om-*` and `service:om-*`) follow the new
   unit names, so a pre-move open unit alert can notify once under the new unit key after
   cutover. The command returning only proves dispatch. Inspect `/var/lib/os-move/steps.log`
   and `journalctl -u os-layout-move -f`.

```bash
sudo python3 -IB /var/lib/os-move/tree/tools/move-layout.py --prove-access
```

4. **Hermes rebuild and readback (same window, while `--back` stays open).** The
   previous Hermes runtime folder is moved aside to `/opt/.os-before-hermes` while
   its build cache moves in place to `/var/cache/om-hermes-build`, so the installer
   rebuilds Hermes into `/opt/om-hermes` during step 3 when network is available.
   Do not run `sudo omctl host update apply` while `--back` stays open: an ordinary
   update runs rollback retention (which can prune pre-move rollback snapshots
   excluded from `before.tar`) and can select a newer release. When
   `/opt/om-hermes/current` is present, verify `om-hermes.service` is active (or
   start it with `sudo omctl host hermes start apply`) and answers
   `omctl host hermes status`. If `/opt/om-hermes/current` is absent (for example
   after a transient network error), the move defers starting `om-hermes.service`
   and reports `Hermes: not started, rebuild owed` — never treat that as green.
   Either run the Hermes-only rebuild below (allowed only when the move finished,
   the undo of the rename is still open, and nothing else is running), then start
   Hermes (`sudo omctl host hermes start apply`) and verify `omctl host hermes status`,
   or return with `--back` (which restores `/opt/.os-before-hermes`,
   `/etc/hermes/config.yaml` and the matching saved Hermes state even if the new
   Hermes already ran once) and make a new rehearsed attempt.
   Undo does not restore the previous mode of the `/etc/hermes` directory
   or remove a newly created `hermes.json`.

```bash
sudo python3 -IB -c "import json, pathlib, sys; sys.path.insert(0, '/usr/local/lib/om/lib'); import om_hermes_paths as hp, om_hermes_update as upd; print(upd.stage(hp.pin_of(json.loads(pathlib.Path('/usr/local/lib/om/templates/toolchain.json').read_text()))))"
```

If you enabled the unnamed viewer on the new layout, disable it before a planned return
with the new kit’s `sudo omctl host browser viewer disable apply`. Check
`tailscale serve status --json` for removal of the new viewer mapping and
preservation of unrelated entries. Never delay an emergency return for this.
Undo leaves Serve unchanged. If the new mapping remains, keep the old viewer
off and report the mapping to the OS lead before trying to enable it.

Through `creators-off`, a failure during shutdown, operation checks, backup or partial
retirement of startup definitions triggers automatic undo. This step retires only
recorded tmpfiles and sysusers definitions with verified contents. The installer
creates their replacements after the renames. On return, `back-creators-off` retires
the replacements before reverse renames. The original definitions return after
the last rename. A missing or corrupt `before.tar` blocks restoration. Keep the
journal and repair the backup before repeating `--back`.

If the move stops before it attempts to retire startup definitions, return can
restore access and restart the original services without waiting again for busy
requests. From the first attempt at `creators-off`, return checks for live
requests before touching the moved data, including on a retry. If the journal
shows `back-requests` and `waiting`, a handler was seen running or queued.
A running handler can take up to **30 minutes** from its start to end.
An `unreadable` entry means two reads failed. Neither entry proves the
request is still open. End nothing by hand. Leave Orca stopped. Wait five
minutes, repeat the same `--back` command and check the returned layout again.
If a read error persists or the wait lasts 40 minutes, stop and get help
through the independent console. Never start a new attempt with an open journal.

Return checks writers at both the current and destination paths, including
restored Hermes state. Follow any instruction to leave a directory before
retrying. The original browser policy directory returns intact. The new
directory, including interrupted writes, is preserved separately at the path
reported in the log. A failed service start after release is reported by name.
Keep the log for the lead.

Before removing new configuration files, return compares them with the
installed inventory. If the digest differs or cannot be read, it keeps a
private copy named by digest under `/var/lib/os-move`. The log names each
source and copy. If there is no space, keep the originals in place and
resolve the space problem before repeating `--back`. Return parks each live
Hermes directory once, even when archive extraction needs another attempt.
If the journal was already retired when recovery stopped, `--back` says
“No move in progress.” Check the returned journal and archive together.
A later backup preserves a leftover `before.tar` as `before-orphan-<number>.tar`.

Before shutdown, retry the first command only if access has not finished. Use
`--prove-access` once after a fresh login. If the machine restarted at that pause,
use `--back`. Once shutdown begins, never resume a stopped forward move. If the
automatic return has not finished, use `--back`. From `agents` onward only
`--back` is available. If preflight names a foreign job, let it finish or arrange
its approved stop before retrying. If a busy slice triggers automatic undo, verify
the return and start Orca for the lead to investigate. A busy request that
caused a completed automatic return allows one retry after five minutes if the
machine did not restart.
If the original login is lost, the old or new policy fails, a record differs, or
the installed identity or integrity check fails, keep services and seats offline.
If `os-layout-move.service` is still running, stop it first with
`sudo systemctl stop os-layout-move.service`, then use the independent console or
original SSH session to start the undo of the rename with
`sudo python3 -IB /var/lib/os-move/tree/tools/move-layout.py --back`.
It refuses while `os-layout-move.service` is active, checks the reversal plan
synchronously, reserves `reversing` in `move.json` under lock, runs the undo of
the rename in its own `os-layout-back.service` from `/var/lib/os-move/tree` (even
if `/usr/local/lib/om` is damaged or missing), and prints
`journalctl -u os-layout-back -f`. A duplicate `--back` while the undo is running
is refused in one sentence; `--back` works from every stop, also when `--back`
itself was broken off (power, reboot, kill), any number of times — repeat the
exact same `--back` command to continue cleanly from `move.json`. Keep the backup
and log for diagnosis. Confirm the original release identity and integrity before
resuming work. After a verified return, start Orca even if the undo log names
role records left unchanged. The lead checks each named seat afterwards and
reconciles it if necessary. A conflicting or new role stays intact while the
rest of the installation returns. The log also names settings preserved aside.

Keep the recovery names in the log and the closed journal. Before extracting
the backup, return saves changed ordinary files, including a later edit to
`.zshrc`, in protected `return-copy-*` files under `/var/lib/os-move`.
It parks entries with extra metadata, unexpected links and other occupants
without replacing an earlier save. Look for parked launcher edits with old
paths at the top of the owner's home under `.os-back-aside-*`. The mover
also keeps `.os-return-*` entries outside scanned settings folders. Check
the source and destination in the log before recovering an edit.
Each interrupted Hermes extraction can
leave a separate `.os-return-partial-*` tree beside the original live tree's
`.os-return-hermes-state-*` copy. Allow disk space for those copies and the
next extraction. If storage is short, keep the originals and saved copies,
resolve the space shortage and repeat `--back`. Never clear files by pattern.
Only a completed backup receives an archive number. An attempt that ends
before backup leaves an earlier loose archive for the next backup to preserve.

The installer may leave one extra line in each of `.bashrc`, `.profile`,
`.bash_profile` and `.zprofile` after return. It sources
`/etc/profile.d/om.sh` only when readable. Verify that file is absent and
record any differences in these four files before accepting the return.

If the layout returns but the log names unrestored agent files, leave Orca
stopped. Resolve the named files and repeat `--back`. The retry checks for
Orca processes and finishes the agent files. On the same boot it leaves
recovered services running. After a restart it repeats startup and verifies
the mount again. Check the logged locations of preserved wrapper edits and
plugin files.

**A restart during the move ends the attempt for that day.** After returning to
the old version, a second attempt requires a separately approved restart on a
later day. This rule takes precedence over the busy-request retry. The next
preflight may report `Target exists` for `/run/om-hermes`, `/run/om-secrets`
or `/run/om-owner-pts`. Do not delete those folders or their contents by hand.

After every return, repeat the privileged download check above. Verify that
`browser.json` selects the original native host and its exact manifest is back
with the recorded contents, ownership, permissions and executable path.

After a completed move, compare the installed commit and tree with the release,
run `sudo omctl host update integrity`, check the active units, repeat the
privileged download check above, then
verify a fresh login and sudo from each registered workstation. Verify the
private gateway, browser extension connection, saved sign-ins, Telegram in both
directions, Watch, scheduled digest, seat identities and pending requests. The
`review-risk-paths` list and renamed files change in the same release; after
installation run `python3 -I /usr/local/lib/om/lib/om_review_risk.py BASE CANDIDATE`
once on a change of an `om_admin` file and verify that it exits `1` and demands
the card. The registered Analysts project keeps its existing real folder and conversation
IDs. If any check fails, stop the return to service and follow the rollback
procedure. Reboot and restart seats only in the approved window. After the move is
accepted, update the private copy of the settings through the lead who keeps it; its
README names the new path.

### Install a verified release on OS

Install the first release with this updater by hand using the
[verified manual procedure](#first-switch-and-manual-upgrades).
The following commands require that updater on the host and a target that checks
the starting release under the transaction lock. Earlier targets such as
`v0.6.630` require the manual procedure with no other update running.
If a release expects different OS folders, accounts or services, the automatic
updater stops before changing the machine. Follow that release’s manual migration
steps with no other update running. The ordinary manual upgrade assumes the same layout.

Review the full commit on GitHub and use the owner's SSH session.

```bash
omctl host update plan
sudo omctl host update apply --commit FULL_COMMIT
```

The updater checks the newest published release, including pre-releases. If the
commit differs, it stops. Omit `--commit` to type the full reviewed ID at the
prompt. If another installation finishes while you decide, plan again.
`--no-pull` still requires a verified download. Only the legacy checkout accepts `--pull`.

For an explicit rollback or a retry of the installed version, replace `TAG` and
`FULL_COMMIT` with that release’s tag and full commit. The updater still checks the build proof and asks you
to type that commit. A later publication cannot change the selection.

```bash
sudo omctl host update apply --tag TAG --commit FULL_COMMIT
```

The approved release card checks the merged commit against main, binds the archive
and manifest digests to the plan and verifies the download again before dispatch.
Governed maintenance downloads a fresh verified copy of the installed release.

From the bound OS lead session, the background form is
`sudo omctl host update apply --no-pull --commit FULL_COMMIT --yes --detach`.
Check `omctl host update status --json` for the job and its log. With this updater,
a repeat request reports a previous success as superseded if a different transaction
is current, or unverified if the completion record cannot be matched. It does not repeat the install.
After a manual rollback to an older updater, do not rely on detached results.
That updater can report an earlier success. Verify the installed files directly.
Check the installed version, full commit, tree and manifest digest in `release.json`
and run `sudo omctl host update integrity`.

### Checkout-based updates

On a legacy checkout-based host, use an SSH login as `j3w1` outside Orca:

```bash
omctl host update plan                              # read-only: what would change
sudo omctl host update apply --commit FULL_COMMIT   # the merge commit you reviewed on GitHub
```

The updater installs the commit the canonical checkout (`/home/j3w1/dev/os`) is at;
`--commit` names the commit you expect there, and a checkout at another commit is refused. With
`--no-pull` nothing is fetched, so fast-forward the checkout to that commit first
(`git -C /home/j3w1/dev/os merge --ff-only FULL_COMMIT`).

Root never runs the checkout. It copies that one commit, checks every object against its id and
the release's `SHA256SUMS`, and installs from the copy
([why](../secure/SECURITY.md#root-installs-only-a-protected-copy-of-one-commit)). Orca keeps running.
Even a tests-only release advances the installed version, full commit, tree and manifest record,
retaining unchanged source without recopying it. Applying that exact release again keeps its identity.
If it prints `HERMES ACTIVATION PENDING`, run `sudo omctl host hermes restart apply`.

The Orca unit's `OOMPolicy=continue` takes effect when the release's policy staging runs
`systemctl daemon-reload`. This setting needs no Orca restart. After staging, check
`systemctl show orca-serve.service -p OOMPolicy` for `OOMPolicy=continue`.

After installation, inspect `omctl host browser status --json`. A pending or unknown controller restart
needs attention. Confirm the browser is idle, check for active downloads, control requests and authentication
waits, and arrange a quiet window before restarting the controller. Recheck status before reapplying the release.
A controller restart interrupts agent connections and returns control to agents.
If the controller is busy, unreadable or pending after the retry, stop and report the unresolved state.


The dev phone needs the declared Android tools and runtime packages. If they are missing, install
them with `sudo omctl host update apply --missing`. The kit enables `om-phone.socket`.
The Android service starts when the OM Browser controller connects. Activate the updated
controller at the quiet point described above so it can use the socket.

When an existing dev host upgrades to a release containing the OM Browser
2,000,000,000-byte download staging mount (`home-j3w1-Downloads-om\x2dbrowser.mount`), the ordinary
release update (`sudo omctl host update apply`) stages managed source, unit definitions
(including the inactive `.mount` unit), and the exact-backing-match udev rule
(`/etc/udev/rules.d/90-om-browser-download-cap.rules`), reloads udev rules, and applies the
identity-guarded `queue/discard_max_bytes=0` setting only if `downloads.img` is already mounted on
its proven loop device — without creating or mounting `downloads.img`, enabling the mount, moving
files, touching `~/Downloads/om-browser`, altering unrelated loop devices or global `fstrim.timer`,
or restarting a live browser. While genuinely unmigrated (no committed
`/etc/om/browser-download-cap.json` and no managed `om-download-cap.conf` drop-ins), ordinary
restarts of `om-browser.service` and `om-browser-controller.service` (`omctl host browser restart apply`,
`omctl host browser restart --controller apply`, or `systemctl try-restart`) continue on existing
staging, while `omctl host browser status --json` reports `download_cap.ok: false` so share-link
downloads stay refused. Migration happens only at a scheduled quiet point (verified from
`omctl host browser status --json` above): stop the browser, controller and its activating
sockets so neither holds the old `~/Downloads/om-browser` bind or stages `.ce-uploads`, review the
read-only setup plan, apply setup to migrate and commit activation, then start OM Browser
again:

```bash
sudo systemctl stop om-browser.service om-browser-controller.service om-browser-controller.socket om-browser-ui.socket om-browser-ui-tls.socket
sudo omctl host browser setup         # read-only plan; changes nothing
sudo omctl host browser setup apply   # migrate, verify, commit state/drop-ins, enable mount
sudo omctl host browser start apply
```

Once committed, `/etc/om/browser-download-cap.json` and the managed drop-ins
(`om-browser.service.d/om-download-cap.conf` and `om-browser-controller.service.d/om-download-cap.conf`)
carry mount enforcement across restarts and later releases, and both
`omctl host browser restart apply` and `omctl host browser restart --controller apply` refuse
pre-stop if the mount is unverified. Migration refuses safely without touching originals if existing
files in `~/Downloads/om-browser` exceed the 2,000,000,000-byte image's ext4 headroom, if `/home`
lacks 2,000,000,000 bytes plus 512 MiB free, if symlinks/special files/hardlinks are present, if a
late write modifies the moved originals before rename (rolling them back intact), if activation
state is corrupt/unsafe, or if an interrupted switch left
`/home/.om-browser-downloads/pre-migration-in-progress`. Pre-migration copies of non-empty
downloads are preserved under `/home/.om-browser-downloads/migrated-originals-*` (never deleted
automatically).

<a id="download-staging-recovery"></a>
### Download staging recovery

Never delete unverified owner files during recovery. Keep OM Browser, its controller and
its activating sockets stopped (`sudo systemctl stop om-browser.service om-browser-controller.service om-browser-controller.socket om-browser-ui.socket om-browser-ui-tls.socket`)
while inspecting or recovering any interrupted switch state:

- **`interrupted-migration` (`/home/.om-browser-downloads/pre-migration-in-progress` exists):**
  1. Check whether the mount is active: `findmnt /home/j3w1/Downloads/om-browser`.
  2. If mounted, compare the live mounted files against `/home/.om-browser-downloads/pre-migration-in-progress`
     (e.g. `sudo diff -rq --no-dereference /home/.om-browser-downloads/pre-migration-in-progress /home/j3w1/Downloads/om-browser`, ignoring `lost+found`). Once verified identical, preserve the
     originals under a timestamped folder (`sudo mv /home/.om-browser-downloads/pre-migration-in-progress /home/.om-browser-downloads/migrated-originals-$(date -u +%Y%m%dT%H%M%SZ)`), then rerun `sudo omctl host browser setup apply`.
  3. If **not** mounted and `/home/j3w1/Downloads/om-browser` is absent or empty, remove the empty
     mountpoint directory if present (`sudo rmdir /home/j3w1/Downloads/om-browser`), restore the
     originals (`sudo mv /home/.om-browser-downloads/pre-migration-in-progress /home/j3w1/Downloads/om-browser`),
     inspect any unmounted `/home/.om-browser-downloads/downloads.img` read-only per the next bullet
     before moving it aside, then rerun `sudo omctl host browser setup apply`.
  4. If the unmounted download path is non-empty and both directories exist, inspect both and
     preserve the newly created directory under a separate name before restoring the originals.
     Follow the same read-only image check before rerunning setup.
- **`nonempty-mountpoint-with-existing-image` (unmounted `downloads.img` beside non-empty `~/Downloads/om-browser`):**
  1. Mount `/home/.om-browser-downloads/downloads.img` **read-only** at a temporary root-only folder:
     `mnt=$(sudo mktemp -d /home/.om-browser-downloads/inspect.XXXXXX) && sudo mount -t ext4 -o loop,ro,nodev,nosuid,noexec,nodiscard /home/.om-browser-downloads/downloads.img "$mnt"`.
  2. Inspect `"$mnt"` against `/home/j3w1/Downloads/om-browser`. Copy any unique owner files from
     `"$mnt"` to a safe location before touching `downloads.img`.
  3. Unmount and remove the temporary mountpoint (`sudo umount "$mnt" && sudo rmdir "$mnt"`).
  4. Only after verifying `downloads.img` holds no uncopied owner data, move it aside (or remove it:
     `sudo rm /home/.om-browser-downloads/downloads.img`) and rerun `sudo omctl host browser setup apply`.
- **Interrupted stage promotion (`downloads.img` hardlinked to `.downloads.img.stage`, `nlink=2`):**
  If a crash happens between promoting the staged image and unlinking `.downloads.img.stage` while
  `pre-migration-in-progress` is absent and the image is unmounted, the next
  `sudo omctl host browser setup apply` retry safely clears only that unmounted staging pair
  without touching originals in `~/Downloads/om-browser`. Any other hardlink (`nlink != 2` or
  unrelated path) remains refused as `unsafe-backing`.
- **`unsafe-state` (corrupt/unsafe `/etc/om/browser-download-cap.json` or managed drop-ins):**
  Startup, restart and setup fail closed without overwriting untrusted symlinks or malformed state.
  Verify `findmnt /home/j3w1/Downloads/om-browser` and `/home/.om-browser-downloads/downloads.img`
  read-only, remove only the confirmed bad state/drop-in file after inspection, then rerun
  `sudo omctl host browser setup` and `sudo omctl host browser setup apply`.
- **`unsafe-backing` (sparse backing allocation on an exact-size live `downloads.img`, `blocks * 512 < 2,000,000,000`) and `start-limit-hit` recovery:**
  Kernel ext4 lazy zeroout or loop `REQ_OP_WRITE_ZEROES` / discard can punch holes in the backing
  file while logical size stays `2,000,000,000` bytes, causing `download-mount-check` (`ExecStartPre=+`,
  exit `10`) to refuse startup and potentially trip `StartLimitBurst=5` / `StartLimitIntervalSec=300`.
  Recover allocate-only (never `truncate`, `dd`, `fallocate --zero-range`, `fallocate --punch-hole`,
  or `mkfs.ext4`, which would alter or destroy ext4 content):
  1. **Prove exact mount, loop identity, backing file safety, and `/home` free space read-only first:**
     ```bash
     findmnt -no TARGET,SOURCE,FSTYPE,OPTIONS /home/j3w1/Downloads/om-browser
     # Replace loopN with the exact loop device from findmnt above:
     cat /sys/block/loopN/loop/backing_file /sys/block/loopN/loop/offset \
         /sys/block/loopN/loop/sizelimit /sys/block/loopN/size \
         /sys/block/loopN/queue/discard_max_bytes
     sudo stat -c '%F %u:%g %a nlink=%h size=%s blocks=%b' \
         /home/.om-browser-downloads /home/.om-browser-downloads/downloads.img
     df -B1 /home
     ```
     Confirm `/home/.om-browser-downloads` is a root `0700` directory, `downloads.img` is a root `0600`
     regular file (never a symlink) with `nlink=1`, exact logical `size=2000000000`, `blocks * 512 < 2000000000`,
     and `loopN` backs `/home/.om-browser-downloads/downloads.img` at offset `0` and `3906250` sectors.
  2. **Restore missing extents allocate-only on the pinned existing file, `fsync`, and disable discard on that proven loop only:**
     ```bash
     sudo /usr/bin/python3 -I -c 'import sys; sys.path.insert(0, "/usr/local/lib/om/lib"); import om_browser_download_cap as c; print(c.ensure_full_allocation(c.IMAGE_PATH, phase="manual recovery"))'
     sudo /usr/bin/python3 -I -c 'import sys; sys.path.insert(0, "/usr/local/lib/om/lib"); import om_browser_download_cap as c; print(c.disable_mounted_loop_discard())'
     ```
     `ensure_full_allocation` pins the existing file with `O_RDWR|O_NOFOLLOW` (no `O_CREAT`, no
     `O_TRUNC`), runs allocate-only `os.posix_fallocate(fd, 0, 2_000_000_000)` without zeroing
     existing blocks, calls `os.fsync(fd)`, and re-verifies identity, exact size, and
     `st_blocks * 512 >= 2,000,000,000`. `disable_mounted_loop_discard` writes only writable
     `queue/discard_max_bytes` (`0644`) on that proven loop device and never writes read-only
     `queue/write_zeroes_max_bytes` (`0444`), which can remain non-zero in sysfs while the loop
     driver rejects backing `fallocate` passthrough.
  3. **Verify read-only proof and clear `start-limit-hit` if a unit stopped restarting:**
     ```bash
     sudo /usr/bin/python3 -I /usr/local/lib/om/bin/om-browser-launch download-mount-check
     cat /sys/block/loopN/queue/discard_max_bytes   # must be 0
     ```
     Once `download-mount-check` exits `0`, if `om-browser-controller.service` entered `failed`
     (`start-limit-hit`), recover only the controller without restarting a running Chromium:
     ```bash
     sudo systemctl reset-failed om-browser-controller.service
     sudo systemctl start om-browser-controller.service
     ```
     If `om-browser.service` itself also hit `start-limit-hit` while stopped, run
     `sudo systemctl reset-failed om-browser.service` followed by `sudo omctl host browser start apply`.
     Confirm `sudo omctl host browser status --json` reports `download_cap.ok: true`,
     `download_cap.state: "ok"`, `download_cap.loop_discard_max_bytes: 0`, and active units.

Hermes does not install releases; a Telegram request is only handed over. For the Director,
on hosts that install published OS releases, `dev.release.install` uses a `Ship it` / `Decline` confirmation card
(`oq-…`) binding the published release tag, commit SHA (verified on GitHub's `main` via compare, even after newer
commits land on `main`), archive SHA-256 and manifest digest; all four values, the GitHub build attestation and green
checks on that exact commit are rechecked before install, and old checkout-format cards are refused. On legacy checkout
hosts, `dev.release.install` requires a `Ship it` / `Decline` confirmation card (`oq-…`) sealing the full
candidate SHA and approved `main` base. An install-only reissue also seals the exact merged `main` SHA.
After PR merge, request the exact checked `main` commit once through `om-govr-…`, which runs from
the protected copy of that commit. The Director must supply that SHA and all checks must pass
([ADMIN.md](ADMIN.md#confirmation-cards)). The install verdict reports whether the controller
restart is pending or its status is unknown. If supported managed-file drift stops an install, propose a separate
`dev.config.replace` card against the installed kit. After j3w1 approves its exact diff and the
operation verifies the files and ledger, recheck the release transaction and resume reconciliation.
Unsupported drift, including a non-symlink command alias, needs an owner SSH terminal. Interactive
`--activate` remains an owner SSH path. Agents must use
`dev.release.install` for post-merge `main` dev installs (working sudo in a Director Orca tab grants no
direct post-merge dev release install under the Standing Orders), while raw `sudo omctl host update apply`
checks the verified archive on OS and the exact protected checkout copy on legacy hosts.
The `host admin` SSH principal guard applies separately to administrative commands.
`sudo omctl host admin` has no `dev.release.install` subcommand (a typed planner contract does not create
an owner CLI subcommand). The owner can review the plan separately in an SSH session.

Do not use install.sh for ordinary releases. Once the [verified updater](#install-a-verified-release-on-os)
is installed, run `omctl host update plan`, then `sudo omctl host update apply --commit FULL_COMMIT`
(or `sudo omctl host update apply`, which prompts for the full commit). Add `--system`
only when the task actually requires Arch or developer-tool maintenance; it keeps Orca running.
`--orca` and `--all` also update Orca and ask
DRAINED (agents survive once Orca is already running under `KillMode=process`; before that first restart
they still stop and are brought back).

## The optional gateway

Gateway operators maintain that machine independently. Use the restricted client described in
[SSH.md](SSH.md#create-dev--edge-access) for status and preview operations.
## Machine maintenance

| Command | Does | Orca |
|---|---|---|
| `sudo omctl host update apply --system` | Arch upgrade, then the newest developer tools and OM Hermes | keeps running |
| `sudo omctl host update apply --only codex,claude` | only the named tools, at their newest, with the installed release's installers: no release, no Arch upgrade, no prompt; every other tool as it is. `--only hermes` builds and activates the newest OM Hermes alone | keeps running |
| `sudo omctl host update apply --orca` | staged Orca settings, then the newest Orca | restarted (asks `DRAINED`; OS's `dev.orca.maintain` waits for busy work it can see instead) |
| `sudo omctl host update apply --all` | both | restarted |
| `sudo omctl host update apply --missing` | only declared packages and tools that are absent | keeps running |

**Chromium upgrades:** Until #398 is fixed, a Chromium upgrade runs only the supervised way, arranged with the OS lead. Do not run `omctl host update apply --system`, `omctl host update apply --all`, or `pacman -Syu` outside that supervised upgrade.

Each runs the release first, in the same command; `omctl host update plan --system` shows it
first. On dev, add `--commit FULL_COMMIT` as for a release. `--only` is the exception: it runs no
release and needs no commit, because no checkout code runs (`omctl host update plan --only
vercel` shows what would change). It takes claude, junie, agy, pnpm, codex, vercel, neonctl,
oh-my-zsh and hermes. Orca and owner shells use the same installed tools; tools may also use their
own supported update mechanisms. New sessions resolve the current owner command. Existing
sessions may keep an older binary or environment until resumed; version readback names what ran.

The update output gives each tool install or shared package transaction a start line and a timed
result. It includes measured artifact bytes when available. The existing installed-version and
runtime checks still determine whether the update is accepted. Claude starts its native installer
from the selected binary after checking the completed download against its SHA-256.
Junie is skipped. An existing installation stays unchanged. The checked installer for Junie comes later.
npm uses a 30-second fetch timeout, including
idle sockets, and verifies packages against the lock's integrity values. A fresh Oh My Zsh checkout
fetches only the selected commit with shallow history.

The usual release apply records the reviewed Orca pin in the kit. Foundation and `--missing`
install that pin when Orca is absent. They try the pinned GitHub artifact first and use
`downloads.orca.dev` if GitHub is unavailable. The fallback is a moving download. Its version,
size and SHA-256 must match the kit before it can be installed. If it moves ahead of the pin,
the plan names the downloaded version and reports that a reviewed pin move is required.
While GitHub is unavailable, adopting a newer vendor AppImage requires a reviewed source change.
The explicit Orca update plan downloads the vendor AppImage to inspect it. Routine Orca status
keeps the lightweight GitHub metadata check and reports the latest version as unchecked during the outage.
The private AppImage transfer enforces its byte limit and five-minute deadline from the start of
the request. DNS, connection setup, response headers and redirects count toward the deadline and the
60-second limit without image bytes. After the transfer, the updater checks the completed file's
size and SHA-256. A vendor fallback uses the same protected file through extraction. Private staging
checks durable cancellation, operation epoch and Maintenance hold
holds at its boundaries. The existing pre-stop gate checks native caller binding and live work after staging.
On an existing dev host, `sudo omctl host update apply --missing` can install `squashfs-tools`,
which reads the AppImage's packaged version without running it.

Authorized maintenance commands that restart Orca capture a sealed window and record its ready
runtime once startup is verified. Most seats come back by themselves
([Orca restart and reboot recovery](../agents/ROLES.md#orca-restart-and-reboot-recovery)); the captured entries stay
held for manual recovery and start nothing.
`host orca resume-owed apply` checks the window's readiness and entries, exiting 0 when only
manual holds remain after readiness while still failing on pending readiness, capture errors or
genuinely owed entries. A closed older window whose recovery manifest is genuinely absent is
settled through `host orca resume-owed apply` with a write-once `settled` window part recording
`superseded_by` and the verified successor proof only when verified journal chronology shows a
later closed window sealed to its own actual complete recovery manifest (never transitively
through another superseded window); open, unreadable, corrupt, mismatched, ambiguous or
unsuperseded missing-manifest windows still refuse after preflight. Ordinary readiness refresh may
run before a later refusal, and a refusal during supersession preflight writes no settled records.
Owed or held entries in any manifest keep their normal handling. Use
[the manifest readback](../agents/ORCA.md#restore-agent-sessions-after-maintenance) and
[the seat report](../agents/ROLES.md#orca-restart-and-reboot-recovery) after the restart.
DRAINED and REPLACE keep their existing human-only rules.

Every Orca stop/start/restart, including interrupted recovery and rollback, uses the same fixed-unit
boundary. It captures and seals before each live stop; only positive native down facts allow a
recorded no-live-agents skip. Prior owed manifests retain their own authorization and are deduplicated
after final readiness. `host orca stop apply` remains stop-only, a later start settles recovery owed,
and start while already up changes nothing. Failure that leaves Orca stopped records per-tab holds.

The monitor reports maintenance automation holds and never reopens them by expiry or old outcome.
The operation's own guarded cleanup can release them; leftovers need an explicit fresh resume.
The owner notice and needs-you inbox explain how to ask the Director to resume Orca automations
with fresh approval, showing the existing typed-request shape without supplying authority.

Orca updates prepare the generated service policy before their first stop. Hand-edited policy in
an unattended update refuses before stopping, with no REPLACE prompt or wait. Subsequent forward
or prior-release starts verify the policy without rewriting it; a mismatch uses the existing
guarded rollback and may leave an explicit hold instead of repairing policy after the stop.

A verified `host orca update apply` (including `dev.orca.maintain`) prunes only
`/opt/orca/releases`, keeping the running version and the greatest older version. Current pointers,
launcher/service dependencies and any mounted or process-held release stay. Unfinished transactions,
unknown package identities and incomplete checks never authorize deletion. Newer, hidden or unrecognized
entries and legacy installer workspaces stay. The update result and `host update status` show retention
and allocated bytes removed. A retention failure reports its holds and the healthy update stays accepted.

During the first verified stop in a governed Orca update, OS can prune stale sidebar status rows
from Orca's `last-status.db`. It protects every tab in the final live inventory or the saved local and
host-partitioned workspace sessions of the known profiles. The reader accepts status schema 202 and
profile database version 3 with Orca's SQLite authority marker. An unreadable session, unknown schema
or unverified stop holds the prune.
Only rows whose worktree paths are beneath `dev` or `worktrees` in the configured owner home can be pruned.
Before any deletion, OS saves and syncs the original database in the private Orca window evidence.
The window receipt and operation result give the number removed and the affected worktrees under the
configured owner home. The regular restart uses Orca's existing restart operation. Any stale rows can
wait for the next governed update.
Restore the copy only with Orca proved stopped and the current database, WAL and shared-memory
sidecars out of the restore path. Use the receipt's backup path and install as j3w1 with mode 0600.
A partial-copy path is diagnostic evidence only.

How `--only` treats your other tools:
- **Lookups:** it looks up the newest version of the named tools only. A lookup failing for another
  tool cannot block or change the update. An agy repair at the reviewed version uses the reviewed
  tarball directly.
- **Other npm tools:** every npm tool you did not name stays exactly at the version it runs now. The
  four share one lock, so one whose launcher runs from outside OS's lock moves into it at that same
  version, even when OS's tree has the same version. The plan, text and `--json` (`relocked`), lists it
  ("vercel 63.1.2 kept").
- **A named npm tool outside the lock:** naming the npm tool that runs from outside OS's lock moves
  it into the lock even when it is already the newest. The plan reports the move.
  The JSON report lists that tool as
  `relinked`. After a run installs the npm lock, every npm launcher must run from it, or
  verification fails and names the tool.
- **OM Hermes (`--only hermes`):** the run looks up the newest stable Hermes, builds it side by side and
  activates it exactly as `--system` does, restarting only Hermes. It runs no Arch upgrade and leaves
  every other tool alone. Unlike in a full `--system` run, Hermes is what the run is
  for, so anything that stops it fails the run. That includes a lookup that is blocked, a release that
  the pristine build checks do not accept, an open Hermes chat, and a failed build or activation. Its own
  transaction keeps or restores the previous runtime. When Hermes is not running, the new release is
  staged for `sudo omctl host hermes restart apply`.
- **Nothing to change:** when every named tool is already the newest and in the lock, the run
  changes nothing and records `unchanged`. OM Hermes reports "already the newest; nothing
  changed", never "updated".
- **An incomplete npm tree:** when OS's current npm tree never finished installing, or its lock does
  not record its manifest, an `--only` run of an npm tool rebuilds it from a fresh lock: the named tool
  at its newest, every other npm tool at the version it runs. The plan reports the repair.
- **Before the install:** OS reads every tool you did not name (claude, junie, agy, node, Oh My Zsh and the
  npm tools) from its files. One that cannot be read refuses the run before anything changes, because
  it could not be held unchanged.
- **After the install:** each of those tools must still have the same identity: the same version, still
  absent if it was absent, still readable. Any difference is named as a change and fails the run. One
  that is unchanged but does not run is named as a warning.
- **Failures:** each run records itself first (`phase: started`), so every exit is its own record:
  discovery (resolving the npm lock included), preflight (an unfinished Orca update or a tool that
  cannot be read included), install or verification (`/var/lib/om/machine-update-status.json`
  `failed_phase`).
- **OM Hermes:** discovery for it runs as you in a transient unit with the network, because its
  planner has neither. The unit is otherwise confined like a coding worker: its own PID namespace, a
  private terminal, and no capabilities. It reports that boundary from inside, and OS refuses an answer
  from a unit without it. The answer is accepted only in the exact shape of a plan for that selection:
  - a selected plan carries a Hermes step only when it names hermes, and then only a current or update
    step with its pin;
  - every npm tool you did not name is at the version its launcher runs, as root reads it;
  - every lock record is a registry tarball with a sha512 integrity, and install scripts come only from
    the reviewed policy.
  The plan is rebuilt from those checked values.
- **OM Hermes's apply:** it runs with no new privileges, so the tools cannot run in its own process.
  After the install they run in a second confined unit with no network at all. Its answer is the only
  verification: a selected tool that does not run there, or a unit that cannot start, fails the run.
  Files never stand in for a run.
- **OM Hermes's readback:** each `dev.system.maintain` run has its own attempt, and reads back only the
  record that attempt wrote (`attempt`, `operation`). Otherwise it reports `outcome_unrecorded`, never
  an older run's verdict. Its success readback keeps the warnings the run recorded.

- **Reboot:** when `host update status` says a new kernel is waiting, reboot when convenient. On
  dev that ends every Orca session. OS never reboots on its own.
- **Orca after `--system`:** running sessions keep the tools they loaded; new sessions get the new
  ones. Restart Orca when nothing runs: `sudo omctl host orca restart apply`, or request the admitted
  maintenance operation through Director ([ADMIN.md](ADMIN.md#orca-maintenance)).

## Finished-task scratch

**Agents' copies.** `/tmp` is memory. Claude sessions therefore keep their scratchpad on disk, under
`~/.cache/om/claude`: each install sets `CLAUDE_CODE_TMPDIR` in the `env` of `~/.local/state/claude/settings.json`
when it is not set, and keeps another value. A session that runs under an Orca Claude profile does not read that file and
stays in `/tmp/claude-<uid>`, and so does a session that was already running. `TMPDIR` is not changed, so `mktemp` and tests still use `/tmp`. To go back, a release that no longer
sets the value is needed, plus removing it from that file; new sessions then use `/tmp` again and nothing is moved.

`om-root-hygiene` runs every hour and removes a session's scratch, in both places, once the session has ended (its tab is
closed or its process is gone), nothing in it changed for an hour and no process holds it open; both are checked again
directly before each removal. A Git copy with changed files, or with commits that no branch or tag of a checkout under
`~/dev` has, stays, and the service's journal names it. Files that Git ignores, and copies without Git data, are not protected. While one live Claude
session cannot be identified, no session scratch goes: the round looks again up to 20 times, for about 2.5 minutes, and
then ends. `/var/lib/om/scratch-round.json` counts why folders stayed. When a round frees no session scratch, or ends
early like that, although ten or more old folders stay for no good reason, Watch mails one lead once: the lead of the repository whose session holds them,
with its folder and tab, else the os lead. After Orca starts, a folder last changed
before that start stays for 24 hours, because its seat may be asleep or still owed; a seat that comes back later keeps
its conversation, not its scratch. While Orca does not run, its start time cannot be read, or it restarts during the
round, no more session scratch goes. A reboot empties `/tmp` itself; only the scratch on disk outlives it.
`omctl host check` warns (`claude-scratch`) when the folder on
disk passes 20 GiB. OS has no backup or sync of `~/.cache`, so nothing copies the folder elsewhere.

The daily user hygiene removes `~/.cache/om/tasks/REPO/TASK` once a week when its task has no worktree and no open
Pod objective. Before that, the lead that owns the repository may remove the folders of its finished tasks by hand, under the
[cleanup rules](../agents/ROLES.md#completion-and-evidence-led-cleanup), without owner keep/preserve questions.
Anything unknown or unreadable keeps the folder. A removal never touches evidence, archive, worktrees,
OS state or tool state.

`/tmp` can run out of file slots (inodes) long before it runs out of space, and then commands and tests
fail on the whole host. `omctl host check` reports both: `space:/tmp` is WARN at 85% and FAIL at 95%, and
`inodes:/tmp` is WARN above 85%. `om-monitor` reads both rows at medium cadence as the incidents
`dev/disk:/tmp` and `dev/inodes:/tmp`. By hand, use `df -h /tmp` and `df -i /tmp`. A live session's folder
is never pruned, however many files it holds: the agent deletes its own copies.

Disk space is checked on demand (and at medium monitor cadence) by `omctl host check` at WARN 85%
and FAIL 95% for `/home`, `/`, `/boot` and `/tmp`. On every sweep, `om-monitor` reads filesystem identity
and `statvfs` capacity from the same open directory for `/`, `/home` and `/boot` as the incidents
`dev/disk:/`, `dev/disk:/home` and `dev/disk:/boot`: independent `/` and `/home` round usage to one
decimal before checking WARN >= 80% and FAIL >= 95% (so 79.96% warns and 94.96% fails), while a
distinct `/boot` filesystem compares unrounded for exact WARN >= 80% and FAIL >= 95%. Confirmed
shared mounts are deduplicated to one primary finding, and current `statvfs` owns every checked
mount (including `UNKNOWN` for unreadable mounts—never falling back to older or same-sweep
`host check` rows without current identity). Persisted disk incident state reconciles by filesystem
identity: a filesystem still observed at another tracked mount keeps its existing incident across
aliases, split, rejoin and swap without double-notifying, while a fresh replacement filesystem
starts clean without inheriting pending or open streak or severity fields (opening a separate
incident and notice when alerting). From those same bounded per-sweep observations (true 24-hour
maximum window, fenced by boot ID and `/proc/self/mountinfo` mount identity, segmented on capacity
changes and gaps over 30 minutes, rejecting unknown identity, and never duplicated across shared
mounts), `om-monitor` computes a per-mount disk-full forecast (`dev/disk-forecast:<path>`, WARN when
under 7 days after at least 4 fresh observations spanning at least 1 hour) and publishes both the
forecast and a daily off-peak space scan to `/run/om-admin/om/monitor-storage.json` (`root:j3w1`,
`0640`). The daily scan runs once per China calendar day (03:00–06:00 China time) in an isolated
low-priority (`nice 19`) owner-credential subprocess with a hard 15 s wall-clock timeout and bounded
output/entry/inode caps, covering each distinct mount among `/`, `/home`, and `/boot` (shared mounts
deduplicated and labeled). It traverses fixed mount roots via `O_DIRECTORY|O_NOFOLLOW` dirfds and
`fstat` (`-x` same-filesystem only), counts allocated 512-byte blocks (`st_blocks * 512`) with
bounded per-filesystem hardlink inode deduplication (50k multi-link inodes), groups folders to depth
3 with explicit remainder accounting while preserving owner-readable names (non-UTF-8 bytes safely
escaped), skips only virtual mounts (`/proc`, `/sys`, `/dev`, `/run`) and Podman storage, collapses
Orca and agent caches as one total, and marks partial/unreadable/stale/changed-identity coverage
explicitly (root-only directories are unreadable by the owner credential boundary and counted as
unreadable; hardlinks beyond the 50k dedupe cap or entries beyond the time/entry/depth caps mark
partial). There is no separate `dev/disk-pressure` notice; host memory pressure
(`dev/pressure:memory`, same-condition two-sweep onset, retaining the incident cause and explicit
active/recovering/unobserved state until four consecutive good sweeps) and its observation blind
spot (`dev/observed:pressure-memory`) are tracked separately on the monitor sweep and surfaced in
`/run/om-admin/om/monitor-findings.json` (see [ADMIN.md](ADMIN.md#monitoring-and-reports)). On each
5-minute sweep, `om-monitor` also publishes bounded per-service (`memory_services`, independent
cgroup v2 `memory.current` frontier totals under `/sys/fs/cgroup` without parent+child
double-counting, capped at 256 directories, depth 4, 1 s budget, top 16 plus remainder) and per-tool
(`memory_tools`, reading only `Name` and `VmRSS` from `/proc/<pid>/status`—never `cmdline` or
`environ`—capped at 2,500 processes, 200 groups, 4 KiB per file, 2 s budget, top 16 plus remainder,
labeled as summed RSS because shared pages may overlap) memory summaries inside
`/run/om-admin/om/monitor-storage.json` with explicit partial/stale/unavailable states and no new
request-time sampler.

## Activate new Orca settings

A release writes Orca's settings but never restarts it. When `host orca status` says settings are
waiting:

```bash
sudo omctl host orca activate apply      # asks DRAINED
```

The admitted `dev.orca.maintain` restart loads waiting settings on its own through its
[existing safe-point gate](ADMIN.md#orca-maintenance). When Orca is also being updated,
`dev.orca.maintain` with action `update` activates waiting settings and starts the new Orca
version in one stop; from an owner SSH shell, `sudo omctl host orca update apply` still
refuses while settings are waiting.

Staged Orca settings waiting for activation are not a failed release; do not activate or restart Orca while
jobs are live.

## Restart window plan

Record the window name, lead, Director, target versions and checks owed for each issue.
For each step, record China time, operation ID where applicable, result and evidence location.
Stop on a failed or uncertain check and record what remains open.

1. **Freeze and take the baseline.** Check that no other maintenance is in progress.
   Wait for any active gate to finish before opening it. The lead checks that Watch starts
   are paused, sends the freeze to each coordinator by `run:` address and confirms work has
   stopped. Save the boot ID, installed versions, policy status, seat report, open objectives,
   Run holders, terminal inventory and blocking dispatches. Record existing discrepancies.
   Check which other services share this host before proceeding.
2. **A. Activate settings and update Orca (one stop).** From an owner shell,
   `sudo omctl host orca update apply` refuses pending policy, so a separate
   `sudo omctl host orca activate apply` is still needed before a shell update.
   In a governed window, use a separate `dev.orca.maintain` with action `restart`
   only when activating waiting settings without an Orca version update. When
   settings are waiting and Orca is also being updated, request `dev.orca.maintain`
   with action `update` for **one stop**: it prepares waiting settings before the
   stop, clears the pending marker and starts the new version with them. Action
   `update` accepts only `target` `latest` (GitHub's latest stable release, default)
   or `reviewed` (the pin in `kit/templates/toolchain.json`), never a version number;
   compare the installed, reviewed and latest versions right before the stop with
   `dev.orca.status`. Before an Orca stop and before the last checks of a reboot, OS
   saves each live coordinator's conversation once per Run (see
   [Orca restart and reboot recovery](../agents/ROLES.md#orca-restart-and-reboot-recovery)).
   For each Orca stop, check the census before requesting it and follow
   [the confirmation rules](#the-confirmation-words). Only j3w1 can give DRAINED for
   the complete current list; an earlier tap cannot cover a later stop. Verify the
   running version, active policy and cleared pending marker, compare owed seats,
   fences and Run holders with the baseline, count skipped and disconnected tabs
   without opening them, and recheck the freeze. Once an Orca update has been
   accepted, update the selected Orca version (`orca`, `orca_sha256` and `orca_size`)
   in `kit/templates/toolchain.json` to follow the installed release (matching the
   official GitHub release asset and the accepted update status).
3. **B2. Maintain the system.** The Director requests `dev.release.plan` with empty arguments.
   Copy `maintenance.plan_digest` from the returned data into the `plan_digest` argument of
   `dev.system.maintain`. The release digest identifies a different plan. If maintenance
   planning failed or the plan expired, obtain a fresh plan before requesting confirmation.
   Verify acceptance, package and kernel versions.
4. **C1. Reboot.** Repeat the idle census and check for active operations, a release transaction
   or a package lock. Once clear, the Director requests confirmation for `dev.reboot`.
5. **C2. Verify and close.** Confirm a new boot ID, the running kernel, Orca, Hermes and relay
   health. Repeat the seat comparison and each issue's live checks. Record manual interventions
   separately from automatic recovery. Release only holds owned by this window, notify the
   coordinators and restore the previous Watch start policy when the lead closes the window.

## Land tool versions

Publishing tool versions is not set up yet. It comes with a pull request in part 6.
The toolchain report still compares observed versions against reviewed pins.
### Move dev to Node 26 and Hermes v0.23.6

1. Install the reviewed release on dev. With Node 24 still installed, the kit reports
   Hermes staging blocked and keeps v0.22.2 running.
2. From the owner's SSH shell, run `sudo omctl host update apply --system` and type
   `PACKAGES` after reviewing the plan. In pacman, confirm the exact conflict in which
   `nodejs` from Arch extra replaces the installed `nodejs-lts-krypton`. The governed package
   transaction uses pacman's default No for conflict removals. `--yes` does the same, and
   `--missing` sees the old package's `nodejs` provide as satisfied.
3. Check the installed `nodejs` package, `/usr/bin/node --version` and the system pnpm.
   Verify Orca, Claude Code, Codex, pnpm, agy and the browser controller on the updated host.
4. Request `dev.system.maintain` with `only: [hermes]`. Confirm the plan names v0.23.6 at
   `a6d60eda2aa6d0bf59189a79647ca8e35600a141`. The Node 24 maintenance plan can leave Hermes blocked
   even when its package transaction succeeds. After the Hermes-only run, check
   `sudo omctl host hermes status --json` and confirm `program.pin`, `program.installed` and
   `program.running` all name that same tag and commit.

To roll back, use the reviewed recovery plan for both the kit pins and the installed runtimes.
Failed Hermes activation already tries the retained v0.22.2 runtime. Reapplying the kit keeps a
newer installed Hermes in place, even when the kit pins an older release. After a successful
activation, returning to v0.22.2 requires reviewed owner recovery that verifies and explicitly
stages the sealed prior target recorded in the activation journal. Then run
`sudo omctl host hermes restart apply` to check compatibility, snapshot state and activate that target.
If v0.22.2 cannot read the newer state, follow
[Hermes recovery](../agents/HERMES.md#hold-after-a-failed-activation) with the pre-upgrade database snapshot.
Return to Node 24 through a reviewed owner-interactive pacman transaction that installs the signed
`nodejs-lts-krypton` 24 package and removes `nodejs` together. Check npm and other dependents in that
same transaction. Ship reviewed pins for Node 24 and Hermes v0.22.2 at
`d923a5eb487a17c0a68801bba9ef0f56c81040a8`, and verify package, interpreter and running Hermes
readback. A kit rollback alone leaves the installed Node package in place.

### Fresh package observations through OS

`dev.release.plan` selects freshly fetched mirror metadata in a separate, protected package cache,
never by refreshing `/var/lib/pacman/sync`. The approved input binds configuration, installed
inventory, snapshot hashes and exact transaction names, versions and artifact digests.
A failed refresh is unavailable, not "up to date" from stale data. Tools-only plans do not inspect
Arch metadata.

Governed apply uses the accepted sync snapshot inside a private mount namespace, with the real
installed database and pacman's native transaction lock. The update verifies the approved inputs
when it prepares the hook. Pacman runs that hook under its lock and aborts before changing installed
packages if the inputs drifted or the operation was cancelled. Governed apply performs the whole
approved system upgrade, never just upgrades selected packages against a freshly changed live sync
database. The ordinary interactive maintenance command retains its full `pacman -Syu` lifecycle.

## When omctl itself is broken

Use the owner's SSH login on dev. Stop other updates first. Read these steps from a trusted
copy of the guide, such as the reviewed release on another device. Never paste commands
from a writable checkout into a root shell. No network or working installation is needed.

### Use a saved release first

Open a clean root shell with `sudo /usr/bin/env -i HOME=/root PATH=/usr/bin:/usr/local/bin /usr/bin/bash --noprofile --norc`.

**1. List the saved copies.** Paste this first block once. It defines `repair_os` for
this shell only. It uses system tools to check the files before running any saved code.

<details>
<summary>Copy this block to check the saved releases</summary>

```bash
cd / && umask 022
repair_os() {
  /usr/bin/python3 -ISB - "$@" 3<&0 <<'PY'
import fcntl, hashlib, io, json, os, re, stat, subprocess, sys, tarfile, time
from pathlib import Path

base = Path('/var/lib/om/release-src')
states = ['installed', 'verified', 'installed-with-warnings']

def require(ok, why):
    if not ok:
        raise ValueError(why)

def protected(path, kind=stat.S_ISDIR):
    st = path.lstat()
    require(kind(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o022,
            f'Unsafe owner, permissions or type: {path}')

def receipt():
    path = Path('/usr/local/lib/om/release.json')
    try:
        for parent in reversed(path.parents):
            protected(parent)
        protected(path, stat.S_ISREG)
        r = json.loads(path.read_bytes())
        if type(r['schema_version']) is int and r['schema_version'] == 1:
            return r['version'], r['source_commit'], r['source_tree'], r['manifest_digest']
    except (OSError, KeyError, ValueError, TypeError):
        return None

installed = receipt()

def check(tree, record):
    protected(tree)
    files = set()
    def fail(error):
        raise error
    for root, dirs, names in os.walk(tree, onerror=fail):
        for name in dirs:
            protected(Path(root, name))
        for name in names:
            path = Path(root, name)
            rel = path.relative_to(tree).as_posix()
            if rel == 'CLAUDE.md' and path.is_symlink():
                require(path.lstat().st_uid == 0 and os.readlink(path) == 'AGENTS.md', 'Bad rules link')
                continue
            protected(path, stat.S_ISREG)
            files.add(rel)
    require({'install.sh', 'SHA256SUMS', 'RELEASE.json', 'VERSION', 'AGENTS.md'} <= files
            and ('CLAUDE.md' in files or (tree/'CLAUDE.md').is_symlink()), 'Incomplete release')
    raw = (tree/'SHA256SUMS').read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if 'manifest_digest' in record:
        require(record.get('manifest_digest') == digest, 'Changed manifest')
    lines = raw.decode().splitlines()
    listed = {line[66:] for line in lines if re.fullmatch(r'[0-9a-f]{64}  .+', line)}
    require(len(listed) == len(lines) and listed == files - {'SHA256SUMS'}, 'Unexpected file list')
    subprocess.run(['/usr/bin/sha256sum', '--strict', '--quiet', '-c', 'SHA256SUMS'], cwd=tree, check=True)
    meta = json.loads((tree/'RELEASE.json').read_bytes())
    version = (tree/'VERSION').read_text().strip()
    extra = set(meta) - {'schema_version', 'version', 'commit', 'tree'} if isinstance(meta, dict) else None
    require(isinstance(meta, dict)
            and {k: meta.get(k) for k in ('schema_version', 'version', 'commit', 'tree')} == dict(
                schema_version=1, version=version, commit=record['commit'], tree=record['source_tree'])
            and (not extra or (extra == {'urgent'} and meta['urgent'] is True))
            and type(meta['schema_version']) is int
            and re.fullmatch(r'0\.6\.[0-9]+', version) and record.get('version', version) == version
            and re.fullmatch('[0-9a-f]{40}', meta['tree']), 'Release identity mismatch')
    return version, digest, len(listed)

def saved(folder):
    protected(folder)
    source = folder/'source.json'
    protected(source, stat.S_ISREG)
    r = json.loads(source.read_bytes())
    require(type(r['schema_version']) is int and r['schema_version'] == 1
            and r['state'] in states and r['path'] == str(folder/'tree')
            and re.fullmatch('[0-9a-f]{40}', r['commit']) and folder.name.startswith(r['commit'][:12] + '-'),
            'Unusable release record')
    if r['origin'] in ('github-release', 'manual-archive'):
        require('version' in r and 'manifest_digest' in r, 'Incomplete release record')
    version, digest, _ = check(folder/'tree', r)
    match = installed == (version, r['commit'], r['source_tree'], digest)
    label = 'matches-receipt' if match else 'check-release'
    return (not match, states.index(r['state']), -int(folder.name.split('-')[1]),
            f"{folder.name}  {version}  {r['commit']}  {r['state']}  {label}", r['commit'])

for parent in reversed(base.parents):
    protected(parent)
base.mkdir(exist_ok=True)
protected(base)
args = sys.argv[1:]
pattern = r'[0-9a-f]{12}-[0-9]+'
if not args:
    copies = []
    for path in base.iterdir():
        if re.fullmatch(pattern, path.name):
            try:
                copies.append(saved(path))
            except Exception as error:
                print('Skipped', path.name, error, file=sys.stderr)
    for row in sorted(copies):
        print(row[-2])
    print('Compare the full commit with your saved release check or the reviewed merge.'
          if copies else 'No usable copy. Use the archive instructions.', file=sys.stderr)
    sys.exit()
if len(args) == 4:
    archive, sha, commit, version = args
    require(re.fullmatch('[0-9a-f]{40}', commit) and re.fullmatch(r'0\.6\.[0-9]+', version), 'Bad release')
    limit = 128 * 1024 * 1024
    with os.fdopen(os.open(archive, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as file:
        require(stat.S_ISREG(os.fstat(file.fileno()).st_mode), 'Expected a regular archive')
        data = file.read(limit + 1)
    require(len(data) <= limit, 'Archive too large')
    require(hashlib.sha256(data).hexdigest() == sha, 'Archive checksum mismatch')
    folder = base / (commit[:12] + '-' + str(time.time_ns()))
    folder.mkdir(mode=0o700)
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as tar:
        tar.extractall(folder, filter='data')
    tree = folder/'tree'
    (folder/('os-' + version)).rename(tree)
    meta = json.loads((tree/'RELEASE.json').read_bytes())
    r = dict(schema_version=1, commit=commit, version=version, source_tree=meta['tree'], path=str(tree),
             origin='manual-archive', archive_sha256=sha, subject='Offline repair', checkout=None,
             state='verified', reason=None)
    _, r['manifest_digest'], r['files'] = check(tree, r)
    (folder/'source.json').write_text(json.dumps(r) + '\n')
else:
    require(len(args) == 2 and re.fullmatch(pattern, args[0]), 'Expected folder and reviewed commit')
    folder, commit = base/args[0], args[1]
protected(folder)
lock = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW)
fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
*_, line, actual = saved(folder)
require(actual == commit, 'Copy differs from reviewed commit')
print(line, flush=True)
subprocess.run(['/usr/bin/bash', str(folder/'tree/install.sh'), 'dev', 'recovery', '--yes'], stdin=3, check=True)
subprocess.run(['/usr/local/bin/omctl', 'host', 'update', 'integrity'], check=True)
PY
}
repair_os
```

</details>

Expect one line per usable copy with `FOLDER VERSION FULL_COMMIT STATE MATCH`.
If there are none, use the archive instructions below. A match to the protected installed
receipt comes first. Within each group the order is installed, verified, then installed with
warnings, newest first. **Verified does not mean approved.** A canceled install can leave
a verified copy. A repair can also change the state back to verified.

**2. Choose the reviewed release.** Prefer a matching receipt unless that update caused the
break. In that case choose the preceding known good release. Compare the third column with
your saved release check or the reviewed merge on GitHub. Stop without a match. Replace
`FOLDER` with the first column and `FULL_COMMIT` with the independently reviewed ID.
This approves replacing the kit source (`INSTALL`). Only the owner can answer a separate
`REPLACE` prompt after inspecting the conflict.

```bash
repair_os FOLDER FULL_COMMIT
```

Expect `PASS installed source and managed configuration checked.` Then type `exit`.

### If no usable copy remains

Cleanup keeps the newest copy matching the installed commit and tree, and skips locked
copies. A retained copy can still be damaged. If none passes the checks, use a local Cut
archive in the same shell with the SHA-256 saved independently from the **attested build**
for the reviewed tag and full commit.
If you need to verify it on another trusted device, download the matching asset from the
[release page](https://github.com/j3w1/os/releases). Replace the archive path and reviewed
commit in `gh attestation verify ARCHIVE --repo j3w1/os --signer-workflow j3w1/os/.github/workflows/cut-release.yml --source-ref refs/heads/main --source-digest FULL_COMMIT --deny-self-hosted-runners`.
After successful verification, compare that file's SHA-256 with the asset digest on the page.
Stop if you cannot establish that match. A checksum beside the download is insufficient.

Replace the four arguments with the absolute path to a regular archive, the 64 lowercase digest digits,
the full commit and the version without `v`. This approves the same repair. It checks the
exact bytes in memory before unpacking them in a new root-only folder, then applies the same
file checks. It leaves the protected copy and its manual archive record for future use.

```bash
repair_os /PATH/TO/ARCHIVE SHA256 FULL_COMMIT VERSION
```

Expect the same integrity pass and type `exit`.

After either repair, stop and keep the evidence if any step failed.
Recovery reports pending or unknown controller restarts. For a damaged
lane journal return to its instructions now. Otherwise, once the machine is stable, use
[ordinary release installation](#install-a-verified-release-on-os) for reconciliation.

## Roll back

The dev kit acceptance lane ships with `INSTALL_LANE_ENABLED = False`, separate from the install
classification switch. Ordinary `host update apply` keeps its existing behavior while disabled:
no lane verification, baseline, binding or journal. This lane covers dev and the kit only.

Use `sudo omctl host update accept plan --json` for the detailed journal, and
`sudo omctl host update accept apply --json` to act. The parent `host update accept` uses the
registry's ordinary plan/apply gate: its bare command shows a generic plan; only the explicit
`apply` word permits changes. Options may sit before or after that word. Reading the private
journal requires root too: a non-root plan returns `record_requires_root` before opening the lock.
Starting new acceptance while the switch is off returns `lane_disabled`; existing recovery and
settled-result readback remain available.
With the switch off, a release whose administrator migration changes nothing no longer rewrites
state.json or republishes pub/status.json.

With the switch on, the lane records a baseline, binds the exact prior kit and runs acceptance.
Recorded kit-backed unit restarts are reversible. Restoration after a definite acceptance failure
requires proof that every effect outside the kit is reversible or made no change, as detailed below.

When enabled, a dev release verifies the current kit against its own manifest and captures a
readable host-check baseline, Hermes health and boundary verdict before promotion. It also records
the monotonic transaction start with its boot id and the pre-forward `ActiveState` of every
concrete kit-backed inventory unit, including loaded template instances, within a 128-unit bound.
Bare template definitions stay in the inventory name match but are never passed to `systemctl show`.
Every state and timestamp observation has a 10-second timeout. Unreadable pre-forward states hold
`unit_state_unreadable`; an unreadable boot id holds `boot_id_unreadable`. PREPARE runs
the Hermes health wait and boundary probe under the apply lock, so that lock remains held during
both probes. It binds and re-verifies the exact newly retained `rollback/kit-<ns>` prior, then
records the candidate. Candidate verification failure is
`candidate_unverifiable`; a mismatched retained prior is `prior_snapshot_missing`. A promotion
that creates no new retained kit (a skipped step, or a resumed step whose source was already promoted) continues
normally with snapshot null, restorable false and `no_retained_prior`. Acceptance can still
complete; a later definite failure holds instead of attempting a restore without that prior.
If the PREPARE record exceeds 64 KiB, it drops the unit baseline and writes a durable
`HOLD lane_record_bound` before any forward change.
An identity-only promotion retains the replaced kit under `rollback/kit-<ns>` with hard-linked
unchanged source and is restorable.

After the install and the Hermes restart, inspect the plan and apply acceptance. Blocking checks
are installed integrity, no new host failures, Hermes health and a current boundary verdict. A
unit already failing in the baseline is not new. A NOT_TESTED row that remains a coverage gap
under the same id is recorded and does not block; a failure on that baseline gap is unknown,
including any `unit:*` failure when `failed-units` was a gap. A failing check emitted only by
the candidate's checker is unknown too: only a check observed on both sides can fail definitely.
Unit failures compare through the observed `failed-units` row. A new gap, a baseline row missing
after installation, or a row that was PASS/INFO before and becomes NOT_TESTED is unknown.
Repeated row ids count as one observed check; the worst level wins, in descending order FAIL,
DRIFT, WARN, NOT_TESTED, INFO, PASS. Failed units from repeated `failed-units` rows are combined.
An id already failing in the baseline cannot fail newly again, even when another subject under
that repeated id starts failing; aggregation compares ids, not individual subjects.
Malformed reports remain unreadable. The closed nonblocking set is
`https-egress`, `preview:*` and `edge:*`: their results are recorded, including WARN/NOT_TESTED,
but do not trigger a kit restore. Other WARN rows remain failures in the baseline comparison.
A Hermes health ValueError followed by a known inactive or failed service is a definite failure
only when Hermes was healthy in the baseline. If it was already unhealthy or unknown, that
failure is unknown. A definite boundary failure likewise counts only when the boundary baseline
was healthy; an unhealthy, unknown or absent boundary baseline makes that failure unknown.
Other probe exceptions except process interruptions are unknown, never a pass or a restore.

`COMPLETE` accepts the candidate. A definite failure permits kit-only restoration only when no
generated configuration or runtime policy changed, the configuration step, the administrator
migration and the Hermes stage each reported a known no-change, the browser engine was `absent` or
`current`, the forward transaction performed no maintenance, and every kit-backed unit it restarted
maps to the installer's unit inventory. A migration that reports any change, warning
or exception holds `irreversible_effect:admin-migrate`; a missing or unknown effect also holds,
including an explicitly skipped phase without a known no-change effect. A no-op store migration
leaves both state.json and pub/status.json untouched, including the public timestamp; history
trimming and serialization changes count as changes. The lane uses the complete migration effect
report and records no administrator-store digests in the release record.
The browser engine holds `irreversible_effect:browser-engine` unless its recorded state is `absent`
or `current`; an install, failure, missing or unreadable result holds.
Hermes holds `irreversible_effect:hermes` unless its stage state is `current` and the managed-config
writer explicitly reports no byte change; a missing, unreadable or incomplete result holds.
The real `reconcile-config` phase performs writes without a complete change report, even when the
plan lists no `GENERATED_CONFIG` changes.
It therefore holds `irreversible_effect:reconcile-config`, and a dev restore stays unreachable until
`reconcile_config` reports its own writes.
After a restore, the machine lock names the candidate's kit version until the next release.
Maintenance (`--system`, `--orca`, `--all` or `--missing`) holds `irreversible_effect:maintenance`.
For `--missing`, the enabled lane records maintenance intent before attempting package/tool
installation; a failed or unanswered attempt also prevents kit-only restoration.
Recorded kit-unit restarts no longer block restoration when they can be mapped through the
installer's rendered unit inventory, including template instances. An unreadable or unmappable
restart inventory still holds `irreversible_effect:units`. Pending browser restart advice is not
an actual restart. `orca-serve.service` is outside this inventory and the lane never restarts it;
Orca maintenance owns that lifecycle.
The certificate guard's actual restart is recorded separately from a no-op configuration migration.

An eligible restore performs one atomic exchange. The exact prior becomes the live kit and the
failed kit stays at the bound `rollback/kit-<ns>` path; neither kit is renamed afterward. If the
exchange is unavailable or refused, including across filesystems, nothing moves and the lane
settles `HOLD atomic_exchange_unavailable`. There is no two-rename fallback. The parent releases
the transaction lock and replaces itself with the recorded retained-runner command, so lazy
imports after the exchange use forward code rather than mixing it with the prior kit.
Before the exchange, the lane renders the installer inventory once. It combines the forward
transaction's actual relay, browser and phase restart receipts with units whose
`ExecMainStartTimestampMonotonic` is later than the recorded transaction start. A changed boot
id counts every observed unit as started later; an unreadable start time or boot id holds
`unit_start_unreadable` or `boot_id_unreadable` before anything moves. Automatically restarted
display units appear in the same receipts. A failed activation records which units started.
`orca-serve.service` remains outside the inventory.

Only that combined list is classed against the pre-forward states. A unit that was active gets
`systemctl restart`; a unit that was failed or inactive is left alone and named, with its state,
in `left_as_before` only after a current `ActiveState` read confirms its pre-forward state; a change
holds `unit_state_changed` before the exchange, and an unreadable state holds `unit_state_unreadable`.
An active unit in neither the receipts nor the observed later starts is
left alone too. Missing or unreadable pre-forward state holds `unit_state_unreadable`. Every
name to restart must satisfy the systemd unit-name grammar and match an inventory unit or an
instance of an inventory template; a bare template or bad name holds `unit_name_invalid` before
the exchange. The intent also reserves the encoded record's maximum size after unit progress,
re-acceptance verdicts and settlement. Optional re-acceptance host-summary fields are omitted,
with `summary_omitted` recorded, only if the full report would exceed that reservation; all four
verdicts and their details remain. If the reservation cannot fit 64 KiB it holds
`lane_record_bound` before the exchange, retaining enough room for every later units checkpoint
and settlement.

An `Accept=yes` per-connection instance loaded after PREPARE holds `unit_state_unreadable`
because it has no pre-forward state to classify safely.
A restore can therefore wait for quiet broker traffic.

After reconciling aliases and before re-acceptance, the retained runner's `units` step runs
`systemctl restart` once per stored unit with the forward relay's shared 90-second timeout. It
uses the stored list, without rendering the restored kit's inventory. Each unit's intent and
result are journaled with the closed progress states `running`, `done` and `failed`; an
interruption resumes at the first unit not recorded done, repeating an unfinished restart. An
empty list skips the step. Immediately after each restart, one combined read records `ActiveState`,
`SubState`, `NRestarts` and `ExecMainStartTimestampMonotonic` durably beside that unit's done result.
After all restarts, one fixed 16-second settle delay exceeds the kit's largest `RestartSec` (15 seconds),
then one combined read per restarted unit checks the same four properties before re-acceptance.
Each read has a 10-second timeout; both must report active/running, with the restart count and main
start time unchanged across the delay. An unreadable or changed value names that unit as failed in
`unit_progress` and settles `FAILED restore_failed`; recovery reuses the durable observations for
units already done and performs the same single delay and readback.
A restart's nonzero exit, timeout or error does the same, with the exact prior live and the
record readback only; nothing retries in a loop, and later restarts and re-acceptance do not run.

The root-only (0600) `/var/lib/om/release-lane.json` is limited to 65,536 bytes. It contains
identities, digests, paths, statuses and short reason codes, not probe output or environments.
Reasons/details and row ids are bounded at 160 characters. Observed blocking row ids have their
own limit of 160 distinct ids, reserving room for failure data and both acceptance reports. The
encoded record, including JSON escapes, must still fit 65,536 bytes. Baseline failure, coverage
and excluded identities together retain
the separate limit of 128, including at most 32 non-PASS excluded ids. Excluded PASS results are
stored as a count and do not consume either identity bound; the host report itself remains limited
to 2,048 rows. Earlier settled records are retained under `rollback/release-lane-<transaction-id>.json`.
Rollback retention preserves the journals and the kits they reference.

An interrupted restore records intent before each step. The plan reports `restore_intent_recorded`
before the exchange and `restored_unaccepted` after it, using the recorded directory identities
if the exchange outpaced its journal update. Text and JSON plans print the recorded command:

```bash
sudo python3 -I /var/lib/om/rollback/kit-<ns>/lib/om_release_lane.py recover --transaction <id>
```

The retained runner prints text by default and JSON with `--json`; its exit code is 0 only for
`COMPLETE`, including when `accept apply` hands off to it. A restored failed install exits 1.

Recovery requires root, a readable 0600 journal naming this exact transaction and kit path, and
verification against the runner digest recorded there before the exchange. A kit's own digest
assertion cannot authorize it. Only a definite mismatch settles `FAILED recovery_runner_unverified`.
An unreadable state observation returns `recovery_state_unreadable`, and an unreadable runner
returns `recovery_runner_unreadable`, without rewriting the record. A pre-exchange or other active
state is refused without effects. Recovery reconciles command aliases to the prior, removes
a managed alias that the prior does not provide, finishes the stored unit restarts, rechecks the
same baseline and records the final outcome. It cannot start a restore, exchange, rename, move or
install a kit.
Likewise, `accept apply` or the restore's initial observation returns `restore_state_unreadable`
without writing its RESTORE journal on a transient read error; fix the read problem and retry.
A loadable but malformed RESTORE journal, such as one missing `restore.failed_path`, can keep
returning `restore_state_unreadable` on every retry and continue blocking new updates. Repeating
the command cannot repair missing fields; use the manual journal procedure below.

Passing re-acceptance settles `FAILED_RESTORED`: the install failed, with the exact prior restored.
A post-exchange error or failed/unknown re-acceptance settles `FAILED restore_failed`. Settled
COMPLETE, FAILED_RESTORED, FAILED and HOLD records are readback only: repeated apply returns
`already_settled`. An active RESTORE journal is never automatically settled by a new update.
A readable PREPARE/FORWARD/ACCEPT journal whose release transaction failed, was interrupted,
was superseded or is unreadable can settle `HOLD transaction_unknown`, then be archived before
a new update. This check runs before replacing the old release record. A still-complete transaction
awaiting acceptance, an active restore or an unreadable lane journal returns `previous_lane_unsettled`;
inspect it rather than deleting the journal to bypass the refusal.

For an unreadable lane journal or a persistent malformed-RESTORE refusal, j3w1 follows these
steps without deleting the journal or inventing missing identity fields:

1. Inspect the journal's type, ownership and mode:

   ```bash
   sudo stat --format='%F %U:%G %a %s' /var/lib/om/release-lane.json
   ```

   If it is a regular file with only incorrect ownership or mode, repair those and read the plan
   again. Do not apply this repair to a symlink or another file type.

   ```bash
   sudo chown root:root /var/lib/om/release-lane.json
   sudo chmod 0600 /var/lib/om/release-lane.json
   sudo omctl host update accept plan --json
   ```

   If the repaired journal is readable and complete, follow its plan. The recorded retained-runner
   command can finish an observed post-exchange restore; it cannot run against an unreadable
   journal (`recovery_record_unreadable`). No move aside is needed after successful repair/recovery.
2. If the journal still cannot be used, inspect its readable bytes as root, the release record
   `/var/lib/om/release-update-status.json`, the installed kit and the retained kits under
   `/var/lib/om/rollback`. A malformed RESTORE may have stopped before or after the exchange;
   do not infer which kit is live from its step alone. Resolve that manually from the kits' release
   identities and manifests. Cross-check the lane journal's transaction id against the release
   record's id, and its prior/candidate identities against the installed and retained kits before
   using its recorded recovery command. If the live kit or command aliases cannot be established
   safely, use
   [the offline repair procedure](#when-omctl-itself-is-broken) through the integrity check.
   That repair verifies and reinstalls the selected source and aliases without reading the lane journal.
   Retain both kits and resolve any runtime effects separately. Do not run the ordinary update yet.
3. Confirm `sudo omctl host update integrity` succeeds. Only after the live kit and any
   interrupted restore are manually resolved, retain the unusable journal with this dated move,
   then retry the update. Confirm the move actually happened: `--no-clobber` never overwrites an
   existing retained journal. This manual action establishes neither acceptance nor an automatic
   restore result for the damaged journal.

   ```bash
   sudo mv --no-clobber /var/lib/om/release-lane.json /var/lib/om/rollback/release-lane-unreadable-$(date -u +%Y%m%dT%H%M%SZ).json
   ```

The accepted limits of this slice are explicit:

- The unchanged installer promotion still uses two renames. A crash between them can leave the live
  kit absent, or the prior at `/usr/local/lib/.om-old-<ns>` before it reaches rollback. The lane's
  atomic restore does not repair that pre-existing forward-promotion window; use the existing repair
  procedure when needed.
- Directory device/inode recovery assumes the documented ext4 single-root layout and stable device
  identities across boots; filesystems with unstable device ids are not certified here.
- Integrity includes managed-configuration drift. A kit restore cannot repair it, and failed
  re-acceptance ends `FAILED restore_failed`.
- Candidate source damage ends `FAILED recovery_runner_unverified` with the exact prior live
  but unaccepted and aliases unreconciled, because recovery must not trust damaged candidate code.
- `HOLD acceptance_unknown` is terminal even for a transient health gap. This differs from a read-only
  recovery-observation refusal, which leaves its active journal available for later readback.
- Archived lane records and their referenced kits are kept without a count limit.
- On a dev host with OM Browser set up, every update restarts `om-browser-cert-window.service`;
  after integrity verification, the release checks a running `om-telegram-relay.service` against
  the installed launcher, kit imports and unit bytes recorded at startup for its current invocation.
  Before promoting the kit, the release records the installed input digest. The configuration step
  writes the unit and completes `daemon-reload` before the release checks the digest again. When bytes
  differ or the earlier digest is unknown, the release records a boot ID and monotonic cutoff after
  reconciliation. A matching receipt from a main process systemd spawned before or during that interval
  can still describe newer bytes than the code or unit profile that started it. Systemd reports the loaded
  fragment path and records `ExecMainStartTimestampMonotonic` for the `Type=simple` process before the fork
  and preserves that timestamp across a manager reload. The release carries the digest or cutoff across
  interrupted runs. Byte-identical rewrites of the managed inputs leave the cutoff unchanged. This
  assumes the release transaction owns the kit and
  managed unit writes during installation. Systemd must report the expected fragment, an up-to-date
  manager and no unit overrides for the readback to qualify.

  A running relay with changed inputs or no receipt gets one `try-restart`. A preflight that could
  not verify the installed inputs or loaded fragment leaves a warning when the relay's start time
  falls before the cutoff and the release has no evidence of a change.
  A stopped relay stays stopped. The release reports a restart only after it sees a new invocation with
  a matching receipt. If that proof has yet to appear after one short grace period, the release reports
  a pending warning. On installed OS, retry with the installed tag and full commit using
  `sudo omctl host update apply --tag TAG --commit FULL_COMMIT` with the actual values.
  On a legacy host with the checkout still at the same reviewed commit, run
  `sudo omctl host update apply --no-pull` again. Even when the kit is already installed, apply
  compares the current invocation's startup receipt with the installed digest and retries
  `try-restart` if the old invocation still needs it. An invocation with verified current inputs
  is left running, and a stopped relay stays stopped. Unreadable inputs, invalid initial evidence or a failed
  request leave a warning with the restart command. The journaled units step can restore both kit-backed
  units, and the release records that a relay restart may have occurred before asking systemd to do it.
  Every dev release also runs admin-migrate; a known no-change report satisfies that phase's
  prerequisite, while a change, warning or unknown effect holds `irreversible_effect:admin-migrate`.

- **The kit** is saved under `/var/lib/om/rollback/` at promotion.
- **Generated files** replaced or removed after `REPLACE` are saved there too.
- **Retention.** Dev keeps the installed release, one previous `kit-*` snapshot, and the newest
  entry per other rollback kind (`nginx`, `managed` per path, `orca`, `orca-profile`, `dns`,
  `pod-policy`, `project-names`), with no age floor, while preserving anything held by a live
  transaction or recovery journal. A hold preserves uncertain entries. The
  periodic root hygiene service handles the package cache and `/tmp` pruning (with complete root
  `/proc` open-file visibility for `j3w1`-owned items >24 h, removing ended Claude sessions' scratch as
  [Finished-task scratch](#finished-task-scratch) says, and capping `node-compile-cache` at 512 MiB and
  20,000 files) every hour, and the daily user
  hygiene service handles user caches plus weekly cache pruning (npm, pnpm, unused Playwright
  browsers, stale `*-validation.*` dirs, closed task scratch) while the full-gate lock is free and
  no browser test runs.
- **Orca:** its updater keeps its own backups and restores them on failure. To undo the trusted-owner
  policy migration to 4.6.5, use an owner SSH shell outside Orca: drain work, run
  `sudo omctl host orca stop apply`, then, as yourself, put the clean, unused canonical
  checkout at the previous reviewed full commit with
  `git -C ~/dev/os switch --detach PREVIOUS_REVIEWED_FULL_COMMIT`. Reinstall with
  `sudo omctl host update apply --no-pull --commit PREVIOUS_REVIEWED_FULL_COMMIT`, run
  `sudo omctl host orca start apply`, then return the checkout with
  `git -C ~/dev/os switch main`; that installs nothing. Before reinstalling, the retired
  PTY state at `/run/om-owner-pts/orca-serve.service` must be absent, and `~/.local/bin` symlinks must resolve
  under `/usr` or the owner's HOME. Follow [the inspection and cleanup steps](../agents/ORCA.md#activate-and-roll-back-the-trust-migration).
  The old release refuses to stage its confined policy over a running trusted NNP=0 process.
  The policy stage keeps removed drop-ins under `/var/lib/om/rollback/orca-*`;
  owner tool and login state stays in place.
- **OM Hermes:** releases stay in `/opt/om-hermes/releases`, and a failed activation rolls back by
  itself.

## Optional login neighbour

The Password Manager can serve one separately installed controller for logins.
Without `/etc/om/neighbour.json` there is no neighbour. Only root may own and read
this file (root group, mode `0600`). Use the controller's exact system cgroup without
the `0::` prefix. List its controller, desk and any related units with one common
service prefix. Never use `om-` or `om-` for the neighbour.

```json
{"unit":"example-controller.service","cgroup":"/example.slice/example-controller.service","units":["example-controller.service","example-desk.service"]}
```

Missing or malformed entries grant no access. The broker checks the peer's UID,
NoNewPrivileges and exact cgroup and pins the process. The neighbour cannot claim
the owner's UI, read passwords for display, change Defaults or open certificate windows.

For the [one-tap reboot window](../agents/ROLES.md#director-maintenance), install the OS
version that understands `restart_socket` **before** adding this optional field to the list.
Use the absolute path of the listed controller's Unix stream socket. Older readers reject the
extra field and block logins, so remove it before rolling back. A list without this field
still permits logins on the new version but blocks one-tap restarts. The controller must
answer `{"v":1,"op":"restart_check"}` within 15 seconds with one JSON line of at most
4096 bytes. The newline ends the reply. OS rejects extra lines in the same read and
does not wait for the connection to close. Only `{"restart_ok":true,"reasons":[]}` allows a restart. To block it,
return `false` for `restart_ok` and explain why in the `reasons` array of strings.

## OS evening release

**Cut release** runs automatically on GitHub every day at 19:05 China time (`11:05` UTC,
from `main` only) and can still be started by hand from `main` (including with `dry_run: true`).
Manual and scheduled Cuts share one concurrency group so two Cuts never run at once.
Nothing depends on an exact start time: if GitHub starts late or skips a day, the next Cut
bundles everything merged to `main` since the last release tag.

Before selecting a commit, Cut writes a summary listing what merged since the last release
(with `main` check status), what pull requests are still open, and the planned Cut time
(`python3 tools/build-release.py cut-preview` prints the same list locally).

- **Nothing new:** when `main` has no commits after the latest complete `v0.6.N` release, Cut ends
  quietly (exit 0) without building, running container trials, or publishing. If `main` is still at
  or behind the highest-numbered `v0.6.N` tag and that tag has no complete non-draft release with
  its archive, Cut stops red and reports the safe repair step instead of silently reporting nothing
  new (a newer eligible commit can still cut the next version without reusing that tag, unless a
  published release missing its archive is selected as the upgrade-trial baseline).
- **In-progress `main` checks:** Cut waits up to 8 minutes for the running `Main` workflow on
  the workflow's `GITHUB_SHA`. Once all ten jobs pass, Cut verifies live `main` membership (stopping
  before reserving any tag if GitHub does not answer) and publishes that exact `GITHUB_SHA`
  (the commit GitHub attests), even if `main` moved forward during the wait; it never publishes
  another commit. If a newer push coalesced and cancelled the older queued `Main` run, Cut ends
  quietly as superseded and records that in its summary.
- **Red `main`:** if `Main` fails or does not turn green within 8 minutes, Cut publishes nothing
  and ends red once with one clear sentence in the workflow summary naming the commit and run.
- **Urgent repairs:** `om_kit`, `build-release.py`, and the offline repair check accept an
  optional signed `"urgent": true` field inside `RELEASE.json` (omitted on routine releases;
  any other value or extra key is refused). The Cut workflow does not expose an urgent dispatch
  input until a release that understands `"urgent": true` is installed everywhere. After an
  urgent repair, the evening Cut still runs when something new has merged.

Keep versions in the `0.6.N` series and increase `N` by one for each release. If a version
is bad, replace it with the next version. Never retag or overwrite a published version.

Cut renders plain-word release notes (`## New`, `## Fixes`, `## Pull requests`) via
`tools/build-release.py render-notes` directly onto the published pre-release page.
Release notes and the pre-Cut preview start from the newest complete pre-release (or shipped
release if none is newer), while the container upgrade trial always starts from the newest
shipped release.
**Ship** makes a pre-release Latest and can add an optional headline and release text of up to
3000 characters. Only the owner can decide to Ship, after the version has proved itself on the
server.

Ship's release text uses short paragraphs and Markdown lists under the headline, before the
full pull request list. Leave it blank to use the automatic New and Fixes sections.

An open code block or HTML comment would hide the list below it. Ship refuses a headline or
text unless each code block closes in the column where it opened, and each comment in its own
line. Cut and Ship also collect texts from pull requests. One that breaks this rule never stops
a release: it is left out, and the run summary names the pull request.

To preview the page without publishing, fetch the release tags, write the text to
`release-text.md`, and run this from the OS checkout with the tags for the release:

```bash
OS_RELEASE_TEXT="$(cat release-text.md)" python3 tools/build-release.py render-notes \
  --tag v0.6.631 --prev-tag v0.6.630 --headline 'A shorter release page'
```

Omit `--prev-tag` for the first public release. To preview an urgent release, add
`--urgent-reason 'Repair the update lock'` to the command above. Ship takes the reason
from the pre-release and keeps the `Urgent:` line between the release link and the
headline. Leave that prefix out of the headline. Ship checks the reason before
publishing and reads it back afterward.

Cut publishes a pre-release. Installation is a separate step. See
[Install a release on dev](#install-a-release-on-dev).

## Release verification

**Main** and **PR** share `main.yml`. A full run has static checks, eight test groups and
an inventory check. Add each new `tests/test_*.py` module to exactly one list in
[`tools/ci-groups.py`](../../tools/ci-groups.py). A focused PR runs **Affected modules**.
The required result stays **PR checks passed**.

Each test job summarizes failures, skips and its ten slowest tests. Public annotations
name up to ten failures per job with the exception type and test line when available.
Details such as the exception message stay in the job log. The full inventory
uses the newest report for each group in that run and commit, including when only failed
jobs rerun. Each group reports its attempt number separately so a missing report
cannot be replaced by an older success. Cut requires all ten jobs to finish
successfully on the same Main run.

For changes matching `INSTALLER_FILE_PATTERNS` in `tools/build-release.py`, PR checks build
the proposed merge as a disposable archive and require a recovery install in an Arch Linux
container. An unreadable diff also triggers the trial. The job has read-only access and
publishes nothing. Before each PR or Cut trial, the hosted runner disables swap and shows
that `/proc/swaps` contains only its header. The container shares that table with the runner.

Follow the [OS evening release](#os-evening-release) rules for planned and manual Cuts.
Publication stops if the selected commit differs from `GITHUB_SHA` (the commit GitHub attests).
A dry run (`dry_run: true`) can still try the newest green commit without publishing. On upgrade,
`Update in a container` keeps the previous release's `/etc/om/settings.toml` unchanged and
runs the real updater (`omctl host update apply --no-pull --yes`) from a root-owned protected
copy so any new required setting without a default fails the trial. Cut publishes one verified
versioned archive with GitHub build provenance and plain release notes.

Start the release PR body with `## ELI5` (what this release brings, in plain words),
following [records, questions and results](../agents/ROLES.md#records-questions-and-results).

Use the reviewed source and its exact commit. Never infer acceptance from a prepared archive,
a successful build or an earlier installation. Verify the installed release and service state
before recording success. Keep incomplete attempts available for diagnosis.

When no label decision was recorded for a commit, review intake falls back to the issue's verified
GitHub label tier (`om_roles_thin.coordinator_issue_tier`), failing closed to `unproved`
(`review-deep` required) when unreadable.

For an unsettled unknown operation, a confirmation card is available when the preview selects
`resolve_without_role`. Settlement neither retries the operation nor restores a role. Never resolve
an outcome from silence or from a missing receipt alone.

Send the release notice after verification with `omctl tasks result ID TEXT --html --post-kind release_notice`.
Follow the [release notice format](../agents/HERMES.md#release-notice).

### Delivery routing

The lead decides routing per this standard.

**Route by coupling, not by theme:**

1. Shared files or tight coupling → one coordinator, sliced.
2. Behaviour-preserving cleanup → waves, always with cross-provider review.
3. Independent issues → parallel single coordinators.
4. SEALs → a PES wave with a file-overlap map, which decides rule 1 or rule 3 per PES.

**Rules for any batch:**

- Start from heads with no open findings.
- Group by shared files, and plan slices that are truly independent.
- The slice is the unit of review, cap, ship and close. A ready slice never waits for its siblings.
  For OS, each slice can merge on its own and goes into the next eligible
  [evening release](#os-evening-release).
- The ledger closes after its members, never before.
- A member closes on install plus a live check wherever mocks can't show the behaviour. Whether the Pod job stays open
  for required live proof or ends with an independent follow-up on the issue follows the Waits rule in
  [Completion and evidence-led cleanup](../agents/ROLES.md#completion-and-evidence-led-cleanup).
- Routes are fixed at open.
- Use smaller slices for the seat-lifecycle files (`om_coordinator_launch`, `om_roles_thin`, `om_orca_resume`, `om_monitor`).
- Other lanes never pause: priority orders slots only.
- Review rounds and cap cards stay; passed work keeps its pass.
- The ledger is one issue with a member table: prior fails, slice, status, release, live check.
