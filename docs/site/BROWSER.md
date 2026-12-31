# OM Browser

OM Browser is the owner's browser workstation on this server: Chromium on one persistent `j3w1`
profile, on its own display, with its own key store, driven by agents only through the OM Browser
controller and watched or taken over by the owner through a private viewer. It runs as `j3w1`,
because it is the owner's browser.

Agents perform j3w1's authorized phone tasks across apps and settings themselves, including live checks when
the phone is free; person-only steps remain with j3w1. Never sign out of Google accounts in OM Browser or
clear site data for `google.com` or `accounts.google.com`.

<a id="browser-scout-routing"></a>
Browser and phone work (any browser, including Orca's) uses `scout`/`scout-deep` with `--exclude-agent codex` until the eager scope fix ships.

**Which browser**
1. The page needs a sign-in, a saved password, a code or the phone: OM Browser.
2. Everything else you look at or click through (previews, local pages, docs, public sites): Orca's browser, in your own tab. If it says `browser_unavailable`, use your own Playwright.
3. Measuring or comparing the same thing on many pages: your own Playwright.
4. Owner-only pages on the configured viewer: none. Report the 403 and stop.

Use `pod dispatch --profile scout --exclude-agent codex` or `pod dispatch --profile scout-deep --exclude-agent codex` (never on the Codex fallback until the eager scope fix ships; routes follow [MODEL-STRATEGY.md](../agents/MODEL-STRATEGY.md)).
Owner-only pages on the configured viewer refuse agents with 403. That is a stop: report it, and do not look for another way in. This covers the Workboard and `/browser`, in every browser.
If the standard browser or phone route needs j3w1's permission, ask by card first and never detour to another device or tool ([Standard way first](../agents/ROLES.md#ask)).
Scouts never open a viewer or mirror on the device or browser it mirrors. Capture from fixtures. Before release, close every tab you opened on the phone or any owner device. If j3w1 is using it, send a **Done / Not now** card under #738 (Owner-fixable waits).
Give a browser scout the whole job and its stop points in one dispatch, such as signing in, deleting an item, verifying it is gone and stopping on any refusal.
In the browser guides, “agents” means browser-holding seats. In OM Browser,
use only MCP after `browser_guide`. Read/export cookies, storage and file: pages, never key or .env files.
While j3w1 controls the browser, only read.

<a id="orca-window"></a>
Exception for j3w1's Orca desktop window: its visual state (sidebar, tabs, badges) is visible to no agent. Check Orca's own data first (worktree list, titles, comments); only if a visual check alone can confirm, send j3w1 one yes/no card or ask for a screenshot. This exception does not apply to a browser page or ordinary browser steps.

To sign in, call `browser_login`; never type a password into a page.
If a page asks for a code, call `browser_login` on it: OS asks j3w1 on Telegram. Never stop there without the call.
If it fails, report it and stop. Never retry the unchanged entry.
No ordinary login cards. Tell the lead the login ID and outcome.
Read [saved-password logins](#saved-password-logins) for sign-in.

This guide covers the host part (the units, the folders, setup, the lifecycle, the key store, and
what the design does and does not isolate), [the controller](#the-controller) and
[agents and MCP](#agents-and-mcp). The viewer and the Password Manager add their own sections.

| Part | Does |
|---|---|
| `ce-browser-display.service` | TigerVNC `Xvnc` on display `:47`, and `openbox` as its window manager |
| `ce-browser-session.service` | A private D-Bus session bus, and `gnome-keyring` as the Secret Service |
| `ce-browser.service` | The OS launcher: preflight, then Chromium on a debugging pipe, served as a one-client socket |
| `ce-browser-controller.service` | The controller: the only client of that socket, through one engine child; agents' MCP, leases, takeover ([its section](#the-controller)) |
| `ce-browser-controller.socket` | Root's socket `/run/ce-browser-api/control.sock`, handed to the controller |
| `ce-browser.slice` | Their memory and task budget, beside `ce-workloads.slice` and `ce-hermes.slice` |

## How the host part fits together

```text
ce-browser.slice (under ce.slice)
├── ce-browser-display.service    Xvnc :47 ── X socket  /run/ce-browser/X11/X47 (cookie /run/ce-browser/xauth)
│                                          └─ RFB       /run/ce-browser/vnc.sock (no TCP)
│                                 openbox  ── Chromium maximized, dialogs centred, nothing to launch
├── ce-browser-session.service    dbus-daemon ── /run/ce-browser/bus (no service activation)
│                                 gnome-keyring-daemon --components=secrets, unlocked from a systemd credential
├── ce-browser.service            ce-browser-launch browser
│                                 └─ /usr/lib/chromium/chromium --remote-debugging-pipe (fds 3 and 4)
│                                    └─ bridge ── /run/ce-browser/cdp.sock, one WebSocket client at a time
└── ce-browser-controller.service ce-browser-controller ── /run/ce-browser-api/control.sock (root's, socket-activated)
                                  └─ node engine.js ── the one CDP client: Playwright MCP sessions, raw CDP, extensions
```

Every unit runs `/usr/local/lib/ce-dev/bin/ce-browser-launch` (standard-library Python, run with
`python3 -I`) as its main process. Each tells systemd it is ready only once what it runs answers: the
display when `Xvnc` reports `:47`, the session when the default Secret Service collection is
unlocked, the browser when Chromium answers `Browser.getVersion` on its pipe and the socket listens.

Chromium is started as `/usr/lib/chromium/chromium`, never through `/usr/bin/chromium`, whose flag
files (`/etc/chromium-flags.conf` and `~/.config/chromium-flags.conf`) anyone with the owner's account
could edit. The launcher builds Chromium's command line from fixed switches and the root-owned
settings file, and its environment from nothing:

```text
--user-data-dir=/home/j3w1/.local/share/ce-browser/profiles/j3w1  --profile-directory=Default
--password-store=gnome-libsecret  --remote-debugging-pipe  --no-first-run  --no-default-browser-check
--start-maximized  --disable-back-forward-cache  --disable-blink-features=AutomationControlled
--load-extension=/usr/local/lib/ce-dev/browser/extension   (the extension setting)
```

With `--disable-back-forward-cache`, Back loads a new document instead of restoring one from that cache.

`--remote-debugging-pipe` alone makes Chromium report `navigator.webdriver` true. Google then refuses to sign you
in ("This browser or app may not be secure"). `--disable-blink-features=AutomationControlled` keeps it false
with the pipe in place. This was the owner's choice (2026-10-15); [Limits](#limits) says what it costs.
Chromium shows “You are using an unsupported command-line flag…” at each OM Browser start because `--disable-blink-features=AutomationControlled` is deliberate for Google sign-in. j3w1 dismisses the warning. Agents must leave the flag and its warning in place.

There is no `--remote-debugging-port`, so no TCP debugging port exists to reach. There is never
`--disable-extensions-except`, which would silently block extensions loaded over CDP, and never
`--no-sandbox`.

## Units, restarts and refusals

A crash restarts a unit (`Restart=on-failure`); a deliberate stop does not, because the launcher
exits 0 after `SIGTERM`. The browser stops gracefully: the launcher asks Chromium to close over the
pipe (`Browser.close`), so the session is saved, then sends `SIGTERM` after 20 seconds and `SIGKILL`
10 seconds later. Chromium exiting on its own, including after its last window was closed in the
viewer, is a failure, so the browser comes back with its tabs.

A start that cannot be right is refused with its own exit code and one journal line. Codes 10 to 18 are
in each unit's `RestartPreventExitStatus=`, because restarting cannot fix them; 255 is not, so the unit
retries it within its start limit:

| Exit | Refusal | Do |
|---|---|---|
| 10 | the launcher settings are unreadable, not root's alone, or malformed; something other than a socket is at `/run/ce-browser/cdp.sock` (or `vnc.sock`, `bus`); or main's committed download staging cap state or mount (`~/Downloads/ce-browser`) is missing, corrupt, wrong, oversized or unsafe | fix `/etc/ce-dev/browser.json`, move any stray non-socket aside, or recover/complete the [download staging cap](#download-staging-cap) setup/migration |
| 11 | the profile folder is missing | run setup; the launcher never creates a profile |
| 12 | the profile does not carry the OS marker | move it aside; setup seeds only an empty folder |
| 13 | the profile is in use: a live process holds it (a held database lock, or a process positively on this profile), or its `SingletonLock` names another host. Not retried: as the profile-check condition it is a skip | stop the other browser, then start OM Browser |
| 14 | the installed Chromium is older than the profile's `Last Version`, or an existing `Last Version` file cannot be read or parsed (on unit starts, a `Last Version` whose permissions prevent opening it is stopped earlier by the host profile-check `ExecCondition=` as retried exit 255) | install that version or newer, or inspect and fix the unreadable `Last Version` file |
| 15 | the key store is locked, absent or unreachable, or its credential is missing | see [Key store](#key-store) |
| 16 | a configured OS extension folder or native-messaging manifest is missing or not root's alone; OM Browser's managed policy, which the launcher reads at `/etc/chromium/policies/managed/ce-browser.json` inside its unit (bound from `/etc/ce-dev/browser-policies`), is missing, not root's, or does not set `NativeMessagingUserLevelHosts: false` and block `file://*`, `chrome://inspect`, `chrome://extensions`, `chrome-extension://mknacpmbegbabgjfeficomijcpacbidb` and `chrome://serviceworker-internals` (`URLBlocklist`), checked whenever an extension or a native host is set; or the profile's `NativeMessagingHosts` is a readable link, a file or a folder that holds anything (a dangling link or an unreadable folder there is refused earlier as `unknown`, exit 255) (the empty folder Chromium makes the first time it runs a profile does not stop a start) | reinstall the release (`sudo omctl host update apply`); for a `NativeMessagingHosts` folder in the profile, look at what it names, then move it out of the profile |
| 17 | a program is missing (Chromium, Xvnc, openbox, dbus-daemon, gnome-keyring, busctl) | `sudo omctl host update apply --missing` |
| 18 | the upgrade rollback copy could not be taken (no room, an unreadable file, three leftovers from interrupted copies, or a swapped copy folder) | free space in /home, inspect and remove any leftover folders named in the journal or `omctl host browser status`, then start again |
| 255 | the profile could not be proved unused (an unreadable profile, database lock or lock-PID fact, an fcntl error). Retried by `Restart=on-failure` within the start limit, then the unit is failed | read the journal line; if it repeats, fix what it names and start again |

`omctl host browser status` names the last refusal of each unit.

### The slice

`ce-browser.slice` sits under `ce.slice` beside `ce-workloads.slice` and `ce-hermes.slice`: the
browser is never charged to Hermes or to the coding workers, and an out-of-memory kill in one slice
never reaches another. There are no per-agent quotas inside it. Its limits come from the host's
visible memory when a release writes it:

- `MemoryMax` is 15% of visible memory for the main browser and one eighth for a second instance.
  Round down to whole GiB, with a minimum of 4 and a maximum of 16.
- `MemoryHigh` is 1 GiB below that. `TasksMax` is 8192.

With 62.8 GiB visible, the main browser gets 8 GiB soft and 9 GiB hard. A second instance gets
6 GiB soft and 7 GiB hard. With 80 GiB visible, the main browser gets 11 GiB soft and 12 GiB hard. The
limits are ceilings, not reservations. `OOMPolicy=continue` keeps the browser running when the kernel
kills one renderer for memory: that tab shows as crashed.

At the soft limit the kernel cannot free page memory (there is no swap), so it brakes every process in the slice:
the session bus, the desktop and the controller stall too, and the engine may not connect. To act before that,
`omctl host check` warns with `browser-memory:browser` from 75% of the soft limit (6 of
8 GiB on the 62.8 GiB host), counting only memory the kernel cannot free. Watch reports it 20 to 30
minutes after it is reached, so a browser that fills faster stalls first. Close heavy tabs in the viewer.

### The sandbox around Chromium

Every unit runs as `j3w1` with `NoNewPrivileges=yes`, `ProtectSystem=strict`, `PrivateTmp=yes`, an
empty bounding capability set and no access to the system bus (`/run/dbus`). The home folder is an
empty read-only tmpfs (`ProtectHome=tmpfs`) with only these folders bound in:

| Unit | Writable | Read-only |
|---|---|---|
| display, session | `~/.local/share/ce-browser/session` | — |
| browser | `~/.local/share/ce-browser`, `~/Downloads/ce-browser` | `~/dev`, `~/worktrees` (unpacked extensions under development) |

Nothing else of the owner's home, `~/.ssh` included, exists inside them. The display and the session
also have no network at all (`PrivateNetwork=yes`): X and RFB are Unix sockets, so even a TCP
listener could not be reached.

The browser, session and parent display each have their own PID namespace and private `/proc`
(`PrivatePIDs=yes`). They cannot see controller or owner processes through the outside
`/proc/PID/root`, `cwd` or `fd` paths. The launcher requires PID 1
and a matching `/proc`, resets its cwd and stdin and closes inherited descriptors; children keep
only their intended CDP, display/readiness or keyring stdin channels. PID 1 handles stop signals
and reaps adopted children without stealing a synchronous helper's exit status. Missing status or
unconfirmed termination fails, rather than claiming a clean stop.

Chromium's `SingletonLock` names a namespace-local PID. Before browser startup, a fixed root entry
checks only its own and the service manager's kernel PID namespace facts. It then execs a fixed
`setpriv` command that sets permanent owner IDs, clears groups and all capabilities, and enables NNP before a
read-only helper checks kernel processes on the exact profile. The helper verifies its actual kernel
IDs/capability sets/NNP and never dereferences root PID 1's ptrace-gated namespace link as the owner;
the isolated launcher checks again. Host status and preservation use that same kernel observation.
Process facts only ever say `live` or `unknown`: a process in the profile's managed cgroup, or one
whose NUL-separated `--user-data-dir` (or, for a Chromium naming none, the `CHROME_USER_DATA_DIR` or
default directory of its readable environment) is this exact profile's inode, under any uid and any
name, is live; an explicit selector that cannot be resolved is `unknown`. A rewritten one-string
Chromium title is never split, because its argument boundaries are lost. "Not in use" comes only from
the kernel, from the profile side: a running Chromium keeps its LevelDB `LOCK` files and SQLite
databases fcntl-locked for its whole life (from about 0.26 s after exec on Chromium 156, released at
any exit). The check walks every folder of the profile, skipping nothing by name or depth, and asks
`F_OFD_GETLK` about every regular file, opened read-only and never read (about 0.2 s for 27,000
files). Links are resolved: a link to a folder is walked, a link to a file is asked on its target, and a
visited set ends cycles. A dangling or unreadable link, a folder or target that cannot be opened, any
other kind of file, or more than 250,000 entries is `unknown`, never free. One exception, Chromium's
own singleton metadata: a `SingletonLock`, `SingletonCookie` or `SingletonSocket` link at the profile
root is resolved by hand, one link at a time (the kernel's ELOOP is never trusted), and is not
followed only while its chain ends in nothing (the normal case) or in a socket; a link that repeats in
its own chain, more than 256 links or an unreadable step is `unknown` (Chromium never makes a looping
singleton link). A chain that reaches a regular file or a
folder, a regular file under those names, and the names anywhere below the root are ordinary entries.
Each exempt link is resolved again at the end of the walk; a change means one rescan, a second change
`unknown`. Hard links need nothing special: the lock is on the inode. Any
held lock is `live`, whatever the holder's uid, name, namespace or argv. OM Browser never locks
itself when no one is using it: with `LOCK` files present, none held, and no positive holder, confirmed
by one fresh check, a lock an exited Chromium left is stale whatever PID it names (a namespace-local
PID, a kernel thread, a reused PID of an unrelated process or of a Chromium on another profile, an
unreadable or hidden process, or none). A profile with a `SingletonLock` but no `LOCK` file yet (a
crash during its very first start) is decided by the lock PID's kernel facts: a kernel thread
(PF_KTHREAD, empty argv), a non-Chromium exe link, no process in a complete `/proc` view (signal 0
answers ESRCH), or a Chromium whose held locks (`/proc/locks`) are all on another profile's files is not
its holder, so the lock is stale; a Chromium holding a lock on this profile is live; a Chromium holding
no lock yet, which may be this profile's first start in progress, and unreadable or hidden facts are
`unknown`. An fcntl error is `unknown`. Without a
`SingletonLock`, which Chromium writes before its first database lock, a held lock is `live`, an
incomplete walk is `unknown`, and only a whole tree observed with no lock held (or, on a fresh profile,
no database yet) is free. No writable PID record grants authority. OS never removes the lock: once
allowed to start, Chromium replaces a stale same-host lock itself.

What retries: `unknown` exits 255. As the profile-check `ExecCondition=`, 255 is a failure, not a skip,
so `Restart=on-failure` retries it every 5 s within the unit's start limit (5 starts in 300 s); when the
limit is hit the unit is visibly failed. A definite holder (`live`, or a `SingletonLock` of another host)
exits 13: as `ExecCondition=` that is a terminal skip (the unit stays inactive and is not retried), and
from the browser's own preflight 13 is in `RestartPreventExitStatus=10 11 12 13 14 15 16 17 18`, never
restarted. The browser uses this launcher and this rule. This
guard prevents accidents. The short window before a starting Chromium takes its first database lock,
a Chromium mode that keeps no database of this profile locked (not qualified: incognito, guest, switches
that disable databases), and deliberate sabotage are outside it; Chromium's own `SingletonLock` handling
remains the last line. OS's own starts never overlap a stop: systemd runs one job at a time per unit,
and preservation stops the unit before it checks. The promise is about a stable profile: after the
end-of-walk revalidation, a tree that an uncoordinated writer keeps changing during the check is outside
this guard, and Chromium's own lock is the last line there. A profile whose tree holds mount points or
other constructs that need root to create (bind mounts of one folder in two places, for example) is
outside its promise beyond this: it never reads free on something it could not resolve.
Missing lock metadata still requires that observation; denied, non-directory or changing profile
metadata is unknown, distinct from a positively absent profile. Status reports loaded
`private_pids_loaded` separately from the active kernel `process_view`: an already-running old
unit can still say `host` until Root arranges activation at a quiet point. The host controller and
broker keep their actual caller PID/cgroup checks, PM admission and `NotifyAccess=main` unchanged.
Synthetic namespace tests prove mechanisms only; disposable service feasibility, Chromium sandbox
startup and real installed-unit/owner acceptance require separate Root evidence.

The browser unit leaves four settings unset on purpose, so Chromium's own sandbox keeps working:
`RestrictNamespaces=` (the sandbox makes user, PID and network namespaces), `SystemCallFilter=` (it
installs its own seccomp-BPF filter and needs `chroot` and `unshare`), `MemoryDenyWriteExecute=` (V8
compiles code) and `PrivateDevices=`/`PrivateIPC=` (shared memory with Xvnc). `NoNewPrivileges=` does
not stop it: Chromium's namespace sandbox uses unprivileged user namespaces, not the setuid helper.

## Chinese text and emoji fonts

The dev package set includes `noto-fonts-cjk` for Chinese, Japanese and Korean text and
`noto-fonts-emoji` for emoji. `fc-list :lang=zh` should list Noto CJK; `fc-match emoji` should
resolve to Noto Color Emoji. Font discovery alone does not prove that a running browser renders
the page: check readable Chinese text on the actual site in OM Browser.

After adding missing fonts through the [missing-software update](../run/MAINTAIN.md#machine-maintenance),
reload the affected tab. If Chromium still shows boxes, arrange a browser restart at the owner's
quiet point, using `sudo omctl host browser restart apply`. The persistent profile restores
open tabs; wait for ongoing browser work to finish before restarting.

## Folders

| Path | What | Owner |
|---|---|---|
| `~/.local/share/ce-browser/profiles/j3w1` | Chromium's user-data-dir; profile `Default`, shown as `j3w1` | j3w1, 0700 |
| `~/.local/share/ce-browser/session/{data,config,cache}` | `XDG_DATA_HOME`, `XDG_CONFIG_HOME`, `XDG_CACHE_HOME` of the browser session | j3w1, 0700 |
| `~/.local/state/ce-browser` | the controller's state (nothing secret) | j3w1, 0700 |
| `~/Downloads/ce-browser` | downloads and save-as (root-managed 2,000,000,000-byte ext4 loop mount, `nodev,nosuid,noexec`) | j3w1, 0700 |
| `/home/.ce-browser-downloads/downloads.img` | preallocated 2,000,000,000-byte ext4 backing image for the browser's `~/Downloads/ce-browser` | root, 0600 (in `0700` dir) |
| `/etc/ce-dev/browser-download-cap.json` | persisted migration activation state for the browser's 2 GB download staging cap (written only when explicit migration/setup commits) | root, 0644 |
| `/etc/systemd/system/ce-browser{,-controller}.service.d/ce-download-cap.conf` | managed mount dependency drop-ins (`Requires=` / `After=` / `RequiresMountsFor=`) written when migration commits and preserved across later releases | root, 0644 |
| `/etc/udev/rules.d/90-ce-browser-download-cap.rules` | managed exact-backing-match udev rule setting `queue/discard_max_bytes=0` only for the browser's `downloads.img` (and `.downloads.img.stage`) loop device | root, 0644 |
| `/run/ce-browser` | `cdp.sock`, `vnc.sock`, `bus`, `xauth`, `X11/`, `runtime/` | root:ce-browser 2770 |
| `/run/ce-browser-api` | the controller's own sockets | root, 0755 |
| `/run/ce-browser-api/control.sock` | the controller's API, created by `ce-browser-controller.socket` | root, 0666 |
| `/run/ce-browser-api/ui.sock` | the private UI, created by `ce-browser-ui.socket`; tailscaled only | root, 0600 |
| `/run/ce-browser-api/ui-tls.sock` | the private UI behind the TLS terminator, created by `ce-browser-ui-tls.socket`; the terminator only | root, 0600 |
| `~/.local/state/ce-browser/{control,status,oscrypt,extensions,engine-tools}.json` | the epoch, the last status, the observed key store, dev-loaded extensions, the engine's tool list | j3w1, 0600 |
| `~/.local/state/ce-browser/journal.jsonl` | the operations journal (two files of at most 512 KiB, nothing secret) | j3w1, 0600 |
| `~/Downloads/ce-browser/.ce-uploads` | checked copies of uploaded files, removed when their session ends | j3w1, 0700 |
| `/etc/ce-dev/browser.json` | the launcher settings (`extension`, `native_host`); setup writes the OS Password Manager extension and its native-messaging host | root, 0644 |
| `/etc/ce-dev/browser-ui.json` | the private UI's settings (owner login, origin, port, frame ancestors) | root, 0644 |
| `~/.local/share/ce-browser/rollback/<last version>-<UTC time>` | the upgrade rollback copy ([below](#upgrade-rollback-copy)); never deleted by the launcher (removing old copies is a job of the leads after the new Chromium works, never of j3w1) | j3w1, 0700 |
| `~/.local/share/ce-browser/restore-rollback/<UTC time>` | the profile and session a live restore moved aside; never deleted | j3w1, 0700 |
| `/var/lib/ce-dev/browser` | backup records, the one-use transport key (`import/`) and verified scratch imports (`scratch/`) | root, 0700 |
| `/home/ce-hermes-preserve/browser-repo` | the checkout of the state repository's `ce-browser` branch, beside OM Hermes's | root, 0700 |
| `/etc/ce-dev/browser/keyring.cred` | the key store password, encrypted | root, 0600 |

The session's XDG folders keep the keyrings, Chromium's NSS certificate database
(`session/data/pki/nssdb`), its Crashpad reports (`session/config/chromium/Crash Reports`) and the
Mesa shader cache inside the OM Browser tree: qualified on Chromium 154, nothing reaches
`~/.config/chromium` or `~/.local/share/pki`.

<a id="download-staging-cap"></a>
### Download staging cap

OM Browser's `~/Downloads/ce-browser` is backed by a fixed-size, preallocated exactly
2,000,000,000-byte ext4 image (`/home/.ce-browser-downloads/downloads.img`, root `0600` in a root
`0700` folder on `/home`), mounted by root through `home-j3w1-Downloads-ce\x2dbrowser.mount` with
`loop,rw,nodev,nosuid,noexec,nodiscard`.

- **Persisted activation state and fail-closed startup (no fallback to uncapped `/home`).**
  Ordinary releases (`sudo omctl host update apply`) stage the `.mount` unit definition inactive
  and the managed exact-backing-match udev rule (`/etc/udev/rules.d/90-ce-browser-download-cap.rules`),
  reload udev rules, and apply the identity-guarded `queue/discard_max_bytes=0` guard only if
  `downloads.img` is already mounted on its proven loop device — without creating or mounting
  `downloads.img`, moving files, touching `~/Downloads/ce-browser`, changing unrelated loop devices
  or global `fstrim.timer`, or restarting a live browser.
  While genuinely unmigrated (no `/etc/ce-dev/browser-download-cap.json`, no managed
  `ce-download-cap.conf` drop-ins, and no `pre-migration-in-progress`), ordinary Chromium and
  controller restarts continue on existing staging; `omctl host browser status --json` reports
  `download_cap.ok: false` (`state: "unmigrated"`), so share-link downloads remain refused. Once
  explicit migration commits via `sudo omctl host browser setup` (plan, no `apply`) and
  `sudo omctl host browser setup apply`, root writes `/etc/ce-dev/browser-download-cap.json` and
  the managed drop-ins (`ce-browser.service.d/ce-download-cap.conf` and
  `ce-browser-controller.service.d/ce-download-cap.conf`), reloads systemd, and enables
  `home-j3w1-Downloads-ce\x2dbrowser.mount`. From that point on across restarts and later releases,
  both `ce-browser.service` and `ce-browser-controller.service` require
  `home-j3w1-Downloads-ce\x2dbrowser.mount` (`Requires=` / `After=` / `RequiresMountsFor=`), bind
  `/home/j3w1/Downloads/ce-browser` mandatorily, and run the privileged read-only
  `download-mount-check` (`ExecStartPre=+`) proving the activation state, managed drop-ins, backing
  image path, root ownership, exact 2,000,000,000-byte preallocated size, `ext4` loop mount,
  `rw,nodev,nosuid,noexec` options without `discard`, sysfs loop backing/geometry and `statvfs` capacity before
  Chromium or the controller starts. The browser launcher also verifies the persisted activation
  state and bound mount inside its sandbox in `preflight()` (exiting `10`, in
  `RestartPreventExitStatus=10 … 18`, never restarted in a loop). `ExecStartPre=+ download-mount-check`
  also exits `10` (bounded by `StartLimitBurst=5` / `StartLimitIntervalSec=300` because
  `RestartPreventExitStatus=` covers only the main process; when the mount unit itself fails,
  `Requires=` / `RequiresMountsFor=` fail startup before `ExecStartPre=` runs). Both
  `omctl host browser restart apply` and `omctl host browser restart --controller apply` run the
  state-gated read-only mount check before stopping the running service. A missing mount or image
  after activation never reverts to "unmigrated", a corrupt or unsafe activation state fails closed,
  and any active browser or controller process predating the committed activation timestamp
  cannot count as capped readiness (`download_cap.ok: false`, `state: "pre-migration-process"`).
  Neither service ever falls back to uncapped `/home`.
- **Aggregate staging limit.** The 2,000,000,000-byte size is aggregate staging, not 2 GB of usable
  file content: ext4 metadata, existing files in `~/Downloads/ce-browser`, staged uploads
  (`.ce-uploads`) and extension staging copies all consume headroom.
- **Quiet-point migration.** Ordinary releases stage managed source and unit definitions without
  migrating, enabling the `.mount` unit, or interrupting a running browser or controller. Migration
  happens only at a scheduled quiet point with `sudo omctl host browser setup` (read-only plan)
  followed by `sudo omctl host browser setup apply` while both `ce-browser.service` and
  `ce-browser-controller.service` are stopped. Setup formats the preallocated image with
  `mkfs.ext4 -E nodiscard,lazy_itable_init=0,lazy_journal_init=0,root_owner=…` (preventing deferred
  kernel inode-table/journal zeroout), mounts staging with `nodiscard`, checks with
  `e2fsck -fn -E nodiscard`, applies the exact-backing-match udev rule and identity-guarded
  `queue/discard_max_bytes=0` on the proven loop queue (leaving read-only `queue/write_zeroes_max_bytes`
  untouched — the advertised write-zeroes limit can remain non-zero in sysfs while the loop driver
  rejects backing `fallocate` passthrough), and verifies full block allocation after
  formatting, after staging copy/sync/unmount and `e2fsck`, after promotion, and after final mount
  before commit — repairing any holes punched by regular-file or loop `REQ_OP_WRITE_ZEROES`
  allocate-only via `posix_fallocate` on the pinned existing exact-size file (`fsync` and re-verified,
  never truncating or zeroing existing ext4 blocks, rolling back on failure). It refuses oversized
  existing content, insufficient `/home` space, unsafe paths/symlinks, corrupt activation state or an
  interrupted prior switch, verifies every copied file's bytes, SHA-256 and permissions before
  switching, rechecks the moved originals after rename and rolls back if they differ from the copied
  snapshot. Stop any other writers before migration.
  A process that still holds an open file descriptor can write into the preserved originals after
  the recheck. Migrated originals stay under `/home/.ce-browser-downloads/migrated-originals-*`. See
  [Install a release on dev](../run/MAINTAIN.md#install-a-release-on-dev) and
  [Download staging recovery](../run/MAINTAIN.md#download-staging-recovery).

## The private runtime group

`/run/ce-browser` belongs to root and the group `ce-browser`, with no access for others. Only the
OM Browser units carry the group (`SupplementaryGroups=ce-browser`); no account is a member. So the
owner's logins, Orca terminals and agents, workers and OM Hermes cannot open the CDP socket, the RFB
socket, the X server, its cookie or the session bus: they reach the browser through the controller.
The X server listens only on its folder socket (`-nolisten tcp -nolisten local`, so no abstract
socket either) and requires the cookie in `/run/ce-browser/xauth`, written fresh at every display
start; a client without it is refused.

What this does **not** isolate, because the browser runs as `j3w1`:

- Any process of the owner's account can read and write the profile on disk. Local Storage,
  IndexedDB, history and the session files are not encrypted; cookies and saved passwords are
  encrypted only while the key store works.
- Such a process can signal the browser's processes (stop or kill them) and fill its disk.
- chrome://flags entries live in the profile's `Local State`, and Chromium turns them into switches
  at start. The launcher reports any it finds in the journal; it does not remove them.

## Setup

The packages arrive with the Arch package set of dev (`chromium`, `tigervnc`, `openbox`,
`gnome-keyring`, `xdotool`, `xclip`, `xorg-xwd`): on a machine that lacks them, run
`sudo omctl host update apply --missing`. Every release writes the units, the slice, the group
and the folders under `/run` and `/etc`, and enables none of them. Then, once:

```bash
omctl host browser setup              # the plan; changes nothing
sudo omctl host browser setup apply   # set it up
sudo omctl host browser start apply
```

`setup apply`:

1. refuses, before changing anything, when a program is missing, or when the profile folder is not
   empty and carries no OS marker (it never adopts, wipes or re-seeds a profile);
2. writes the unit files, creates the group and the runtime folders, and refuses if the group has
   members;
3. writes the default launcher settings when there are none;
4. creates the key store credential once: a random password, given on stdin to
   `systemd-creds encrypt --with-key=host`, never printed or written in clear;
5. creates the folders as the owner's, without following a link anywhere;
6. seeds a new profile before Chromium first runs it, then writes the OS marker
   (`.ce-browser-profile`) last;
7. enables the units (the controller's socket and service included). It does not start them;
8. registers the OM Browser MCP server with Claude Code, Codex and Antigravity (`agy`) through their own CLIs
   ([Registration](#registration)). A missing CLI or a failed registration is reported, not fatal.

Running it again changes nothing it made: the credential, the settings, the profile and the
registrations are kept.

The seed, and what Chromium 154 did with it (qualified over three sessions, with a graceful stop and
a crash between them): every setting was kept.

| Setting | Where |
|---|---|
| visible name `j3w1`, chosen by the owner | Local State `profile.info_cache.Default` (Chromium reads the name from here), `last_used`, `profiles_order` |
| developer mode on (otherwise a reload disables an unpacked extension) | Preferences `extensions.ui.developer_mode` |
| downloads to `~/Downloads/ce-browser` without asking | `download.default_directory`, `prompt_for_download`, `directory_upgrade`, `savefile.default_directory` |
| continue where you left off | `session.restore_on_startup` = 1 |
| Chromium's own password saving and automatic sign-in off | `credentials_enable_service`, `credentials_enable_autosignin` |

`omctl host browser status` reads them back and says which Chromium changed.

## Lifecycle

```bash
omctl host browser status [--json]    # units, profile, key store, versions, disk, memory, controller, agents
omctl host browser doctor [--json]    # the same as checks: PASS, WARN, FAIL, INFO, NOT_TESTED
omctl host browser version [--json]   # Chromium, TigerVNC, gnome-keyring, openbox, OS
sudo omctl host browser start apply   # every OM Browser unit
sudo omctl host browser stop apply    # the browser only; the display and key store keep running
sudo omctl host browser restart apply # the browser only, through its graceful stop
sudo omctl host browser restart --controller apply # the controller only (the X bind recovery below)
```

`status` and `doctor` read more with `sudo`: the key store is behind `/run/ce-browser`, so root asks
it with the units' own credentials (`setpriv` as `j3w1` with the `ce-browser` group). They ask the
controller for its own status over its socket (the owner and root may), and fall back to the
`status.json` it writes every 10 seconds. To stop everything, the sockets that would start the
controller on the next connection and the private name's terminator and renewal included:
`sudo systemctl stop ce-browser.slice ce-browser-controller.socket ce-browser-ui.socket ce-browser-ui-tls.socket ce-browser-tls.socket ce-browser-tls.service ce-browser-tls-renew.service ce-browser-tls-renew.timer`;
`sudo omctl host browser start apply` starts it all again (the controller service brings its sockets
back), except the private name's terminator and renewal, which only `sudo omctl host browser viewer enable
apply` turns on ([BROWSER-UI.md](BROWSER-UI.md#the-private-name)). `stop` and `restart` touch the browser only: the controller keeps running, and its engine reconnects
when the browser is back. A stopped browser stays stopped: the controller is ordered after it but never
starts it, so an agent, OM Hermes, the relay, the private UI or `host browser status` connecting to the
controller does not bring it back. It starts at boot and with `start apply`.

Before its graceful stop, `restart apply` runs the fixed profile check as `j3w1`, without capabilities
and with no new privileges. It walks every process and every held profile lock, including multiple
holders of one file. It skips only host PIDs proved to belong to this browser unit by both their
kernel cgroup membership and its `cgroup.procs`. An unknown or live holder elsewhere refuses before
any systemctl call, so a running browser keeps running and a stopped browser stays stopped.
Missing, malformed or unreadable PID/cgroup and lock facts count as unknown. A process proved to have
exited during the check is skipped; a lock naming a proved-gone positive PID is skipped only when one
fresh read of `/proc/locks` no longer lists its PID plus device and inode, regardless of the line ordinal.
If that refresh introduces any new profile lock identity, the changing snapshot counts as unknown,
including flock locks; unrelated locks and waiters do not prevent the restart.
The unit's post-stop ExecCondition still decides whether Chromium may start. `restart --controller`
keeps its existing behavior.

`doctor`'s `browser-keystore` row is INFO before setup and NOT_TESTED while `ce-browser-session.service` is
stopped: there is nothing to ask. It is FAIL when the key store is locked, or does not answer while that
unit runs.

### The X bind in each unit's private /tmp

The browser, display and controller units run with
`PrivateTmp=yes` and bind `/run/ce-browser/X11` on `/tmp/.X11-unix`. Seen from the host, the folder that bind
is mounted on is an empty folder in `/tmp/systemd-private-<boot>-<unit>-*/tmp`, and systemd's own
`systemd-tmp.conf` empties such private folders after the `/tmp` age (10 days). Removing that folder detaches
the bind: the X clients the unit already runs keep working, but no new one (xclip, xdotool) reaches the display
(#335). The kit's `/etc/tmpfiles.d/ce-browser.conf` therefore excludes exactly these
folders, one `x` line per unit (`x /tmp/systemd-private-%b-<unit>-*/tmp/.X11-unix`); they protect units that are
already running from the next cleaning on, with no restart. `systemd-tmpfiles --cat-config | grep X11-unix`
shows them.

`doctor` checks it from two sides:

- `browser-display-link` is FAIL when the controller cannot open a new connection to its display (its status
  says `desktop.reachable: false` and why, for example `x11_folder_missing`). Restart only the controller:
  `sudo omctl host browser restart --controller apply`.
- `browser-x-bind-<unit>` (with `sudo`) looks for `/tmp/.X11-unix` in each unit's private `/tmp` through
  `/proc/<MainPID>/root`, one read-only check per unit. It is FAIL for the controller (same remedy) and WARN for
  the browser and display units: harmless while running; a restart at a QUIET moment remakes the bind;
  checkpoint any agent browser work first.

`restart --controller` restarts the controller unit only. Its sockets stay open, and Chromium, its pages and the
display keep running. Agents' sessions and the viewer reconnect, a lease or control request in progress ends,
control returns to agents and the epoch advances. Without `apply` it says so and
changes nothing.

## The CDP socket

`/run/ce-browser/cdp.sock` (0660, `j3w1:ce-browser`) serves Chromium's debugging pipe as a WebSocket
to one client at a time: a second connection is answered `409 Conflict` until the first has gone.
Clients connect with `ws+unix:///run/ce-browser/cdp.sock:/devtools/browser` (Playwright accepts that
form). Messages cross unchanged; a binary message or a NUL byte ends that client, never the browser.

Because the pipe is one connection for Chromium's whole life, Chromium never cleans up after a client
that goes away: its sessions stay attached, auto-attach with `waitForDebuggerOnStart` keeps new
targets paused, and download overrides stay. When a client disconnects, the launcher therefore detaches
every session that client held (on the browser session, which answers even while a JavaScript dialog
blocks a page), turns auto-attach and target discovery off, resets download behaviour and request
interception, and disposes the browser contexts the client created. Only then is the next client
accepted. Pages in the default context stay open. The launcher holds no session of its own, and an
answer to one of its own commands is never passed to a client, however late it arrives.

## The controller

`ce-browser-controller.service` runs `/usr/local/lib/ce-dev/bin/ce-browser-controller`
(standard-library Python, `python3 -I`, package `ce_browser_ctl`) as `j3w1` in `ce-browser.slice`,
with `NoNewPrivileges`, the groups `ce-browser` (the CDP and X sockets) and `ce-browser-auth` (the
relay's browser socket), no network (`PrivateNetwork=yes`: every socket it uses is a Unix socket in
the file system) and the same empty home as the other units, with its state and the downloads
writable and the projects, worktrees, the engine's dependencies, `~/evidence`, `~/archive` and the
task scratch folders readable (uploads come from there). Its cgroup is the `CE BROWSER CONTROLLER`
context the vault broker and the relay trust. It is ordered after the browser but neither wants nor
requires it: a connection to its sockets never starts a browser the owner stopped, and a browser restart
never restarts the controller.
The controller retains its loaded UI assets until it restarts. Every install result and `host browser status`
report when the controller process predates its installed inputs, with the exact supported
controller-only restart command. `status --json` exposes the controller report in `controller_restarts`;
`pending` persists until a newer controller starts, including across unrelated installs. Unavailable process
or input timestamps are `unknown`. When mapped controller inputs change, the release attempts a controller-only
restart at a quiet point.
Follow [the install steps](../run/MAINTAIN.md#install-a-release-on-dev) to leave a busy or unknown controller pending
and report it when no quiet point comes. The controller's live summary includes `credential_flow`,
`takeover_waiting`, `resuming` and pending `control_requests` alongside its mode and lease for that check.
When acceptance requires proof of delivered viewer assets, the owner executor follows the served-byte checks
at a quiet point. The procedure includes a reconnect notice and records the static responses from the owner
device before and after activation. [Activate delivered viewer assets](BROWSER-UI.md#activate-delivered-viewer-assets).

It is the only client of the launcher's CDP socket, through exactly one engine child:
`node <release>/browser/engine/engine.js --modules ~/.npm-global/ce-browser-engine/current/node_modules`,
started with an environment built from nothing (`NODE_OPTIONS` empty). The engine is restarted with
backoff when it loses the browser (exit 3: the browser restarted) and when it crashes. When a
JavaScript dialog was open as the engine attached, the attach is blocked (`connect_blocked`): only a
person can close that dialog, in the viewer; `status` names the blocking pages and the engine tries
again every few seconds. A page whose process was killed (Chromium shows it as crashed) would block
every attach too, and so would a restored tab that Chromium has not loaded yet. The engine loads a
restored tab from its history, with its page and typed text; only when the process is really gone does
it open the address again, once per connect and never by sending a form twice. A hung page or a dialog is never touched, because it can hold unsent input. The unit's journal
names the host of each such page and which case it is.

### The API socket

Root creates `/run/ce-browser-api/control.sock` (`ce-browser-controller.socket`, mode 0666 in root's
0755 folder) and hands it to the controller. The folder stays root's: a folder the owner's account
could write would let any owner process replace the socket and pose as the controller, for instance
to receive 2FA codes from the relay. Anyone may connect; the controller classifies every connection
from the kernel's view of the peer (`SO_PEERCRED`, its pinned pidfd and its cgroup through
`ce_context.classify`), checks it again before every effect, and refuses everything else:

| Principal | Context | May |
|---|---|---|
| owner | the owner's login sessions; OS's owner-level admin agent | MCP, `status`, `lease.*`, `control.takeover` (presence grace also applies without a viewer), `control.resume`, `control.stop_agents` (sticky pause without a viewer) |
| orca_agent | Orca (`orca-serve.service`) | MCP, `status`, `lease.*` |
| coding_worker | OS's sandboxed coding workers | MCP, `status`, `lease.*` |
| hermes | OM Hermes's service, chat and investigation units (`ce-hermes`); its build, probe, snapshot and observation units are refused | MCP, `status`, `lease.*` |
| relay | the Telegram relay (`ce-telegram`) | `auth.deliver` only |
| native_host | the browser's own cgroup: the OS extension's native-messaging host | `native.*` ([the OS extension's requests](#the-os-extensions-requests)): four requests, none answered with a value; a save offer needs the owner's control |
| root | root's sessions | `status` only |
| owner_ui | the owner's private UI (through Tailscale Serve, on ui.sock) | the controls, files, sign-in waits, Password Manager (journaled `owner_ui`) |

Connections are counted per principal (owner 64, of which at most 48 MCP sessions; Orca 64; coding
workers 32; Hermes 16; relay and native host 8; root 4), so no principal's clients can crowd out
another's, and the owner always has room for a takeover. A plain connection that says nothing for 30
seconds is closed.

Newline-delimited JSON: a plain request is `{"v":1,"op":"status"}`, answered `{"v":1,"ok":...}`.
A connection whose first line is `{"v":1,"op":"mcp.hello","client":{...},"hints":{...}}` gets one
answer line and then speaks MCP both ways; the hints (the Orca terminal, the folder, the agent) are
labels for status and the journal, never authority.

### One workspace, one lease, one input at a time

- **The control epoch** advances on the owner's takeover, resume and stop, on a lease expiring, on a
  controller restart (it is kept in `control.json`) and on every engine (re)connection. Input that
  was queued is dropped on an epoch change, never sent, and refs or coordinates seen before it are
  refused (`stale_view`) until the session looks again (a snapshot, a screenshot). The epoch is kept in
  `control.json` on a best-effort basis: a full disk or an unwritable state folder never stops a takeover, a
  stop or an expiry, and the first failed write is logged. Input that acts on the page or the desktop as it
  is now also needs a look since the last epoch change: keys (`browser_press_key`,
  `browser_press_sequentially`, `browser_keydown`/`keyup`), `browser_evaluate` and `browser_webmcp_call`,
  back, forward and reload, and desktop `key`, `type` and `focus`. A dialog answer also accepts the answer
  every other tool gets while a dialog is open, which shows the dialog; that counts as a look at the dialog
  only.
- **The lease**: one holder {principal, session, purpose} at a time, taken by the first input call when
  free, renewable, 60 seconds without input by default (at most 300), released when its connection
  ends, once an input call of it that reached the engine has ended (queued calls are dropped). Another agent's
  refused input joins the [waiting list](#fair-turns); the refusal names the holder, purpose, since when and the
  caller's place (`lease_held`). Reading never needs the lease and remains available during ordinary owner control; Stop still blocks it.
  Releasing, or losing, the lease never undoes what was already sent.
- **Serialization**: input runs one call at a time; a call that does not answer within 150 seconds
  restarts the engine (which ends it) and is reported `unknown`. Copies and hashes of files run off the
  controller's event loop, and a FIFO or other non-regular file is refused, never waited on.
- **Own tab first**: input needs a tab the session opened or chose (`browser_tabs` new or select) in
  the current engine connection.
- **The owner wins**: `control.takeover` revokes the lease and any credential flow and refuses agents'
  input until manual or automatic safe Resume. Pure page and desktop reads remain available, including a completed
  read spanning takeover; they grant no input authority. Stop withholds an in-flight read even after a quick Resume. Presence grace applies to a terminal/admin takeover without an active viewer too: it may
  return automatically. Use `control.stop_agents` for a sticky pause without a viewer; it also refuses every agent tool except status, the
  guide, waiting and control requests. Both work without any agent's cooperation and cancel pending authentication waits.
  Input that is already running ends too: desktop input is killed, and an agent's call in the engine
  ends with the engine, which restarts (the agent gets `unknown`; the browser and its pages stay). On resume,
  and at every controller start, the display's clipboard and primary selection are emptied, each on its own,
  before any agent's input runs, so nothing the owner pasted through the viewer stays there by accident. This is
  hygiene, not a gate (#335; the owner's rule: OM Browser never blocks agents): a selection that cannot be
  emptied (xclip missing or failing, or the display unreachable) is tried 4 times within 3 seconds, each xclip
  call within 2 seconds, so agents' input waits at most 20 seconds. Then agents
  continue, `clipboard_get` included. One log line names what was not cleared, and `status` shows it
  (`desktop.clipboard_cleared: false`, `not_cleared`, and `desktop.clipboard_clear` with its state, attempts
  and reason); `doctor` warns (`browser-clipboard-clear`). The next resume or controller start tries again. One
  clearing runs at a time: a resume while one runs is served by one more clearing after it, and agents' input waits
  for the latest requested clearing, never longer than 20 seconds. `control.resume` first waits for the panel's fill the engine is still doing; a takeover or
  a stop while it waits cancels it. From the moment Resume is asked the owner's input ends and the panel starts
  no further fill. Password fields keep their values when control returns to agents, including what the owner
  typed; Resume does not check pages for passwords as a condition of agent access.
  A fill from the viewer's Password Manager panel that gets no answer
  within 30 seconds ends the browser engine (it restarts; the browser and its pages stay), and Resume waits until
  that engine has exited, so the fill sends nothing more after agents have control.
  A page whose JavaScript dialog holds the fill keeps every new engine away until a person closes
  the dialog in the viewer.
- **Presence handoff** uses that same `Controller.resume`, with no second control mode or agent tool. The Browser
  page reports remote-screen focus on a visible/focused page, ordinary activity, first-input takeover and heartbeats over an authenticated,
  origin-bound connection. One viewer with its screen (or Android keyboard field and bar) focused keeps ordinary control even if another hides or closes.
  Ordinary control resumes after 10 seconds with no viewer, 3 seconds with only hidden/blurred viewers, or 300
  seconds without viewport input. Heartbeats every 5 seconds expire after 15 seconds silent: a silent loss normally
  hands back 25 seconds after its last report. A typed or filled password observed as a boolean by the existing
  `page.typed_password`, an in-flight owner fill, authenticated Look/Fill work in the viewer's Passwords quick-fill drawer,
  or an unavailable observation gets 120 seconds from the start of
  the continuous absence; changing absence reason does not restart it. Opening Passwords, Files, Connection details
  or Control help counts as leaving and gets no password extension by itself; the bar, its handle, view controls,
  takeover overlay and request buttons keep screen focus. Return to the screen within grace cancels
  that handoff; **Releasing in N s** is visible during absence. Passive return/reconnect refreshes authoritative
  status without takeover; obsolete status cannot restore green ownership after agents resume.
  The last 30 idle seconds show a countdown with Keep control; it resets the idle timer. These are fixed trusted
  controller/viewer settings, not durations a page or an agent can supply. Hold control pins ordinary control,
  Unpin control ends that Hold, and Resume clears it; Stop agents stays stopped until Resume. Presence and
  viewport input cannot undo Stop. Activity only refreshes already-owned control, never takes over or cancels a
  manual Resume. Control events describe transitions; the owner's viewer counts down locally without waking
  agents every second.

### Asking for control

Call `browser_request_control {"purpose": "check the viewer for #192"}` to ask for OM Browser. The only argument
is `purpose`: plain one-line text, 1–120 characters, with no controls or bidi characters. The tool returns at once;
use `browser_wait` for the next event instead of retrying input.

| Browser state | Result |
|---|---|
| Agents may act and the lease is free or yours | `state: granted`, with `lease` and `epoch` |
| Another session holds the lease or a credential flow | `state: waiting`, with `holder`, `waiting`, your `place` and a `next` hint to wait for `lease` events |
| The owner holds control or has stopped agents | `state: asked`, with `request_id`, `since` and a `next` hint to wait for `control` events |
| The owner answered Not now for your session in this owner period | `state: not_now`, without a new prompt |

One owner request per session coalesces: another call updates its purpose and keeps the same id. At most eight
requests may wait (`request_limit` refuses another); an unanswered pending request expires after 600 seconds,
when its session closes or when agents resume. A request alone changes no mode, Hold, Stop, presence or epoch.
The viewer shows the readable name and purpose with **Let it**, **Not now** and **In 1 minute**. When no viewer is
visible, OS attempts one card on Telegram, including if the last visible viewer disappears later. A refused
card leaves `telegram: refused` and the viewer prompt available; no card is retried.

**Let it** runs the existing safe Resume, clearing Hold/Stop and granting the requester a lease if still connected.
Other pending requests end `resumed`; those sessions must ask again. **Not now** tells that session and suppresses
its further prompts until agents resume. **In 1 minute** defers the same Resume/grant for 60 seconds, with a viewer
countdown. Hold, Unpin control, Stop, Keep control, another answer or Resume cancels a deferral (Resume resumes);
other cancellations return it to pending without another card. Existing presence release can still happen earlier.
Only the owner's bound viewer or Telegram answer authorizes this handoff; see
[the viewer's controls](BROWSER-UI.md#requests-for-the-browser).

### Fair turns

Between agents, one input call runs at a time and reads need no lease. An actual input/tool call refused with
`lease_held` or another session's `credential_flow`, or `browser_request_control` while another session holds the
lease, joins a first-come waiting list. Internal checks and credential-flow probes do not join. Each session has
one place; joining again updates its purpose without moving it. Each call from the session refreshes its wait;
120 seconds without a call, or disconnecting, removes it.

When the lease becomes free in agent mode, the first live waiter receives it immediately, without polling or a
competing agent taking it first. `browser_wait {"events": ["lease"], "timeout_s": 60}` wakes on the `granted` event;
continue waiting with the returned `next` as `since`. A grant gives 30 seconds to start input or a credential flow.
Unused, it passes to the next waiter without advancing the epoch. A grant resets page, desktop, dialog and chooser
views: observe again before using refs or coordinates, or get `stale_view`. A read begun before the grant cannot
refresh the new view.

While someone waits, a holder gets 180 seconds of continuous holding, measured from acquisition; renewals do not
restart that turn. Its current input finishes before the lease passes. A credential flow and an in-progress
download attributed to that holder finish first; uploads are covered by the in-flight input rule. An attributed
download that reports no progress for 30 seconds stops protecting the turn, and attribution ends at Take over,
Resume, Stop and an engine restart (the browser's own download history survives the restart). Download
attribution is conservative: a download first observed in progress in agent mode belongs to the holder then, or
to **an agent** when no lease is held. A download first seen in an owner mode stays owner-started. This is a
coordination heuristic, not proof of who initiated a download.

The holder receives a notice on its next tool result once per new live waiter, naming who waits, their purpose,
since when and `browser_lease {"action": "release"}` to release early. A fair pass emits a `passed` lease event;
the old holder is told and can request another turn. `lease_held` includes a readable explanation plus
`holder` (with `who`, `identity`, `purpose`, `since`), `waiting` (ordered names, purposes, times and places) and the
caller's `place`. The viewer shows the same waiting order beside **Agent working**.

Takeover, Resume, Stop and controller-start epoch advances empty the waiting list. Lease expiry and fair passing
preserve the remaining order. Fair sharing affects agent leases only: it never takes control from the owner,
clears Hold/Stop, changes presence or cuts a credential flow.

### Readable agent names

Live control status, events, refusals, notices, the takeover overlay, request prompts and Telegram cards use one
controller label: **role · task (project #issue)**, for example **Coordinator · Browser viewer (os #192)**
or **Analyst · Login review (os #192)**. Missing parts and separators are omitted. With no role or task,
the fallback is **an agent in worktree-name** (or the current folder); special principals read **OM Hermes**,
**you (terminal)** or **a coding worker in folder**. The final label is at most 120 characters, shortening the task
first, then the role.

`ce-browser-mcp` reads the agent's own `ORCA_TERMINAL_HANDLE` from Orca's native records using
`orca-ide terminal show --terminal H --json`, then `orca-ide worktree show --worktree path:P --json`.
It can use the PATH `orca` executable as a fallback, skipping the system screen reader. Each read has a 3-second
timeout and runs in the background: hello and client requests never wait for identity. A cached identity travels
in hello; a later change uses `notifications/ce_browser/identity`. Client traffic triggers refresh at most once
every 60 seconds, and reconnect triggers a refresh too; one lookup runs at a time. A failed read yields no identity.

The role comes from a recognized role at the start of the tab title, ignoring a leading status glyph; the task
is the worktree display name without its trailing issue suffix, the issue is its linked issue, and the project
comes from the registered checkout/worktree path. The controller sanitizes the fields and uses the latest
`browser_request_control` purpose, `browser_lease` acquire purpose or `browser_login` `task_label` for automatic
leases; otherwise it uses the tool word. Labels are display-only data read by OS code from Orca's records,
never authority. Owner answers bind to the request id and its original controller session, not its label.
Raw session ids, terminal handles and principal diagnostics remain available to agents and logs; the viewer puts
raw control ids only in **More → Connection details**.

### Credential flows and masking

The login track holds the browser with a credential flow from the fill to its verified submit: no input runs
meanwhile, the requester's included (`credential_flow`), and a takeover, a stop or the flow's expiry (20 minutes)
revokes it at its next step. Each submit is sent once. The lease, input lock, epoch and `stale_view` checks still apply.

A password appearing in a page never makes it unavailable to agents. An agent's `browser_login` fill and submit,
the viewer's Fill, an owner-typed password after hand-back and an open save offer do not refuse page reads or
withhold the page from tool answers. Agents can read snapshots, screenshots, evaluate results, console messages,
network lists, bodies, headers and URLs, page-reading CDP and the desktop, list tabs and close their own tab,
including one they logged in with. Their extension loads, reloads, actions, logs and pages have no password-based
restriction. Owner control and Stop agents still refuse access as described above, and the other tool guards stay.

For a value of four characters or more that OM Browser fills through `page.fill_secret` (an agent's
`browser_login`, the viewer's Fill or a TOTP code), the engine replaces that value with `[REDACTED]` in the text it
writes to agents: snapshots, evaluate results, console messages, network lists, bodies, headers and URLs,
page-reading CDP and the text files the engine writes to its own output folder. It masks raw, JSON-escaped (up to four layers), URL-encoded and
form-encoded forms from the fill until its tab closes, including across submits and navigation. Tabs that the
filled tab opens keep the same masking until they close too, followed by a short grace period. Masking never
refuses a tool or withholds its page. Owner-typed values are not masked. Screenshots and PDFs, desktop window
titles, the desktop clipboard and binary files are not masked. Caller filenames are confined to new direct
children of the private session output folder; its UTF-8 text outputs are scrubbed regardless of filename suffix.
Masking ends when the browser engine restarts; see [Limits](#limits).

`browser_login` refuses a login form that sends its fields in the address (`get_form`): `method="get"`, a submit
button with `formmethod="get"`, a form that names no method but names where it goes (an `action` other than `#`),
or a form that names neither and whose page shows no `submit` handler for it on the form, an ancestor element or
its shadow root (OM Browser asks the browser; a handler only on the document or the window does not count);
a form the page's handler sends (a single-page login) is filled. Every form OM Browser fills is guarded:
a GET submission of it that no page handler cancelled is stopped, and one a handler kept from the guard goes
without its password fields; a login whose submission was stopped ends `get_form`, with its filled fields
emptied. It also refuses a form whose response opens in a window or frame it names (`form_target`: a `target`,
`formtarget` or `<base target>` other than `_self` or `_blank`). Both are refused before anything is filled and
before the owner is asked; the panel's Fill refuses both the same way. These checks keep the login's submission
on its intended path; agents can still read the page and its network requests.

### Authentication waits

A flow registers a wait {request id, kind (`code`, or `human` with a factor: `passkey`,
`device_approval`, `captcha`, `other`), account, labels, session, tab, loader id, expiry}. The
controller asks the relay to prompt the owner (`auth.request` on `/run/ce-telegram/browser.sock`,
one request per connection). Device approvals also carry bounded, nonsecret facts from the main
frame's visible page: its exact prompt, match number when clear, named device and stated expiry.
The card shows the number prominently, or explicitly says no number could be read, and quotes the
page prompt. Its service, account, source browser (OM Browser) and card expiry
are always shown. The choices are **Approved /
No prompt arrived / Number differs / Another way**. Failure choices reach the agent distinctly so
it can read the current page and offer its real alternatives. A changed page challenge withdraws
the old card and sends one replacement with fresh facts; another change stops the login.
A stale answer never approves the replacement. The card contains no viewer link or takeover instruction.
Challenge comparison normalizes countdown values (including split lines, clocks, `30s`, `25sec`,
`2min`, `30 segundos`, `Expires (30)` and compound timers such as `1 minute 30 seconds`) while
preserving the number and instructions, including instructions on an expiry line.
The exact page quote remains unchanged on the card. Prompt-only changes replace the card even when
the number is unchanged or unreadable. The watcher reads every 0.4 seconds: the engine has no prompt-text
change event to observe. One consecutive CDP read error is retried with the same bound wait; a second
consecutive error, a lost tab or an unavailable engine ends the wait. An answer still requires a fresh page reading.
Non-device cards, including CAPTCHA and passkey/security-key steps, say plainly that the step cannot
be completed from Telegram; they do not instruct the owner to take over the browser.

The relay delivers the answer as `auth.deliver`. It is accepted only:

- from the relay (or the owner's private UI, which delivers a code the same way);
- for a pending, unexpired wait of the same kind;
- once;
- for a code, only while the tab still shows the same document.

Anything else is refused and dropped. A human step is bound to its tab, not its document, because
finishing it can move the tab on before the owner answers.

For a code-only login, OS accepts only a direct reply to its protected Telegram code prompt.
The card shows the page's exact origin, including its scheme and any non-default port, and any
readable device match number. Device-approval cards also show the page origin. OS checks the
code's original tab, origin and document at delivery and checks the field again before filling.
The private viewer offers no input for this wait.

The owner's Cancel on a code prompt arrives as `decision: decline`. A wait ends on its expiry, its
requester disconnecting or a stop. A takeover ends code waits. Human waits survive a takeover
(optional manual owner control) and end when the owner resumes agents, after which the page is
checked. That existing feature is not an instruction for an agent to request a takeover for sign-in.

A wait's changes are `auth` events (`wait_kind` names its kind), so `browser_wait {"events":
["auth"]}` follows them. A prompt answered in the private viewer is withdrawn (`auth.cancel` with
reason `answered`) and closes with "Answered in the private viewer."

A saved-password login registers no wait (OD3): there is no `approval` kind and no `auth.source` any more.
The relay refuses both as invalid, and a tap on an approval card an earlier release left in Telegram is answered
as retired and acts on nothing.

Codes are never logged, journaled or returned. The Telegram transport's limits are in
[SECURITY.md](../secure/SECURITY.md#the-administrator) (OM Browser requests and protected input).

### Saved-password logins

`browser_login {tab, task_label, account?, entry?, wait_s?}` runs a login as a controller task bound to
the requester's session and principal, the account, the tab and the task label. `browser_login {login_id}` or
`browser_wait {"events": ["login"]}` follows a login that outlives the call (at most 55 s).

A username page followed by a password page is one login attempt: OS continues with the account's Default
or named entry on the allowed origin. A bare assertive screen-reader announcement such as Google's "Welcome"
is not an error. Alert roles, error markers and invalid inputs remain error signals in any language;
an assertive announcement without those markers counts only when it contains recognized English or Spanish
failure wording. These signals are heuristics; an unmarked error in another language may go unrecognized.

- **No approval (OD3).** The controller fills the Default without asking anyone, for every caller: the owner,
  the owner's UI, OM Hermes, Orca agents and coding workers. No wait is registered for a saved password, Hermes
  needs no `auth.source`, and agents never ask the owner whether to use a saved password. The owner is asked
  only for a code, a human step, the entry to try after a failure, or an account that is genuinely ambiguous.
- **The account.** `account` is an id or a path, resolved through `pm.accounts` (metadata only) in both
  partitions. Left out, OS takes the one account whose origins include the tab's main-frame origin: several are
  `refused` `ambiguous_account`, with `candidates` (`id`, `label`, `username`, `path`, at most 50); none is
  `no_account` except on a verified code-only page. A partition that cannot be read is `unavailable`,
  since it may hold another match. Another
  account that listed the origin until it was removed or edited away in the last 30 days (`pm.accounts` given
  the tab's `origin` returns their ids as `held`) also makes it `ambiguous_account`, so an account standing in
  for it is never picked by origin alone; name the account if your task means it. A path that names an account
  in both partitions is `ambiguous_path` (use the id), and so is a path another account had until it was removed
  or moved in the last 30 days, in either partition (`pm.accounts` given the `path` returns their ids as
  `held_path`); a path named while a partition cannot be read is `unavailable`, since that partition may hold
  the same path.
- **The entry.** `entry` (`e` and 16 hex digits) names a history entry instead of the Default. It must be one of
  the account's password entries, or of its identity provider's account for an SSO login; otherwise the login
  is `refused` `unknown_entry` before anything is read or filled. The result's `entry`, `{id, default}`, says
  which password went into the page and whether it is the Default (`null` when none did). A success with
  another entry never changes the Default; making it the Default is a [proposal](../secure/SECRETS.md#default-changes).
- **Stop and tell me (OD6).** A failed login reports the entry that failed and changes nothing. Neither OS nor
  an agent tries another entry: the agent tells the owner and waits for the owner to name the entry to try.
  `browser_login` refuses it with `login_failed_before` while its last recorded login is a failure, unless the
  owner selects **Allow one retry** on the entry's Password Manager history row.
- **The record.** After the outcome, the controller sends `pm.login_result` once for each entry it filled, which
  records the entry's last login and the account's last use in the Password Manager's audit. It is best effort,
  bounded at 15 s, and never delays or fails the login.

- **Origin.** A login starts on the account's own login page: the tab's main-frame origin, read from
  CDP, must be one of the account's `origins`. Its identity provider's origins (`idp_account`, in the
  same environment) are allowed only after the login's own submit. A field is filled only for the
  account that lists its own frame's origin. Sign-up and change-password forms are never filled. An SSO
  account (`auth: sso`) needs no password of its own, only an identity provider account (`idp_account`) in
  the same environment; a password is read only from the account whose frame asks for one, and an SSO
  account's own page asking for a password is refused (`no_password`) before anything is filled.
- **Which username field (#336).** For a password field, OS takes a username field of the same form (fields
  outside any form share one), from those BEFORE the password in document order, or those after it only when none
  is before. Of those, it takes the one with the clearest signs: `autocomplete` username (or email, in this form),
  then a name or id that says user, login, email or account, then any other. Two or more with equally clear signs
  are `refused` `ambiguous_username`, with nothing filled: OS does not guess; the agent reports to its lead.
  This is a heuristic, not a reading of what each field means: on a whole-page form whose login username comes before
  the password (and has signs at least as clear as a search box before it), the header search box and the footer
  newsletter field are not filled; but a page with no username field before the password falls back to one after it,
  and a field with uniquely clearer signs wins. The submit is Enter
  in the step's own field (the password, or the chosen username on a username step), so no other field ever gets
  Enter. A username-only step uses the same choice. After the login's own first submit (a password, code or human
  step), a username-kind field is a login step only when it says `autocomplete` username; a lone email box on the
  page the submit led to (a dashboard's newsletter after the code) is not, and the login ends as it does on a page
  with no login field (`success` `left_login`, or `signed_in` when the page shows it).
- **Plain http on the LAN (R12).** A frame whose origin is `http://` is filled only when that origin is an
  account origin for a private host ([SECRETS.md](../secure/SECRETS.md#private-hosts-and-origins)) and the address
  Chromium reports for that frame's document is private. The engine keeps `remoteIPAddress` of every document
  response, per frame and document, on pages and out-of-process frames (no response bodies are kept), and
  hands it with each login field. No reported address is `refused` `address_unknown` (load the page again: a
  document that loaded before the engine attached, or one served from a cache or a service worker, has none);
  a public address, or a public host, is `address_public`. Both come before the vault is asked, before a code
  or the owner, and before anything is filled. The controller has no network of its own and resolves no names,
  so the address the browser reached is the only source. The dev partition's `http://localhost` and
  `http://127.0.0.1` are allowed in that partition. Origin binding, form checks, masking, a single submit and no
  retries are the same on the LAN. Plain http sends the password unencrypted across the LAN. An https frame whose
  document loaded through a [certificate exception](#private-host-certificate-exceptions) (Chromium marks its
  response insecure; the engine passes `certificate_error` with each field) is checked exactly the same way: a
  private host at a private address Chromium reported, else `address_unknown` or `address_public`.
- **Certificate eligibility before every fill.** The engine records a document's certificate error synchronously
  with its response, marks its leaf lookup pending, and reports `certificate_error`, `certificate_state` and
  `leaf_sha256` with every field, bound to that field's frame and loader. An error document needs a fresh positive
  `pm.cert_check(host, leaf)` before each username, password or code fill, including the owner's panel and TOTP.
  The engine checks the same leaf again immediately before inserting text. The background guard is separate from
  this authorization. `certificate_pending` means wait for the lookup and look again; `certificate_unaccepted`
  means no current acceptance, missing leaf or failed check: nothing is filled, tell the owner and accept an intended
  private-host warning only through `browser_cert_accept`. Private HTTPS with unknown state is `certificate_unknown`:
  load the login page again before retrying. Public HTTPS keeps its existing rule. At reconnect OS rescans loaded
  documents and interstitials, including out-of-process frames; an unverifiable document, including a same-process
  subframe with no response observation, stays ineligible on private HTTPS until it loads again.
- **Filling.** The login holds one credential flow from its first fill to its outcome so no other
  input runs between a submit and the next step. It lets go during ordinary owner prompts.
  A code-only login takes the flow before sending its Telegram prompt and holds it while the owner
  answers, even past the lease's idle limit. Cancel, expiry or another login outcome ends the flow
  and releases the lease it acquired. Every value goes from `pm.fill`, the owner's reply
  or `pm.totp` straight into the engine's `page.fill_secret`. The submit is `page.submit`: Enter on a
  shown tab, or the form's own submit button on a background tab (Chromium does not deliver key
  events to a document that loaded in a background tab); a background form without a submit button
  is refused `background_tab`. A login acts only on the document it started on and on documents
  its own submit (or the owner's continuation of a human step) led to; any other navigation, a closed
  tab, or a document that changed under a pending fill ends it as `invalidated`. Fields filled but not submitted are
  emptied on abort as a best effort (`page.clear_field`), including a fill the field cut short. If the code fill
  response is lost or the requester disconnects, the engine cancels a pending insertion or waits up to 20 minutes
  for Chromium's reply to one already sent. It then checks the original field, document and origin again and clears it.
- **Outcome.** What the page shows after the submit: `success`, `failure`, `challenge`,
  `human_required` or `unknown` (a new page with an error, or one off the account's origins without a
  sign-out control). Before a fill it can also be `signed_in`, `no_login_form`, `declined`,
  `expired`, `invalidated`, `cancelled`, `unavailable` or `refused`. A fill or a tool return is never
  reported as a login. Nothing is retried and no code is guessed; a lost submit
  leads to one recheck and at most one fresh code request.
- **Codes.** A code is asked only through OS's protected Telegram code prompt and filled exactly as sent: leading zeroes, letters, one
  character per box for split fields, refused (`invalid_code`) when longer than the field. An account
  with `totp_auto` gets `pm.totp` instead; when the clock is not synchronized, the owner is asked.
- **Code-only pages.** After a provider sign-in leaves a site such as Neon asking for an authenticator
  code, call `browser_login` with `tab` and `task_label`. The page must have one visible entry field in its
  main frame and clear evidence such as `autocomplete="one-time-code"` or a visible instruction to
  enter the code from an authenticator app associated with the field or in its form or section.
  OS uses no password for this step. A matching account can supply enrolled automatic TOTP
  even if the account has no password. For a Telegram reply, OS fills a printable code of at least
  four characters once and masks it in browser text
  output and logs. A changed tab, document, origin or field ends the attempt. If the first read
  sees no login field or sees a code field on a page still loading, OS waits up to eight seconds
  on the same document and origin. Navigation or a control epoch change ends that wait. An incomplete
  main-frame read at the end of the wait returns `unknown`. A visible code field on a page that stays loading
  can still use the matching account's regular code flow. The journal records `login.observe`
  with the login ID, field counts and readiness.
  A site that draws digit boxes over a transparent OTP input is eligible when the main-frame
  input is the page's only input, has a real on-screen box, and identifies itself as an OTP
  field. OS rechecks those conditions at fill and submit. A transparent password field
  still fails the visibility check.
- **A code page with other fields.** A page that asks for a code beside other fields needs the matching account, but no
  saved password: an SSO or password-less account gets its automatic TOTP or the Telegram code prompt. A dialog
  (`dialog`, `role="dialog"`, `aria-modal`) that asks for a sign-in code, in its text or by `one-time-code`, comes before
  the fields of the page behind it, and those are never filled when the dialog closes. Its field needs no telling name.
  Any other dialog, such as a ZIP code popup, does not come before a login form.
- **A password dialog beside another login box.** When a dialog has a password field and there is another login box, on the
  page or in a second dialog, OS never chooses: it fills nothing and says why, `refused` `ambiguous_dialog` (`unknown`
  after a submit). Every drawn box counts, also one that is moved aside, covered or disabled, so a site that keeps a
  closed login or sign-up panel drawn in its login page is refused too. Close the dialog if it is open and not needed,
  then call again; otherwise that sign-in needs hand steps. A dialog that is the only login box is used, and a dialog
  without a password field changes nothing. OS does not see a dialog around a login frame, in a closed shadow root or
  in another site's frame.
- **No silent code step.** When OS refuses a page that asks for a code and sent no prompt, it tells j3w1 on
  Telegram why (`code.notice`), also when it could not enter an automatic code. The journal records its delivery.
- **Human steps.** Agents follow [sign-in prompts P1-P6](../run/ADMIN.md#ask-the-owner-from-an-orca-agent):
  warn before triggering a prompt, then give the device-approval card its exact page number and
  prompt. Never ask j3w1 to open the viewer or take over OM Browser for a sign-in step; codes go
  through the Telegram code prompt, never an ordinary card or chat message. If that prompt is
  unavailable, stop and report to the lead. OS does not stand in for a real authenticator.
  An approval causes a fresh look at the page and proves no success by itself.
- **Status.** `status` shows `logins` and `browser.tabs` (target and origin). The journal records op
  `login` with principal, session, origin, outcome and signal, and op `login.result` for each
  `pm.login_result`.

To sign in, call `browser_login`: it fills the Default (or the `entry` you name) with no approval; never type
a password into a page. When a login fails, report which entry failed, the outcome, signal and message, and
the entry's username, and stop. Never run `browser_login` again on the unchanged entry, not even for the error
text. Try again only after the owner updates that entry or names another.
Plain `http://` is filled only for the owner's private LAN hosts (private addresses,
`.local`, `.lan`, `.home.arpa`) at a private address; public sites are https only. Ask the owner only for a
code, a human step, the entry to try, a Default confirmation or a genuinely ambiguous account.

### Private-host certificate exceptions

PES #149 R12 c: a device on the owner's network with a self-signed (or otherwise invalid) certificate can be used,
for its own private host only, and nobody clicks through a certificate warning anywhere else.

- **No override by default.** OM Browser's managed policy sets `SSLErrorOverrideAllowed: false`: the warning has
  no way through, for agents and for the owner alike, on every site, public sites included. There is no launch
  switch (`--ignore-certificate-errors*`), and the three `Security.*` overrides stay refused (above). The launcher
  refuses to start OM Browser when the policy does not set it, when the policy itself names
  `SSLErrorOverrideAllowedForOrigins`, or when the managed-policy folder holds any file but the policy and the
  window below (Chromium reads every file there; it ignores dot-files).
- **The ledger is the list.** An exception belongs to one Password Manager account: a private host among its
  origins and the SHA-256 of the leaf certificate's DER that was accepted ([SECRETS.md](../secure/SECRETS.md#certificate-exceptions)).
  `pm.cert_check` answers whether any account of either partition holds exactly that host and leaf.
- **The window.** Only while the controller applies an exception, the secrets broker writes the one file beside the
  policy, `/etc/ce-dev/browser-policies/ce-cert-window.json`, as `{"SSLErrorOverrideAllowedForOrigins": [host]}`
  for that one host. The controller first obtains a host/leaf-bound permit with `pm.cert_window prepare`, then
  consumes it with `open`; both require the accepted ledger and private host. It retires that same permit with
  `close` and writes CLOSED (`[]`) right after. A window older than 60 s is closed by the next broker request of any kind, or, with none, by
  `ce-browser-cert-window.service`, which setup enables with OM Browser's other units, within a second of its
  deadline; every release writes it closed, and OM Browser does not start while a window has held a host for more
  than 75 s. A file timestamp more than 5 s ahead of the wall clock is expired too, so a backwards clock
  correction cannot extend the window. These are file deadlines: Chromium can keep honouring a closed window for
  about 10–12 s more in the measured Chromium 154 fixture runs. The 20 s backstop margin is a conservative
  allowance based on those measurements, not an acknowledgement from Chromium that it reloaded the policy.
- **The flow** (`ce_browser_ctl/certs.py`), one at a time. When a tab shows a certificate interstitial (the engine
  reports it, `event.certificate`, with the host, Chromium's error and the leaf's SHA-256 from the tab's visible
  security state) whose host and leaf the ledger holds: open the window; reload the tab until Chromium lets the
  interstitial proceed (Chromium 154 reloads its policy a few seconds after the file changes: 10 to 12 s in the live
  check), for at most 60 s; read the chain again on that same tab; proceed with Chromium's own interstitial
  controller (`certificateErrorPageController.proceed()`, engine `page.cert_proceed`) only while it is still that
  leaf for that host; close the window, on every path. Chromium then remembers the decision (host, error, chain)
  for about 7 days, on every port of the host. When it lapses, or the owner clears it, the warning shows again and
  the same flow runs by itself while the ledger holds the exception. A changed certificate is another leaf: it
  shows the warning again and needs a new acceptance.
- **The guard.** Every document that loads although its certificate has an error, in any tab, main frame or
  subframe (the engine reports it with its host and leaf, from `Network.getCertificate`), is checked against the
  ledger and must have a private remote address Chromium reported for that document. Unknown addresses close the
  tab too: a private suffix or an earlier acceptance cannot prove where it connected. Otherwise (an exception revoked
  while Chromium still remembers its decision, a decision made before this
  release, a public host, a leaf Chromium did not give) the controller closes the tab, adds a `certificate` event and
  a journal line (`certificate.guard`, without the digest), and writes nothing. An agent that held the lease gets
  `certificate_guard` on its next call; `browser_status` lists the closures (`certificates.guard_closed`).
  After a watcher attaches and its Page and Network domains enable, it also verifies existing documents, including
  a tab opened directly with `Target.createTarget {url}`. A certificate error without an observed response has an
  unknown connected address and closes the tab.
- **The backstop.** It holds while any tab shows a certificate interstitial, throughout an engine reconnect's
  certificate scan, and from before the controller requests a policy window until at least 20 s after its successful
  close. The broker keeps one root-only, atomically replaced and fsynced permit record in
  `/var/lib/ce-secrets-broker/window-fence.json`, under the window lock. Prepare replaces the prior permit and
  binds a new one to the accepted host and leaf; open consumes it durably before writing policy. Close retires it
  before writing CLOSED, including when open is still queued. A duplicate, consumed or replaced permit cannot open
  or close a newer flow. The proof does not depend on when an `Accept=yes` broker instance starts: even an open
  queued longer than the former 171 s allowance is refused after close or startup reset.
  Cancelling stops waiting for a broker thread, not its request. An unknown or interrupted close/reset therefore
  holds agents without a timer escape until broker reconciliation succeeds; opens are never blindly replayed.
  Every controller starts by resetting the broker fence and closing policy, and reads the safe policy file only
  after that acknowledgement. A new controller cannot finish recovery while an old permit can still open.
  Reconciliation shares the whole-flow lock, so an old reset acknowledgement cannot clear a later uncertain flow.
  The controller pulls in the broker socket even before vault configuration; only the kernel-admitted, exact reset
  needs no catalog or store of accounts. Missing fence state can be initialized only by reset, which writes CLOSED;
  corrupt or unsafe state is retained and fails closed. A new connection or another certificate flow can retry
  failed reconciliation. Before opening, every flow (automatic reapplication, owner and agent accept) closes admission and
  waits under the input lock for input already running to end. Desktop typing checks the backstop and control
  state between chunks of at most 64 characters (about half a second at the configured delay); a refused or
  cancelled call discards its remainder. The accept tool acquires the flow and input locks in that same order.
  Chromium normally takes up a policy change in 10 to 12 s. Started with the window open and kept busy from its first
  moment, it still held the exception 36 to 38 s after the close, when the measurement ended (159).
  The hold while a warning is shown has no time limit and does not depend on this.
  So `ce-browser-launch` starts Chromium only when the certificate window is closed: it logs that it waits, for at
  most 75 s (60 s and the guard's 15 s grace), and then refuses the start with the command that closes the window.
  Window holds use a monotonic clock and survive navigation and engine reconnect. After a controller restart,
  input also waits on a validated root-owned policy file: an open or unreadable/unknown state holds admission
  closed, and a recently closed file holds through its modification time plus 60 + 1 + 20 s, converted once to
  monotonic time. A safe closed file with an anomalous future timestamp instead holds for one 60 + 1 + 20 s
  monotonic allowance from observation; repeated reads do not restart that allowance. An open, missing, unreadable
  or unsafe file cannot recover on elapsed time alone. This startup allowance conservatively includes the window
  deadline and expiry tick. A failed `engine.status` reconnect scan retries up to three times, one second apart,
  with the existing 15 s request timeout. Exhaustion stays held until a new engine connection is scanned; stale scans
  cannot release or change the next connection's scan state. `browser_status.certificates` and input refusals show
  `scanning`, `scan_attempts`, `scan_error`, `scan_exhausted`, `recovering`, `recovery_state`, `window_active`,
  `unresolved_open`, `fence_ready`, `fence_error` and `hold_remaining_s` so a hold can be diagnosed.
  `unresolved_open_remaining_s` is null while reconciliation is required: elapsed time cannot settle it.
  Agents are refused (`certificate_interstitial`)
  every engine tool that acts on a page as it is (clicks, typing, keys, the mouse tools, drag, `browser_evaluate`,
  form fills), desktop input (`key`, `type`, `click`, `move`, `scroll`, `focus`), and every `browser_cdp` call,
  on every target and for every method, including delayed scripts and reload scripts. OS checks again immediately
  before dispatch: CDP can act on tabs other than its named target. An HTTPS `chrome-error://` navigation holds the
  backstop immediately, before the asynchronous certificate lookup, and the engine also refuses agent CDP while
  any main frame is an unclassified HTTPS error page or confirmed certificate warning. A verified non-certificate
  failure (such as DNS failure or connection refused) clears both pending holds only for the matching loader;
  a stale document read or unknown security state cannot release them. Only confirmed certificate warnings appear
  as certificate cards in status and the owner's panel. Agents may look, leave or close the tab through
  the engine tools, or accept a private host's certificate with `browser_cert_accept`; raw CDP waits until no warning
  or policy hold remains. Never click Proceed or type `thisisunsafe`.
- **First activation from the unfenced protocol.** Before activating this controller, the administrator must drain
  already-running legacy broker instances (their 90 s runtime limit applies only after instance start) and verify
  none remains. Legacy queued requests handled by the new code lack a permit and are refused. A new fence cannot
  constrain an old process that already loaded the old writer; fresh-container tests do not prove this transition.
  From the owner SSH session, retain the installed commit and source-install completion time from the update
  report. These read-only checks identify loaded instances and their process/start-time facts:

  ```bash
  omctl host update status --json
  sudo systemctl list-units --all --plain --no-pager 'ce-secrets-broker@*.service'
  sudo systemctl show 'ce-secrets-broker@*.service' -p Id -p ActiveState -p SubState -p MainPID -p ControlPID -p ControlGroup -p ExecMainStartTimestamp -p ExecMainStartTimestampMonotonic -p RuntimeMaxUSec -p KillMode
  ```

  Have the administrator settle every instance that could have loaded pre-update code and verify its processes
  are gone before activating the controller. A newly started new-code instance is not a legacy writer. Do not
  infer settlement from an elapsed 90 seconds or a clean container; retain actual unit/process readbacks.
- **An unresolved recovery barrier.** Read `omctl host browser status --json` and the certificate diagnostics.
  After the broker/state problem is resolved, an administrator can trigger a new barrier and scan with
  `sudo systemctl try-restart ce-browser-controller.service` at the approved restart moment; it restarts the
  controller and engine, preserving the browser and its pages. Apply the first-upgrade drain above when relevant.
  This is a recovery trigger, not a repair for corrupt state: unsafe/malformed `window-fence.json` is deliberately
  retained and refused. Preserve that diagnostic state and have the administrator correct the cause before
  retrying. Agents must not edit/delete the fence, replay opens or treat elapsed time as authority.
  `fence_error=busy` means a store/window lock could not be acquired; `unavailable` means the broker or policy
  I/O was unavailable; `unknown_outcome` means no definite acknowledgement was received; `refused` requires
  administrator review of caller/state validation. None authorizes input by itself.
  If the fence record is corrupt rather than merely unavailable, an administrator uses a maintenance window.
  First stop the controller and its activating control/UI sockets plus the broker socket:

  ```bash
  sudo systemctl stop ce-browser-controller.socket ce-browser-ui.socket ce-browser-ui-tls.socket ce-browser-controller.service ce-secrets-broker.socket
  ```

  Settle and verify every broker instance as above. Before proceeding, verify the policy file is safely CLOSED
  with the installed no-follow validator (the existing expiry guard may need to close an open window first):

  ```bash
  sudo python3 -I -c 'import sys; sys.path.insert(0,"/usr/local/lib/ce-dev/lib"); from ce_browser_ctl.certs import read_window; assert not read_window()[0], "policy still open"'
  ```

  If validation fails, stop here and repair the policy/guard problem first. Only after process settlement and
  that successful check, explicitly move the bad fence aside under a unique diagnostic name inside its root 0700
  state folder. Replace `UTC` with a unique timestamp; do not follow links, delete a live permit or change unrelated
  permissions:

  ```bash
  sudo mv --no-clobber /var/lib/ce-secrets-broker/window-fence.json /var/lib/ce-secrets-broker/window-fence.json.recovery-UTC
  ```

  Verify that the move happened and retain the diagnostic object privately. Then start the normal browser units:

  ```bash
  sudo omctl host browser start apply
  ```

  The next controller reset initializes the now-missing record as CLOSED. Retain its successful fence/scan
  readback and reload allowance before agent input. These are administrator recovery steps, never an agent-side
  fence edit or a timed escape.
- **The document binding.** Before reading a warning's certificate, `page.cert_proceed` enables Runtime on its own
  session and records the main frame's default execution context's unique id and loader. It rechecks both after the
  read, then evaluates Proceed with that unique context id. A changed loader, destroyed or cleared context, or a
  context gone at evaluation is `certificate_changed`: nothing proceeds. Look again and accept a changed certificate
  only when the owner confirms the device changed it.
- **`browser_cert_accept {tab, account?, task_label?}`** (agents and Hermes). The tab must show a certificate
  interstitial. A public host is refused (`public_host`) before anything else. The account is the one whose origins
  hold the tab's host, in either partition (`account` names it when several do: `ambiguous_account` with
  candidates; none is `no_account`: add the account, with an origin on that host, first). Then `pm.cert accept` as
  the controller for that agent (its label in the audit) and the flow. The answer names the host, the leaf's
  SHA-256, the account, whether it was `added` or `exists`, whether it proceeded and whether the page now shows;
  never a value.
- **Resolution refusals.** Accept and automatic reapplication preserve the broker's `address_public` (any public
  result, including mixed private/public DNS) and `address_unknown` (no usable resolution), with an explanation.
  No reload or Proceed is sent for either. Tell the owner and check the device address and DNS before trying again;
  a public site needs a valid certificate. The guard uses these codes for the document's actual remote address too.
- **The owner** accepts from the private UI (Browser page, Password Manager panel, **Accept this certificate**) the
  same way, as `owner_ui`, and revokes from the account view on the Passwords page; the CLI has
  `secrets cert list|accept|revoke` ([COMMANDS.md](../reference/COMMANDS.md)).
- **Limits.** An exception trusts whichever device presents the accepted certificate on that host. A decision
  covers every port and scheme of the host. Chromium keeps it about 7 days and OS re-applies it from the ledger. A
  revoke takes effect at the next load, when the guard closes the tab. Existing main documents and out-of-process
  frames are verified when a watcher attaches and after reconnect; an unobserved connection address is still
  unknown. Same-process subframes without an independent security observation stay unknown and cannot be filled
  until verified after reload. Subresources and workers (no document) that load through a remembered decision are
  not checked; OS checks documents.

### The OS extension's requests

The native-messaging host (principal `native_host`, the browser's own cgroup) sends `native.*` requests
([PROTOCOL.md](../../kit/browser/extension/PROTOCOL.md)); only it is served them. There are four: `native.hello`,
`native.save_offer`, `native.login_result` and `native.dismiss`. **No answer carries a value**: no answer carries a
password, a username from the vault or an account. The extension does read a password a page submits, in that
frame's content script, and passes it to its own worker, which offers it to the controller; code running as the
extension would therefore see every password submitted in any http(s) frame. So the extension has no page, and OM Browser's
policy blocks its `chrome-extension://` pages and `chrome://serviceworker-internals`: DevTools, which stays
(the owner's decision), cannot run code in its worker. DevTools on an ordinary page still reaches the extension's
content script in that page ([Limits](#limits)). The host refuses every other op without asking
the controller, and the controller refuses it too.

- `native.save_offer` needs the owner's control: the viewer's Take control or Stop agents (the modes in which no
  agent can send input); otherwise it answers `agent_in_control`. It holds only within the control epoch it was
  admitted in. It first asks the engine which extension holds the OS id: the installed one
  (`/usr/local/lib/ce-dev/browser/extension`), enabled; anything else under that id (Load unpacked of a copy with
  the OS key) is refused and logged, and the engine not answering is `unavailable`.
- An open save offer does not restrict agents' page reads, tab operations or extensions after hand-back.
  A password the owner's viewer fill just put into a page of that origin is the vault's own: its offer is
  answered exactly like any other (a different answer would tell code running as the extension whether a guess
  is the vault's password), but it keeps no password and the panel never lists it.
- `native.dismiss` drops an open offer; one being saved, or a partial save the owner should see, is refused: only the
  panel's Dismiss drops it.
- An offered password lives only in the controller's memory, for at most 300 s and 16 offers; an offer being saved is
  kept until its save settles, past both limits (a new offer then pushes out the oldest other one, and is refused when
  all 16 are being saved). Only a login reported
  as a success is listed in the viewer's panel and can be saved there, through `pm.write`; see
  [The private UI](#the-private-ui).
- An offer from an origin that cannot be a fill origin (a public `http://` site) is refused; the password is not
  kept. This does not restrict agents' access to the page.

### Status and journal

`status` (and `browser_status`) shows the engine and browser versions, the key store Chromium reports
(`Browser.getHistograms`: `secret-service`, or `basic`/`fallback`, which `host browser status` flags),
the lease holder, `control.activity` (readable name, identity, purpose/tool, activity kind and since),
`control.waiting` (ordered names, purposes, times and places), `control.requests` (ids, names, purposes, pending or
deferred state and Telegram delivery state), the epoch and mode, `control.presence` (owner presence,
owner held, stopped or agents, a pending release reason/countdown and the last release reason: closed, hidden,
blurred, idle or button), waits, downloads, dev-loaded extensions and pages
whose dialog blocks the engine; `desktop` shows the last clipboard clearing (`clipboard_clear`: `pending`, `ok` or
`failed`, with attempts and reason) and whether a new X client reaches the display (`reachable`, with
`unreachable_reason` when not; checked at start, after a failed clearing and every minute); `extension.native_host` says whether the native host is served (`served`,
`paused` during an agent's extension load, or `suspended` after a load that took the OS id could not be undone,
with `attention` saying to restart OM Browser). The journal (`journal.jsonl`) records the principal, session, tool or
operation, page origin, epoch and outcome (`ok`, `refused:<code>`, `failed`, `unknown`) of every call,
never arguments, typed text or values. Connected/visible/focused/present counts are available only in the
authenticated owner's UI status. Agent status and shared events carry control state and handoff reasons/countdowns
without those counts; watching while agents hold control emits no presence event. After `unknown`, look at the page
before retrying anything.

### The private UI

The controller also serves the owner's private UI ([BROWSER-UI.md](BROWSER-UI.md)) on
`/run/ce-browser-api/ui.sock`, which root creates for it (`ce-browser-ui.socket`, mode 0600 in root's folder,
so only tailscaled connects) and hands over by socket activation beside control.sock; the two are told apart
by name (`FileDescriptorName=control`, `ui`). The UI acts as the principal `owner_ui`, journaled apart from
the owner's terminal sessions, and has no state of its own:

- **Take control**, **Resume agents** and **Stop agents** are the owner's `control.takeover`, `control.resume`
  and `control.stop_agents`. The controller refuses unconfirmed viewer takeover with `agent_active` while an
  agent is active; the overlay confirms it. Stop agents is one tap without confirmation. The viewer forwards
  input only while no agent can send any: after Take control and after Stop agents.
- **Files**: the visible regular files directly in `~/Downloads/ce-browser`. An upload is written to a new
  `<name>.part` and given its name only when complete, `name (1).ext` when the name is taken; it never
  replaces a file, and one that ends early is removed.
- **OS Workboard** (`/`): the OS Workboard page, with Work (`/`), Agents (`/agents`), Releases (`/releases`), Steps (`/steps`) and Usage (`/usage`) tabs (old `/work` and `/om` addresses redirect to these top-level paths),
  copyable owner steps, filters and China-time readings. The page refreshes OS's existing record projection
  and current steps through the owner read socket. The authenticated document shows the monitor's last observation
  time and a sample of the observed Work → Now rows. The Now read starts after that paint, while its styles and renderer load.
  The preview stays visible until the interactive view is ready. Other tabs, lanes and details request the full board on demand.
  The browser fetches the other tabs' renderer modules and full styles when needed. Versioned
  JS and CSS support gzip when the client explicitly requests it. The board and compact document use identity encoding
  when their content is ineligible for compression. The document resets the compression dictionary around session fields.
  Later refreshes keep the board visible while checking live bindings. A step write appears on the next read.
  Refresh shows when a read is running and queues one follow-up if clicked during that read. Source gaps stay visible. Its seven-call local shim and
  pinned D3 are same-origin assets; no artifact runtime is used. Existing private owner/session/CSRF checks and
  CSP remain in force. The page has no operation controls. `omctl tasks status` retains the generated text view.
- **Sign-in waits**: a code typed in the UI is delivered like the relay's, with the same checks, and the
  Telegram prompt is then withdrawn.
- **Password Manager**: `pm.tree`, `pm.search`, `pm.get`, `pm.write`, `pm.status`, `pm.audit`, `pm.removed`,
  `pm.proposal`, `pm.confirm` (channel `ui`), `pm.sync`, `pm.import`, `pm.cert`, `pm.cert_check` and
  `pm.cert_window`, asked of the secrets broker by the
  controller as `owner_ui` (the owner's UI), which may do everything the owner may; a login's own requests go as
  the requester's (`controller`).
- **The viewer's Passwords quick-fill drawer and `/passwords` page**:
  - **Quick-fill drawer (400 px on desktop, bottom sheet on mobile).** Opens prefilled for the active tab, listing
    ranked matching accounts with **Copy username**, **Copy password**, live **TOTP** code, and **Fill** on the active
    tab, plus live count links to `/passwords#waits`, `/passwords#offers` and `/passwords#certificates` and **All
    accounts →**. On **Fill**, the controller reads the active tab's login fields and their frames' origins from the
    browser (`page.login_fields`), confirms the account names one of those origins, and only while the owner holds
    control (Take control or Stop agents), in the control epoch and on the main frame's document the panel looked at,
    puts the account's username and password from `pm.fill` into the fields of the frame whose origin the account lists,
    through the engine's `page.fill_secret` with that origin and that frame's document; any change refuses with a plain
    reason (`agent_in_control`, `control_changed`, `document_changed`, `origin_mismatch`, `no_login_form`,
    `no_password`, `get_form`). The filled values follow the engine's [masking rules](#credential-flows-and-masking),
    and agents can read the page after hand-back. Nothing is submitted: the owner submits. No value is in any Fill
    answer, event, log line or journal entry (`ui.fill` records the origin and the outcome).
  - The fill uses the account's Default and follows the [LAN rule](#saved-password-logins) of `browser_login`.
  - **Logins to save (`/passwords#offers`).** The OS extension's offers of logins that worked: site, username, and whether the save would
    update an account (the site's password accounts with the same username) or create one. A new account's path
    comes from the one slug rule, `/web/<host>/<username>/` with `-2`, `-3`, … when it is taken, which the owner may
    change. A private-host `http://` offer is saved to `password-manager` (only the `localhost` forms go to
    `password-manager-dev`).
  - **Update** adds the offered password to the account's history (`add_entry`, source `browser_save`); it never
    changes the Default. It sends the account's revision the page showed: an account changed since is a
    `conflict` and nothing is written. A password the history already holds is `unchanged`. A new account is
    created with the password as its Default, in one write.
  - **Save as Default** (`default: true` on the save, accepted from the owner's UI only; the OS extension
    can never send it), a separate button beside **Update** for each account the offer would update, makes the
    offered password the Default: an owner's change, with no confirmation.
  - **Certificate warnings and exceptions (`/passwords#certificates`).** The tabs that show a certificate warning, each with its host, the leaf's SHA-256
    (shortened, the full one on demand) and Chromium's error, alongside saved private-host exceptions. A private host offers **Accept this certificate** for
    one account whose origins hold it ([exceptions](#private-host-certificate-exceptions)); a public host gets no
    offer.
  - A vault answer after which nothing was written keeps the offer for another save, for the rest of its 300 s:
    the vault unreachable, a `conflict` or a folder already taken (`exists`). Any other vault answer consumes the
    offered password, so a save is never written twice. A save whose outcome is unknown is never written again; it
    stays listed on `/passwords#offers`, without a value, with what happened, until the owner dismisses it or an hour passes.
    Dismiss drops an offer. Saving works whether or not the owner holds control: no page is touched.

The controller serves control.sock without the UI when the UI cannot start, and starts the UI again when it
fails.

## Agents and MCP

Agents start `ce-browser-mcp` (standard library, `python3 -I`), a stdio relay to `control.sock`.
When the controller cannot be reached it still starts: it serves a minimal MCP server whose
`browser_status` says why. It tries again by itself, with pauses of 2 to 30 seconds, and at every request
(replaying the client's `initialize`, so a controller restart costs the agent only a refreshed tool list).
A controller whose service is stopped but whose sockets are not therefore starts again within half a minute; to
keep it stopped, stop its sockets too (`ce-browser-controller`, `ce-browser-ui` and `ce-browser-ui-tls`). The agents' guide is
[`kit/browser/guide.md`](../../kit/browser/guide.md), served by `browser_guide`.

### Tools

| OS tool | Does |
|---|---|
| `browser_status`, `browser_guide` | state and the guide (answer even while agents are stopped) |
| `browser_lease` | acquire, renew, release, status |
| `browser_request_control` | ask the owner or join the agent waiting list with a short purpose; returns at once ([outcomes](#asking-for-control)) |
| `browser_wait` | wait (at most 60 s) for control, lease, auth, download, engine, login or certificate events |
| `browser_login` | log in with a saved Password Manager account, its Default or a named entry: origin and LAN address checks, fill, submit, verified outcome; no approval |
| `browser_cert_accept` | accept the certificate a tab's warning shows for a private host, for the account whose origins hold it, and open the page ([exceptions](#private-host-certificate-exceptions)); never a public host |
| `browser_desktop` | the private display: screenshot (xwd, as PNG), windows, focus, key, type, click, move, scroll, clipboard |
| `browser_cdp` | one raw CDP command (control needed) |
| `browser_extension` | load, reload, uninstall, list, logs, trigger_action, open_popup, open_options |
| `browser_downloads` | list, wait, verify size and sha256 |

Beside them, the engine's Playwright MCP 0.0.83 tools, each agent connection in its own session
(`mcp.open`), filtered by one reviewed allowlist (`ce_browser_ctl/policy.py`). Not offered:
`browser_run_code_unsafe`, `browser_install` and `browser_close` (never, the engine refuses them
too); `browser_resize` and `browser_emulate_media` (the window belongs to the shared display, and an
override on a shared tab outlives the agent's session); request mocking and offline mode (they apply
to the owner's whole browser context); cookie and local/session storage writes, deletes and clears, and
storage-state import; tracing, recording and video (captures of the
owner's pages); highlight, annotate and resume (overlays and pauses on shared pages).

Raw CDP for agents permits cookie read/export (`Network.getAllCookies`, `Network.getCookies`, `Storage.getCookies`)
and `DOMStorage.getDOMStorageItems` without the input lease, including during owner control. Stop still blocks
these reads. Other raw CDP calls retain the input lease. Agents cannot import or clear cookies/site data through
these tools. Raw CDP refuses `Extensions.*` (use `browser_extension`, which
loads only from `~/dev` and `~/worktrees` and loads again after every browser restart), commands that
hand local files to a page (`DOM.setFileInputFiles`, drag events, file-chooser interception: use
`browser_file_upload` and its rules), protected or invalid `file:` targets, and certificate-error overrides
(`Security.setIgnoreCertificateErrors`, `Security.setOverrideCertificateErrors`,
`Security.handleCertificateError`: `certificate_override`), so no agent switches certificate checks off; the
engine refuses those three, closing or crashing the browser, download redirection and session plumbing for
everyone, the owner included.

Agents may navigate to regular `file:` pages through `browser_navigate`, `browser_tabs new` and raw CDP.
Before dispatch OM Browser normalizes scheme chains, controls, percent escapes and symlinks, checks both the
named and resolved original path, then copies the regular file through the existing upload descriptor/copy port
into that connection's private staging tree. The upload key, credential, environment and secret-folder exclusions
also apply, plus OS state, browser profiles/runtime, Infisical, existing upload and extension copies.
The tool navigates to the checked copy's `file:` URL. Missing files, directories and device/proc/sys targets are
refused (`file_url`, or `cdp_refused` for raw CDP). The original file is never opened by Chromium: its permanent
`file://*` policy permits only the browser's `.ce-uploads/session-` prefix, even with the engine disconnected.
Each connection uses `session-` plus 32 random bytes; the staging parent and higher listings are blocked.
The launcher requires that exact allowlist even without an extension or native host. Relative sibling originals
are not copied; file links outside the staging prefix are blocked, while links inside it can load.
A page cannot discover other sessions' copies; a disclosed sibling URL remains usable.
Open additional originals explicitly through the checked tools. Copies use mode `0600`, a shared 512 MiB and
256-file session cap, and session cleanup; refused preparation removes that call's copies. This coordinates
cooperating clients; it does not isolate owner processes that read files outside the browser. The safe-file rule covers every approved principal, including Hermes.

Read/export tools are `browser_cookie_list/get`, `browser_localstorage_list/get`, `browser_sessionstorage_list/get`
and `browser_storage_state`. The first six return requested values in MCP results. Storage-state export includes
cookies and local storage; it uses a new JSON basename within the existing private engine session output folder,
with file mode `0600`, never a caller-selected repository, log or evidence path. Existing files and symlinks are
not overwritten. Exports are removed at session close; Stop removes only the withheld request's export.
At engine creation, before any session opens, stale MCP session output folders (exports and other artifacts)
are swept; a hard crash can retain them until that next start. Session storage is read through its own list/get
tools. Cookie and storage values belong only in the requested tool result or private export, never argv, logs, evidence or repositories. Filled-password text
masking remains active. No live-cookie export is part of source-only verification.

No agent but the owner names the OS Password
Manager's id in any argument or CDP parameter (`extension_reserved`), sends raw CDP to one of its pages or its
service worker, or names an execution context (`contextId`, `executionContextId`, `uniqueContextId`,
`executionContextName`: an extension's content-script world is one). Agents run no code in pages while an OS
page is open, or before the tabs have been read after an engine reconnect.

Agents never open the browser's own pages and tools (`chrome:`, `chrome-untrusted:`, `devtools:` and every other
`chrome-*:` scheme) or the pages of an extension their principal did not load (`chrome-extension:`), in any argument
of an engine tool or raw CDP parameter, in any form (`view-source:`, any case, without slashes, with spaces):
`privileged_page`. No raw CDP goes to such a target, and no agent code runs (`browser_evaluate`,
`browser_webmcp_call`) while such a tab is open: `chrome://extensions` drives every extension, the OS Password
Manager included, and a DevTools page runs code where it inspects. While such a page is open in a tab (reached
through another tab, the history or an extension), agents only switch, close or navigate tabs (`browser_tabs`,
`browser_navigate`; `privileged_page_open`). The New Tab page and the network error page count as none, and a
DevTools window stops only agents' code. The owner's own sessions may. These refusals do not depend on the browser
policy. Agents never navigate to a `javascript:` URL (`javascript_url`, in any `url` argument, raw CDP's included): the
browser would run it in the page the tab shows; typed text may hold one.
Raw CDP that acts on the page as it is now needs a look since the last epoch change (`stale_view`): `Input.*`,
`DOM.*`, `Runtime.evaluate`, `Runtime.callFunctionOn`, `Runtime.runScript`, `Page.handleJavaScriptDialog`,
`Page.reload`, `Page.navigateToHistoryEntry`, `Page.setDocumentContent`, `Debugger.evaluateOnCallFrame` and
`Debugger.setScriptSource`; so do `browser_file_upload` and `browser_tabs` close or select with
an `index` (for an upload, the failed answer that shows the open file chooser counts as that look). A target whose
URL changed between OS's check and the send is refused (`target_changed`): look again and retry.

`browser_extension` never loads a folder whose manifest key gives the OS Password Manager's id (OS computes the
id as Chromium does, from the key's bytes, or from the folder's path when there is no key), never loads a
folder that would replace an extension OS did not load for an agent (`extension_not_yours`), and reloads only
what it loaded (`not_dev_loaded`). An extension is its loading principal's: another principal's load of its id (the
same manifest key, or the same keyless folder), and its reload, uninstall, actions or worker logs, are refused
(`extension_not_yours`); so are an agent's uninstall, actions or logs on an extension no agent loaded (the owner's
own). An agent's load, reload, trigger_action, open_popup, open_options, logs and extension pages remain available
after a password fill, subject to the owner-control and Stop agents gates. At an engine connection OM Browser
loads an agent's extension again only when those gates permit it: under the owner's control or Stop agents,
one the browser no longer has waits for a later engine connection or its agent's own load, and status names why
(`owner_control` or `stopped`). Agents never reload, uninstall or drive the OS Password Manager extension.
A load that still comes back under its reserved id (the folder changed after the check) is undone at once, and
the native host is not served while an agent's load runs. A load that replaced another extension is shown in status
as `replaced <id>`.

### Uploads and downloads

An upload names absolute paths. Owner, Orca and coding principals may upload from
`~/Downloads/ce-browser`, `~/dev`, `~/worktrees`, `~/evidence`, `~/archive` and
`~/.cache/ce-dev/tasks`; OM Hermes from `~/Downloads/ce-browser` only. Paths are resolved first,
so a link out of those folders is refused, and keys, credentials and environment files (`.env*`,
`*.pem`, `*.key`, `id_*`, `.netrc`, keyrings, `.ssh`, ...) are refused inside them. The browser gets a
copy, taken through a descriptor opened without following links, in
`~/Downloads/ce-browser/.ce-uploads/session-<random>` (the engine's Playwright session has it as its only
root); copies go when their session ends and at every controller start. Downloads are tracked by the
engine; `browser_downloads verify` hashes only files inside `~/Downloads/ce-browser`, and lists show a
download's origin, never its URL (it can carry a token).

Set `include_attribution` to `true` on `browser_downloads` list or wait to include the `frame_id`
Chromium reported when it started that GUID. Recovered partial files, progress-only records, and
downloads whose start omitted the frame show `frame_id: null`. The `target_id` is `null` because
this observation leaves the page target unverified. Use the exact `guid` to distinguish same-name downloads.

### Registration

| Agent | How | Where it lands |
|---|---|---|
| Claude Code | `claude mcp add --scope user ce-browser -- /usr/bin/python3 -I /usr/local/lib/ce-dev/bin/ce-browser-mcp`, as the owner, with `CLAUDE_CONFIG_DIR=~/.local/state/claude` | `~/.local/state/claude/.claude.json` (`mcpServers`) |
| Codex | `codex mcp add ce-browser -- ...`, as the owner, with `CODEX_HOME=~/.local/state/codex` and without `ORCA_CODEX_HOME` | `~/.local/state/codex/config.toml` (`[mcp_servers.ce-browser]`) |
| Antigravity (`agy`) | `agy mcp add ce-browser -- ...`, as the owner | `~/.gemini/config/mcp_config.json` (`mcpServers`) |
| OM Hermes | The managed configuration declares `CE-Browser` beside `CE` | `/etc/hermes/config.yaml` |

Codex inside Orca runs with Orca's own runtime home (`~/.config/orca/codex-runtime-home/home`). Orca
rebuilds that home's `config.toml` from `~/.codex` (a link to `~/.local/state/codex`) at every Codex
launch, MCP servers included, so Orca's Codex sees the server from its next start; a server added to
the runtime home itself would never be copied back, which is why registration names the canonical
home explicitly. Hermes's server is not called `browser`: Hermes aliases a server's name to the
toolset of the same name, and its own `browser` toolset is switched off, which would switch the
server off with it. `host browser status` reads each registration back without starting the server.

## The OS Password Manager extension

Chromium loads the OS Password Manager extension from `/usr/local/lib/ce-dev/browser/extension` at every
start (`--load-extension`, the `extension` setting); its id, `mknacpmbegbabgjfeficomijcpacbidb`, is fixed by
the key in its manifest. It offers to save a password the person at the viewer typed, once the login worked, and
only while that person holds control of OM Browser (Take control, or Stop agents). It fills nothing and receives no
value: the owner fills a login and saves an offer in the private viewer's Password Manager panel
([above](#the-private-ui)). Agents log in with `browser_login`.

| Part | What |
|---|---|
| The extension | finds login forms in every http(s) frame and, after a typed login that worked, offers it to save; the page then says it waits in the viewer's Password Manager panel (no save button; "Not now" drops it), and the toolbar icon's badge counts such logins. It has no popup |
| `com.example.ce_browser` | its native-messaging host, `/usr/local/lib/ce-dev/bin/ce-browser-native`, started by Chromium inside `ce-browser.service` |
| `/etc/chromium/native-messaging-hosts/com.example.ce_browser.json` | the host's manifest, root's, allowing this extension alone (the `native_host` setting) |
| `/etc/ce-dev/browser-policies/ce-browser.json` | OM Browser's managed Chromium policy, root's, staged by every release. `ce-browser.service` binds its folder read-only onto `/etc/chromium/policies/managed`, so it applies to OM Browser's Chromium only and is the only managed policy that Chromium reads; no other Chromium on dev (agents' headless renders and Playwright runs included) gets it, and the release leaves `/etc/chromium/policies/managed` an empty folder, the mount point. `NativeMessagingUserLevelHosts: false`: Chromium otherwise starts a host named in the profile's own `NativeMessagingHosts` folder before the root-owned manifest, and the owner's account (or a page that changed the download folder) can write the profile. `URLBlocklist` `file://*`, `chrome://inspect`, `chrome://extensions`, `chrome-extension://mknacpmbegbabgjfeficomijcpacbidb`, `chrome://serviceworker-internals`: local originals stay blocked; an exact browser `URLAllowlist` permits checked session staging copies; no remote-inspection page, no extensions page (Load unpacked, file access), no page of the OS extension (it has none; its toolbar popup was removed) and no worker list (which inspects its service worker), so DevTools never runs code beside the OS worker, for everyone, the owner included. The extension pattern names the host alone: a URLBlocklist path is a literal prefix, so `.../*` blocks nothing; agents' `browser_extension` loads over CDP are unaffected. DevTools stays available, the owner's decision (see [Limits](#limits)). Not set, on purpose: `DeveloperToolsAvailability` (at 2 Chromium refuses every CDP attach) and `ExtensionDeveloperModeSettings` (developer mode off disables an unpacked extension that reloads itself; setup seeds it on). The launcher refuses (16) to start with the OS extension or its native host when it does not see this policy, and while the profile's `NativeMessagingHosts` is a link, a file or a folder that holds anything (the empty folder Chromium makes the first time it runs a profile does not stop a start). Without `/etc/ce-dev/browser-policies` the unit does not start at all: systemd cannot make the bind, and the journal names it. |

The host forwards four requests to the controller ([above](#the-os-extensions-requests)) and never reaches the vault.
The extension takes origins from Chromium, not from pages, keeps no password anywhere (`chrome.storage` holds ids,
origins and usernames only, in memory) and writes nothing to the console; the host's diagnostics in the browser's
journal carry no value. An offer is made only for a password someone typed (one a page script set is not offered),
after a submission, once the login is judged a success (the page left the login, and two looks two seconds apart
show no login form, error, one-time code or step only a person can do; a code page keeps the watch going for up to
three minutes, then the login is unknown); a failed or unclear login is never offered, and the controller can never
save it.

Limits: detection is heuristic, so some sites resist it; an offer's origin is the frame's own; closed shadow roots and
`form.submit()` are out of its reach.

## The private viewer

The owner watches and takes over OM Browser from their own devices through the controller's private UI
([BROWSER-UI.md](BROWSER-UI.md)). A page that fails to start says so ("The page failed to start: ...", with Reload)
instead of staying on "Connecting to the desktop…", and reports the error to the controller's log (`ui: client
error ...`); after a controller restart an open viewer reloads once for a new session, then shows "Session expired -
Reload" ([startup errors](BROWSER-UI.md#startup-errors-and-an-ended-session)). The desktop opens at its actual size from its top-left corner, clipped to the window; **More → Fit to screen**
fits all of it to the window with its aspect preserved (panning while watching: #344). A slim top bar overlays
it with Take control / Hold control / Resume agents / Stop agents, presence countdown, readable agent activity,
the waiting list and a pin. It auto-hides after 4 seconds; the top edge/handle reveals it. **More** holds Reconnect,
Fit to screen / Actual size, Full screen, touch Keyboard, Files, Connection details and Control help. The **Passwords**
button opens the 400 px quick-fill drawer (search, matching logins with Copy username, Copy password, TOTP and Fill on
the active tab, plus live count links to `/passwords#waits`, `/passwords#offers`, `/passwords#certificates` and **All
accounts →**); Files opens a drawer too. Esc or an outside click closes a drawer without resizing the desktop.
`/passwords` (with full-width Sign-in waits, Logins to save, Default changes, Accounts Vault and Certificates) and
`/files` keep their standalone pages and deep links. The sidebar, Clipboard panel/toggle, bottom toolbar and
main-surface epoch/summary are removed; direct clipboard sync remains. Tailscale Serve publishes the UI over HTTPS to the owner's tailnet
devices, never to the internet (it needs the tailnet's HTTPS certificates, which the owner enables in the
Tailscale admin console):

```bash
omctl host browser viewer status
sudo omctl host browser viewer enable apply    # https://<machine_name>.<tailnet>.ts.net/browser
sudo omctl host browser viewer disable apply
```

While you hold ordinary control, agents may read the page and desktop but send no input. Stop agents blocks reads
too, including content from reads already in progress. To sign in, use the Password Manager panel's Fill on the tab
you look at: OM Browser puts the account's username and password into that tab's login form and you submit it.
When you press Resume agents the viewer stops forwarding your input at once and the panel fills nothing more; agents get
control after a fill the engine was still doing has finished (or its unresponsive engine has exited), the display
clipboard and primary selection are emptied, and the epoch advances. A takeover or Stop while Resume waits cancels
that hand-back. The page keeps what you entered, including password fields. Agents can read the page, its network
requests and the desktop, list tabs and close their own tab without a password-based refusal. Values OM Browser
filled follow the [masking rules](#credential-flows-and-masking) until their tabs close plus a short grace;
values you typed yourself are not masked.

Opening the viewer, hovering and wheel/trackpad scrolling only watch. With no active agent, the first genuine
click, tap or key takes control and replays after the controller acknowledges it. With an active agent, the
gesture is dropped and an overlay names who is working, their purpose/tool and since when. **Take over** (Enter)
confirms without replaying that gesture; **Watch only** ignores screen gestures until the bar's **Take over**;
**Cancel** (Esc) leaves the next gesture to ask again. **Don't ask again for 10 minutes**, followed by Take over,
remembers confirmation in this open page only. The controller checks activity itself: a stale viewer cannot send
an unconfirmed gesture through the `agent_active` refusal. **Stop agents** needs one tap and no confirmation.
Activity includes held/granted leases, credential flows, attributed downloads and in-flight/recent input (10 seconds).
Resume agents when done, or let presence handoff do the same safe Resume (the fixed times above). Hold control and Stop agents keep
control deliberately. The controller still checks every desktop input message, so an agent's lease never mixes
with the owner's input. While Take control waits, changing focus, visibility, connection or control discards the
pending gesture, including its release.
The trusted gesture focuses the canvas before validation. Pointer takeover waits for release; a first touch must
complete as a single tap. Canceled touches, touch drags/scrolls and longpresses while watching do not take control.
After control is confirmed, ordinary touch gestures work and cancellation releases held input without a click.

### The desktop's size

OM Browser's desktop is 1600x1000 for the agents. Taking control, connecting or reconnecting with the same host
window keeps the desktop's current size (#850); while you hold control with Take control or Hold control, resizing or
rotating the host window asks to resize the desktop to the viewer's screen size (#526). Under Stop agents the viewer
never asks, so the desktop keeps the size
it has. The RFB proxy (`ce_browser_ui/rfb.py`) forwards a viewer's SetDesktopSize only while you hold the input (Take
control, Hold control or Stop agents), only after that viewer's SetEncodings announced
ExtendedDesktopSize (-308), and clamped to one screen of 500 to 2560 px wide and 300 to 1440 px high. Anything else
is dropped and the viewer stays connected; the count is the relay's `resize_dropped`. Without
ExtendedDesktopSize, TigerVNC 1.16.2's Xvnc crashes on a SetDesktopSize (signal 11), so the proxy never forwards one.
Openbox keeps Chromium maximized, so its window, and the pages in it, follow the new size.

When the agents get control back (Resume agents, an automatic hand-back for idle, absence or a closed viewer, an
answered request, Telegram) and at every controller start, the controller restores 1600x1000 before any agent's
input runs: `Desktop.restore_size()` connects to the browser's `vnc.sock` as one more shared viewer, reads the screen
layout Xvnc reports, asks for 1600x1000 with the same screen id and waits for Xvnc's answer, at most 5 seconds. A
failure never blocks the agents: the controller's log says `the desktop size was not restored for the agents`, with
the reason, the size before and the size asked. Stop agents keeps your size, because you still hold the input then.
If you take control back while Xvnc is still answering, the restore checks once more right before it asks and sends
nothing, so your size stands (its state records `skipped`, `owner_has_control`).


![Wireframe: viewer takeover confirmation](../images/browser-viewer-takeover.svg)

Wireframe: synthetic desktop and agent labels, not a screenshot or native owner acceptance.
The [viewer guide](BROWSER-UI.md#the-app-shell) includes desktop and both phone orientations, the Passwords drawer
and the measured screen-section/canvas shares, with a [fixture-capture procedure](BROWSER-UI.md#reproduce-the-mocked-fixture-captures)
for evidence kept outside the repository. The dark OS theme stays the same under light and dark device
preference. A control request never hands back the browser by itself: answer Let it, Not now or In 1 minute
[in the viewer or its Telegram card](BROWSER-UI.md#requests-for-the-browser).

## Preservation and restore

The profile lives on the `/home` disk and survives restarts, releases and Chromium updates. That is
persistence, not a backup: a lost or corrupted disk, a bad update or a deletion loses it, and a
VMware snapshot is a short-term undo for the whole VM. A backup is encrypted and leaves the machine.

### Backup

Run a backup only when the owner asks ([Owner defaults](../agents/ROLES.md#owner-defaults)). These
commands document that requested operation; they are not a prerequisite for ordinary work.

```bash
sudo omctl host browser backup                # plan only, may send a low-space notice
sudo omctl host browser backup apply          # publish to the configured repository, branch ce-browser
sudo omctl host browser backup DEST apply     # or one encrypted file DEST
```

`apply` stops the browser through its unit (Chromium closes over its pipe and saves the session), copies, and
starts it again, also after a failure; a stopped browser stays stopped. The key store keeps running.

| Goes into the backup | Left out (listed in its manifest.json) |
|---|---|
| The `j3w1` profile; the session's `data/` (keyrings, NSS certificate database) and `config/` | Caches Chromium rebuilds (HTTP, code, GPU, shader and Dawn caches, `session/cache`), the running browser's locks, crash dumps, half-written temporary files, links and sockets |
| The key store's unlock secret, decrypted by root from `/etc/ce-dev/browser/keyring.cred` into the encrypted stream only | `~/Downloads/ce-browser`, the controller's state, the upgrade rollback copy |

The credential is encrypted with this machine's host key and cannot be opened on a rebuilt machine; without
the secret inside the backup, restored cookies and saved passwords would be unreadable. The stream is
`tar | zstd | age` to the classic X25519 `age_recipient` in `/etc/ce-dev/hermes.json`, straight into a
`.part` file that is synced and renamed: nothing unencrypted
reaches the disk, and the secret is in no command line, environment, log or manifest.
Set up the shared recovery recipient on a registered workstation before the first backup
([Hermes setup, step 6](../agents/HERMES.md#set-it-up)).

Set [`state_repo`](../agents/HERMES.md#preservation-and-restore) in `/etc/ce-dev/hermes.json`
before backup or restore, including a file backup or a transport key request.

**To the state repository (default).** Backups go to the configured private repository on their own branch
`ce-browser`, never `main`: `ce-browser/payload/<UTC time>.tar.zst.age` (Git LFS) and a record of numbers
beside it (sizes, versions, exclusions, the SHA-256 of the encrypted file). Publishing works the way OM Hermes
preserve does: the same root-only deploy key, GitHub's pinned host key, hooks off, objects first, a push that
is never forced, and a read-back of the new object from a fresh clone; then the local copy is removed. A push
GitHub rejects (branch protection, rulesets, a key without write access) is refused with GitHub's reason; the
commit waits and the next `backup apply` publishes it first. **Cost:** GitHub meters LFS storage and bandwidth
and never frees storage; every backup adds its whole encrypted size for good. The plan shows the repository's
LFS use; apply shows the encrypted size before it pushes, and refuses when the repository would pass
`lfs_cap_bytes` less a reserve of twice OM Hermes's payload (256 MiB before Hermes has published), so Hermes
always fits. Without `lfs_cap_bytes` nothing is published.

**How many more backups fit?** Once the plan can read the repository's LFS usage, **Headroom**
estimates how many more browser backups would fit at the last published backup's encrypted size.
The estimate is unknown until there is a published size and a cap. After publishing, `apply` shows
the estimate again using the new backup's size and the space left after it. Browser and OM Hermes
backups share the cap. The estimate counts usage across all branches and keeps the Hermes reserve
free. The plan looks for the current Hermes commit in both local checkouts. If neither has it,
**Headroom** stays unknown until `backup apply` fetches the repository. Actual backup sizes can change.

When fewer than two more fit, the command prints a warning and sends the owner a Telegram notice.
The warning stays visible on every run. OS repeats the notice only if the repository, cap or number
that fit changes, and retries on the next low-space check if the relay did not accept it.

1. **Raise the cap** if the budget allows. Check the account's remaining GitHub LFS allowance and
   confirm that the budget blocks overages. In `/etc/ce-dev/hermes.json`, increase `lfs_cap_bytes`
   while keeping it well below the GitHub plan limit. OS never raises it automatically.
2. **Switch to a new, empty private repository.** Finish any pending uploads to the old repository.
   Keep the old checkouts and their records together as described in
   [Hermes preservation](../agents/HERMES.md#preservation-and-restore). Create the private repository
   and give its own deploy key write access. Configure the matching root-only key on the host.
   In `/etc/ce-dev/hermes.json`, set `state_repo` to the new `OWNER/REPO`.

   Switching repositories does not reset the cap calculation. OS records object sizes before each
   LFS upload attempt in the shared local ledger, `lfs-uploads.json`. Even for an empty repository,
   `lfs_usage` counts those objects against `lfs_cap_bytes`. Subtract that carryover and the Hermes
   reserve from the current cap to see whether another browser backup fits. Old uploads also count
   against GitHub's account-wide LFS budget. If the cap still leaves too little room, raise it only
   if the remaining account budget covers the additional uploads.

After either change, run `sudo omctl host browser backup` and check the destination and any warnings.
Then run `sudo omctl host browser backup apply` and check the updated **Headroom**.

**To a file.** `DEST` is a new file in a folder that is root's or yours, reached without a link and writable by
nobody else. It is refused inside the browser's own folders, downloads, `/tmp`, `/run`, and any folder coding
workers can write (projects, worktrees, task scratch, `~/evidence`, `~/archive`, `~/.cache`). The file is 0600.
On the profile's own disk it protects against deletion and a bad update, not a lost disk: copy it off.

<a id="restore-re-encrypt-on-laptop-1-import-here"></a>

### Restore: re-encrypt on your workstation, import here

The recovery identity never comes to this machine. In this example, supply your configured repository
and replace `YOUR_MACHINE_NAME` with the development host name:

```bash
sudo omctl host browser restore                       # the published backups; the steps (changes nothing)
sudo omctl host browser restore --import-prepare      # 1. a one-use transport key; prints its recipient
pwsh -NoProfile -File .\machines\windows\Export-BrowserRestore.ps1 -Repository OWNER/REPO -Recipient age1... `
     -Identity C:\path\recovery.txt -Out C:\browser-import.age -Apply              # 2. on your workstation
scp C:\browser-import.age YOUR_MACHINE_NAME:Downloads/browser-import.age             # 3.
sudo omctl host browser restore --import ~/Downloads/browser-import.age --target scratch  # 4. verify
```

1. The key is root-only in `/var/lib/ce-dev/browser/import/`, replaces any earlier one, and expires after 24 hours.
2. `Export-BrowserRestore.ps1` plans by default. It clones only the `ce-browser` branch, fetches only the chosen
   backup's object (the newest, or `-Payload NAME`; `-Backup FILE` for a file backup), checks it against its
   record, decrypts it with your identity and re-encrypts it at once to the recipient: the plaintext only passes
   between two `age` processes. It prints the new file's SHA-256. Without the Windows helper:
   `age -d -i IDENTITY BACKUP | age -r RECIPIENT -o OUT`.
3. Into `~/Downloads/`, not the home folder itself. The workspace layout allows only its own entries there: a file
   directly in `~` fails `omctl projects check` (unexpected-home-entry) and blocks every worktree and registry
   change until it is removed. Remove the file when the restore is done, `rm ~/Downloads/browser-import.age`: once an
   import `apply` has decrypted it, its transport key is gone.
4. The import prints the same SHA-256 (compare), decrypts with the transport key into a root-only folder and
   checks it: the archive holds exactly what its manifest counted, the profile carries the OS marker and is named
   `j3w1`, the login keyring and the unlock secret are there, and, where gnome-keyring is installed, the restored
   keyring unlocks with the restored secret on a throwaway private bus. A wrong key, a malformed archive or a
   failed check changes nothing. `--target scratch apply` keeps the verified import in
   `/var/lib/ce-dev/browser/scratch/` (without the secret). After an import `apply` has decrypted, the key is
   destroyed: a further import needs `--import-prepare` and a new re-encryption.

**What a restore gives back.**

- The profile's cookies and saved passwords come back readable, because the backup carries the key store's
  secret.
- Each site still decides whether a restored session stands. A session it revoked or expired, or bound to the old
  machine (its device, its address, or a key kept outside the profile), asks you to sign in again. Some sites,
  Google among them, may also ask you to confirm a sign-in from a new device.
- The Password Manager's accounts live in the shared root broker's local store, with optional Infisical sync,
  outside the browser profile. A browser restore neither restores nor migrates those accounts.

**Replacing the live profile.** `sudo omctl host browser restore --import FILE --target live` is switched off
until #398 is fixed. It refuses at once, with and without `apply`, before touching the transport key or opening
the import file. Backups and `--target scratch` (preview and `apply`) work as before.

### Upgrade rollback copy

When the installed Chromium is newer than the profile's `Last Version` (the first start after an Arch upgrade,
before Chromium migrates the profile), the launcher copies the profile and session to
`~/.local/share/ce-browser/rollback/<last version>-<UTC time>/` first, without caches. The launcher never
deletes anything in `~/.local/share/ce-browser/rollback/`: removing old copies is a job of the leads after
the new Chromium works, never of j3w1. The folder of a new copy is held open from its creation to its final
name; if it is swapped meanwhile, Chromium does not start and nothing is deleted. A copy counts only when
every folder named in its `rollback.json` record is really there as a real folder; it is reused only when
its `rollback.json` also names matching folder inodes (`root_ids`), even when another copy has a later date
(copies with a valid record and present folders but missing or non-matching `root_ids` stay visible in
`omctl host browser status` as `not checked against its folders`, are never reused, and do not count toward
the three leftovers). A leftover of an interrupted or failed copy (`.partial-<last version>-<UTC time>`, or
a final-named folder without a complete valid `rollback.json` or missing a recorded root) is never deleted
automatically by a later start; it is named in the journal and in `omctl host browser status`, and three
leftovers refuse the next upgrade copy (exit 18) in plain words so the disk cannot fill up. If the copy
cannot be completed, or if an existing `Last Version` cannot be read or parsed (exit 14 in `preflight`, or
retried exit 255 from the host profile-check `ExecCondition=` on unit starts when file permissions prevent
opening it), the browser does not start: a migration never starts without its rollback.
`omctl host browser status` shows the newest copy's versions, time and size, how many complete copies there
are with their total size and the age of the oldest, and any leftovers. To roll back an upgrade that damaged
the profile:

```bash
sudo systemctl stop ce-browser.slice ce-browser-controller.socket ce-browser-ui.socket ce-browser-ui-tls.socket ce-browser-tls.socket ce-browser-tls.service ce-browser-tls-renew.service ce-browser-tls-renew.timer
mv ~/.local/share/ce-browser/profiles/j3w1 ~/.local/share/ce-browser/profiles/j3w1.after-upgrade
mv ~/.local/share/ce-browser/session ~/.local/share/ce-browser/session.after-upgrade
cp -a ~/.local/share/ce-browser/rollback/<copy>/profile ~/.local/share/ce-browser/profiles/j3w1
cp -a ~/.local/share/ce-browser/rollback/<copy>/session ~/.local/share/ce-browser/session
mkdir -m 700 ~/.local/share/ce-browser/session/cache
sudo pacman -U /var/cache/pacman/pkg/chromium-<last version>-*.pkg.tar.zst    # if the cache still has it
sudo omctl host browser start apply
```

Without downgrading Chromium first, starting the browser with the restored older profile sees an upgrade and
will copy and migrate the restored profile again (for a readable `Last Version`, exit 14 only refuses a
Chromium older than `Last Version`, not a newer one; it also refuses an existing unreadable or unparseable
`Last Version`): downgrade Chromium before starting, or restore a backup once available. The copy is on the same disk as the
profile: it undoes an upgrade, it is not a backup.

### What preservation does not cover

- A profile under `/home`, its rollback copy and a file on the same disk are not backups; only an encrypted
  copy off this machine is.
- Restored sites may still ask you to sign in: servers revoke sessions, rotate tokens, and some cookies are
  bound to the device or its TLS keys.
- Not preserved: tabs and form input since the last graceful stop, website transactions that were in flight,
  sessions a server has revoked, downloads, and the caches Chromium rebuilds.
- Where the backups are kept and who holds the recovery identity are your decisions: the repository and its
  GitHub account, an off-host copy of a file backup, the identity in your password manager, apart from the
  backups (PoD#23).

## Key store

Chromium encrypts cookies and saved passwords with a key it keeps in the Secret Service of its session
bus. OS runs `gnome-keyring-daemon --components=secrets` on the private bus and unlocks its `login`
keyring at every start with a password that only root holds: `LoadCredentialEncrypted=` hands it to
the session unit, and the launcher gives it to the daemon on stdin, so it is never in a command line,
an environment or a log. The keyrings themselves are in `session/data/keyrings`.

The launcher runs Chromium with `--password-store=gnome-libsecret` and refuses to start it while the
default collection is not unlocked: qualification showed that Chromium otherwise falls back, silently,
to a fixed key (cookies then start with `v10`; with the key store they start with `v11`). `status`
shows the prefixes it finds, read from the cookie database without the browser and without any secret,
and warns when there are only `v10` ones. It also shows the key Chromium reports in its OSCrypt histograms:
the Secret Service, the basic store or a fallback, decided by the Secret Service provider's own status. The
Secret Portal provider is always temporarily unavailable, because OM Browser's session runs no
`xdg-desktop-portal`; that does not mean a fallback.

How it fails:

- **The credential no longer opens the keyring** (it was replaced, or the keyring was): the session
  unit refuses (exit 15) and nothing is replaced. Restore the matching credential, or move
  `session/data/keyrings` aside and run setup again; then sign in to sites again.
- **The credential is lost** (`/etc/ce-dev/browser` is on the system disk; the keyring and profile
  are on `/home`): the profile survives, but what Chromium encrypted with the old key is unreadable.
  Cookies and saved passwords are lost; sign in again.
- **The host key changes** (`/var/lib/systemd/credential.secret`, created by systemd, also on the
  system disk): the credential no longer decrypts, with the same result.

## Updates and downgrades

Chromium comes from Arch and is upgraded with the system: `sudo omctl host update apply --system`.
A running browser keeps the old version until it restarts: `sudo omctl host browser restart apply`;
`host browser status` says so (attention) and `doctor` shows `browser-running-version` once the controller
reports another version than the installed one.

A release can restart a quiet browser controller while Chromium and the display keep running. For other
browser units that loaded changed code, the plan and report name the affected units and give the restart
command. Only running units are restarted. When Chromium itself restarts, it closes over its pipe and
saves the session.
Chromium writes the version it last ran into the profile's `Last Version`; a Chromium older than that
is refused (exit 14), because a downgraded browser can damage the profile. The first start after an
upgrade takes a local [upgrade rollback copy](#upgrade-rollback-copy) before Chromium migrates the profile.

A release installs the automation engine's dependencies when its lock changed: a clean install of
`kit/browser/engine/package-lock.json`, as the owner, without install scripts or development
dependencies, into `~/.npm-global/ce-browser-engine/<lock digest>` (outside every folder a worker can
write), with `current` pointing at it and the previous tree kept. The lock is checked first (every
record a registry tarball with a sha512 integrity), and every top-level package must install at its
locked version. A failure is a warning in the release report: the engine's code is the new release's, its
dependencies stay the previous ones, and the engine refuses to start (the controller shows a failed engine;
the journal names both versions) while they are not the versions its package.json names. Rerun
`sudo omctl host update apply`.

The engine's mocked suite (`node --test kit/browser/engine/test`, a fake browser behind the real engine) runs
in the gate through `tests/test_browser_engine_suite.py` when the engine's dependencies are installed
(`CE_BROWSER_ENGINE_MODULES`, or `~/.npm-global/ce-browser-engine/current/node_modules` at the locked
versions) and is skipped with the reason otherwise. `CE_BROWSER_ENGINE_REQUIRED=1` turns that skip into a failure.

## Network calls Chromium makes on its own

During qualification, with no sign-in, Chromium itself contacted `update.googleapis.com`,
`edgedl.me.gvt1.com`, `android.clients.google.com` (GCM), `accounts.google.com`,
`content-autofill.googleapis.com`, `optimizationguide-pa.googleapis.com` and `clients2.google.com`.
OS sets no policy against them yet.

## Limits

- Sites cannot tell an agent-driven session from the owner's. OM Browser reports `navigator.webdriver` false
  while agents drive it over CDP (`--disable-blink-features=AutomationControlled`, the owner's choice, so that
  Google lets the owner sign in). A site's own automation checks then see an ordinary browser, for every account
  in the profile. A site that detects CDP by other means may still refuse; OS does not hide those.
- Desktop input reaches the browser's own window. The policy permits only checked staging copies for file pages and blocks `chrome://inspect` and
  `chrome://extensions` there, so no one loads an unpacked extension or changes an
  extension's file access from the desktop; the owner manages extensions through `browser_extension` too. Other
  `chrome://` pages (`chrome://history`) stay reachable from the desktop.
- DevTools stays available in OM Browser, the owner's decision, and desktop input reaches it. That is the
  unrestricted desktop access PES R13 names: an agent with desktop input can run code in any page through the
  console, and a DevTools Workspace opens any folder the browser unit can read (`~/dev`, `~/worktrees`,
  `~/Downloads/ce-browser` and the profile, whose Local Storage and IndexedDB are plaintext). OM Browser's policy
  blocks the OS extension's pages and the worker list, so DevTools cannot run code in the OS worker. DevTools on a tab
  still reaches that tab's page and the OS content script's world in it: code there, a logpoint while DevTools stays
  open on the tab, or the Network panel sees what that tab submits; its Application panel reads the extension's
  session storage (offer ids, origins, usernames, deadlines; never a password) and can stop or start its worker.
- Code an agent already put in a page (`browser_evaluate`, raw CDP, DevTools, an extension it loaded) sees what
  is filled or typed there later, including the panel's fill. Resume keeps the owner's typed fields as they are,
  and agents can read them after hand-back. Masking changes only the text the engine writes to agents, never
  the page's values or copies its scripts kept.
- Masking covers browser-filled values of four characters or more in engine text output and the text files the
  engine writes to its own output folder.
  Values shorter than four characters are not masked: replacing those strings would mangle unrelated output.
  Owner-typed values are not masked. Screenshots (page and desktop pixels), PDF and screenshot binary files
  (`browser_pdf_save`, `browser_take_screenshot`), desktop window titles (`browser_desktop` windows) and the desktop
  clipboard (`clipboard_get`) are not masked. A page can reflect a filled value into any of these. A file an agent
  asks a tool to write must be a new direct child of its private session output folder; outside paths,
  subdirectories, existing files and links are refused. Supported text formats in that folder are scrubbed. The engine keeps the values it masks only in its own
  memory, so masking ends for tabs that stay open when the engine restarts (an owner takeover that ends running
  input, a fill that got no answer, a crash). Only the four listed forms are matched: another encoding of a filled
  value (base64, as in an HTTP Basic `Authorization` header a page script builds; `\uXXXX`-escaped JSON; a hash), a
  value cut in the middle of a truncated body, and files Chromium writes itself (a download's contents) are not
  masked. These tools
  remain available under the ordinary control rules; masking is accident protection for transcripts and provider
  logs, not a boundary against agents reading passwords.
- Code running in the OS content script of a tab (through that tab's DevTools) can propose a save offer with any
  password for that frame; nothing is saved unless the owner saves it in the panel, which shows its site, username
  and time.
- Without the back-forward cache, a page may still restore a text field's value on Back (a password shown as text,
  a typed code); Back loads a new document. The engine's masking of a filled value continues until its tab closes.
- An extension an agent loaded before a fill keeps running through it: its service worker and the content scripts
  it injected see what the tab shows, the filled password included, and its existing code can still be set off (a
  page open in a tab, history or reload into one, a site messaging it). Agents can load or reload their extensions,
  use their actions and logs, and open their own extension pages after a fill. Owner control and Stop agents still
  apply; the extension's existing code keeps running while the owner holds control.
- A page's own script can still put a filled value into the address: its `form.submit()` of a GET form fires no
  submit event, so OS's guard does not see it, and a script can build the URL from the field.
- A command the browser engine had already sent before it was ended is the browser's: ending the engine stops what it
  had not sent yet (a fill waiting behind a page's alert has not).
- An unpacked extension an agent loads gets the full extension APIs on http and https: cookies, webRequest, and
  content scripts on every site, the viewer's typing included. It never reaches local files: OS refuses
  (`extension_file_access`) a manifest with a `file:` pattern or `<all_urls>` in `host_permissions`,
  `optional_host_permissions`, `permissions`, `optional_permissions` or a content script's `matches`, or with the
  `downloads` or `debugger` permission (each reads a local file); `*://*/*` is http and https. The browser loads a
  checked copy of the folder that only OS writes (`~/Downloads/ce-browser/.ce-extensions/`), without links, special
  files and key, credential or environment files (the answer names them, `left_out`): load or reload the extension
  with `browser_extension` to take changes; its own reload reloads the copy. A keyless extension's id is that of its
  copy; the OS id is undone at once if a load still takes it.
- The units' sandbox settings are reviewed but not yet proven under systemd on dev: chrome://sandbox,
  the key store histograms and the slice limits are checked after installation (the release's
  acceptance), not by the mocked tests.
- The owner's account can read the profile and stop the browser (above); the group protects the
  sockets, not the files.
- `chrome://flags` entries in the profile become switches at start.
- One profile, one browser, one client on the socket: parallel automation goes through the
  controller's own scheduling, never a second CDP client.
- The controller coordinates cooperating clients; it is not isolation against code running as the
  owner. Such code can read the profile on disk (Local Storage, IndexedDB and history are not
  encrypted), signal the browser, or speak MCP for itself from an owner context. The lease, the
  epoch and the refusals keep honest agents from colliding and from acting on stale views.
- Raw CDP and `browser_evaluate` can still read what a page holds (non-HttpOnly cookies, storage): the
  read/export tools also expose cookies and storage intentionally. Values never belong in argv, logs or evidence.
- Typed desktop text reaches the page as key events and shows in the viewer; the display's clipboard
  may be shared with the owner's device by the viewer.
- Login outcomes are judged from page signals (error indicators, sign-out controls, CAPTCHA and passkey
  wording, all booleans and counts) and whether the login document was left. A site that hides its errors
  in images, or keeps a login field after signing in, gets `unknown` or `failure`, never a false
  `success`. A site that never shows a code field to the engine cannot be answered.
- `page.submit` in a background tab uses the form's submit button, a synthetic click; a site that ignores
  untrusted clicks needs its tab in front.
- The controller's unit settings are reviewed, not yet proven under systemd on dev (no
  `ProtectProc=invisible`, `PrivateNetwork=yes`, the X socket bind); the engine-backed tests ran the
  real engine and Chromium in a scratch folder, not under the units.
