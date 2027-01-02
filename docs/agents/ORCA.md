# Orca on the development host

Orca ([stablyai/orca](https://github.com/stablyai/orca)) is the multi-agent coding server. On dev it
runs headless as `orca-serve.service` and owns the repositories, worktrees, terminals, agents and
provider accounts. Registered workstations and the phone connect as clients: this is
Orca's **remote server mode**, not a second Orca on your workstation reaching dev over SSH. Never add `ce-edge`
as an Orca SSH host; its relay needs Node and build tools, which do not belong on edge.

The kit pins Orca **v1.4.324** and its AppImage byte count and SHA-256 in
`kit/templates/toolchain.json`. Fresh installs try the GitHub release first, then the
[vendor download](https://downloads.orca.dev/latest/orca-linux.AppImage) when GitHub is unavailable.
The AppImage must match all three pinned values.

## Set it up on a fresh machine

Foundation installed Orca. As part of [REBUILD.md](../build/REBUILD.md), with the projects already cloned:

1. `sudo omctl host orca start apply` starts the service.
2. [Pair each workstation](#pair-workstations), then [pair phone](#pair-phone).
3. `omctl host orca repos apply` adds every cloned project to Orca with its `~/worktrees` base.
4. `omctl host orca skills apply` installs the [skills](#skills) on the server.
5. `sudo omctl projects orca-default /home/j3w1/worktrees` checks Orca's own default worktree folder
   ([why](#where-worktrees-go)). If it differs, the command fails and names the step in Orca Settings.
6. [Check](#check-it) that a worktree made in Orca lands under `~/worktrees`.

## Start, stop and check

```bash
sudo omctl host orca status            # service, settings, readiness, pending activation, OS's hold
sudo omctl host orca start apply
sudo omctl host orca stop apply        # asks DRAINED (agents survive once running under KillMode=process)
sudo omctl host orca restart apply     # asks DRAINED
sudo omctl host orca reconcile apply   # rewrite generated settings while stopped, or retire a proved-stale marker while running
```

- The service uses one fixed profile, a virtual display, the tailnet address, TCP port 6768 and
  software rendering. It can run headlessly without a GPU. The kit's firewall controls who can reach it.
- Start waits for Orca's own ready message from **this** run and checks the effective trusted-owner
  policy. An unknown extra setting fails it.
- `/opt/orca` belongs to root. Never run Orca as root; owner authority is exercised through sudo.
- Stop, restart, activation and mobile pairing must run from a separate owner administration
  shell outside Orca. They refuse an Orca caller, because stopping its service would kill the
  command before it can verify the replacement invocation. OS's governed maintenance runs
  outside Orca and keeps its existing drain gate.
- A DRAINED stop or restart of a running Orca (these commands, `update`, `update-recover`,
  `host update --orca|--all`) and a `dev.orca.maintain` restart or update now record an
  [Orca window](../run/ADMIN.md#orca-windows): right after DRAINED and immediately before the stop, OS reads
  Orca's runtime id and every live terminal handle, then records when the stop completed and, once
  known, the next runtime. Pod uses it to let open objectives continue after the restart without an
  owner question. A failed read never blocks the stop; that window just cannot be used.

## Check panes before maintenance

Before opening a [restart window](../run/MAINTAIN.md#restart-window-plan), the os
lead chooses a unique window name and runs `omctl tasks start-ready --freeze-window window-a`.
Replace `window-a` in each command. Use up to 48 lowercase letters, digits, hyphens or
underscores, starting with a letter or digit.

The freeze pauses Watch's ready-issue starts and stopped-coordinator restarts. The monitor
can still resume a coordinator after a quota limit or content refusal. Manual recovery
remains available, though the start lock is busy while the lead sends notices.
The command prints the snapshot path. It records the boot ID, coordinator Runs, local panes
and live workers before sending a freeze notice to each coordinator by Run address.

Check the recorded receipts against the Runs. An unconfirmed delivery leaves Watch frozen.
Check the affected Run before resending anything. To repeat the entire freeze, first abort
the window, release it by name and choose a new name. Watch can start work again between
release and the new freeze. The previous snapshot stays on disk.

Confirm work has stopped. A pane prepared before the freeze can appear after the snapshot
even if Watch blocks its prompt. Repeat the seat report and preflight below before each
stop and resolve any changes before continuing.

During that freeze, the same lead can run `omctl tasks start-ready --cleanup-window window-a`
to **record blockers only**. Each completed check saves a separate private report beside
the original snapshot and prints its path. The report lists disconnected or orphaned panes and
worker dispatches whose terminal handles are absent from the same runtime's complete local
listing. It excludes workers known to run on another host.
The command leaves the freeze in place. It never opens or closes a pane or changes a worker.

On a nonzero exit, inspect the listed blockers or the reason the check could not finish.
An absent handle does not prove a worker exited. A single visible pane does not prove it
is the only saved pane in its tab. Even an empty report cannot authorize a stop or replace
the Director's fresh census.

After recovery checks, the lead runs `omctl tasks start-ready --release-window window-a`
with the same name. This releases only that window's freeze. The lead must separately
notify coordinators that they can resume. Neither command authorizes an Orca stop.

The Director can request `dev.orca.status` with empty arguments for a read-only preflight.
Use the full `data.inventory` result. The summary shows only a few examples.
Read `busy` and `unknown` for blockers and `active_dispatches` for every active dispatch ID
and terminal handle, including workers whose panes were absent from a complete listing.
Status lists disconnected and orphaned panes without opening them. If `complete` is false,
resolve the missing evidence before relying on the list. A missing handle alone cannot
prove a worker has exited. This check neither closes tabs nor replaces the fresh stop census.

## Restore agent sessions after maintenance

An authorized restart or update records a sealed maintenance window. A stop-only action leaves
the window pending. A later verified start records readiness. Multi-stop updates wait for the
final accepted runtime, including a positively accepted rollback.

Every live stop captures a private root-owned manifest under
`/var/lib/om/admin/orca-resume/` before the fixed unit command. Captured terminal handles
default to held for manual recovery. Most seats come back from their own records, by one service that
runs once for every start of Orca. [Orca restart and reboot recovery](ROLES.md#orca-restart-and-reboot-recovery)
says in which order, what it proves first and what it never closes.

`sudo omctl host orca resume-owed apply` records readiness, checks for outstanding entries in the sealed
maintenance manifests and brings owed seats back now.
Once readiness is recorded, captured entries marked `held` and `manual_resume` stay readable in
`/var/lib/om/admin/orca-resume/WINDOW.json` as manual holds rather than unfinished automated
settlement. When only manual holds remain, the command exits 0, names those held entries and
points to [manual seat recovery](ROLES.md#orca-restart-and-reboot-recovery) (starting with
`sudo omctl tasks roles report --json`) without printing a
generic-agent role command or suggesting a retry. Pending readiness, capture errors, missing or
mismatched window manifests, unreadable records and genuinely owed entries still fail the command.
Pod owns worker and reviewer retry (`pod dispatch --retry ASSIGNMENT`).

Updates prepare and verify the generated service policy before the first stop, while the admitted
caller is still live. An unattended run refuses hand-edited policy before stopping and never waits
for REPLACE. Forward and prior-release starts only read and verify the prepared unit and drop-ins.
A mismatch enters guarded rollback or leaves an explicit hold. A missing required capture companion
refuses the stop. A process census that cannot prove the unit is empty cannot authorize a no-live
skip. Failed final checks keep the operation failed and its automations paused until a freshly
authorized resume.

### Late recovery siblings

The existing work-monitor upkeep keeps inspecting recorded live Director, lead and open Pod coordinator
worktrees after recovery; Orca can restore an old pane much later. The recorded role binding or the open
objective's native Run receiver wins. A coordinator twin is reported once to its repository lead; a lead
twin or a taken lead Run goes to the verified Director. Reports name the Run holder, handles, process IDs
and sessions. OS never closes a live twin automatically or sends the report to the taken Run.
If the Director's own Run is taken or unbound, the exact binding/process report stays in the monitor
readback with an explicit gap; no message is addressed to that Run.

An extra tab is eligible for exact-pane `orca terminal close` when it has one pane, its tab and pane have
the default role title or `Terminal`, and two consecutive upkeep passes prove the same live winner/provider
and the same lone login shell, with no children or jobs. At least four minutes separate the two observations.
A stale agent label can remain on a bare shell.
Custom pane titles and splits hold the tab. The sibling pass runs on each monitor sweep for the first
ten minutes after boot and while a first observation awaits confirmation. Otherwise it follows the
ten-minute work-upkeep interval. A failed project discovery is named in the report and other projects
continue. Native worker history excludes dispatched terminals and scopes a malformed row to its verified
worktree when possible. A finished dispatch with an explicitly absent terminal resource needs no exclusion.
Any unreadable owner process environment, missing identity, changed receiver or incomplete inventory refuses
closure when it cannot be scoped. The final fresh checks and native close
are separate operations, with a residual race; no atomic close-if-shell contract is claimed. An uncertain
close keeps its intent/readback requirement and is never blindly replayed. If the final authority check
refuses before the close call, the receipt records that it was never attempted and fresh observations can retry.

Upkeep reports only the count of unmatched public status pane keys; it reads no Orca database. Orca 1.4.261
has desktop status-drop IPC APIs but no supported headless persisted-status prune contract. The sibling
pass reports numbered title gaps and performs no title writes. Outer titles can be set through
`orca terminal rename`; headless `orca terminal set-pane-title` requires a desktop. Existing record
presentation remains separate; this pass preserves custom names and meaningful Pod suffixes.
The Orca 1.4.261 source paths were `src/main/runtime/terminal/title/runtime-terminal-names.ts` and
`src/preload/api/agent-status/agent-status-api.ts`. [Orca #43270](https://github.com/stablyai/orca/issues/43270)
is closed; its headless gaps are followed in
[Orca #56849](https://github.com/stablyai/orca/issues/56849). Live acceptance requires its own check.

### Coordinator wakes and seat reporting

A coordinator returning to an open Pod objective checks the receiving pane against the current Run
owner once per wake or return, as described in the coordinator Standing Orders. A different
holder or unclear identity puts that turn on **Wake hold**. The coordinator mails its lead once, shows the reason and
observed identities in its own pane and ends the turn before any Pod mutation. An explicitly
authorized `pod resume` is how a coordinator takes over. The wake hold is a coordinator workflow.
Enforcement inside Pod's objective locks is tracked separately in [Pod #387 (Run owner enforcement)](https://github.com/j3w1/pod/issues/387).

The [read-only seat report](../run/ADMIN.md#manual-role-recovery) calls a pane `TWIN` when live coordinator
launch receipts prove both that pane and the current Run holder in the exact registered Pod
worktree. The report joins the Pod objective and same-runtime Orca inventories of worktrees,
terminals and workers. It shows the owner and twin handles, pane keys and incarnations. A title or
worktree path alone cannot prove a role. Orca can restore a provider session with a new handle,
pane or incarnation, and the original launch receipt is bound to the old identity and process.
A restore without matching live proof stays `UNKNOWN`. The report only reads, and the wake check
runs on events in the existing coordinator workflow.

For a one-shot timed, CI-run, or helper-Dispatch end wake without polling in an agent turn, an agent with its
own bound Orca Run runs `omctl tasks wake --at TIME`, `omctl tasks wake --ci-run ID`, or `omctl tasks wake --dispatch DISPATCH_ID` (see
[Watch](../run/ADMIN.md#monitoring-and-reports)). Admission verifies the native Orca peer, live local
pane, bound Run and (for `--ci-run`) registered repository under the caller's admission budget and
peer-liveness fence (including the store lock and pre-replace write check), and records the waiting
row in `watch.json`. When the time arrives or the GitHub Actions run completes with any conclusion
(success or otherwise), Watch sends one direct Orca orchestration mail (`orca orchestration send
--to run:<RUN> --from service:om --retry-request <id>`) to the asking seat's own Run (pre-update
`service:ce-dev` mails stay readable). For a CI
completion wake, transient Orca outages and receiptless replies retry under the same retry id within
Watch's bounded sweeps. A nonempty mailbox message id or exact `request-show` readback confirms
delivery and marks the attempt `fired`. If Watch drops the wake while delivery remains uncertain,
including after an `absent` readback, asking again for the same attempt returns `dropped` without
sending another message. Orca wakes the receiving Run from its mailbox.

For os, the lead wake shows open Run asks.
Reply with `orca orchestration reply --id ASK` so the direct reply is linked and addressed to the
asker's Run. A reply starting with `Held:` leaves the ask visible until the lead or Director replies
again with the answer. Read the complete output of an ordinary `orca orchestration check`. For a long
batch, save it to a file and read the whole file. A preview leaves the batch unread.

Who wants an answer sends `--type question`; mail of any other type is never counted as an ask.
When Watch relays an overdue ask, the Director answers within standing rules or recorded decisions,
replies to the original ask, and informs the lead. A new decision goes to j3w1 by card.

## Trusted-owner execution

The generated `/etc/systemd/system/orca-serve.service` runs as `j3w1`, with the owner's ordinary
sudo, HOME, tools, SSH and user-system access. It retains firewall admission, `om-workloads.slice`,
and its restart and kill settings. The three legacy restriction drop-ins are removed on staging,
with rollback copies; an unfamiliar edited file needs the owner's `REPLACE` decision. Unrelated
drop-ins are retained; effective restrictions are checked rather than removed blindly. The binary
updater still requires its exact reviewed policy snapshot, including known drop-in paths.

Orca coordinators, workers and reviewers share owner authority. Use registered projects and
worktrees by convention. `omctl agents run apply` remains the separately built, one-project
confined mode ([PROJECTS.md](../run/PROJECTS.md#working-modes), [SECURITY.md](../secure/SECURITY.md)). Registering a
project no longer rewrites Orca policy or requires a restart.

When new settings are written while Orca runs, `host orca status`, `host check` and the console
report a pending activation. Apply them when nothing is running:

```bash
sudo omctl host orca stage apply       # write and check new settings, no restart
sudo omctl host orca activate apply    # restart onto them; does nothing if nothing waits
```

Any start, restart or pairing restart also loads them, OS's `dev.orca.maintain` restart
included. See [MAINTAIN.md](../run/MAINTAIN.md#activate-new-orca-settings). If a leftover marker is
proved stale (service active, verified server process with error-free `NNP=0` context bound to the
same non-empty `InvocationID` as `policy_state` `CURRENT` for that exact marker generation, and
immutable unit/drop-in policy with exact loaded drop-ins), `omctl host orca update` plans
read-only and managed updates, `sudo omctl host update apply --orca` (skipping a separate
activation restart) or `sudo omctl host orca reconcile apply` retire it under the Orca management
lock with a journal entry, without `DRAINED` or interrupting Orca. Pending, unknown, unreadable,
mismatched, inactive and unverified markers still refuse.

### Codex copy and export

In Orca terminals the installed `codex` clipboard adapter hides the server's display variables for
interactive TUI commands, so Codex copies
through the terminal's OSC 52 bridge to the viewer's clipboard instead of a virtual server one.

- `/copy` opens a picker: choose **Whole response**. `/export` offers the clipboard or **Save to
  file**; when the owner asks for an export, save large transcripts to an archive path.
- OSC 52 has no acknowledgement, so **Copy unconfirmed** can appear when it worked. Paste on the
  viewer to check.
- The originals stay in `OM_CODEX_SERVER_DISPLAY` and `OM_CODEX_SERVER_WAYLAND_DISPLAY` for a tool
  that needs the virtual display. Children, hooks, MCP servers and a Codex daemon started from a
  masked session inherit the mask; a daemon already running keeps its own environment.
- Running Codex sessions keep their old environment: exit and resume them.

<a id="pair-laptop-1"></a>

## Pair workstations

Repeat these steps for each registered workstation. Establish its separate SSH
client/server access using [the workstation SSH workflow](../run/SSH.md#workstation-ssh-client-any-registered-workstation),
retaining existing keys and aliases. SSH success does not prove Orca pairing. Pair each workstation
to the **running dev service** with its own desktop grant; leave other grants and running work intact.
In each remote Orca terminal, `hostname` must print the configured `machine_name`; local Windows terminals
must print that workstation's actual hostname. Because `orca-serve.service` loads
`/etc/om/environment` (`PATH` includes `~/.local/bin`), remote server mode on registered
workstations automatically discovers `agy` installed on the development host without a
Windows-local install or extra service configuration. Verify local and remote Codex/Claude/Antigravity readiness separately with each tool's native
version/login readback, without copying provider state or starting a second server on dev.
Record missing local/remote proof explicitly; mocked SSH tests do not establish any of it.


```bash
omctl host orca pair desktop
```

1. On your workstation, keep Tailscale connected.
2. In Orca, open **Settings → Remote Orca Servers → Add Server**, name it after the configured `machine_name`, paste the
   link and connect.
3. Choose **Advanced → Active Server**, then the configured machine.
4. In a remote terminal, check that `hostname` prints the configured `machine_name`.

The link is shown in full because a shortened one cannot pair. Never copy it into a repository or
report; revoke old grants with Orca's own revocation.

## Pair phone

From j3w1's own terminal on dev (outside Orca, without sudo):

```bash
omctl host orca pair --mobile
```

Keep phone on the tailnet, open Orca Mobile, choose **Pair** and scan Orca's QR in the
terminal. The command reads dev's Tailscale IPv4 address with `tailscale ip -4`, the same
source the service launcher uses, and passes it to Orca's native `--address` option.
If that address is unavailable, it refuses before creating an offer. The command uses
the running service: no restart, mode switch,
`DRAINED` or `pair-complete` is needed. It returns after displaying the offer; it does not
wait for or claim a successful pairing. Check the connection in Orca Mobile.

An unused offer expires after **10 minutes**, as described in
[Orca's pairing documentation](https://orca.dev/docs/mobile#pairing). Run the command again
if needed. Only the QR is displayed; the plaintext pairing link is never printed or saved
by this form. Redirected output and agent/service contexts are refused.

The restart-based mobile-mode workflow remains available. It restarts the service, so drain first:

1. `sudo omctl host orca pair mobile apply` (asks `DRAINED`).
2. On phone, join the tailnet, open Orca Mobile, choose **Pair** and paste the link.
3. `sudo omctl host orca pair-complete apply` returns the service to normal mode.
4. Reconnect all paired clients.

Mobile mode reuses the same service, profile and owner authority. Never run two Orca processes on one
profile.

## Skills

```bash
omctl host orca skills             # dry run: which skills, for which detected agents
omctl host orca skills apply       # as j3w1, never as root
orca-ide skills installed --json
```

It installs **`orca-cli`** and **`orchestration`** for the agents Orca detects. Check on the server:
a skills screen on your workstation does not prove a server-side agent has them. For an agent Orca does not
detect, use the CLI's explicit target option rather than inventing a name. `computer-use` needs a
desktop, so it belongs on your workstation, never on the server.

## Tools inside Orca

Orca uses the owner's installed tools and their supported update mechanisms. HOME remains real;
OS's intended `CODEX_HOME=~/.local/state/codex` and `CLAUDE_CONFIG_DIR=~/.local/state/claude` are
unchanged, as are Orca's native managed-account selections. No provider cache or login is moved.
Version commands report the tool actually invoked. Running sessions can retain an older binary or
environment until resumed; new sessions resolve the current owner launcher.

OS prepends `/usr/local/lib/om/orca-terminal` on Orca's service and terminal PATH for its
small command adapters: `codex` (clipboard routing), `adb` (directing Android work to Phone),
and the `git` and `gh` [public write guards](../secure/SECURITY.md#the-administrator)
(Git also refuses empty `orca/` push refspecs. Orca 1.4.322 itself refuses
empty and unknown orchestration addresses). Seat launches and Orca also export `BASH_ENV=/usr/local/lib/om/templates/orca-bash-env.sh`
so non-login `bash -c` shells (such as Antigravity `run_command`, Codex, and Claude) keep `/usr/local/lib/om/orca-terminal`
ahead of system binaries on `PATH`. Bash skips `BASH_ENV` when its input is a socket and `SHLVL` is
unset or 0, so seat launches set `SHLVL` to at least 1. A running seat keeps its old `PATH` until it is launched again. Any pre-existing
`BASH_ENV` is saved in `OM_SEND_GUARD_ORIG_BASH_ENV`, expanded with quote-safe leading `~`/`~/` and `$VAR`/`${VAR}` expansion (no
`eval` or command substitution), and sourced with native Bash `BASH_ENV` semantics (inheriting stdout/stderr, ignoring non-zero
command/return status so managed seats still apply the wrapper afterward, and honoring explicit `exit N`). Each adapter resolves the current owner tool each time.
For public writes the GitHub adapter pins inspected file and stdin content in memory.
Adapters never write an owner
launcher. Orca's native Codex shell function calls `command codex` after its launch preflight and
`--no-daemon` handling, so an OS shell function would be bypassed. The installed adapter preserves
that native integration. Orca's own native CLI remains in its config's `cli/bin`; owner PATH
outside Orca is unchanged. There is no copied tool set or refresh lifecycle.

The former runtime launcher directory is left in place for existing sessions and diagnosis;
staging removes its bind and no longer builds or refreshes its contents.

## Sidebar

1. Use [`omctl tasks add`](../run/PROJECTS.md#tasks-and-worktrees) for project tasks. OS names them and verifies the target project's lead as the default parent. The project's verified lead can override it.
2. Tree: ★ Director → ◆ Lead → task → child task. Analysts → Lab → task.
3. A lead row is named `◆ Lead · <repo>` and sits under ★ Director. Its repository chip uses the row's own Orca repository registration. A task is named `Short job #N`.
4. Tabs use `<Role> │ model/effort[ │ job ≤34]`. Leads use `Lead │ <repo> · model/effort`. Pod names worker tabs.
5. Run `omctl projects check` after installing on dev. Review the sidebar findings for parent, lead name, and repository chip mismatches.

The check prints Orca commands to fix a lead's name or parent when the target is unambiguous.
Apply a parent correction explicitly after reviewing it. For a chip mismatch, inspect the repository
registration with the command shown. If the registration is correct and the client shows a different
chip, record the Orca client version and the affected rows on the affected workstation for the Orca renderer.


| Orca project | Icon | Workspace | Folder |
|---|---|---|---|
| Analysts | lightbulb (`💡`) | Lab (each Analyst below it) | `~/.local/share/ce-dev-analysts` |

`omctl projects check` is the single Sidebar check (reading real tab titles from Orca's `visualLayouts`), reporting placement, raw worktree names, and live tab titles that break rule 4. It runs only when called; Watch sends no mail about it.
Use `sudo omctl tasks roles lead PROJECT reconcile apply` to retry a missing lead parent once Orca lists the Director. Lead start, recovery and reconcile apply the lead name and normalize legacy lead titles. The next monitoring sweep also checks for missing links after a mass bring-back and repairs a task only when its start-ready receipt identifies the exact live coordinator. A parentless task with ambiguous creation intent is reported for inspection.
The same sweep keeps the os lead first under the Director. It changes only that lead's own place, also after another lead was moved above it by hand.
When a registered project has its own registered, protected `director` worktree, its lead sits under that Director instead of ★ Director; roles, mail routes and rights stay unchanged.

**Comments and Lab hover notes:** Role seats' comments are OS-managed (`om_orca_names.apply`); Lab rows' comments are the Analyst's. Each Lab row keeps its task-slug name (no renames/title writes), shows helper tabs only while running, sets its hover note on each stage change through Shipped (`orca worktree set --worktree <selector> --comment "<square> <stage> · <what it waits on>"`), and closes with its workspace and Run ([Analyst guide](/usr/local/lib/om/templates/roles/analyst.md#stages-and-triage)).

### Tab names

Coordinators do not rename worker tabs. Leads and coordinators name and place worktrees and tabs at creation (`omctl tasks add`, `om-coordinator-launch`, `pod dispatch`, or `orca orchestration worker-start --task-title ... --worktree new-child`); OS runs no background tab renamer. The coordinator launcher names only the new pane it opens; it never renames an existing calling pane. An approved coordinator exception adds a trailing `│ ⚑ <short card ID>` segment. Keep square brackets, assignment IDs, profile words and stable dispatch markers in records.

On the OM refresh after a coordinator opens or resumes a Pod issue, the coordinator tab and Agent Map
show the issue in the job segment. When several open objectives belong to the same coordinator, the most
recent binding or resume supplies the issue and `+N` counts the other objectives. The job segment is at most
34 characters.

Use short model names `opus`, `sonnet`, `neon`, `helium`, `sol`, `astra` and efforts `low`, `med`, `high`, `xhigh`.

Roles are Builder, Builder (deep), Builder (UI), Reviewer (fast), Reviewer (deep), Scout, Scout (deep), Analyst, Designer, Challenger, Coordinator, Lead and Director. Tabs read `ROLE │ model/effort │ job`. The role describes what the seat does. The launcher's explicit `--tab-role Designer` or `--tab-role Challenger` takes precedence over the OS default role mapping below.

- `build-fast` → Builder
- `build-deep` → Builder (deep)
- `ui-light` → Builder (UI)
- `ui-design` → Builder (UI)
- `review-fast` → Reviewer (fast)
- `review-deep` → Reviewer (deep)
- `scout` → Scout
- `scout-fast` → Scout
- `scout-deep` → Scout (deep)
- `analyst` → Analyst
- `challenger` → Challenger
- `coordinator` → Coordinator
- `implement` → Builder
- `review` → Reviewer
- `investigate` → Scout

For dedicated workspaces, use `Coordinator │ neon/med`, `Lead │ pod · opus/med`, `Analyst │ opus/high`, `Director │ opus/med`. Pod may show `Designer │ opus/high` in the Analyst folder. Give `designer --title` a short design topic that omits the repository and workspace name. Shared-workspace titles include `Builder │ neon/med │ Isolate OM tests`, `Reviewer (deep) │ neon/high │ Check download staging` and `Builder (UI) │ opus/high │ Draft settings panel`.

## Where worktrees go

Projects live in `/home/j3w1/dev/REPO` and worktrees in `/home/j3w1/worktrees/REPO/TASK`; the
workspace convention remains the same under trusted-owner execution. Orca picks a worktree folder from, in order:

1. the repository's own worktree base;
2. a remote client's per-host setting;
3. the server profile's `workspaceDir`.

Upstream's default `workspaceDir` is `~/orca/workspaces`, outside OS's approved worktree layout.
Trusted-owner access does not make it an approved checkout root. `omctl host check` reports it as
`orca-workspace-writable`:

| Result | Meaning |
|---|---|
| `PASS` | The default folder is an approved worktree base |
| `INFO` | The default is outside the approved layout but empty, and every repository has its own base |
| `WARN` | A repository without its own base would fall back to the default outside the approved layout |
| `FAIL` | Content already sits outside the approved worktree layout |

### Workspace trust and blocked coordinator starts

For a Codex coordinator or lead, OS can pass a `projects` setting on the command line
for just the launch folder. This leaves the owner's and Orca's Codex files unchanged.
The existing rules for choosing a lead's provider still apply.

OS checks that the canonical checkout is registered, its Git origin matches the owner's
repository and GitHub still reports that owner and name. For a task folder, both Git
links must connect it to that checkout. OS leaves the trust decision to Codex if a check
fails, the settings are unreadable or the checkout or task has an explicit refusal in
either Codex home. Analysts and workers receive no Codex trust setting from this launcher.

When OS adds a repository to Orca, it uses the same ownership checks for Claude. It adds
only the exact registered checkout to Claude's existing project settings. An explicit
refusal stays in place. OS checks the file again just before replacing it, reads it back
two seconds later and retries at most once using the latest settings.

A running Claude can save the file at any time, even after verification, and the entry
can disappear. If the entry is missing, Claude asks once at the first start. A blocked
coordinator start alerts the lead. OS never answers the dialog.

Antigravity gets session settings for one verified folder only. A coordinator gets its task
worktree and an Analyst gets the Analysts folder. OS refuses Antigravity for leads because
it cannot enforce their tool restrictions. Orca starts workers and handles their trust.

When Orca reports a dialog during a fresh issue start on any of the three programs, OS
leaves the tab open without typing and sends the lead a handoff with the tab and reason.
Ask the owner to review the question there. If delivery cannot be confirmed, the launcher
reports that the caller needs to notify the lead.

### Give one repository its own worktree base

`omctl host orca repos apply` sets `~/worktrees` for every cloned project. For one repository
added by hand (`orca repo add --path …` sets no base), use Orca's own command:

```bash
orca project setups --json                     # find the repository's setup id
orca project setup-update --setup SETUP_ID --worktree-base-path /home/j3w1/worktrees
```

### Check the server's own default: `omctl projects orca-default`

```bash
sudo omctl projects orca-default /home/j3w1/worktrees
```

It reads the setting from the database Orca uses, `profile-state.db`; the `orca-data.json` beside it is an
old copy. It changes nothing. When Orca uses another folder, or the database cannot be read, it fails and says so.
The profile is the active one in `orca-profile-index.json`; use `--profile` if that is unclear.

To change the default, open Orca Settings on a paired device and choose this server under **Host** at the top.
Then set **General > Workspace folder > Workspace directory**. The **Apply to** list beside that field, shown for
your own computer, changes only that device's setting.

OS itself has no supported route to the server's default (read in Orca 1.4.321):

| Route | Why OS cannot set the server's `workspaceDir` |
| --- | --- |
| `orca` CLI | `orca agent-context --json` lists no settings command; `serve` has no worktree-folder option |
| Runtime RPC | `settings.update` refuses `workspaceDir` from the local CLI, agents and plugins: "Change the workspace folder from Orca Settings" |
| Browser client | Only a person can use it: it is a paired device that sends this setting to the server. It keeps only its own client settings in `localStorage` |
| Desktop settings on the server | They use an Electron `ipcMain` channel, which `orca serve` does not have |

Never edit Orca's profile files by hand.

### Check it

1. Create one throwaway worktree from Orca.
2. Check with `omctl tasks list REPO` and `omctl projects check --deep` that it landed under
   `/home/j3w1/worktrees`.
3. Remove it.

A folder outside the workspace convention needs review; never move someone's work merely to silence a check. To remove finished
work, see [project cleanup](../run/PROJECTS.md#clean-up-completed-project-work): the repository's lead does it by hand.

## Update Orca to the latest stable

A fresh install gets the pinned release. To move a running machine to the newest stable release:

```bash
omctl host orca update                         # read-only: installed, running, pinned, newest
sudo omctl host orca update apply              # asks DRAINED; from an owner shell
sudo omctl host orca update-recover apply      # only after an interrupted update
```

`sudo omctl host update apply --orca` runs the same update after a release
([MAINTAIN.md](../run/MAINTAIN.md#machine-maintenance)).

1. It refuses inside Orca or a worker, when the service is stopped or failing, when new settings wait
   for activation, or when the service settings were edited by hand.
2. It checks GitHub's latest stable release and verifies its size and SHA-256 before probing it in
   an isolated home and installing it beside existing releases. When GitHub is unavailable, it reads
   the vendor AppImage as data. Installation from that source requires the reviewed version, byte
   count and SHA-256. A different embedded version reports that a pin move is required. Governed
   maintenance uses one vendor transfer per operation, checks for cancellation during the transfer,
   compares the pin at each selection, and verifies the staged bytes before extraction. The verified
   AppImage stays in a root-owned temporary directory. The owner-run extractor can read and execute
   that file and writes its output to a separate owner-writable directory. Routine Orca status
   reads GitHub metadata only. HTTP 403 allows fallback only when GitHub reports an exhausted rate
   limit. HTTP 451 stops selection.
3. After `DRAINED` it backs up the profile and Orca's data, switches the release, rewrites the
   service settings and waits up to 60 seconds for this run's ready message, the command channel,
   the TCP 6768 listener, the trusted-owner checks and matching version markers.
4. A failure restores the previous release and profile. An Orca that does not stop within
   its 60 seconds, so that systemd ends it by force, counts as a failure too: the previous release starts again
   and, under `KillMode=process`, agents keep running. A profile path the failed run changed is
   kept, not deleted, under `~/.local/state/om/orca-update/<transaction>/`; one it left as
   backed up is kept nowhere, since there is nothing to keep. Nothing lands in your home folder. Journal and
   backups are under `/var/lib/om/orca-update/`, root-only. The release a rolled-back update
   promoted stays beside the others until the same version is tried again, which first sets it aside
   as `/opt/orca/releases/.<version>.rolled-back-<transaction>`.
5. An interrupted update blocks every other start of Orca until `update-recover apply` finishes.
   The updater's own starts (the new release, or the rollback) carry a root-owned start
   authorization for that transaction and boot, valid for 30 seconds and removed once Orca is
   accepted; Orca's start check, which runs in Orca's own process namespace and cannot see the
   updater, accepts only that.
6. A start that failed leaves `orca-serve` `failed` with nothing running. The updater's stop resets
   that state once no process is left, so a rollback or `update-recover apply` goes on. While an
   update is incomplete, `sudo omctl host update apply` still installs a release that leaves
   Orca's runtime policy as it is (it says recovery is owed); a release that changes that policy, or
   any maintenance, waits for the recovery. Through OM Hermes, "update Orca" recovers the
   interrupted update first: a stopped Orca has nothing busy in it, so nothing is waited for.
7. After an Orca update is accepted, the lead goes through
   #171 (Orca: what OS waits for, and what to check at every release) and
   starts every item the installed version covers.

Reconnecting every registered workstation and phone is not tested by the command; check it yourself. The kit's pin moves only
with a reviewed release. If GitHub metadata becomes unavailable after an upgrade, pin inspection
compares the vendor AppImage's version, size and SHA-256 to the root-owned receipt for the current
accepted install. An older receipt without those fields holds the vendor pin move.

### Screen contract and recovery confirmation

OS admits the screen and footer contracts of Orca **1.4.229, 1.4.230, 1.4.248, 1.4.251,
1.4.258, 1.4.261 and 1.4.263**. Codex footer proof requires one of these versions.
The 1.4.248 source comparison is pinned to
[`965978bc78bf03a6a43187c1ed28fcffe0e01bb5`](https://github.com/stablyai/orca/commit/965978bc78bf03a6a43187c1ed28fcffe0e01bb5);
1.4.251 ([`a162e08b29b2883b02d8a0dfcc99e26c80b2cfe7`](https://github.com/stablyai/orca/commit/a162e08b29b2883b02d8a0dfcc99e26c80b2cfe7))
changes only where those read, projection and composer-draft sources live.
The 1.4.263 fixture records Codex and Claude from an isolated headless runtime. The Claude pane
used an offline fixture key and exercised an empty bordered composer and native draft and row
metadata. For the first live update to 1.4.263, arrange an approved maintenance window with one
Claude role eligible for recovery and the remaining managed roles parked. Once the updated
runtime is ready, check that role's Claude account state, named composer and suggestion placeholder
before resuming the other roles. Record the results and any exact holds in
#485.

In the same window, verify that an idle Claude tab showing its background-session list reads as
idle. If Orca restores a coordinator tab, record whether OS continued it or the exact hold
reason. If Orca restores no coordinator tab, record that observation and repeat that check in a
window with a restored tab. When resuming the parked Codex leads, verify their readbacks settle
without `native_identity_unknown`.

### Orchestration records

Since Orca 1.4.248, every `orca orchestration` command prints a concise view by default, without
the record OS checks (a Run's `coordinator_handle`, a message's `from_handle`, the runtime
identity). OS passes `--full` on every orchestration command it runs and reads the full record;
the legacy retry without `--full` for Orca 1.4.230 and older is retired. An exact parse-time
refusal of `--full` on an orchestration command is classified as `orca_contract` with
`outage=True` so no reader treats it as "no Run", "terminal gone", or a final "mail not
delivered", and a missing field never counts as proof.

An Orca frame can omit a real draft from `tail` and put it in `draft`; a bare visible glyph alone
never proves empty. On Orca 1.4.324 with Claude Code, a live three-repeat verification on a fresh
helper terminal without `promptSuggestionEnabled: false` measured that Orca leaves `draft` unset
for grey `Try "…"` suggestions and `orca terminal send` submits without gluing the suggestion, but
both `orca terminal read --screen` and plain `orca terminal read` still return `❯ Try "…"` inside
`tail` (whereas really typed unsent text, with the cursor either at the end or moved to the start
via `Ctrl+A`, returns bare `❯` in `tail` and populates `draft`). Because `om_roles_thin.composer_gap`
requires a bare `❯` line in `tail`, grey suggestions still trigger `unsent_composer_text`, so the
per-invocation `promptSuggestionEnabled: false` setting (alongside removing
`CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION`) remains required on Claude seat launches. Before retrying
removal on a future Orca release, verify across repeats on a fresh helper terminal that: (1) both
`orca terminal read --screen` and plain `read` return bare `❯` in `tail` with `draft` unset while a
grey suggestion is visible, (2) `orca terminal send --enter --wait-submit` submits cleanly without
gluing or holding, and (3) really typed unsent text (cursor at end and at start) still reports in
`draft` so `composer_gap` holds on typed drafts.
The [Claude setting](https://code.claude.com/docs/en/settings-reference#promptsuggestionenabled) has a
session environment override; a rendered suggestion still holds regardless of requested settings.
For a visible ambiguous suggestion in an ordinary owner tab, inspect its draft in Orca, preserve
any typed text, and turn off Prompt suggestions in Claude's `/config` before recovery continues.

**Send guard and loop safety.** Loops building `orca orchestration send|reply` targets or `git push`
branch names must use arrays (or explicit per-field variables) and check for empty values before
sending; never rely on zsh word-splitting of a scalar string (such as `set -- $p`), which leaves
positional fields empty and expands to `--to run:` or `HEAD:orca/`. Orca 1.4.322 itself refuses
empty and unknown orchestration targets (`--to ""`, `--to run:`, unknown Runs/terminals, and `@`
group addresses), and OS's `git` send guard (`/usr/local/lib/om/orca-terminal/git`) refuses
`git push` refspecs whose target ends in `orca/`.

## Through OM Hermes

Requests such as “drain Orca” or “update Orca” use the
[role and decision contract](ROLES.md#who-acts). The existing `dev.orca.status` and
`dev.orca.maintain` operations are documented once in [ADMIN.md](../run/ADMIN.md#orca-maintenance),
including busy-work detection, background-job limits, notices, the final drain gate, rollback,
hold reporting and readback. The monitor never reopens maintenance holds automatically, even
after expiry, cancellation or a terminal outcome. It reports them in the existing owner notice
and needs-you inbox. Ask the Director to "resume Orca automations"; it submits the existing typed
resume request after fresh owner approval. The interactive commands above keep their own
confirmation words.

An unreadable maintenance-hold inventory is unknown, never "no hold". The status, owner notice
and needs-you row give the unreadable count and the existing readback command
`sudo omctl host orca status --json`; automations may still be paused. No unknown inventory
can authorize a release.

## Troubleshooting

- `omctl host context` in an Orca terminal must report `ORCA TRUSTED OWNER` with no-new-privileges
  clear; in a worker, the narrower worker.
- **Once Orca runs under `KillMode=process`, an Orca-only stop, restart or update keeps live agents running.**
  Before that first restart (while running under `KillMode=mixed`) and on any host reboot, every running
  process in Orca ends. Read the
  [maintenance manifest](#restore-agent-sessions-after-maintenance). Most seats come back by themselves
  ([which do not](../run/ADMIN.md#manual-role-recovery)).
  Pod owns worker and reviewer retry. Shell jobs do not resume after a reboot. Maintenance still waits for busy
  work it can see; a background job (`cmd &`) is not among it.
- **Keyring or message-bus warnings** are normal on a headless server. Trusted Orca can use the owner's system bus; independently confined units keep theirs hidden.
- **A missing hook, a read-only command folder or a wrong profile** needs that exact path or profile
  fixed, never deleted credentials.
- **Terminal history** lives under `~/.config/orca/terminal-history/`, which the service can write.
  Use task scratch and evidence paths for task output, and archive paths only for owner-requested
  exports, rather than OS's own state ([Owner defaults](ROLES.md#owner-defaults)).
- A failed main process, a missing ready message or the wrong active server is a failure, not a
  warning.

## Activate and roll back the trust migration

Installing this release stages policy and reports activation pending; it never restarts Orca.
Old descendants remain confined, and retain their agent access to the secrets broker and OM Browser
until restart. The Director schedules activation only after live work is drained. The owner uses
`sudo omctl host orca activate apply` (DRAINED), or asks Hermes for `dev.orca.maintain`.
After the replacement service starts, OS waits for readiness, verifies trusted-owner execution,
records the generation and clears the pending marker. It then cleans only the retired Orca devpts
source through the existing root helper: daemon-reload removed its old stop hook. No live PTY is
cleaned during staging, and confined workers retain their own PTY lifecycle. A failed trusted-runtime
check retains the pending marker. A failed legacy cleanup reports a separate warning and keeps its
state at `/run/om-owner-pts/orca-serve.service` for inspection; activation remains verified. Inspect
with `sudo ls -la /run/om-owner-pts/orca-serve.service` before rollback. A marker left by an interrupted
command does not prove the running invocation is still confined: status reads its NNP and generation.

After activation, a fresh terminal must prove `j3w1`, `sudo -n true`, controlled root write/read/remove
under `/var/lib/om-trust-probe`, an ordinary owner file read and an authorized
`ssh -o BatchMode=yes` connection without printing a key. A fresh `agents run` worker must still
prove confinement. Source fixtures and clean containers cannot replace that native evidence.

Rollback to the reviewed 4.6.5 release must stop trusted Orca **before** installing that release.
Its old staging check refuses a running NNP=0 process, so installing it while trusted Orca runs
cannot stage the confined policy. From an owner SSH shell outside Orca, drain all work, then:

```bash
sudo omctl host orca stop apply
sudo ls -la /run/om-owner-pts/orca-serve.service
git -C ~/dev/os status --short
git -C ~/dev/os switch --detach PREVIOUS_REVIEWED_FULL_COMMIT
sudo omctl host update apply --no-pull --commit PREVIOUS_REVIEWED_FULL_COMMIT
sudo omctl host orca start apply
git -C ~/dev/os switch main
```

Root installs only the commit the canonical checkout is at, so select the previous reviewed full
commit there first, as yourself, never with sudo. The checkout must be clean (`status --short`
prints nothing) and unused: no agent, Hermes task or terminal may be working in it. `--no-pull`
keeps the update from offering to fast-forward the checkout back to main. After the start, switch
the checkout back to main. That installs nothing; a later `host update apply` from main installs
the newer release again, so run one only when you mean to leave the rollback.

The inspection path must be absent before reinstalling. If legacy PTY state remains, keep Orca
stopped, inspect the retained record and mounts, then use the existing validated cleanup helper:

```bash
sudo /usr/bin/nsenter --mount=/proc/1/ns/mnt -- /usr/bin/python3 -I /usr/local/lib/om/bin/om-owner-pts cleanup orca-serve.service
```

Do not remove that state by hand or reinstall until cleanup succeeds and the path is absent.
Also inspect `~/.local/bin` before reinstalling: 4.6.5's launcher preparation refuses a symlink
whose resolved target is outside `/usr` and the owner's HOME. Preserve and resolve any such
owner-created launcher deliberately before starting the old service; never delete it to force
the check through. The stopped reinstall generates the confined policy without the old running
NNP check, and the final start loads it. Policy backups are under
`/var/lib/om/rollback/orca-*`; no owner tool or login state is moved or removed by migration.
