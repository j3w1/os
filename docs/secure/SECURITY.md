# Security rules

This kit serves one trusted owner account, `j3w1`. It keeps four kinds of authority apart, and
none of them implies another:

- **Local privilege**: whether a process can use `sudo`.
- **Where a process may write**: which folders are writable to it.
- **Remote administration**: which SSH keys reach which machine.
- **Cloud authority**: which provider API keys a process can read.

Do not collapse these into a single "sandboxed" label. A worker with no `sudo` can still delete a
cloud database if its API key allows it.

## Local roles

The working modes and what each may touch are in [PROJECTS.md](../run/PROJECTS.md#working-modes). The
security facts behind them ([OM Hermes](#om-hermes) has its own section):

- **Owner shell.** An SSH login as `j3w1` with deliberately approved passwordless `sudo` and its
  own SSH keys.
- **Orca terminals and agents.** Trusted-owner execution as `j3w1`, never root as the service
  identity. Coordinators, implementers and reviewers have working owner sudo, the real HOME, owner
  tools, SSH keys, user processes and D-Bus. The service retains firewall admission, the shared
  `om-workloads.slice`, restart and kill settings. Its former security, runtime and project
  restriction drop-ins are removed transactionally when policy is staged; existing descendants
  keep their inherited confinement until the scheduled restart.
  - `catatonit` remains a signal-forwarding subreaper, now in the host PID namespace, to retain
    orphan cleanup (stablyai/orca#28147). Orca no longer needs a private devpts instance: with owner
    authority it already reaches owner terminals. The `om-owner-pts` lifecycle stays on confined units.
- **Workers** from `omctl agents run apply`. Explicit confinement, independently built from
  Orca's unit: no-new-privileges, read-only system and home, hidden SSH and privileged bus, private
  processes and terminal, and writes to one project plus approved tool folders.
- Every confined owner profile clears its capability bounding and ambient sets explicitly, which
  also clears what it inherits from PID1: changing uid and setting NoNewPrivileges alone leaves the
  inheritable set.
- **The public `omctl agents admin` launcher is retired.** Use a trusted-owner Orca terminal
  instead. Internal `om-admin-*` units remain.
- **OS owner-level runs** (`owner.exec`) are the same kind of unit, `om-admin-HEX`, with
  the same label and the same `NOPASSWD: ALL`. Root admission starts them on a verified owner
  instruction, and the administrator's operation record, not the sessions file, records them
  ([the administrator](#the-governed-administrator)).

Orca's native CLI lives under its own `~/.config/orca/cli/bin`; it does not replace owner launchers.
One installed OS Codex clipboard adapter delegates dynamically to the owner's current command, without
copying it or moving login state ([ORCA.md](../agents/ORCA.md#codex-copy-and-export)). Other tools resolve the
owner's installed commands. This is not a hostile multi-tenant machine.

**Trusted-owner limits.** Orca agents can become root and change policy, credentials, other work and
local records. Root-owned configuration, journals and receipts are not tamper-proof against them;
independent recovery matters for host-wide disaster. Scope and real owner instructions still govern
what an agent may do. Browser, credential, broker, relay, Hermes and independent executor units retain
their own confinement; trusted Orca can bypass local controls with sudo.

"No new privileges" is inherited and no child can clear it, but it alone does not prove every
mount restriction or remove cloud rights. `omctl host context` reports what it can see and
what it cannot.

### Where confined workers may write

`writable_profiles` in `/etc/om/config.json` is the write list for explicit confined workers.

- `~/evidence` is on it, so agents can record findings. It is shared by all projects and never read
  as authority: a folder an agent can write is where you read its claims, never where you verify
  them.
- `~/archive` is on it too, at the owner's request, for inactive material such as an exported
  session. The grant is the whole folder, deleting included: any agent on any project can change or
  remove what is in it. It provides no independent protection against loss; the grant does not
  authorize discretionary archives or backups ([Owner defaults](../agents/ROLES.md#owner-defaults)).
- `~/.local/state/om/tasks`, `~/.local/share/claude`, `~/.local/share/junie` and
  `~/.local/share/agy` are never on
  it: the kit drops them by name, even when an operator added them, and keeps every other entry an
  operator added.
- `~/.local/state/om/cleanup` is refused outright, like `~/.local/state/om` itself: it
  holds project cleanup's run records and keeps ([cleanup authority](#om-hermes)).

Changing `writable_profiles` invalidates the
[worker acceptance record](#what-the-worker-acceptance-record-proves). It no longer changes Orca's
policy or requires an Orca restart; trusted Orca has the owner's ordinary authority.

### Programs the owner runs are not worker-writable

No program on the owner's PATH lives in a folder a confined worker can write, so that worker cannot replace
what the owner runs next.

- The owner PATH is `~/.local/bin:~/.npm-global/bin:/usr/local/bin:/usr/bin`. The pnpm folders
  under `~/.local/share/pnpm`, which workers can write, are not on it: a global `pnpm add -g`
  writes there, but its commands are not found by name. Project dependencies (`pnpm install`,
  `pnpm exec`) work normally.
- The npm tools install from the reviewed lock into `~/.npm-global/ce-tools/<lock>`, outside the
  write list.
- Claude, Junie and Antigravity (`agy`) keep their program versions in `~/.local/share/claude`,
  `~/.local/share/junie` and `~/.local/share/agy`, off the write list, with self-updates off (`DISABLE_AUTOUPDATER`,
  `JUNIE_SKIP_UPDATE_CHECK`, `AGY_CLI_DISABLE_AUTO_UPDATE=true` in the owner environment), so updates are explicit owner maintenance. Their state stays writable:
  `~/.local/state/claude`, `~/.claude`, `~/.junie` and `~/.gemini`.
  - Claude's installer and the binary's own staging download into the kit's private installer
    folder, never into `~/.claude/downloads` or `~/.cache/claude`, which workers can write. Workers'
    private `/tmp` and PID/proc namespace hide that folder.
  - The installed binary must be a regular file the owner owns, with the pinned digest, opened
    without following a link. Otherwise it is removed, and a launcher pointing at it is put back
    where it pointed before the run, or removed.
- Where the kit, as root, creates folders for the owner inside worker-writable trees (the pnpm store
  and bin folders), it opens every component without following links and changes ownership only
  through the open folder, so a planted link stops the run instead of redirecting it. A folder it
  created is handed over only while still empty and root's; an existing last folder only if it is
  the owner's, or root's and empty.
  - Residual: in the moment between creating a folder and opening it, or before the run for the
    last folder, a worker could rename an empty root-owned folder from the same parent onto the
    name, and it would be handed over. Only that empty folder changes owner, and none of those
    parents holds a root-owned folder on dev.
- `host check` and the version checks run each tool by absolute path, with the PATH cut to
  `/usr/local/bin:/usr/bin`. Inside a restricted context the version checks read the files instead
  of running the tools, and say so.
- Pod's launcher `~/.local/bin/pod` is not writable, but its code in `~/.agents/skills/pod` and
  `~/.local/share/pod` is.
- Ordinary confined owner profiles use `PrivatePIDs=yes` with a private `/proc`, so an outside same-uid
  process cannot expose its original root or file descriptors through that mount.
  The fixed role-provider reader is the narrow exception: with `PrivatePIDs=no`, the pinned
  Claude launcher runs only `agents --json`, and fixed installed code checks the selected host
  process's UID, executable, PID/start ticks, cwd and Orca ancestry, including final rechecks.
  It retains the read-only home/system, no-new-privileges, cleared capabilities,
  hidden SSH and privileged bus, and private terminal protections. The helper accepts no
  program, arguments or profile override; generic observation and project profiles keep their
  own PID namespace. Actual route proof still joins the fresh status projection, public
  session, UID, PID/start ticks, executable, cwd and Orca ancestry. This is a cooperative
  same-owner read, with the trusted-owner limits above.
- `PrivateDevices=yes` keeps the outer `/dev/pts`, so on its own it does not separate owner
  terminals. Each confined owner unit therefore gets a fresh devpts instance and a matching
  `/dev/ptmx` bind:
  - A fixed root helper prepares them under root-only `/run/om-owner-pts` before the payload starts
    and removes them after the unit ends. Its only inputs are `prepare` or `cleanup` and one
    validated service name. It runs as a `+` lifecycle command in PID1's mount namespace; the main
    command still runs as `j3w1` with every confinement property. Transient builders pass literal
    unit names, because D-Bus properties do not expand unit-file `%n` specifiers.
  - Interactive workers keep their own passed terminal descriptors, and programs may allocate new
    PTYs in their unit. Trusted Orca uses the owner's host terminal view.
  - A failed preparation blocks startup. A failed mount, changed identity, busy unmount, unsafe
    record or non-empty staging folder keeps the private state for inspection and refuses reuse.

### What the worker acceptance record proves

`omctl agents test REPO apply` writes its result to
`/var/lib/om/standalone-agent-boundary.json`, owned by root and outside every writable
folder, so a confined worker cannot write its own certificate. `omctl host check` refuses a
record that is not root-owned or that others can write.

The record is tied to the current boot and to a hash of every input that decides what a worker may
write: `om_agent.py`, `om-sandbox-probe`, `om_policy.py`, `om_core.py`, `om_context.py`,
`om_owner_pts.py` and `om-owner-pts` (private terminal preparation and cleanup), and
`/etc/om/config.json`. Changing any of them, or rebooting, turns `host check`'s answer back
to `NOT_TESTED` until the test runs again.

The probe checks the project folder, the home root, `~/.local/bin` and `~/.ssh`. It does **not**
walk every `writable_profiles` entry, so a new entry is not proven safe by it: review each addition
on its own merits. The kit only rejects the known-dangerous roots.

`/var/lib/om/project-migrations.jsonl`, written by `omctl projects migrate`, follows the
same rule for the same reason: an agent that could write it could claim its own migration had
finished.

## OM Hermes

OM Hermes ([HERMES.md](../agents/HERMES.md)) adds a sixth identity and a new remote control channel. This
section is the boundary of its own account. [The role contract](../agents/ROLES.md) assigns the
OM Hermes record reads and handovers; native operation callers have the separate
[administrator boundary](#the-governed-administrator).

**Cleanup authority.** OS has no automatic task-removal engine. Each repository's lead removes finished worktrees,
branches, tabs and scratch by hand ([the role contract](../agents/ROLES.md#completion-and-evidence-led-cleanup)),
with the access its own session has and nothing more. The hourly `om-root-hygiene` round
(`om_task_cleanup.hourly_round`) stays strictly read-only (dropping to the owner via `as_owner` for Git, GitHub, Pod
and Orca queries) and writes `/var/lib/om/task-cleanup-round.json` with private mode `0600` (skipped on `--dry-run`).
`omctl tasks clean [PROJECT] [apply] [--json]` runs only in the owner account (never as root), previews the exact plan
without `apply`, and on `PROJECT apply` requires an existing owner-only `~/.local/state/om/task-cleanup-keep.txt`
(fail-closed on symlink, foreign ownership, group/world-writable mode or invalid entries), re-proves all conditions
under `cleanup_lock` and the Pod checkout lock, caps removals at 5 folders per run, never uses `--force`, deletes local
branches only at the proved commit, and never deletes GitHub branches. The read-only root helper `om_cleanup_state.py`
only reads: `role-reservations` answers which role worktrees ordinary worktree commands must never remove, `presentation`
answers display bindings, `terminal-cwds` answers local Orca pane process cwds, and `folder-procs` checks registered
task worktrees against `/proc` for live processes or bound Unix sockets. It changes nothing.

**Fresh package metadata.** A fixed installed root reader refreshes only a disposable package
database in `/var/cache/om/package-metadata`, retaining content-bound protected snapshots.
Each maintenance plan is also saved root-owned under `/var/cache/om/package-metadata/plans`
keyed by its `plan_digest` and bounded in age (2 hours / 7200s); `dev.system.maintain` admission
and effect verify that stored plan and snapshot against the digest instead of re-reading live
mirrors, failing closed with a prompt to plan again if missing, tampered or expired.
The acquisition ancestors permit the configured pacman downloader to traverse them; it cannot
write sealed snapshots. Downloader sandboxing and native signature policy remain enabled.
Transactions bind accepted metadata over the live sync path only in a private, non-propagating
mount namespace; the real local database and native lock remain in use. A native pre-transaction
hook revalidates exact inputs. No checkout code or owner-writable Pod module is imported as root.

**Its own account.** `om-hermes.service` runs as the system user `om-hermes`, never in `wheel`,
with "no new privileges"; the owner is never in its group. `/home` is an empty mount except for
`/home/om-hermes`, so none of `j3w1`'s files, SSH keys or cloud logins exist for it. Its program is
root-owned under `/opt/om-hermes`. Its own Codex login lives in its home and is never copied from
`j3w1`'s.

**One root helper, the new privileged surface.** `om-hermes-broker@.service` answers one JSON
request from a fixed action table.
- It keeps only `CAP_DAC_READ_SEARCH` and writes only `/var/lib/om/hermes`. It can reach the
  system bus, which `systemd-run --wait` needs; as root it already reaches PID1 through
  `/run/systemd/private`, so the bus gives it nothing new.
- Observations run one fixed command each as `j3w1` under the worker invariants, with the PATH cut
  to `/usr/local/bin:/usr/bin`. Pod alone is invoked by its explicit owner launcher
  `~/.local/bin/pod`, inside the bus-hidden confinement, from the recorded worktree or requested
  registered repository; privileged commands never gain an owner PATH lookup.
- Bounded owner reads use fixed system-managed clock/deadline guards inside the same confinement.
  Expired activation is rejected before private PTY preparation, native commands receive only the
  execution time remaining, and cgroup termination plus PTY cleanup retain a separate teardown
  reserve. Caller timeout cancels/stops only the generated observation unit, never a named live
  service; a failed or unconfirmed stop retains the OS operation as unknown. A result is usable
  only after command and unit completion within the caller deadline; natural command exits remain
  distinguishable from unit/timeout failure.
- Only `host orca status` and `host check` also see the system bus, so they can say whether Orca
  and Hermes run. Every program they run there is root-owned: `host check` skips the owner's
  developer tools inside an observation.
  - Residual: `host check` runs `git worktree list` in the registered repositories. Workers can
    write their `.git/config`, but git runs nothing from it for that command.
  - Polkit decides what the bus allows. Each of those runs first asks polkit (`pkcheck`) and runs
    nothing unless unit management is refused. The question is about unit management in general,
    so a local rule that allows one named unit would not show. The boundary probe records the same
    check (`manage_units_denied`). Both hold their own unique system-bus connection open and use
    its name as the subject, so polkit resolves the actual process across the private PID
    namespace; a namespace-local PID never identifies a host process. A connection or check error
    refuses the observation and fails the probe.
  - logind still lets `j3w1` take inhibitors, turn on its own linger and end its own sessions.
- `host update status` and `net status` run git in worktrees that workers can configure, and `pod`
  is code workers can write, so those observations keep the bus hidden.
- The Hermes service, its chats and its task units cannot open the bus socket at its path, and the
  probe checks that.
- Owner-confined units have a private PID namespace with a `/proc` mounted for it, so outside owner
  shells and observations, their `root` and `fd` paths included, are absent. Processes within one
  unit still share its view; installed boundary acceptance is required.
- A unit's stdin is always a pipe from the broker, never the broker's own connection to Hermes. An
  observation's status travels as its exit code through PID1, not through a pipe.
- Authority comes from the peer: `SO_PEERCRED` must be `om-hermes`, and the peer's cgroup must be
  the gateway, an owner-launched `om-hermes-chat-HEX` unit or a recognized historical investigation unit. The
  connector is pinned by its pidfd and every message carries its own credentials
  ([below](#the-governed-administrator)), so a recycled pid or a passed descriptor borrows nothing.
- A chat's task scope is read from PID1, where only the owner's `sudo systemd-run` could have set
  it: a chat the owner opened for one task works only in that task.
- Gateway/chat broker requests are narrowed to the OM Hermes record/handover allowlist before
  any legacy action dispatch. Retained observation and task runners serve admitted native callers;
  their presence grants no OM Hermes operation authority.
- No broker action itself publishes, pushes, merges, deploys or deletes; that work runs through
  [the administrator](#the-governed-administrator). Once the administrator is set up, every broker
  tool is an administrator request too: recorded, held by a stop, and a change names the owner
  instruction it acts on.

**Scoped edits.** Everything the broker runs as `j3w1` runs in a transient confined unit, never
through `runuser`.
- The broker reserves `pod-coord-*` for OS-started coordinators and refuses its task actions for
  that namespace, even if a matching Hermes branch or ledger entry already exists. A new coordinator
  never adopts an existing path solely because its Git metadata matches: its operation retains the
  successful native creation and filesystem identity. Historical `orca/pod-…` bindings remain exact.
- A task unit binds one worktree and its cache read-write, and the canonical Git metadata and the
  worktree's `.git` pointer read-only. It has no network by default.
- Commits run in the certified one-project worker boundary, with `GIT_DIR` from the broker's ledger
  and Git configuration, hooks and fsmonitor switched off, so a task cannot redirect the worktree
  to planted configuration that the next git run would execute.
- A task **can** still leave a nested `.git` inside the worktree, which Git would honour from that
  subdirectory, for the broker or for you. The broker detects it after every action, marks the
  worktree tainted and refuses commits. Treat a Hermes worktree like any agent-edited tree before
  running your own `git` inside it.

**A Pod objective is wider than an edit.** A lead starts its coordinator itself, in an ordinary Orca agent tab on
the [Codex route chosen for the task](../agents/ROLES.md#roles-and-fixed-routes), with trusted-owner sudo, ordinary HOME/tool
access and the owner's configured logins. The administrator no longer starts or messages one: the
`pod.objective.*` operations are retired (#403) and their stored records are read only.

**Telegram is a remote control.**
- Only `telegram_user_id` is answered. Other direct messages are ignored without a pairing code,
  group chats are refused, and the start guard refuses a managed configuration that says otherwise.
- A Director chat answer (#643) carries no new authority. The handover to the Director adds only the
  message ID of j3w1's own message, and only the running Director can record `omctl tasks result ... --reply-to N --chat`
  (a Lead or a missing `--reply-to` is refused). The relay sends it as the same escaped text, plain and
  threaded to that message, and the quick lane touches only results flagged `chat`. The typing indicator
  is `sendChatAction` to the owner chat only, at most every 4 seconds and for at most 120 seconds per
  message, kept in memory.
- Hermes long-polls the Bot API. On dev, `host check` permits one TCP listener at exactly
  `127.0.0.1` when the `ss` kernel cgroup filter confirms the same socket in the exact
  `om-hermes.service` cgroup.
  The check fails on another Hermes listener, a Hermes UDP socket, a different listen address
  or a different socket cgroup. Scans outside the host namespaces report NOT_TESTED.
- The bot token is written from a hidden prompt to `/etc/om/hermes/telegram.env`, root-only,
  and systemd hands it to `om-hermes.service` alone. Chat, task, probe and observation units never
  receive it, Hermes strips it from the commands its agent runs, and it is never preserved.
  Hermes's own helpers, such as a shell hook, run with the gateway's environment.
  - Residual: the token is in the gateway process's environment, so another `om-hermes` process
    could read it through `/proc` (the same-account limit above). Anyone holding it can impersonate
    the bot to you, read what you send it and take delivery away from Hermes (a webhook, or polling
    first), but cannot send as you, so cannot impersonate you. Revoke it with @BotFather
    and store a new one.
  - Relay mode closes that residual. The gateway's Bot API endpoint is then OS's relay on loopback
    (`http://127.0.0.1:6790/bot`, pinned in the managed `telegram:` block and its `extra:`), only
    the relay holds the real token, and the gateway's environment holds a client token the relay
    alone accepts. The token Hermes could read before stays valid until the owner rotates it with
    @BotFather; until then the monitor reports the relay's custody as WARN
    (`relay-only-previously-exposed`). Fallback addresses are off
    (`HERMES_TELEGRAM_DISABLE_FALLBACK_IPS=1`), and the start check refuses any endpoint, proxy or
    address but the relay.
- The start check refuses a `TELEGRAM_BOT_TOKEN` in Hermes's `.env` that differs from the unit's
  own: `.env` loads with override, so it would put a second bot in the gateway.
- Hermes's Telegram adapter treats the managed `allow_from` as the sole authority when a message
  arrives, but inline queries and button presses use Hermes's general allowlist. Two things would
  widen that allowlist: `TELEGRAM_ALLOWED_USERS`, `TELEGRAM_ALLOW_ALL_USERS`,
  `GATEWAY_ALLOWED_USERS` or `GATEWAY_ALLOW_ALL_USERS` (the start check refuses these in Hermes's
  `.env`, `.op.env` or `config.yaml`, as it refuses `TELEGRAM_WEBHOOK_URL`, a listener), and an
  approved entry in Hermes's pairing store. Keep inline mode off.
- The start guard also refuses a managed configuration whose Telegram switch or `allow_from`
  disagrees with `hermes.json`, or that turns WhatsApp on. Every policy key is pinned twice, in the
  managed `telegram:` block and in its `extra:`, which Hermes's own writable `config.yaml` could
  otherwise override. Every start also checks that Hermes really applies all of this (below).
- The home channel, where cron results and cross-platform messages go, is the owner's direct
  messages. OS pins it twice from `telegram_user_id`: `platforms.telegram.home_channel` in the
  managed configuration, and `TELEGRAM_HOME_CHANNEL*` in Hermes's managed `.env`
  (`/etc/hermes/.env`), which Hermes applies last, over its own `.env`, at every load. The root
  guard refuses a start without that `.env`, and the start check refuses unless the gateway, cron
  and the managed `.env` all name the owner's DM, with no topic. Cron reads Hermes's own `.env`
  before the environment, so the managed `.env` alone would not hold it. `/sethome` from the
  owner's DM writes the same values, and Hermes leaves the pinned keys alone. A change to Hermes's
  `.env` while it runs is the residual below.
- WhatsApp is not a channel. The redactor still removes WhatsApp identities and QR payloads, and
  preservation excludes any WhatsApp pairing left on disk.

**Managed configuration is a control.**
`/etc/hermes/config.yaml` is root-owned and read-only to `om-hermes`. Hermes enforces it: no other
providers or fallbacks, history pruning off, no borrowed Codex login, no lazy installs, and the
owner's preferences (busy messages, memory notices, scheduling and its bounds) exactly as
`hermes.json` sets them. The start guard refuses a start if it is missing, drifted or unparseable.

The file alone is not enough, and Hermes itself can write everything that would undo it, so a
prompt-injected turn could:
- upstream Hermes skips the file when its gateway cannot process Hermes's own `config.yaml`
  (broken, or valid YAML of the wrong shape), and when its `.env` or `.op.env` sets
  `HERMES_MANAGED_DIR`;
- code in Hermes's home or workspace runs inside Hermes and can undo any setting: plugins (a model
  provider is imported with Hermes's configuration module), gateway hooks, a `secrets:` helper
  command, and a workspace module, which `python -m` put first on the gateway's import path;
- variables choose what Hermes loads and whom it trusts or answers (`HERMES_BUNDLED_PLUGINS`,
  `HERMES_HOME`, `TELEGRAM_WEBHOOK_URL`, allowlists, proxies). Hermes takes them from `.env`,
  `.op.env` and every top-level scalar of `config.yaml`, which the gateway exports into its
  environment at start.

So:
- The unit runs Hermes's Python with `-I`, so no working directory is ever on its import path.
- Every start of the gateway and of every chat first runs `om-assist-state effective`, as
  `om-hermes`, in the same unit and environment:
  1. Before importing any Hermes code, it refuses any plugin, gateway hook handler or enabled
     `secrets:` helper; a `config.yaml` that does not parse as a mapping when read as Hermes reads
     it (UTF-8, libyaml) and identically by the pure-Python parser (otherwise Hermes silently falls
     back to its last-good copy in `backups/config/`, which the check would never have seen); and a
     top-level scalar the gateway would export as a variable Hermes's files may not set, or a helper
     or such a scalar in a last-good copy.
  2. It then runs the gateway's own start in order, `hermes_cli.main`'s and `gateway.run`'s `.env`
     loads, and stops and refuses if they set a variable Hermes's files may not set: `HERMES_*`
     (except the few its own setup writes), `GATEWAY_*`, `TELEGRAM_*` (the bot token included),
     `PYTHON*`, `PYTEST_*`, `LD_*`, `PATH`, `HOME`, `VIRTUAL_ENV`, proxies and CA bundles. With the
     protected environment active it refuses the whole protected subset, and first requires every
     mount of that protection in its own unit.
  3. It reads Hermes's `.env` with cron's tokenizer too; every such variable must hold exactly what
     the environment holds, so a variable the managed `.env` pins (the home channel) may appear only
     with its pinned value.
  4. Only then does it import `gateway.run`, which exports `config.yaml` and discovers plugins, and
     take the runner's configuration. It refuses unless: the managed folder is `/etc/hermes`, read
     as it is; the gateway can process `config.yaml`; every managed key is in effect in the CLI's
     and the gateway's configuration; no MCP server runs but OS's and those the owner declared in
     `hermes.json` (below), exactly as managed, and none with an `env:`, which could preload native
     code that `-I` does not stop; there are no shell hooks (`hooks:` commands fire on session and
     tool events); Telegram is the only platform, with every policy key, no webhook, and no other
     Bot API server, proxy or address (`base_url`, `base_file_url`, `proxy_url`, `fallback_ips`,
     `local_mode`), since such a server would see the token and could spoof any sender (in relay
     mode `base_url` and `base_file_url` must be exactly the relay); every Mixture-of-Agents preset
     and side task stays on the subscription; and there is no second Hermes profile, which the same
     gateway would serve with its own configuration, `.env` and bot.
  5. Only its explicit verdict passes. A check that cannot finish, or takes over 60 s, refuses with
     the same exit code. Its message names paths and variables, never a value, and `restart apply`
     prints it.
- The guard and this check are `ExecCondition=`s of `om-hermes.service`: a refusal (exit 3) skips
  the start, and systemd does not retry it. (As an `ExecStartPre=` the guard would be retried every
  5 s, because `RestartPreventExitStatus=` covers only the main process.)
- The units pin `HERMES_MANAGED_DIR=/etc/hermes`, which `.op.env` never overrides. `.env` can, and
  the check refuses that.
- Residual: while it runs, Hermes re-reads its `.env` before every turn and cron run, parts of its
  `config.yaml` (its `mcp_servers` every 60 s, starting any server added there) and its
  model-provider plugins. A change made during a run can therefore take effect before the next
  start, which then refuses it. The protected environment closes this for `.env`.
- Every Hermes command imports the home's model-provider plugins, so OS runs none unchecked. The
  planned-stop mark, the health check after a start and `hermes pause` after a restore run behind
  `om-assist-state guarded`, which applies the same home and `.env` checks first; a refusal skips
  the stop mark (the stop just goes unmarked) and fails the health check or the restore. The cgroup
  sweep after a stop runs as its own file, needing only the standard library. The compatibility run
  of a new release checks its copy of `config.yaml` first.
- OS's own Python never imports from Hermes's writable places. Every OS Python helper that runs
  where `HOME` is Hermes's or a task's uses `-I`: the root guard, the boundary probe, the OS MCP
  server Hermes starts, and the task and observation helpers. Without it, `/usr/bin/python3` would
  import a `usercustomize` from `~/.local`, and the probe's verdict could be forged.
- Hermes's own Python children never import `~/.local` either: the units set `PYTHONNOUSERSITE=1`,
  because the gateway runs the system `pip` at every start for its environment probe, and the start
  check refuses a Hermes `.env` that sets any `PYTHON*` variable. That probe is also off in the
  managed configuration (`agent.environment_probe: false`): it ran `python3 -c` and
  `python3 -m pip` in the gateway's working directory, a workspace Hermes writes, where a module
  named like the one imported would shadow it. The agent's prompt loses only a one-line toolchain
  summary.
- **Routes and native jobs.** The managed configuration pins every route to the `openai-codex`
  subscription: `model.base_url` (any other value is the Codex OAuth route's proxy override and
  would receive its token), every auxiliary task's `provider` and `base_url`, subagents, and the
  Mixture-of-Agents default preset (upstream's names OpenRouter). The start check refuses any other
  MoA preset or side-task route. Kanban dispatch and the model catalogue are off.
- Scheduling, `/loop` and `/goal` are the owner's preferences, bounded (by default 48 loop ticks at
  least 300 s apart and 20 goal turns). OS cannot tell a scheduled turn from a live one. What it
  enforces for every change is the age of the cited instruction: the owner input OS last handed Hermes within
  the hour, a named Telegram message at most a day old, a GitHub issue or pull request created at
  most a day ago, or a comment or review last edited at most a day ago (`source_stale` otherwise);
  scheduled turns have the same narrowed OM Hermes capabilities. The [control contract](../agents/ROLES.md#stop-pause-and-resume)
  still holds. Jobs in `cron/jobs.json` from before 4.1.0, when OS kept an empty store over it, were
  moved to `cron/restored-inert/` once and never fire.
- A learned skill never gains authority beyond the tool it calls.
- **OS's OM Hermes guide is read-only.** Every Hermes unit binds the installed release's `ce-operator` folder
  read-only over `~/.hermes/skills/ce-operator`, so the guide in force is the reviewed one and
  Hermes cannot rewrite it; what it learns goes to its own `ce-operator-notes`, which grants
  nothing. An activation that changes the guide clears the stored prompt and tool list of
  conversations holding the older one, through Hermes's own session store, history kept.
  Preservation leaves `skills/ce-operator/` out, and OS's helper units (inventory, capture,
  restore, probes) run without the mount.
- The linked role, operation and runtime homes are release-bound installed copies
  under `/usr/local/lib/om/docs/`, readable outside the hidden owner home.
  Their only authored sources remain in repository `docs/`, included as installer
  inputs. The existing atomic source install, change detection and integrity
  manifest cover them. Missing or linked policy input refuses promotion before
  the installed release is touched. No owner-home bind or writable policy mount is added.
- **One process on the Hermes home.** A chat the owner opens, or a historical investigation still settling, pauses the
  gateway (`Conflicts=`, `After=`, and a hand-back that starts it again). They run as the same
  account: side by side, the Telegram-facing gateway could open the owner's chat terminal (a
  `om-hermes`-owned pty) to read what the owner types or write escape sequences into the SSH
  session, and an investigation could read the relay client token from the gateway's environment.
  Taking turns keeps a model that Telegram or a log can reach away from both.
- **A declared MCP server is the owner's own trusted code.** It runs inside Hermes's gateway, with
  the gateway's OS broker authority, so OS cannot make it safe; it only refuses the obvious ways to
  run something else. The command must be the server program itself under `/usr` or `/opt`, never an
  interpreter, package runner, shell or wrapper (`npx`, `node`, `python3`, `uvx`, `sh`, `env`,
  `sudo`, `su`, `runuser`, `setsid`, `nice`, `timeout`, `flock`, `script`, `strace`, `awk`, `sed`,
  `find`, `git`, `make`, the dynamic loader and others), and no argument may hold a home, temporary
  or relative path, a `$` variable or `..`.

**The protected environment (administrator mode).** An overlay alone cannot hold
`HERMES_MANAGED_DIR`: Hermes applies its managed `.env` last, but reads `HERMES_MANAGED_DIR` from the
environment at every call (`hermes_cli/managed_scope.py`), so a value in its own `.env` would also
move the overlay. Once `sudo omctl host admin setup apply` brings the administrator up, the
`.env` Hermes reads is OS's:
- Hermes edits `~/.hermes/user.env`. Root renders its ordinary keys into
  `/var/lib/om/hermes/env/effective.env` in `om-hermes-env.service`, which reads the file as
  data, without following links, and never imports Hermes. It refuses the protected subset
  ([HERMES.md](../agents/HERMES.md#administrator-mode-protected-environment-and-relay)) and any key the two
  parsers Hermes uses would read differently or interpolate. It writes in place, keeping the inode
  the bind holds.
- Every unit where Hermes code loads (the gateway, chats, and OS's own Hermes runs) binds that file
  read-only over `.env`, an empty file over `.op.env` and an empty read-only folder over
  `profiles/`. Hermes's home and `cron/` are bound onto themselves, so neither can be renamed aside
  and rebuilt.
- The root guard refuses a start when the installed unit is not rendered for the active state, is
  not loaded, or a bound file is not root's. The start check, inside the unit, refuses when a mount
  is missing or writable. A chat takes the mode from the installed unit, which the owner can read.
- Ordinary settings stay writable without sudo; native writes to `.env` (`hermes config set`,
  `/sethome`) fail instead.
- Residual: OS's preservation units, which run no Hermes code, see the real files, as they must to
  capture and restore them.

**The state repository.** Backup and restore require an explicit `state_repo` in `/etc/om/hermes.json`.
Before reusing a checkout, preservation checks its fetch and push destinations. Pending uploads
must match both the repository and branch. Preservation pushes as root with a repository-scoped deploy key in
`/etc/om/hermes/deploy_key` (root-only, one repository, never printed). It pins GitHub's host
key and fixes the LFS endpoint, with hooks off. The snapshot is built as `om-hermes` with no network.
History is encrypted to an `age` recipient whose identity never exists on this machine.
- **Recovery.** That identity never comes to dev, not even by prompt. The owner decrypts on their workstation
  and re-encrypts each component, in memory, to a one-use transport key made on dev, root-only. The
  key expires after 24 hours, is never used after that, and is destroyed by the import that
  decrypts with it.
- Root fetches the revision itself, and the import must decrypt to exactly the plaintext that
  revision's manifest recorded. So an export can carry only the state of that revision, whoever
  made it: anyone can encrypt to the public recipient, but not to those digests.
- A credential path inside an archive is refused, never written over the credentials a restore
  keeps.
- The preview's decryption and a scratch import run as `om-hermes`, in units that see only the
  clone and the scratch folder, with no network and no live home. A live import decrypts again in
  the restore unit, which sees the live home it replaces.
- Residual: the transport key and the decrypted state exist in those units for the import's
  duration. That bounded exposure is accepted.
- **Restore never replays.** Old cron jobs and queued deliveries come back as data only
  (`cron/restored-inert/`). A set-up administrator moves its epoch before a live restore replaces
  anything, so no operation requested before the restore starts after it.
- A backup puts nothing readable on GitHub: four age-encrypted parts with fixed names, and a manifest, a commit
  and messages that name no file, folder, database or link. Names of files that cannot be read go only into
  `/var/lib/om/hermes/preserve-unreadable.txt`, readable by root alone.
- Root takes the parts from the capture through one check (no links, one name, that account), refuses a file
  that does not start as age output, and compares size and digest. It cannot look inside a part, because the
  recovery key is not on the machine: the content is the capture's.
- The state program runs as `python3 -I`, so nothing in the Hermes account's own Python paths runs
  inside a capture or a restore.

**The acceptance record.** `start apply` and `restart apply` write
`/var/lib/om/hermes/boundary.json`, root-owned, tied to the boot and to a hash of the broker,
the Hermes policy and unit files, and `hermes.json`. Any change turns it back to `NOT_TESTED`.

<a id="the-governed-administrator"></a>

## The administrator

[ROLES.md](../agents/ROLES.md) is the role and decision contract;
[ADMIN.md](../run/ADMIN.md) owns operation safety. This section documents the actual security boundaries.
The OM Hermes holds no typed execution lane. Existing root/owner executors remain available only
through OS's verified native caller/duty binding and the owner's own supported interfaces.

**Owner-level authority, not a sandbox.** Admitted native callers may request `owner.exec`, which
runs as `j3w1` in a `om-admin-HEX` unit with passwordless sudo, native logins and the vault through
`omctl secrets`. Trusted-owner Orca already holds this authority independently of OS.
The capability table describes reliable operations; its caller allowlists and source/scope checks
remain admission boundaries. A role label, a board display or copied sender dictionary grants nothing.

**What OS still enforces.**
- **Provenance, by integration code.** A change names the owner instruction it acts on, and
  admission checks that reference with the integration that saw it, never with text the model
  wrote ([below](#whose-instructions-count)).
- **Reliability.** Every request is a root-owned record with its source, plan, notice, steps and
  outcome. A retried or redelivered instruction finds its first operation; locks serialize
  conflicting work; plans bind exact commits and native facts; an outcome nobody saw stays
  `unknown` until it is read back natively.
- **The protected install of exact commits.** Root installs only a verified copy of one commit
  ([below](#root-installs-only-a-protected-copy-of-one-commit)).
- **Executor confinement** of the typed `om-govx` steps ([below](#executors)).
- **Credential custody.** Each executor step receives its credentials for that step alone; Hermes
  never holds one. Coding workers never get admin-audience vault values or the edge key. The relay
  alone holds the bot token. Hermes's `.env` is OS's protected environment
  ([above](#om-hermes)). Password Manager values are not step credentials: by the owner's decision
  admitted requesting agents may read them ([vault retrieval](#canonical-vault-retrieval)).
- **Stop.** The model-free entry and epoch contract live in [ROLES.md](../agents/ROLES.md#stop-pause-and-resume).

**What remains.**
- **A compromised or confused model has owner authority.** A prompt injection a root-capable native caller follows, a
  misread instruction or a wrong step can do anything the owner can, root included, until someone
  stops it. With root, a command can also change any local control: the administrator's store,
  policy and records, the managed Hermes configuration and its protected environment. Everything
  OS enforces against the `om-hermes` account holds for Hermes's own tools, not for an owner-level
  command. Records and notices make the work visible; they do not limit it.
- **Provenance proves who wrote an instruction, not that it was interpreted correctly.** It proves
  the account, not the person: anything that holds the owner's GitHub login, Orca terminals and
  coding workers included, can write text GitHub attributes to `j3w1`, and OS takes it as the
  owner's. Whoever controls the owner's Telegram account can supply a verified instruction.
- **The destructive check is not exhaustive.** Its patterns catch common irreversible commands. A
  script can do more than they see, and a command that matches none runs without a notice.
- **Output redaction cannot recognise every secret value.** A command that prints a value the
  redactor does not recognise puts it in front of Hermes, in the operation record and in Hermes's
  history.
- **Input refusal is narrower still.** A command, script or published text is refused
  (`secret_shaped`) only for a credential written literally: a known token shape, a private key, a
  JWT, an Orca pairing link, a password hash; a URL password of any length; an `api_key`,
  `access_token`, `refresh_token`, `client_secret`, `token`, `password`, `secret`, `sig`,
  `signature`, `X-Amz-Signature` or `X-Goog-Signature` URL parameter of 8 or more; an
  `Authorization` header with `Bearer`, `Basic`, `token`, `Bot`, `Digest` or `Key`, or an
  `X-API-Key`, `X-Auth-Token`, `X-Access-Token`, `Api-Key` or `PRIVATE-TOKEN` header, with a value
  of 8 or more; a setting named like a token, key, secret, password or passphrase given a literal
  value on the same line: quoted, of 6 characters or more; bare, mixing letters and digits (8 or
  more for a token or key), or for a password or secret of 6 or more with a digit or symbol. A
  reference (`$VAR`, `${VAR}`, `$(…)`, `{{…}}`), a plain word or identifier (`password=password`,
  `password: PasswordField`, `client_secret=client_secret`), a concatenation or a call never counts,
  and the separator stays on its line, so `if password:` followed by code is not an assignment. Code
  that handles a token without holding one passes, and so does a secret in any other shape. The
  check runs in linear time.
- **Password Manager values reach requesting agents.** An admitted caller can read a value into its context
  when a task needs it, and a Default proposal returns the old and new values once in ephemeral output (OD4).
  Keep both passwords out of agent chat. Report the account, proposal ID and actual confirmation channels.
  OS shows the owner both values on the private UI's Passwords page and in its own Telegram message when
  delivered. The values stay out of the operation record and remain in the requesting agent's history
  ([vault retrieval](#canonical-vault-retrieval)).
- **A delivered file is what the owner could read.** `owner.file.send` refuses links, second hard
  links, key and environment file names and a file holding a recognisable credential; another kind
  of secret in a document under the allowed folders reaches the owner's own DM, and nowhere else.
- Hermes can send messages as the bot, including text that looks like an OS notice.

<a id="whose-instructions-count"></a>

**Whose instructions count.** The source of a change is one of these, and nothing else:
- **Telegram:** an update the relay received from the owner's DM. `{kind: telegram}` alone means
  the last input OS handed Hermes within the last hour, never a newer held arrival; an explicit
  `update_id` names its original update or mapped relay-served number, up to 14
  days back, and a day for a change (`source_stale`).
- **GitHub:** an issue, pull request, comment or review that GitHub's API attributes to the owner,
  by login and numeric account id. Setup binds both from the owner's own gh login. A
  `github.attribution` step reads the object again: another author is evidence
  (`source_not_owner`), an OS receipt carrying a `om-op` marker is output (`source_receipt`), an
  edit since Hermes read it is refused (`source_changed`), and for a change an issue or pull
  request must have been created within a day, a comment or review last edited within a day
  (`source_stale`). An issue's last activity moves with every comment, OS's own receipts included,
  so it is not used; an old issue needs a fresh comment from the owner. OS cannot tell a scheduled
  turn from a live one; these ages are what it enforces.
- **A chat** the owner opened over SSH, cited only from that chat's own unit.
- **The owner's terminal:** `sudo omctl host admin …` (below).

A read needs no owner source. The monitor acts on enumerated standing authority for
observations and existing routine repairs. Its forwarded observation notices are data only, not
owner instructions or new caller/duty authority ([ADMIN.md](../run/ADMIN.md#monitoring-and-reports)). Quoted text, logs and other people's content
are evidence unless the owner adopts them; that rule is Hermes's to follow, and OS checks only the
reference.

**The lead quota fallback, removed (#403).** `dev.quota.continue`, its request-bound owner Telegram lane and the
Hermes Director's `director-quota-conserve` duty are gone: no code path exits, launches or returns a provider
for quota. A lead's provider changes only
on j3w1's explicit route choice, admitted through the owner SSH terminal or j3w1's confirmation card
(generic delivered WorkRecords handover requests were retired in R3). Stored quota operations are retired records:
they load, show and settle, and nothing admits, plans or resumes one.

**The Director's typed rows (OS status).** The registered Director (role record `director`,
caller role `director`) is deny-by-default at the same native caller endpoint, with the same terminal,
incarnation, Run, worktree and route checks at admission. It calls only its enumerated
rows ([om_admin_callers.py](../../kit/lib/om_admin_callers.py), `CLAUDE_DIRECTOR_ROWS`): host and
record reads. `owner.exec`, every `secrets.*` row and every repository row always refuse
(`director_scope_refused`). Generic delivered WorkRecords handover requests currently refuse
(`om_admin_callers._request` retired WorkRecords request authority in R3), including for all listed host rows.
The active authorities that admit a Director row are:

- `director-record-read`: `admin.capabilities`, `work.overview`, and own-role `dev.roles.status`.
- `director-status-sweep`: the eight observation rows, with no arguments.
- `director-standing-delegation`: a host row that is not on the confirmation list
  (`om_decisions.confirm_row`, the one predicate). The list is `dev.reboot`, `dev.system.maintain`,
  `dev.release.install`, `dev.config.replace`, `dev.orca.maintain` with action `restart` or `drain:true`
  (`restart`/`update`), `dev.roles.start`, `dev.roles.retire`, `dev.roles.switch`, and `dev.roles.resume` or
  `dev.roles.reestablish` that carries `model`, `effort` or `agent`.
  As the one switch-gated exception on `dev.roles.switch`, when the owner's `single_seat_restart` switch
  (`om_admin_store.single_seat_restart_on`, default off and off under Stop, switched on only by owner card)
  is on, `director-standing-delegation` may run a single-lead `dev.roles.switch` with `"action":"restart"`
  and no route overrides, one at a time (a second restart while one is pending, or restarting the same lead
  within 10 minutes, goes to a confirmation card). Restarting the Director itself stays on the confirmation
  card. OS proves the lead is live, exact (matching PID and start time), unique in its reserved workspace,
  has no running background child work (`seat_background_work`; only Claude's `_idle_claude_service`
  children are normal; Codex and Antigravity have none), is idle, and has an empty input line before closing
  it and resuming the exact retained conversation and settings (wakes living only inside a session cannot be
  read from outside). Multi-seat batches, model/effort changes, fresh sessions, and `bring-back` still
  require a confirmation card.
  `dev.roles.reconcile` and typed idle Orca updates remain available to the duty. The Orca busy gate
  rechecks for working sessions before the stop. Outside `dev.release.install`, a listed
  operation needs j3w1's tap on an ordinary confirmation card (the `owner-card` principal, below; generic delivered
  WorkRecords handover requests refuse). `dev.release.install` likewise refuses standing duty and generic delivered
  handover requests and is admitted only through its root-sealed `Ship it` / `Decline` confirmation
  card (`oq-…`, `owner-card` principal below) followed by one post-merge typed request with the exact merged
  SHA and the sealed request reference. Leads and Analysts never hold this duty.

Director calls normally recheck the native actor at effect boundaries. `dev.roles.switch` is on the
confirmation list (its earlier delivered-owner-request route was retired in R3) and runs through j3w1's
confirmation card (`owner-card`, which does not depend on a live Director after approval) or j3w1's owner
SSH CLI (`sudo omctl tasks roles … switch … apply`). A claimed Director self-park (`dev.roles.park` under
`director-standing-delegation`) can finish after exit while rechecking its standing-duty authority, exact
saved Director binding, cancellation and administration epoch.
The role claim excludes other OS mutations for that role. Orca slot and Run witnesses bracket native
create and bind because Orca 1.4.261 cannot compare them atomically.

For release installations, `dev.release.install` requires the
sealed `oq-…` ship card, merged PR and exact merged SHA through `om-govr`, and by operating rule agents must
use that governed typed flow rather than direct CLI sudo (working sudo in a Director Orca tab grants no
direct post-merge dev release install). Raw `sudo omctl host update apply` checks the verified archive on OS
and the exact protected checkout copy on legacy hosts. The `host admin` SSH principal guard applies separately.
Outside the Director flow,
the owner can inspect the plan and apply the exact approved commit.
What typed operations add is the record: each call is an operation with its plan, locks, receipts and outcome. Director request custody
(routing a request on, binding a programme requirement) was the Hermes Director's. Its record is retired and no
record can hold it; its code is still installed and refuses.

**Settling an unknown operation.** One pure classifier owns preview and consuming-leaf policy: j3w1's
outcome for an UNKNOWN operation, recorded with no role restored and no provider effect. A changed preview/apply
class, action or target refuses with no mutation; the CLI cannot dispatch a second resolver from an earlier
preview. Every outcome uses the same typed result and total renderer. A complete bounded, acyclic report
projection is recorded with the intent; post-commit failures report the durable phase instead of raising an
application error or claiming no change.

**Who may connect.** Authority comes from the connecting process, never from what it sends.
- **Hermes requests** go through the Hermes broker socket. The broker pins the connector by its
  pidfd (`SO_PEERPIDFD`), every message must carry that connector's credentials (`SCM_CREDENTIALS`,
  `PassCredentials=yes`), and the caller's uids, NoNewPrivileges and cgroup are read again before
  each effect. A recycled pid or a passed descriptor borrows nothing.
- **The Telegram relay** uses a second socket, `/run/om-admin/admission.sock` (root:om-admin 0660),
  with the same pinning. Its requests include `/om_*` commands, Hermes's turn state
  and fixed native message-count confirmation,
  the owner's protected input for a waiting operation (`pm.input.deliver`, one sealed memory file
  that admission never reads, only checks and hands on) and the classification of an OM Browser
  controller peer from its pidfd (`peer.classify`, below). A descriptor comes with a request only
  for those two, and every message still carries the connector's credentials.
- **The monitor** runs as root in `om-monitor.service` and calls admission in process. It is
  identified from its own process, and the table lets it observe, run routine repair and stop
  administration, nothing else.
- **Ordinary owner requests** use `/run/om-admin/owner-requests.sock` (0660 root:j3w1), served by
  `om-owner-requests@.service`: the root admission program in the admission unit's sandbox.
  Orca agents may ask questions and acknowledge or close their own requests;
  a non-Orca owner process may read Needs you for ordinary questions and the generated `work.status`
  projection. The private browser controller uses fixed reads for status, the Workboard and read-only yolo
  status as the owner account. The bodyless `GET /api/om?view=answers` requires the private UI's owner
  login, session and CSRF token. It uses the dedicated `board.read` part `answers`, which admits only the
  pinned owner peer in the exact browser controller service cgroup with `NoNewPrivileges`.
  Admission checks the peer before reading and again before returning the whole answer rows and their coverage.
  The Workboard serves answer text in that live JSON response with `Cache-Control: private, no-store`. The response
  uses identity encoding and has no ETag. For this response, `om.json` supplies only snapshot freshness.
  The published snapshot, ordinary projections and initial HTML omit stored answer text. Over this socket
  the Workboard's steps are written only by the Director's verified role sender; j3w1 writes them in process with sudo as the owner SSH
  principal, so a confined owner unit outside Orca (a Hermes task) reads but never writes. They grant no authority.
  Admission verifies the native terminal handle,
  incarnation, agent identity, local host and worktree. For standing role seats (`director` and
  repository `lead`), `owner.ask` durably binds `source.role_seat` only when verified against the
  authoritative running `RoleRecords` entry and live Run; exact-ID readback (`owner.read` /
  `omctl tasks show-request`) allows only the recorded sender or the verified current holder of that
  exact role and repository (covering pre-feature cards only when `RoleRecords` and `slot_exited` prove
  the exact historical terminal, incarnation, Run, thread and project with no cross-role ambiguity) to
  read its own answered ordinary requests without exposing decisions, ship confirmations, protected
  input, strict follow-ups, Telegram nonces/owner IDs, or raw delivery/native details, failing closed on
  missing, stale, corrupt, ambiguous or mismatched identities. This is cooperative same-UID attribution:
  another process running as j3w1 can claim that terminal's identity, so it is not isolation between
  the owner's processes and grants no administrator authority.
  `omctl tasks wake` uses the same socket and the same attribution: a process that claims an
  agent's terminal can set, or use up the four, waiting wakes of that agent's Run, and the only effect
  of a wake is one mail to that Run.
- **The owner's terminal** (`setup apply`, `resume apply`, `resolve`) is `sudo omctl host
  admin …` in process, accepted only as root through sudo with `SUDO_UID` and loginuid equal to
  j3w1, from the owner's active SSH login session, on a terminal. Every system service has an unset
  loginuid, so Orca, Hermes, the executors, `owner.exec` units and admin agents cannot satisfy it.
- **The confirmation card** (`owner-card`) is the one other principal that is j3w1's own decision.
  The Director can propose a card. A lead may request settlement within its own repository. The broker rechecks the proposer
  under the store lock when it writes the card. Asking admits nothing.
  Root makes the principal in one place only (`Admin.admit_card`): for ordinary confirmation
  cards when the relay delivers j3w1's `Approve` tap, and for a `dev.release.install` ship confirmation
  card (`kind=question`, `Ship it` / `Decline`) only after merge when the verified Director requests
  `dev.release.install` with the exact merged SHA and `"authority":{"request":"oq-…"}` (tapping `Ship it`
  admits nothing by itself). No other socket, request field or typed caller reaches `Admin.admit_card`.
  - **What it can admit:** exactly the confirmation list (`om_decisions.CONFIRM`): `dev.reboot`,
    `dev.system.maintain`, `dev.release.install` (sealed ship card with exact 40-hex candidate SHA, admitted
    once post-merge for the exact verified merged SHA), `dev.config.replace` (REPLACE card bound to the exact
    diff SHA-256 delivered via `owner.file.send`), `dev.orca.maintain` (`restart`, or `restart`/`update` with
    `drain:true` as a DRAINED card bound to the exact live session census digest), `dev.roles.start`,
    `dev.roles.retire`, `dev.roles.switch`, `dev.roles.resume` or `dev.roles.reestablish` with a route choice,
    `owner.exec` as exactly `omctl projects add|unregister SLUG apply` as root, and `admin.resolve` when the
    preview selects `resolve_without_role` for `ordinary_unknown` or `cancelled_or_advanced`. Nothing else, and
    never another `owner.exec` command: the match is on every
    element. `dev.roles.reconcile` stays outside the card list.
  - **What root checks at admission:** the row is sealed and unchanged, the answer is j3w1's authenticated
    button tap (`Approve` on an ordinary card, `Ship it` on a ship card) on the card message the relay bound
    to the configured owner account, the epoch is current and administration runs, the tap is within its
    window (15 minutes for ordinary cards; 24 hours for a ship card), the card is unused and was not
    withdrawn or replaced, and the sealed operation still validates against the current list, including its
    waiting time. For a ship card on a published-release host, root binds and rechecks the release tag,
    commit SHA, archive SHA-256 and manifest digest directly before install, verifies the GitHub build attestation
    and passing checks on that exact commit, proves via GitHub compare that the commit is on `main` (tip or
    ancestor, failing closed on any other status or mismatched merge base), and refuses old checkout-format cards.
    On a legacy checkout host, root also verifies the complete paginated PR list (failing closed if
    incomplete or ambiguous) and that the merged SHA is checked current `main` with exact
    two-parent Git ancestry with the approved base and the exact candidate.
    A pre-merge `Ship it` tap must strictly precede the PR's canonical UTC or strict RFC-3339 `merged_at`.
    An install-only card issued after merge seals the exact merged SHA, with the named candidate as second
    parent, and its tap must be at or after `merged_at`. Root establishes `watch=True` atomically in the
    locked creation/spend transaction, enforces 24-hour tap
    freshness (`om_decisions.ship_tap_fresh`) at every unclaimed effect boundary, and carries the authenticated
    card binding/spend, operation and epoch as a root launch proof through `om-govr` (recording a locked
    verification-start claim `verifying` checked atomically with Stop/epoch and tap freshness before
    `om_kit.verify_tree` without holding the lock during verification or conveying finish policy, and
    separately recording the updater-dispatch claim `dispatching` after rechecking all conditions under the
    store lock right before the updater runs). Exact spent-card readback is strictly read-only (never mutating
    the card or operation or rearming Watch) and returns the original operation to the authorized Director for
    the same authentic card receipt, capability and SHA across retirement, Stop and expiry, without conflating
    historical receipt authenticity with new-effect eligibility. Fresh admissions are checked before planning
    and again, with the store lock held, at the write that records and spends the operation (or settlement);
    the operation takes the card's epoch. One card admits one operation, once.
  - **A tap on j3w1's Telegram account suffices for these operations.** There is no second factor and no
    SSH step. Whoever controls that account, or the relay process that reports its taps, can approve a card
    that is waiting: at most three wait, each for a listed operation that a verified role agent asked for,
    with text root wrote. They cannot create a card, change one, or approve anything that is not on the
    list. The relay could already present forged owner messages to admission; cards add the listed
    operations to what a compromised relay can start.
  - **DRAINED and REPLACE card boundaries:** both confirmation words share this same owner-only Telegram card
    mechanism (15-minute `CONFIRM_TAP_SECONDS` window, single-use, never by an agent) and the existing
    `dev.system.maintain` operation plan digest. OS records the spend before launching the executor.
    A `dev.orca.maintain`
    `drain:true` card seals root's live session census (plain names, count and stable session identity digest)
    and re-reads it at admission and again at the actual stop, failing closed on any changed or unreliable
    census; it stops Orca only and never parks, retires or edits role records or receipts. A `dev.config.replace`
    card reserves its full proposal and a confirmation slot before delivering the exact diff via `owner.file.send`.
    The actionable card must reply to that document. The receipt binds its Telegram file identity and size
    and OS's exact diff SHA-256. OS rechecks the files and safeguards before the guarded writes,
    and records rollback copies and dispatched write intents before committing them.
  - **Not covered:** every person-only boundary (money, production deploys, Default passwords,
    restores, Pod-repository merges, first setup, resume after Stop), `projects rename` and
    `migrate`. A settlement card requires `resolve_without_role` in the preview. The card and the
    owner SSH command record the outcome without restoring a role. j3w1 may still give `DRAINED`
    (including `--activate`) and `REPLACE` through their interactive terminal paths.
- **Residual.** Software the owner runs unconfined in that same SSH session has the owner's
  authority by definition. That is documented, not prevented.

**What runs, and the notice first.** A typed row names its inputs, targets, profile, credentials
(by id), locks, native effect and readback. A disruptive row (class D), a request that states a
`consequence` and a planner's own line (what an Orca maintenance waits for) send the owner one
line through the relay before the work starts. It is a notice, not a question: the operation starts
even if Telegram did not take it, and the record says whether it was sent.
- An `owner.exec` command that matches a destructive pattern (a recursive delete, a force push, a
  dropped database, a disk write, the firewall, a reboot, a cloud delete and similar) is refused
  before anything is recorded unless it states its `consequence`.
- A merge over failed checks needs `override_failed_checks` and a `consequence`.
- A push whose commit changes `.github` needs a `consequence` (below).

**Owner-level execution (`owner.exec`).** It is not a sandbox, and OS adds reliability, not
permission:
- The internal unit builder is retained after retirement of the public admin launcher: as j3w1, with sudo (`sudo -n` when the
  request asks for root), outside the requester's cgroup and lifetime. A script reaches it on stdin
  from a root-only file; its output goes to a root-only log.
- When the unit ends, root keeps the whole output through the same redactor in a root-owned 0600
  file beside the operation records. Its path and saved byte size stay in the private operation;
  agents still receive only the existing redacted tail. At 16 MiB the saved file keeps the first
  and last parts with an explicit count of redacted bytes omitted from the middle. This cap bounds
  retention, not raw output. Retention is best effort: an isolated child has 10 seconds and a
  256 MiB address-space budget for redaction. A timeout, memory or write error records only a private
  error category and does not change the command's native outcome. The file expires with its operation;
  the raw log and script are deleted even on retention or settlement failure. If a failed store read or
  a killed stop hook bypasses that cleanup, operation pruning removes raw files for terminal owner.exec
  records and orphan raw files older than 30 days; it preserves every nonterminal record's raw files.
  There is no aggregate log budget. Unrecognised secrets may remain in the private log. A unit stopped at its time limit (90
  minutes by default, at most 6 hours) is `unknown`: its effect may be partial, and the same
  instruction does not run it again until it is checked and resolved.
- `admin_cancel` stops the unit. A stop of all administration lets it finish.
- `secrets.reveal` is a root step: it reads one vault value (a catalog binding as root, or a Password
  Manager name, optionally a history `entry`, through the broker's `pm.get`)
  and hands it to the relay in a sealed memory file, never in JSON text. The relay sends it to the
  owner's DM as exact, copyable text: plain text without a parse mode, a label line before the value
  and a line after it, and one `code` entity over the value, counted in UTF-16 units. OS messages
  to the owner's DM allow copying, forwarding and screenshots. The relay compares Telegram's copy
  of the message with the value and reports equality only; a message that does not hold it exactly
  is deleted and the reveal fails. A value too long for one message (4096 UTF-16 units with its
  label) is refused before anything is sent, never split. The value never reaches Hermes, the record
  or a log; the message stays in Telegram until the owner deletes it.
- The Password Manager rows (`secrets.pm.*`) are root steps and clients of the secrets broker, under
  the compatibility broker caller `hermes`: none opens the store or reaches Infisical itself, and each request carries the
  operation id as its audit label. Admitted requesting agents may read values (OD4), but none enters the
  operation record. A value the requesting caller sends (a password, a note, an import's digest) is declared ephemeral by its row
  and travels to the step in a sealed memory file on its stdin. A value a row returns
  (`secrets.pm.value`, a proposal's old and new values) goes back once, through the pipe of the
  waiting caller (`systemd-run --wait --pipe`), and never into the operation's arguments, digests,
  plan, result, notice or log. `secrets.pm.password` still takes the value from the owner's own reply
  to an OS request in Telegram, handed over the same way: the relay passes the reply to admission as a
  sealed memory file, and admission checks that the operation still waits for exactly that prompt.
  Nothing is staged on disk. No row changes a Default: `secrets.pm.default.propose` proposes, and the
  broker applies the change only on the owner's confirmation. Removing an entry, an account or a field
  is class D: the owner gets its notice first, and it stays restorable for 30 days. A write whose answer
  was lost is `unknown` and never replayed.
- `owner.file.send` is a root step too. Root never opens a path in the owner's home: the file is
  read as the owner, in the same confinement as the owner probes (no sudo, `~/.ssh` and `/run/user`
  hidden), component by component without following links, and only under `~/archive`, `~/evidence`,
  `~/dev`, `~/worktrees` and `~/.cache/om/tasks`. Root scans the file for credentials (what
  reads as text, UTF-16 with a byte-order mark and Latin-1 included; a refusal names the first
  line), writes the bytes into a sealed memory file and passes its descriptor to the relay, which
  checks size and digest and uploads it to the owner's DM alone. Nothing is staged on disk. Hermes's
  own `ProtectHome=tmpfs` is unchanged: it never sees the owner's home directly. Through OM Browser's DevTools,
  desktop input can show the files the browser unit reads ([OM Browser limits](../browser/BROWSER.md#limits)).

<a id="the-telegram-chain"></a>

**The Telegram chain.** The OS relay (`om-telegram-relay.service`) is the only holder of the bot
token and the only poller of the bot.
- **What Hermes gets.** The gateway talks to the relay on loopback with a client token, so it does
  not hold the bot token. The relay answers Hermes only for the owner's private chat, and blocks
  webhooks, log-out, pins, forwards and edits of OS's own messages, and quotes (`reply_parameters.quote`)
  of OS's own messages or of a secret-bearing message: Telegram refuses a quote that is not in the
  message, so a quote could test a guess.
- **What the relay attests.** It records owner-update identity for 14 days: the original update and
  message ids, the date, the reply-to, a text digest and literal cleanup choices. Existing structured
  handover retains bounded ordinary owner words after protected-input interception; unavailable
  or secret-shaped words are never reconstructed. Served-number mappings and the last handed
  entry preserve source identity across re-offers, never choosing a newer held input.
  Pending delivery/status edits retain their metadata longer, without renewing the source date or
  authorization. Admission asks it (`ingress.get`) whether a request's source names such an update.
  For `relay.work` text replies and target choices, the authenticated relay instead includes its exact
  ingress answer and bot identity in that request: the capped admission unit cannot reach the control
  socket. Admission accepts only identity `ok`, the matching update and validated source fields/words.
  This request-scoped answer replaces only that exact `ingress.get`; every other callback retains its
  existing boundary. Missing attestations use the old callback and fail closed when it is inaccessible.
  No group, capability or socket permission is widened.
- **Model-free Telegram entries.** The relay handles the [control contract](../agents/ROLES.md#stop-pause-and-resume),
  native status, work-board and Needs-you entries without a Hermes turn. Old `ce1:` approval buttons
  are answered as retired and reach no one.
- **Secret-bearing messages.** The relay marks every reveal, and every answer the owner gives to a
  OS request, by message id (ids only, across restarts). A reveal's mark and the mark of an answer OS
  deleted are kept 14 days; a reveal is also recognised by its own shape (an unprotected text form), and a
  Default confirmation by its fixed first line, after the 14 days or if a crash lost its mark between sending
  and marking. An answer OS could
  not delete keeps its mark with no age limit (the 10,000 newest), and so does a message OS withheld
  because it may be a code or a password, from the moment it is held. At start the relay marks again
  every answer its requests record (`auth.json`), so a mark whose save failed is not lost; a failed save
  is retried and shown as `redaction: unsaved` in the relay status. An unused answer no request records (a
  reply to an OS prompt whose record is gone) is kept by id in `auth.json` until its mark is saved. Until a
  restart could tell that a message OS did not use is secret (its mark saved, `auth.json` recording it, or
  the message deleted), the relay does not acknowledge its update to Telegram, so after a restart Telegram
  offers it again and it is marked again; while that lasts the relay reads no updates beyond 100 newer
  ones. An owner message whose id is marked is never offered to Hermes when Telegram offers it again after a
  restart. The same rule covers every reply to an OS request that OS did not use (one that came late, after a
  cancel or the request's expiry, from another thread, or that OS could not record): it is acknowledged only
  once a restart could tell it is secret. An answer to an open request is used once: its request records the
  update that answered it before the value is delivered, so it is never held, used or offered again after a
  restart. A plain message that may have been sent before the relay started (offered again after a restart, or
  sent while the relay was down) is never ordinary input when a code or password request that existed then could
  have wanted it, even when neither id store could save its mark. Telegram dates whole seconds by its own clock,
  so any message it dated up to 60 seconds after the second the relay started counts as such. The request's own
  record, saved before its prompt was sent, keeps it from Hermes until that request stopped wanting an answer
  (answered, cancelled, refused or expired, plus the same 60 seconds), and it is dropped unused with a notice; the
  owner sends it again if it was meant for Hermes. In the first minute after a start, a plain message no open
  request wants therefore goes to Hermes unless such a request ended less than a minute before it. If `auth.json`
  cannot be read at start, every such message is kept from Hermes. This assumes Telegram's clock and this
  machine's agree within a minute when the relay starts. A request whose record cannot be saved sends no prompt. While neither `sensitive.json` nor
  `auth.json` can be saved, an answer waits with Telegram, the relay reads no updates beyond 100 newer ones,
  and the status shows `redaction: unsaved`; an answer OS could not record may be used once after a restart
  if its request is still open then. If `sensitive.json` cannot be read,
  the relay fails closed: every copy of an owner message reaches Hermes as the placeholder, every
  external quote is dropped and Hermes may quote nothing (`redaction: fail_closed`), across restarts. To
  accept that the lost marks are gone, the owner stops `om-telegram-relay`, removes
  `/var/lib/om-telegram/sensitive.json` and starts it again. Before any update or Bot API
  answer reaches Hermes, a copy of such a message in `reply_to_message` or `pinned_message` keeps
  only its ids and a fixed placeholder text, and a `quote` of it is dropped. This covers replies,
  quotes, edits of replies and pins, and it happens before a message is held while Hermes works.
  Text the owner copies out of a reveal and sends again is an ordinary message.
- **OM Browser requests and protected input (#137).** The OM Browser controller asks the owner through
  the relay's `browser.sock` (`/run/om-telegram/browser.sock`, 0660, group `om-browser-auth`, whose
  only members are the relay and the controller unit). A peer is served only when its
  `SO_PEERCRED` uid is the owner's and admission, reading the process its pidfd pins, classifies it
  as `CE BROWSER CONTROLLER` (the relay itself cannot read another user's `/proc`). The relay sends
  fixed prompts only, with the controller's labels escaped as plain text: a 2FA code request the owner
  answers by replying to it, or a human step (passkey, device approval, CAPTCHA) with Done / Cancel
  buttons under the `ce2:auth:` prefix and a single-use random nonce per request. A saved-password
  login asks nothing (OD3): the approval kind and `auth.source` are gone, and a tap on an approval card
  an earlier release left in the chat is answered as retired and acts on nothing. A button counts only
  from the owner, on that exact message, in the owner's private chat, never an inline or inaccessible
  message, and once; every tap is answered. A controller has at most 3 pending requests and 5 new ones
  a minute. Hermes can neither send `ce2:` buttons nor answer OS's callbacks.
  The controller may send `code.notice`: why a page that asks for a code brought no code prompt. It carries a
  login ID, bounded task, service and reason labels and the page origin, asks nothing and has no answer controls.
  It shares the five-a-minute notice limit below and is sent once per login.
  - An answer is decided in the relay's poll, before routing, the ingress record, busy holding and
    Hermes, so no digest of a code or password is ever stored. It binds only as a fresh `message`
    from the owner in the private chat, replying to a pending, unexpired, unanswered OS prompt, not
    forwarded, not via a bot, not from another topic or an external reply; the value is the message
    `text` exactly (never a `quote`). It is used once: the request records only ids, state, Telegram's
    date of its prompt, when it stopped wanting an answer and the update that answered it, before the value is delivered, so a restart never
    replays it.
  - A request and its button nonce are recorded before its prompt is sent, and a prompt is sent once: a
    send that fails or whose answer is lost leaves the request undeliverable, never resent. A reply to a
    OS prompt that names no open request (its send receipt was lost, it came before the prompt's id was
    recorded, or the request's record is gone) is known by the prompt's `ce2:auth:` button or its fixed
    text, and is an unused secret answer: never used, never offered to Hermes or recorded in the ingress,
    deleted where possible, and the owner is told. An external reply to a bot message while a code or
    password is asked for is an answer from another thread. While a prompt whose send receipt was lost
    may be in the chat, a plain message it could want is withheld as well, with only Send to Hermes
    offered, and dropped when that request ends. An external reply is judged by the requests that were
    asking when Telegram dated it (never one whose prompt Telegram dated later), so it is decided the same
    way if Telegram offers it again after a restart. An answer offered again after a restart whose id OS
    already marked is never used; if its request is still open, the owner is asked to reply again.
  - Codes and human-step answers go to the controller's socket, `/run/om-browser-api/control.sock`, after the
    relay checks that it is served by the owner's uid; a password goes to admission as above. When
    the consumer is unreachable or refuses, the value is dropped and the owner is told OS did not use
    it. An edited reply, a forwarded or wrong-thread reply, one to an expired, cancelled or answered
    request: none is used, none reaches Hermes, and the owner is told why.
  - A plain message (not a reply) while a code is asked for is not bound. A code-shaped one, or any
    text while a password is asked for, is held back from Hermes with a one-tap choice: use it for
    that request, or send it to Hermes. Its text is held in memory only, while Telegram keeps the update
    (the poll offset waits for it), and its id is marked secret-bearing from the moment it is held. When
    no request can use it any more it is dropped, unused and not sent to Hermes. Offered again after a
    restart, it is held again while a request can use it, and otherwise dropped the same way, also when
    neither its mark nor its request's record of it could be saved (its request's time decides); Send to
    Hermes takes its mark away (unless it was edited while held). A message already offered to Hermes
    before a restart is offered again, never held.
  - The relay deletes the owner's answer once, best effort; a failed delete never fails the login and
    is never retried. Telegram bot messages are ordinary cloud messages, not a Secret Chat: deleting
    a consumed code or password removes it from the chat, but OS cannot prove what Telegram or the
    owner's devices still hold. The message passes through Telegram's servers and may show in the
    owner's notifications and on their other devices. This is the transport the owner chose for these
    answers, stated here once (R13); OS does not refuse a login because of it.
- <a id="default-confirmations"></a>**Default confirmations (PES #149).** An agent's change of a Password
  Manager Default takes effect only when the owner confirms on its actual Telegram/UI channels (OD14); the owner's
  own changes need no confirmation ([SECRETS.md](SECRETS.md#default-changes)).
  - **The request.** Only the secrets broker asks: `confirm.request` on the relay's `control.sock`, which admits
    uid 0 alone, with the old and new values in one sealed memory file and never in JSON text. The broker's
    unit reaches that socket through the groups `om-admin` and `om-browser-auth`, not a capability:
    `CAP_DAC_READ_SEARCH` would let it read every file, and every other socket open to those groups classifies
    its peer and serves the broker nothing. The relay checks the request's exact shape: the proposal id, the
    account and entry ids, a 32-hex nonce, an expiry of at most 15 minutes, the proposer as one of OS's own
    four phrases, and each value nonempty UTF-8 without NUL, at most 4096 bytes. Under the store lock, the broker
    limits nonexpired pending proposals to ten across both partitions and all confirmation channels;
    `proposal_limit` refuses before another proposal is stored. The relay independently limits its waiting
    confirmations to ten.
  - **Display safety.** Plain text, no parse mode, no buttons, no inline keyboard or `force_reply`, and fixed
    first and last lines OS recognises after its record is gone. The account's label, site and username stand
    each on its own line after a fixed caption, at most 100 characters, with line breaks, bidi and format
    controls, `U+2028`/`U+2029`, piles of combining marks, every space separator but the ASCII space and blank
    fillers (`U+3164`, `U+2800` and the like) shown as visible escapes, and a run of spaces shown as one. The
    first and last lines and the Old and New captions are bold entities, which plain-text labels cannot make, and
    each label is an italic entity, so a label that a phone wraps onto a line of its own still cannot pass for a
    caption or another line of the message. A notification preview shows no formatting; the opened message does. Each value stands alone on its line as one `code` entity, exactly; a value
    holding line breaks says so in its caption. The text is measured before sending: over one message is
    `too_long`, and nothing is sent. Telegram's returned copy must equal the sent text, each code entity each
    value (compared in constant time), and the bold and italic entities those OS sent; otherwise the message is
    deleted, or withdrawn without values, and nothing can be confirmed in Telegram. An `unavailable` or `too_long`
    result may leave the proposal on the Passwords page's card only, within the broker's cap; relay `rate_limited`
    refuses the proposal without a UI-only fallback and removes that never-delivered record and its held value;
    the nonsecret audit keeps the refusal's diagnosis. The message is sent without
    content protection so the owner can copy the
    values, is marked secret-bearing and OS's own (Hermes cannot edit, delete, quote or forward it), and a
    reply to or quote of it reaches Hermes only as a placeholder.
  - **Who can confirm.** The answer is decided in the relay's poll, before routing, the ingress record, busy
    holding and Hermes. It counts only as a new text message from the owner, in the owner's private chat,
    replying to that exact message, not edited, forwarded, quoted, sent via a bot or as an external reply, and
    before expiry. `yes`, `y` and `confirm` confirm; `no`, `n` and `decline` decline; any other text gets a
    short notice and the proposal stays open. A plain "yes" that is not a reply goes to Hermes and confirms
    nothing.
  - **Recording it.** The relay consumes the request first (single use, persisted like a code request across
    restarts), then connects to the broker's relay socket, `/run/om-secrets/relay.sock` (root:om-telegram
    0660), checks that root serves it, and sends `pm.confirm` with the binding (account, old entry, new entry
    and the proposal's nonce) and the Telegram ids as evidence, its credentials on every message. That socket
    serves the relay's own unit alone (uid `om-telegram`, NoNewPrivileges, its cgroup) and only `pm.confirm`
    on channel `telegram`; the broker's main socket never serves the relay, and no other caller may confirm through
    the relay socket (`refused`). The authenticated `owner_ui` caller confirms on channel `ui`, under the private
    UI's existing session and request checks. The relay never sends an answer twice: a lost answer or a restart while recording leaves the
    message saying the outcome is unknown, and the proposal's status tells it.
  - **What the broker refuses.** No confirmation at all: every direct Default change by Hermes, an admin agent,
    an Orca agent or a coding worker is `confirmation_required`. A forgery: no agent context can reach
    `pm.confirm` or the relay socket, the nonce is in no answer or message, and a reply to a look-alike message
    Hermes sent binds to no OS record, so it is deleted unused. A replay: a decided proposal is
    `proposal_used`. Another account, entry or message: the binding and the prompt's message id must equal the
    proposal's exactly (`binding_mismatch`). An expired one: 15 minutes by the broker's own clock
    (`proposal_expired`). A stale one: the Default is no longer the old entry, the new entry or the account is
    gone, or the account changed partition (`proposal_stale`). A stand-in: an agent's account that fills a password
    (its own Default, or an SSO account's identity provider account's), in either partition, at a place another live
    account holds (a username, compared without case, edge spaces or invisible characters, at an origin or site), at
    any origin or site a removed account holds or such an account left in the last 30 days (whatever the username,
    since a login alias is the same identity), or at a removed or moved-away path, by re-adding, moving, editing,
    importing or restoring; and an agent's change to the sign-in method or provider of an account whose login fills a
    password (`replaces_account`). A login that names no account also counts the accounts that held its origin in
    those 30 days (`ambiguous_account`), and one that names a path counts those that left it in either partition
    (`ambiguous_path`).
    Each refusal and decision is in the audit; none changes anything.
  - **What it does not do.** It stops an agent from changing the Default by itself; it does not hide the
    values, which agents may read anyway (OD4). It binds the broker's callers, not root: an owner-level
    command that uses sudo (`owner.exec`, an admin agent) can change any local control, the store included
    ([what remains](#the-administrator)), and trusted Orca can do the same with sudo; explicit coding workers remain confined. This Default policy is cooperative for root-capable agents. The message and its values are an ordinary Telegram cloud
    message: OS edits it to the outcome without the values and deletes the owner's reply where it can, but
    cannot erase what Telegram or a device keeps.
- **What the relay sends for OS.** Notices before disruptive work; results, replying to the owner's
  message; documents (`document.send`: one sealed memory file per request from root, re-hashed,
  owner DM only); reveals (`secret.send`, above); OM Browser and enrolment prompts and Default
  confirmations (above); and the single custody delay or stale-cutover notice.
  Every covered input enters private 0600 `pending.json` after redaction and before Telegram
  acknowledgement. A baseline and every served-number mapping are saved before exposure. Only one
  covered input is offered between turns, on a fresh idle gateway. Confirmation is a rise above the
  saved baseline in distinct native user-message ids; compression copies cannot raise it. The
  relay-only admission read uses standard-library SQLite in read-only mode with a two-second busy
  timeout, fixed owner/chat/date constraints, safe file checks and the managed-bot identity, which
  the relay attests on its own kernel-pinned request: admission makes no call back to the relay, so
  it needs no relay control access and never waits on the relay's custody lock. It
  imports no Hermes code, returns counts only and refuses a read that would create WAL/shm files.
  The existing root-only relay control socket also fences exposure for the managed pristine
  cutover; its bounded hold changes no owner source or operation authority.
  Unknown store/runtime state holds input and never confirms or re-offers it. Payloads stay until
  confirmed or cancelled by `/stop` or `/new`; metadata keeps its original source age. Re-offers
  use increasing served numbers and can run a turn twice. Re-offered handovers reuse existing
  same-update records without new authority; typed operations deduplicate identical inputs only.
  Immediate controls retain offset acknowledgement and can be lost if Hermes crashes at that
  instant. A stored row proves Hermes took the input, never that the work finished. The precise
  retries, controls, limits and pristine cutover are in [HERMES.md](../agents/HERMES.md#at-least-once-owner-input).
- **Residual: the token was exposed before setup.** The model could read the bot token from the
  gateway's `/proc` environ until setup moved it into the relay's custody. After setup the owner
  revokes it in BotFather and stores the new one with `sudo omctl host hermes telegram apply`;
  the bot and the chat stay the same. Until then the relay reports custody
  `relay-only-previously-exposed`, which the monitor shows as WARN. The
  relay keeps the sha256 of every token that was ever in Hermes's environment and refuses to accept
  one again.

<a id="executors"></a>

**Executors.** A typed step runs in a transient unit outside the requester's cgroup and lifetime.
Unless it must be root (root steps, below) or runs as the owner (above), that is a `om-govx-…`
unit:
- **Identity:** a dynamic uid of its own per step.
- **Confinement:** no capabilities, NoNewPrivileges, no home; only its own processes visible; no
  system bus; no route to the LAN, the tailnet or local services; root-owned code started with
  `python3 -I`, refusing any writable import path; a clean environment.
- **Instructions and credentials** arrive as files in its private credentials directory, put there
  by systemd from the root-only credential service. That service delivers once per step, only while
  setup is recorded and administration is not stopped, and only a credential the step's row lists in
  the capability table that the secrets catalog admits for the admin executor. It reads the owner's
  native login (gh's `hosts.yml`, an SSH key) without following any link, at effect time. Nothing
  secret appears in a command line, a unit property, a record, a reply or the journal.
- **What the boundary probe proves.** `sudo omctl host admin probe` shows, on this machine,
  that a process confined like the Hermes gateway and one confined like a coding worker can neither
  read an executor's environment, memory or credentials, nor attach to it, nor reach the credential
  socket, the admission socket or the store.
  - Require installed probe evidence before treating executor egress as verified.
- **Residual.** An executor that runs git, ssh or an HTTP client holds that operation's credential
  while it runs, so a defect in those programs exposes that one credential. The dynamic uid stops it
  spreading to later operations or persisting.
- **Egress.** A `om-govx` unit may reach the internet (GitHub's API), never the LAN, the tailnet or
  local services; DNS goes through the local resolver stub. An edge step may also reach the accepted
  policy's edge address, and nothing else.
- **Root steps.** OS's own root operations (release installs, maintenance, unit starts, a Hermes
  restart or setting, Orca maintenance, the full host check, a reboot, `secrets.reveal`,
  `owner.file.send`) run in `om-govr-…` units, as root. The Orca updater's
  governed path accepts only such a unit (root, in a `om-govr-…` cgroup) and a drain gate passed
  as a function; its interactive path still asks DRAINED and still refuses Orca and workers.
  That is no sandbox. They are bounded by running only root-owned installed code with `python3 -I`,
  only the step the plan bound, with a clean environment, NoNewPrivileges, and credentials only
  through `LoadCredential=`. A family front started after its blocker settled, such as a Pod start,
  runs in a `om-govf-…` unit, which starts the owner-confined units itself. The boundary probe
  covers `om-govx` units only.

**Orca session recovery.** A private root-owned manifest records only native role/terminal,
session/process, route and fixed launch metadata, never prompt text, transcripts, environment
values or secrets. Director and repository leads retain their exact existing role authority and
reciprocal protected window receipts. A coordinator can receive the fixed Pod-resume instruction
only in an already restored receiver: its sealed session/file identity, route, worktree and kind must
join one current local Pod objective and native Run receiver, with replacement incarnation/process
and a fresh empty composer. Every effect retains the original window source/epoch/cancel checks.
OS creates no coordinator terminal, takes over no Run and executes no Pod continuation itself.
Workers, reviewers and ordinary tabs remain held for manual recovery; labels never authorize actions.
Any doubt yields generic held/readback. Orca's missing exclusive restore claim and the exact
proof requirements are described in [session recovery](../agents/ORCA.md#restore-agent-sessions-after-maintenance).

#329 native screen confirmation runs before provider route/footer consumption in the new role-child
observer and outer verifier, with the fixed Hermes callback only for Hermes. Its total budget is
capped at ten seconds and the existing admission deadline; it provides no route/session/process/Run
authority. Every positive closed identity field, current source/epoch/cancel check and actual empty
composer guard remains. After awaited frame/route work, a fresh pinned identity fence precedes the
nonblocking records-only source fence and fixed input. These sequential native operations are not
atomic. Claude per-invocation false settings/statusLine and override removal do not permit clearing
or ignoring real draft text. Exact HOLD codes and manual commands remain in the independent report.

The existing `om_orca_window` module owns the sole fixed-unit stop/start/restart port. A live
session-ending effect requires the current caller's existing admission, its window and the sealed
resume manifest before the unit command. Only positive native down/PID-zero/empty-cgroup facts permit
a recorded no-live skip. Interrupted recovery retains the current maintenance admission; every
older manifest retains its own original source/epoch/cancellation checks. Cross-window session
deduplication grants no replacement authorization and never replays an unknown launch or send.
Stop-only and final failed paths record holds without readiness or continuation authority; only the
notice's source check can accept a proved stopped window without an after part. Launch and input
checks still require readiness. This adds no principal, public command, executor or privilege.

A private same-operation lifecycle seal preserves the original pre-stop admission after its own
positive dispatched crossing. The first live caller/route/Run check is unchanged and remains after
capture waits at the first stop. The seal binds original operation/plan/args/source/epoch, fixed
updater targets, original window and the actual root executor's native cgroup unit/invocation;
caller environment assertions supply no identity. Only start, acceptance, rollback, final stop and
prior-release restore can be claimed, once each. Read-only acceptance probes consume no new claim.
Same-operation compensating stops advance the current window with only unconsumed IDs. Another
operation/executor/unit, changed target/plan, old window, foreign boundary, final settle or epoch
change refuses. An orphaned or unknown intent never authorizes blind replay. No seal can authorize
role-child admission, tab input, a new action or another unit; those retain their own exact guards.
Factual journal/result writes cannot refill a grant or prove readiness. Existing updater policy,
start authorization, deadlines and rollback checks are retained.

Project-policy writes happen entirely before the first boundary seal under the live admission and
pinned native executor. Preparation checks drift before effects; unattended drift never prompts for
REPLACE. Shared managed-file writes use an optional installed-code guarded atomic writer, with all
other callers keeping their defaults. Directory/permission changes, retired-file removal, ledger
writes, reload and failure cleanup retain their own final fences. The project-policy writer is
closed after crossing; forward and prior starts perform read-only policy equality checks. A
mismatch can enter guarded rollback but cannot authorize new policy content. Policy generation
uses the installed OS template/configuration, independently of the selected Orca binary.

The monitor's maintenance-hold sweep is report-only. Neither expiry nor an ended operation can
authorize an automation enable; only the owning operation's guarded cleanup or a fresh explicit
resume can release it. Existing owner notices and needs-you rows retain the recovery instruction
and typed request shape, which contains no manufactured authority. Known sent/unknown notice
results suppress repeat delivery. Non-maintenance records remain outside this sweep.

Hold inventory uses the supported strict Store read and validates hold structure. Unreadable or
invalid records produce a typed unknown result with a count, never an empty list; status and the
existing notice/needs-you path preserve that uncertainty and a fixed readback command. Only a
successful strict empty read permits the positive no-hold claim. Unknown inventory cannot enable
or release an automation.

Every maintenance read boundary separates absence from unknown with one typed result: the Orca
process census (a complete cgroup walk; only a vanished process is gone), the hold directory and
record shapes, the pending-activation marker, the profile index and listing, the resume root and
manifests, native automation and terminal lists, and readback facts. Unknown is busy at the stop
gate, a refusal for activation, update snapshots and profile choice, and a held or reported state
for holds and recovery; it is never empty, absent, succeeded or exited. Readback proves success
only from the operation's own crossed grant (well-formed window
ids), pinned journal and recorded final acceptance. Failed final checks fail definitely
and keep the hold. Staging and retirement re-check the current pre-stop authority before each
mutation, and Path B re-reads its owner parent inside the final record-lock admission. An Orca
restart without complete window recovery proof holds every role and coordinator with its command
and never enters the role/Pod fallback, which remains for reboots with a complete retained restart
proof; authority holds keep their own reason first. That hold names its reason
(window_recovery_unknown), gives each coordinator its exact readback and records the existing lead
notice for when each lead is back; recording or delivering it resumes nothing. Retention keeps any maintenance record that may still own a pause.
OS 4.6.168 retired conditional maintenance, which produced those lead-continuation notices
(#403, #347).
The public Store status projection does not count unreadable operations
(#348).

Report/manual generation is pure and precedes every held/unknown write, independent of native or
catalog availability and notice success. The original owner/read command survives moved anchors.
Definite sent and durably returned unknown native results suppress resend, including controller
crashes before manifest settlement; intent/unsent/failed attempts retry with the same existing
native idempotency reference. Native.notice only delivers prepared text and persists its result in
the existing private UI notice. Original source/epoch/cancel guards remain required at UI and relay
ports. No new principal, public UI route or executor is added.

Current protected source checks bracket native reads and repeat at each mutation port after
preparation. Owner-notice row creation repeats its records-only check inside the existing store
lock, before any row write; its private callback is not public input. Role admission/receipt
writes have the same leaf check, and every native role write repeats its existing effect binding.
Factual window/progress/receipt records confer nothing alone. Revoked automation cleanup retains
the owned hold; missing mutation versions never authorize an enable. Fixed Claude launch
environments remove `CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION` in addition to the per-invocation false
setting, without changing global configuration or claiming that a launch request proves an empty
composer.

The credential service retains its existing sandbox, which cannot reach the service manager, so it
cannot observe a native caller. Protected record checks still run at delivery, under the store lock.
The dedicated root-entry case is:
- the secret-free root step instruction of `dev.orca.maintain`, whose root
  entry performs the mandatory native caller/source/plan binding before effects, after waits and
  at its final gate.

For other already-admitted typed callers on governed executor steps, the launcher records a digest
after its native check. For `om-govx` steps, the launcher makes the final native caller observation.
The digest binds the protected operation, exact unit, step and credential set. Delivery rechecks the
saved proof and the protected role, caller, source and cancellation records under the store lock before
reading any credential. Only registered executor steps, the known intermediate probes, the
`git.push` bundle and the write policies below qualify. Root steps repeat native binding before effects. For `dev.release.install` (admitted via the sealed
`oq-…` ship card) and `dev.system.maintain` (admitted via confirmation card), the root executor
rechecks the proof and protected records under the store lock after preparation, just before launching the
update. This adds no callable row. The Director still cannot use `owner.exec`,
secrets or repository rows as typed operations. Refusal diagnostics are bounded and redacted and
contain no payload.

**Public GitHub writes.** In a managed seat, use the PATH version of `git push`.
Git adds a configured pre-push hook alongside the repository hooks. It reads
Git's actual ref updates, including tags. Keep verification on. GitHub CLI reads
visibility from GitHub with a 30-second cache. Public pushes refuse LFS pointers.
Direct LFS pushes and LFS upload hooks require a proved private remote.
Unknown visibility stops the write. Governed issue, comment and pull request writes
check the final payload. Governed `git.push` checks verified objects inside the
executor before dispatch, even though that push disables hooks. These steps receive
the policies through the existing credential socket. Probes and readback receive neither.

Use the PATH version of `gh` and put the command and subcommand before the flags.
The guard reads the actual subcommand's flags from its help. Unreadable help,
unknown options or extra arguments (except release asset arguments on `release upload`,
`release create` and `release delete-asset` against proved private targets) stop a write
even in a private project.
It checks the checkout, environment default, explicit repository options and GitHub
addresses together. A private destination never cancels a public one. Only listed
reads and local sign-in commands pass directly. Unlisted writes require proved private
targets. REST template generation, public creation from a template and changes to
public visibility are refused. Explicit private creation may use a template.
Public writes run with prompts disabled. For a merge, specify the merge method
so the CLI cannot ask for new text after inspection.

For a public issue, pull request, review, comment or release, supply explicit text.
Use `--repo OWNER/REPO`, `--title` and `--body` or `--notes` as appropriate.
`--body-file`, `--notes-file` and REST `gh api repos/OWNER/REPO/… --input -`
keep the inspected bytes in memory until the CLI reads them. Public REST writes
are limited to explicit issue, pull request, comment, review and release fields.
`PATCH repos/OWNER/REPO` may change only `pull_request_creation_policy`, alone.
`POST repos/j3w1/<name>/statuses/<40 hex>` is also permitted (on both public and
private repositories) only via `-f`/`--raw-field` with `context` set to `Pod gate`,
`state` set to `success` or `failure`, and `description` of at most 140 characters
(checked by the word list on public repositories; `--field`, `--input`, `@file`
and custom headers are refused).
Repository protection `PUT` writes (`interaction-limits`, `actions/permissions`,
`actions/permissions/workflow`, `actions/permissions/fork-pr-contributor-approval`)
and `POST`/`PUT` `rulesets` writes with `--input` are also permitted with fixed
fields, scanning every key and value inside ruleset JSON while keeping nested JSON
refused on other REST writes.
Taking a pull request out of draft with `gh pr ready` publishes no new text.
An editor, web form, generated notes, uploads and publication of draft releases
are refused. Write the full command when an alias cannot be checked, even when
the current repository is private. `gh co` must resolve to exactly `pr checkout`.

Give `gh repo create` an explicit visibility. Public repositories must start empty.
You can connect a local checkout with `--source` and `--remote`, then push separately.
Public names, descriptions, homepages and topics are checked. The guard refuses
to make an existing repository public.

The guard protects against mistakes by our agents using normal `gh` and `git`
commands and OS operations. Someone deliberately running the underlying binary,
changing PATH or using the website can bypass it. It cannot read words drawn into
pixels. An SVG that embeds a picture needs visual review too.

The lead maintains two root-owned files under `/etc/om`, mode 0640 with the
owner's group. Never copy them into a repository, report or message.

- `private-words` is UTF-8, one `literal:TEXT` substring or `regex:PATTERN` Python
  expression per line. Both ignore case. Everything after the colon counts.
  Blank lines and lines starting with `#` are ignored. The rule number is the physical
  line starting at one. An empty, invalid, missing or unsafe list stops public writes.
- `picture-reviews` contains one JSON object per line. A named reader looks at the
  picture or other unreadable binary. The lead records `reader`, relative `path`, lowercase `sha256` and calendar
  `date` (YYYY-MM-DD). The scanner never records a review. Changed bytes require
  another look. A blob in the proved public base needs no new review.

Before publication, run the normal `tools/check-secrets.py` gate in the source tree.
Then run `python3 -I tools/check-public.py DIRECTORY --result NEW_FILE` against the
plain export. This checker also activates rules prefixed with `#copy ` in memory,
keeping their original line numbers. The ordinary push check treats those lines as comments.
Repeat with `--refs` on the committed repository for all local
branches and tags. Choose a new result file outside the target each time. Exit 0
means clean, 1 means blocked and 2 means a usage or report error. The check applies
the secret patterns before the private rules, including to removed content, SVG text,
PNG metadata and ZIP, gzip and tar members. It stops at four archive levels, 16 MiB
per file, 256 MiB total scan budget or a two-second pattern budget per text.
Other binary formats, including fonts and unsupported archives, require review by checksum. A matching path
and its descendants each appear as `file-` plus the
first 12 hex digits of its relative path's UTF-8 SHA-256. Use the reported location,
line and rule to fix the source locally. Never paste a match into a report.

**Pushes (`git.push`).** The commit lives where coding workers can write: they can change its
checkout's refs, configuration, hooks, fsmonitor and replace objects. So OS trusts only the bytes of
objects that hash to their ids.
- At request time a confined, network-less reader re-hashes the commit, and the plan binds its tree
  and parents.
- The bundle is made as the owner, without privileges or a network, in a scratch repository that
  only borrows the checkout's object store. The checkout's configuration, hooks, refs, grafts,
  shallow file, commit-graph and multi-pack-index are never read.
- The executor verifies the bundle in a private repository with no Git configuration, hooks,
  fsmonitor, filters or replace objects, allowing only https. It fetches the base from GitHub,
  checks the commit against the plan, runs fsck and checks for a fast-forward before it pushes. The
  refspec has no `+`. Push and pull request creation admit task branches under `om/`, `hermes/`,
  `orca/` and `agent/` after rejecting `main`, `os/` branches, `orca/ce-lead` and
  `orca/ce-director`. The plan names the full commit, because a 12-digit prefix can be ground to
  match another commit.
- A commit that changes `.github` since GitHub's base is refused (`workflow_change`) unless the
  request states its `consequence`, which the owner is told first: a pushed workflow runs on push
  with its own permissions, before anyone reviews it, and could land a change on `main`.
- The token reaches git only through a credential helper that reads the file systemd delivered and
  answers for github.com alone; it is never in a command line or an environment.
- **Residual.** Reconcile reads a branch back without a credential. At boot it has no network at
  all, and from the owner's `reconcile apply` it can read only a public repository, and only to find
  success. An interrupted push stays `unknown`, holding its branch lock, until it is checked and
  resolved; it never becomes success by assumption.

**Restricted gateway.** The executor pins the gateway address, dedicated user and host key.
Its unit can reach only that address. The account must enforce a forced command and a narrowly
scoped sudo rule. Do not use a general administration key. The caller sends JSON over stdin,
never remote shell words. A refusal, malformed response or missing proof leaves an effect
unconfirmed. A compromised gateway can still misreport its state. Route observations and
a verified certificate chain provide different evidence.

**Admission concurrency.** Deduplicating and creating an open request happen in one store
transaction. Checking and reserving resources is another atomic step, released before any launcher
waits. A reserved detached launcher is consumed once; an unknown operation keeps its reservation.

**Uncertain writes.** The executor durably records its intent before a GitHub, Git or edge write.
A lost response, failed readback or unexpected exception after that leaves the operation `unknown`,
holding its resources and request identity. Only a proven refusal before dispatch, a native result,
a native readback or a resolution after checking the native state releases that reservation.
- A request is identified by its capability, inputs, initiator and source. One bound to a Telegram
  update or a GitHub object returns the first operation whenever that one started, so a retry, a
  redelivery or a resumed conversation never repeats it. Only work that ended with no effect may
  run again.
- A stable `client_ref`, bound to its initiator, names one intended action: the same reference
  returns the original receipt, and changed inputs are refused. A deliberate second action takes a
  new reference. Receipts keep this protection for their 30-day retention.

**Tools-only host maintenance.** A tools-only update (`--only`) updates developer tools in the owner's home
or builds OM Hermes (`--only hermes`) from `/opt/om-hermes`. It runs only the installed release's own
installers, or Hermes's protected copy of that commit, and refuses from anywhere else.

<a id="stop"></a>

**Stop.** The [single control contract](../agents/ROLES.md#stop-pause-and-resume) owns control
meaning and current owner-shell escape hatches; [ADMIN.md](../run/ADMIN.md#when-an-outcome-is-unknown)
owns native cancellation, transaction boundaries and uncertain outcomes.

**Monitor observations.** The [model-free monitor](../run/ADMIN.md#monitoring-and-reports) forwards
quoted observation data to the existing Director through exact WorkRecords/Path B receipts: the
Director (role record `director`). While none is registered the observation stays pending. An
observation is bound once and never retargeted, and it grants nothing.
It launches no new Hermes investigator. Historical investigation state and units remain readable
for settlement; unknown process state never proves exit or grants new authority.

**Delegated coding work.** A Pod objective the lead commissions runs as an ordinary Orca coding context:
trusted-owner authority, the owner's gh and cloud logins, and the assigned workspace convention. OS adds no sandbox inside it.

**Messages to a Pod objective (4.3.29).** OS's source-bound messages and returned results reach a
coordinator through its Orca Run mailbox. A short-lived OS relay terminal posts each one under that
terminal's own handle, never `--from`. Its request waits in `/var/lib/om/admin/relay`, the one
part of the admin store that is not root's alone:
- The folder is 2750 root:j3w1 and each file 0640, bound to the boot. The setgid bit gives each request the
  owner's group, so the broker that writes it needs no CAP_CHOWN (it has none). A request expires two minutes after
  it is written, and OS removes it once its relay is done; tmpfiles empties anything older than a day.
- Any process running as j3w1 (Orca terminals and their agents) can read a pending request: the same
  text Orca's mailbox then holds for every Orca process. None of them can write one.
- In that window such a process could run `om-hermes-relay send <operation>` itself. Orca would then
  record exactly OS's text from that process's terminal. OS settles the operation `unknown` (or delivered,
  when its own create reply was lost and that process ran in a new terminal in OS's canonical checkout)
  and never sends it again.

Orca's sender identity is attribution, not a boundary between the owner's own processes. A
coordinator treats a mailbox message as data, never as the owner's authority.

## Decision records

[Consent and yolo](../agents/ROLES.md#consent-and-yolo) owns the user and role contract;
[ADMIN.md](../run/ADMIN.md#consent-cards-and-yolo-operations) owns the commands. OS stores
confirmation and yolo-default decisions (and the lead-answer decisions an earlier release recorded) in the existing root-owned
`/var/lib/om/admin/owner-requests/oq-*.json` store (directory `0700`, files `0600`).
The service validates the exact decision shape and renders card text from its saved binding.
Only a nonce-bound option tap from the configured owner in the exact private chat/message
answers a decision card. Text, Other answer, Explain, `answer_in_tab`, an ordinary question
row or caller-written approval JSON grants nothing. A default card expires unanswered after seven
days, a [confirmation card](../run/ADMIN.md#confirmation-cards) after the time its class names. Answered
rows retain their original decision time and binding through compaction; supersession and epoch
retirement still apply.

OS relays no merge consent and no yolo scope to Pod. The owner-request socket refuses the
retired `owner.decision.verify` operation and the retired merge and yolo-scope card operations.
While AFK is active, Watch can answer an ordinary question with a progress option its asker typed.
The courier record carries no Telegram source, so it never passes as owner evidence, and the open
card still takes j3w1's tap. Protected flags, untyped options and stopping options keep a card waiting.
The owner-request store can also bind a question to a Pod objective, typed progress choice,
exact option and protected exclusions.
Watch asks a verified standing seat to select the exact open card's recommendation.
The broker binds the selection to the card, revision, Run and AFK window after checking
that the selector is distinct from the asking seat. The current Pod Run holder presents
the matching choice. Under the admin store lock, the broker consumes the selection once
and returns the active window ID, start time and owner start words. Money, secrets, REPLACE,
DRAINED, Default passwords and waivers remain owner decisions. A data-integrity mark admits only
another review round or a split.
Older or unbound cards also stay manual. Pod checks its own Run binding and records the
delegated choice separately from owner words.

The verifier's `drop-orphan` action verifies the caller against the
repository's protected standing lead record, live provider and local Orca Run, and binds
the verdict to the requested repository, objective and orphan Run. Pod checks the source
issue, missing worktree and unowned orphan Run before recording the drop.

The `dispatching-lead` action names the lead Run that launched a coordinator, so that Pod can
wake that lead when the objective closes. The launcher proves the calling lead and keeps its Run
on the coordinator's owner-private launch receipt. A resume copies it from the pane that held the
Run to the new pane's receipt, or to the adoption marker of a pane that Orca restored. The
verifier reads only the closing pane's own two records, and only when Pod's own log binds
the repository, objective and Run to that pane's worktree. Otherwise it gives no verdict and Pod sends no wake. The action grants no authority. Unsupported
actions and choices, including merge and Park, receive a refusal.

OS validates the optional `pending_decisions` and `decisions` arrays in single-objective
status as record data. Pod omits routine person decisions and bounds each delegated or
superseding row in that projection.
A merge follows j3w1's `merge_authorization` in Pod. A `consent` or `standing` row that an earlier
release stored is a record only. It loads and shows; the service closes it as superseded at the
relay's next read when it still waited for a tap or a delivery; a tap on its card is refused because
the question is no longer open; nothing verifies, delivers or cites it. This store supplies no
deployment consent, release consent or session authority.

The old `tasks yolo` / `yolo.json` policy store is retired: Pod 0.22 reads none of it, and OS
applies none of it to an objective. Agents cannot set, widen or renew merge defaults; j3w1 sets
`merge_authorization` directly in Pod or per objective tab. OS relays no revoke to Pod.

Lead answers of Pod 0.21 questions that an earlier release recorded are records only: OS no longer
delivers them, nor any other answer to a Pod 0.21 objective. A delivery due on one retires it as
superseded, once, and sends nothing new. Pod 0.22 keeps no questions.

These are cooperative controls. Existing same-UID native attribution still allows another
trusted `j3w1` Orca process to claim a coordinator/lead identity; trusted-owner sudo can alter
the root store. Root ownership and attribution are not
hostile same-UID/root isolation or independent proof of human authorship.
Exclusion forwarding is also cooperative: the lead must forward the new risky acts and
owner-only blockers in [Owner defaults](../agents/ROLES.md#owner-defaults), with scope growth and
existing consent/yolo boundaries still applying. Routine authorized secret/model use and
completed-objective disposal need no new confirmation.

## The dev phone

The dev phone runs as a privileged Android guest on dev's kernel. It may open host loop and
device-mapper minors in the allowed device classes, including minors allocated outside the guest.
j3w1 accepted that shared-kernel exposure under option A so apps can run
on the dev phone and agents can test them.

The owner's live Phone picture uses the Browser viewer's same-origin WebSocket session checks.
The selected phone, view lifetime and route bind the stream. WebSocket viewers receive picture
bytes only. Phone input still goes through the controller's current control epoch and picture
bounds, and Stop retires the stream. After two minutes without picture-stream bytes, the UI closes
the stream with a Phone idle reason. An open Phone view uses its existing reconnect path.

## OM Browser

The browser, session and parent-display services use separate `PrivatePIDs=yes`
namespaces and private `/proc` mounts. Direct path masks alone cannot stop same-uid access via an
outside process's `root`, `cwd` or `fd`; those processes must be absent from the untrusted view.
Launcher entry closes inherited outside descriptors before spawning children. The controller and
broker remain in the host PID view for kernel peer authentication. No shared PID
namespace or caller-written PID label replaces it. Namespace-local SingletonLock PIDs are checked
against host kernel profile holders before startup and by preservation, with unknown facts refusing
mutation. Process facts (managed cgroup, an explicit or environment-selected profile inode, any uid or
comm) only ever say live or unknown; "not in use" is the kernel's answer from the profile side: every
regular file of a complete walk (every folder, no name or depth exclusion, links resolved with a cycle
guard; a dangling or unreadable link or an entry bound is unknown, except a root `SingletonLock`,
`SingletonCookie` or `SingletonSocket` link whose chain, resolved by hand with a step bound, ends in
nothing or a socket and still does when revalidated at the end of the walk: Chromium's own metadata; a
repeating chain is unknown) is asked with `F_OFD_GETLK`, and any
held lock is live whatever its holder's uid, name, namespace or argv. With present, unheld `LOCK` files and no
positive holder, after one fresh check, a left lock is stale whatever PID it names. Without any `LOCK`
file (a crash during the first start) the lock PID's kernel facts decide (kernel thread, exe link, ESRCH
in a complete `/proc` view, its own held locks in `/proc/locks`); a lock-less Chromium there and
unreadable facts are unknown. Unknown exits 255, a failure the unit retries within its start limit; a
definite holder exits 13, a terminal skip. The window before a starting Chromium's first database lock,
modes that keep no database locked (not qualified), a tree an uncoordinated writer keeps changing during
the check, a tree holding mount points or other root-made constructs (beyond never reading free on what it
could not resolve), and deliberate sabotage are outside this accident guard, whose promise is about a
stable profile; Chromium's own lock handling remains. Loaded policy does not prove activation: status
reports the active namespace separately.
The fixed root condition reads only manager/self namespace kernel facts, then execs a permanent
owner/group/capability drop with NNP. Profile inspection starts only in the read-only owner helper,
which checks its real kernel IDs and privilege state. Missing/denied proof refuses as UNKNOWN.
An absent writable SingletonLock still requires kernel-holder observation before reporting free.
Source fixtures do not establish installed-service, Chromium sandbox or Owner acceptance.

The viewer checks identity at the tailnet boundary, then checks the exact origin, session and CSRF token.
For a named viewer, the TLS listener accepts only the configured SNI and the trusted proxy connection.
The gateway signs a request for that name. Its restricted account cannot use this grant to sign a wildcard.
The private key stays on the development host. Verify the name, key and trust chain before installation.
The owner's browser workstation ([BROWSER.md](../browser/BROWSER.md)) is shared by the owner, OM Hermes and the
coding agents. Its controller coordinates them; it does not isolate them from code that runs as the owner.

- Only the OM Browser units' group opens the browser's CDP and display sockets in `/run/om-browser`; every
  other process reaches the browser through the controller, its only CDP client.
- Root creates the controller's socket, `/run/om-browser-api/control.sock`, in root's folder, so no owner
  process can replace it and pose as the controller (to receive 2FA codes, for example). The controller
  classifies every connection from the kernel's view of the peer (`SO_PEERCRED`, a pinned pidfd, the
  cgroup), checks it again before every effect and refuses unknown contexts; what a client says about
  itself is a label, never authority.
  OM Browser's readable identity is display-only data read by OS code from Orca's records for the
  agent's own terminal, then sanitized by the controller; it grants no principal, control or owner authority.
- The owner can take over or stop the agents at any time, without any agent's cooperation; queued input is
  dropped, never sent, and running input ends.
  Owner control refuses agents' input (`owner_control`) until manual or automatic Resume, while pure page/desktop
  reads remain available and completed reads may span takeover. Reads grant no input authority. Stop suppresses
  in-flight read content even across a quick Resume (`stop_periods`, `STOP_SPANNED`). Stop agents
  (`stopped`) refuses every agent tool except status, the guide, waiting and control requests until Resume.
  The authenticated viewer's first genuine viewport click, tap or key asks for takeover; its translated
  input, including a quick release, waits for confirmation that earlier input ended. A failed or stale takeover
  drops it. Opening the viewer, hovering and wheel/trackpad scrolling take no control. Ordinary activity only
  refreshes already-owned control and cannot cancel manual Resume. Presence uses a separate session/origin-checked
  WebSocket carrying only event words and booleans, with a server-created connection identity and monotonic time.
  A viewer counts as present only while its page is visible and focus is on the remote screen itself (or the
  phone keyboard field and bar that type into it); focus or input in the Passwords, Files, Connection details
  or Control help drawers counts as leaving. The bar, its handle, control buttons, the More menu's view items,
  takeover overlay and request buttons keep screen focus; Stop agents is one tap with no confirmation.
  Take control moves focus into the screen. Present, visible viewers
  aggregate; one absent device cannot release another present device's control.
  Ordinary owner control invokes the full safe Resume after 10 seconds disconnected, 3 seconds hidden or with
  focus outside the remote screen (shown as a "Releasing in N s" notice), or 300 seconds without viewport input. Heartbeats every 5 seconds expire after 15 seconds of silence, then the
  disconnected grace runs (normally 25 seconds from the last report). A value-free page observation of a typed
  or filled password, credential work observed through authenticated Fill-a-login Look/Fill calls, or an unavailable
  observation, extends absence grace to 120 seconds from the start of that
  absence. No password value leaves a page for presence. A return within grace cancels the handoff; a visible
  30-second idle countdown has a one-tap cancel. Deliberate Hold and Stop never auto-release; Unpin ends Hold and
  Resume clears it. Every automatic release waits for the panel's fill in progress (or its unresponsive engine's
  exit), empties the display clipboard and primary selection, advances the epoch and journals its release reason.
  Manual and automatic Resume keep the page's password fields as they are, including what the owner typed;
  neither checks pages for passwords as a condition of agent access. Viewer/visible/focused/present counts belong
  only to the owner's UI status; agent status/events expose control state/reasons/countdowns, never those counts,
  and watching while agents hold control emits no
  presence event. Shared control events describe transitions; countdowns run locally in the owner's viewer.
  An expired presence handle policy-closes its transport, and reconnect uses the same session/origin checks.
  Fixed timing policy belongs to the controller/viewer, never to reports or agent tools.
  The takeover activity gate is in the controller: unconfirmed viewer takeover or first input is refused
  `agent_active` while an agent works, without changing control or epoch. The viewer drops that gesture and
  asks for explicit Take over; stale page status cannot authorize input through this gate.
- OM Browser control-request decisions bind to the request id and its original controller session through
  the viewer's authenticated session, CSRF and origin-checked API, or the relay's single-use nonce-bound card
  on the owner's exact private-chat message. Display names never select the request or authorize its answer.
  A request, fair turn or label never changes owner mode, Hold, Stop or a credential flow by itself. Let it or
  In 1 minute is the owner's bound Resume decision; a fair turn only passes an agent lease after its current
  input, credential flow and attributed transfer finish. Control requests remain available while stopped,
  but asking alone never resumes agents.
- Agents read/export cookies and local/session storage using explicit read tools, including during owner control.
  Cookie CDP reads and `DOMStorage.getDOMStorageItems` need no input lease; other raw CDP retains it. Stop still
  blocks reads. Storage-state exports stay in private session output, mode 0600, with no overwrite or symlink
  following. Values never enter argv, logs, evidence or repositories. Cookie/storage writes, clear and import
  remain excluded. File pages are allowed after normalization and symlink resolution, subject to the upload
  secret-name/folder exclusions plus OS state, browser profile/runtime and Infisical folders. The controller
  stages checked regular-file copies through the upload copy port. Native file://* blocking plus an exact
  browser `.ce-uploads/session-` prefix holds even while detached; random session names cannot be discovered
  through parent listings. Sibling originals are not copied; links outside the staging prefix stay blocked,
  while disclosed links inside it can load. File-policy validation is unconditional. Staging is capped at
  512 MiB and 256 files per session, and refused preparation removes its copies. Exports are removed on session
  close; Stop removes only its withheld request's export. Engine creation sweeps stale MCP output folders before
  sessions open; a hard crash retains artifacts until then. Staged uploads retain their original exclusions; Hermes cannot load extensions. Hermes uses the managed browser server.
  These are coordination rules, not isolation from owner processes that read files outside the browser.
- The OS extension's id is reserved. Through the engine (its tools and raw CDP) no agent loads, reloads,
  uninstalls or drives it, reaches its pages or service worker, names an execution context, or opens the
  browser's own pages (`chrome://extensions` included) or DevTools pages (`privileged_page`, with or without the
  browser policy). A load that took the id is undone, and the native
  host waits meanwhile. Network lists, request bodies, request headers and URLs are returned to agents, with the
  engine's text masking described below. OM Browser's managed Chromium policy blocks original file pages,
  permits only checked staging copies through its exact browser allowlist, and blocks `chrome://inspect`, the extensions page, the Password Manager extension's own pages and the worker list for every
  principal. DevTools stays available (the owner's decision), so desktop input can run code in a page (the OS Password
  Manager's content script world in it included) and open the folders the browser unit reads, but not beside the OS
  Password Manager extension's worker
  ([OM Browser limits](../browser/BROWSER.md#limits)).
- The viewer writes the desktop's clipboard to the owner's device while the owner holds control, and puts the
  device's on the desktop for a paste. The RFB filter forwards every clipboard request, peek, notify and provide only
  then: only the capabilities pass without control.
  The display clipboard and primary selection are emptied on Resume and controller start, as hygiene and never as a
  gate (#335; the owner's rules: OM Browser never blocks agents, and no unasked concealment of the owner's
  data). A failed clearing is tried again a bounded number of times (agents' input waits at most about 20 s);
  then agents continue, `clipboard_get` included, while status, one log line and `doctor` show the failure.
  - It also makes every viewer negotiate the extended clipboard with no unrequested text, from ClientInit on, and
    forwards a viewer's own capabilities only as its own (text, every action, no unrequested data). So Xvnc never
    pushes the desktop's clipboard to a viewer without control, whatever client it is.
- OM Browser does not tell sites it is automated: `--disable-blink-features=AutomationControlled` keeps
  `navigator.webdriver` false although its debugging pipe would set it, so that Google lets the owner sign in (the
  owner's choice, R13). Sites cannot tell an agent-driven session from the owner's.
- Chromium's native-messaging hosts come only from root's `/etc/chromium/native-messaging-hosts`: OM Browser's
  managed policy `NativeMessagingUserLevelHosts: false`, which its unit alone binds read-only onto Chromium's
  managed-policy folder (no other Chromium on dev gets it), ignores a manifest in a profile, which the owner's
  account can write. The launcher refuses to start the OS extension or its native host without that policy, or
  while the profile holds such a manifest.
- OM Browser does not refuse agents' tools or withhold page content because a password is present or was filled.
  An agent's `browser_login` fill and submit, the viewer's Fill, an owner-typed password after hand-back and an open
  save offer leave page and desktop reads, network requests, tab list and close, and the agent's own extensions
  available under the ordinary control rules. The credential flow still holds input from fill to verified submit,
  expires after 20 minutes, and keeps origin/document binding, the `get_form` and `form_target` refusals, the
  GET-submission guard and one submit.
- For values of four characters or more that OM Browser fills (an agent's `browser_login`, the viewer's Fill
  or TOTP), the engine replaces them with `[REDACTED]` in text it writes to agents: snapshots, evaluate, console,
  network lists, bodies, headers and URLs, page-reading CDP and the text files the engine writes to its own output
  folder, in raw, URL-encoded and form-encoded forms, and JSON-escaped forms through four layers: up to two in a
  page's echoed value, one in snapshot formatting and one in RPC serialization. Playwright can quote control
  characters and U+007F–U+009F as `\xNN` in snapshot text; filled values using that YAML spelling are not masked
  there. Masking runs from the fill until the filled tab and tabs it
  opened close, plus a short grace, including through submits and navigation. It never refuses anything.
  Owner-typed values and filled values shorter than four characters are not masked (short strings would mangle
  unrelated output). Screenshots (pixels), PDF and screenshot binary files, desktop window titles and the desktop
  clipboard are not masked; a page can reflect a filled value into any of them. A file an agent names (a tool's
  `filename`) is not masked, and masking ends when the browser engine restarts, since it holds the values only in
  its own memory. Masking reduces accidental copies
  in transcripts and provider logs; it is not a boundary against agents reading passwords.
- The private viewer is reachable on the owner's tailnet at the configured `web_address` through Tailscale Serve's
  TCP forwards to the root loopback TLS terminator. The name resolves only to dev's tailnet address. The terminator admits only connections the kernel names as root's (an exact netlink query for a
  live, established socket of uid 0), because any other local process could counterfeit the PROXY header that names the
  device; Tailscale SSH and a Tailscale operator stay off, since their forwards would arrive as root's. It runs as
  root without capabilities or IP sockets of its own, hidden from systemd's private bus, tailscaled's state, SSH host
  keys and shadow, and caps what one tailnet address can hold: 32 of 1024 connections, with request-head deadlines on
  the UI side. With one IPv4 and one IPv6 address per kit machine, their four tailnet addresses can hold at most 128,
  leaving at least 896 connections for other devices.
  A fast local connection flood can still reset some new owner connections while it lasts. Running it as an
  unprivileged user, with a narrower view of /run, is a recorded follow-up. Both UI sockets admit root alone, and
  the UI checks the peer uid, the owner's login (Serve's header, or `tailscale whois` of the PROXY source), the
  host, a SameSite=Lax session bound to its origin with a CSRF token, and the exact origin; it refuses forwarded
  identity headers that reach it from the terminator's side. It also refuses a request without exactly one client
  address, or from one of this machine's own addresses or the kit's other machines (`self_addresses`,
  `refused_peers`), because those carry the owner's login. Before it serves a request, it also asks
  `tailscale whois` about its source and refuses the kit's machines, tagged nodes and any request whose source
  whois cannot name; `viewer status` flags a Tailscale operator user. A top-level document navigation from
  Telegram can open the viewer directly and reuse the session cookie, including when `Sec-Fetch-User` is absent.
  Open Browser and Phone WebSockets close at 12 hours idle, seven days from issue, or on eviction
  or revocation. The UI sends a session reason when the transport permits a close frame and aborts a
  stalled transport. Authorized desktop input and accepted visible, focused presence reports renew the
  idle deadline, as do ordinary authenticated HTTP requests.
  Cross-site frames, images and scripted fetches to viewer pages receive 403. The private key stays on the development host
  under root control. The restricted gateway signs a request for the private name. A compromised gateway
  could issue a certificate for that name and impersonate it.
  Viewer input reaches the desktop only while no agent can send input.
- Codes and human-step answers reach the controller only from the relay (or the owner's private
  UI for a code), once, for a pending wait bound to its tab and, for codes, to its document.
  The values are never logged, journaled or returned to any client.
- A saved password is filled only by the controller, only into a field whose frame origin the account lists,
  and with no approval for anyone (OD3): the owner, the owner's UI, OM Hermes, Orca agents and coding workers
  alike. The record of agent use is the controller's journal and the Password Manager's audit, which names the
  requester, the entry filled and the login outcome. A failed login changes nothing and is never retried with
  another entry. `pm.fill`, `pm.totp` and `pm.login_result` are served to the controller's unit alone.
- **The LAN (R12).** Plain http is filled only on an origin whose host is private (RFC 1918, `169.254.0.0/16`,
  `fd00::/8`, `fe80::/10`, or a `.local`, `.lan` or `.home.arpa` name), and only when the address Chromium
  reports for that frame's document (`remoteIPAddress` of the document's own response, kept per frame and
  document) is private. No reported address is `address_unknown` and a public one `address_public`, both
  before anything is filled; the controller has no network of its own and resolves no names, so a page
  served from a cache or a service worker is refused. Public hosts stay https-only, with Chromium's
  certificate checks. The limits, as facts: plain http sends the password unencrypted across the LAN,
  readable by any device on its path, and a device that takes over the page's private address receives it;
  and LAN reach depends on the development host's own network.
- **A fill's own certificate check.** A document response records its certificate-error state synchronously; a leaf
  lookup is `pending` until it completes. Every field reports that state and its own document's leaf. Agent logins,
  the owner's panel and TOTP fills require a fresh positive `pm.cert_check(host, leaf)` before each credential
  primitive on an error document; the engine rechecks that leaf with the frame/loader immediately before insertion.
  `certificate_pending` means wait for the lookup; `certificate_unaccepted` means a missing leaf, failed check or no
  current acceptance: tell the owner, never fill. Private HTTPS with unknown state is `certificate_unknown`: reload
  the page before retrying. Reconnect scans existing documents and interstitials; an unverifiable private document
  remains ineligible until reload. Public HTTPS keeps its existing rule. A background guard closure is never fill
  authorization.
- No agent switches certificate checks off: `browser_cdp` refuses `Security.setIgnoreCertificateErrors`,
  `Security.setOverrideCertificateErrors` and `Security.handleCertificateError` to agents, and the engine
  refuses them to everyone, the owner included.
- **Certificate exceptions (R12 c).** OM Browser's managed policy sets `SSLErrorOverrideAllowed: false`: nobody,
  the owner included, clicks through a certificate error, on any site. There is no global override: no
  `--ignore-certificate-errors*` switch (the launch command is fixed and tested), no browser-wide CDP override, no
  trust-store change. The launcher refuses to start the browser when the policy does not set it, names
  `SSLErrorOverrideAllowedForOrigins` itself, or shares Chromium's managed-policy folder with any file but the
  window below (Chromium reads every file there).
  - An exception is a Password Manager record: a private host of one account's origins and the SHA-256 of the leaf
    certificate that was accepted ([SECRETS.md](SECRETS.md#certificate-exceptions)). Owners, agents, Hermes and the
    controller (for the agent whose tab shows it) accept and revoke them; it is no Default change, so nobody is
    asked, and the audit names who did it.
  - **The window.** Chromium's only per-host switch is the policy `SSLErrorOverrideAllowedForOrigins`. While the
    controller applies an exception, the secrets broker writes `/etc/om/browser-policies/ce-cert-window.json`,
    beside OM Browser's policy in the folder `om-browser.service` binds read-only onto Chromium's managed-policy
    folder, as exactly that one key for that one host, only when the ledger holds that host and leaf, and closes it
    again (`[]`) right after; a window older than 60 s is closed by the next broker request, or, with none, by
    `om-browser-cert-window.service` (root, no network, writing only that folder and the broker's state) within a
    second of its deadline, under the window's own lock, which the broker holds only around a look and a write, never
    behind a long store write, and every release writes it closed; OM Browser refuses to start while a window has held a
    host for more than 75 s. Both treat an open file timestamp more than 5 s ahead of the wall clock as expired,
    so a backwards clock correction cannot extend a window. Chromium can keep honouring the closed window for
    about 10–12 s more in the measured Chromium 154 fixture runs. The 20 s backstop margin allows for that measured
    delay; it is not a Chromium acknowledgement of policy reload. A named host gets an exception or a window
    only while the broker resolves it to private
    addresses alone. The broker writes there because that folder is root's and the browser unit only reads it;
    `om-secrets-broker@.service` gets `ReadWritePaths=-/etc/om/browser-policies` for it (the rest of `/etc`
    stays read-only under `ProtectSystem=strict`), and the code writes that one file, atomically, root 0644, with no
    other key. The relay and adoption units get no such access.
  - **The flow and the guard.** The controller reloads the tab until Chromium lets its warning proceed, reads the
    chain again on that tab and proceeds by Chromium's own interstitial controller only for that host and leaf;
    the proceed evaluation names the checked main document's unique execution context, with its loader and context
    rechecked after the certificate read (`certificate_changed` refuses a navigation or lost context). Chromium then
    remembers its decision (host, error, chain). Every document that loads with a certificate error,
    in any frame, must match the ledger and have a private connected address Chromium reported for that document,
    or its tab is closed and nothing is written; an unknown address closes it too. Watchers verify existing documents
    after Page and Network enable, including direct `Target.createTarget {url}` tabs: a certificate-error document
    whose response was missed closes as address-unknown. Accept and automatic reapplication
    preserve the broker's `address_public` and `address_unknown` refusals with clear explanations, before reload or
    Proceed: check the device address and DNS before retrying, and tell the owner about a public resolution. The
    agents' backstop holds while a warning shows, during a reconnect's certificate scan, and from before the controller
    asks to open a policy window until at least 20 s after its successful close. The broker orders policy writes
    with a bounded singleton in `/var/lib/om-secrets-broker/window-fence.json` (root 0600, no-follow bounded reads,
    atomic replace and file/folder fsync under the window lock). Prepare replaces the prior permit and binds a new
    one to host/leaf. Open consumes it durably before writing policy; close retires it before writing CLOSED, even
    when open is still in the socket queue. Duplicate, consumed or replaced permits are refused. A queued service's
    start time is irrelevant to retirement: no controller send-time lifetime is used as proof of the last write.
    Cancellation stops waiting for a broker thread, not the request. Unknown or interrupted close/reset holds input
    indefinitely until successful broker reconciliation; no timer, safe old policy read or later scan alone releases
    it. Every controller first resets the durable fence and closes policy at the broker, then reads the root policy
    file for its reload allowance. Old queued opens cannot land after that barrier. Reconciliation and the entire
    window flow share one lock, so a stale reset acknowledgement cannot clear a newer unknown close. The controller
    starts the existing broker socket even without a vault; only the admitted exact reset bypasses catalog loading,
    with no account/value authority. Missing state initializes only through reset and CLOSED; corrupt/unsafe state
    is retained and refuses reconciliation. A reconnect or later certificate flow can retry a failed barrier. The
    broker receives requests within ten total seconds, preserving its byte, peer and service resource limits.
    Every opener first closes admission, then waits for input already running under the input lock, including
    automatic and owner flows. Desktop typing rechecks control and the backstop between chunks of at most 64
    characters; refused or cancelled input discards its remainder. Window holds use a monotonic
    clock and survive navigation and engine reconnect.
    After controller restart, a root-owned, regular 0644 policy file in a safe root-owned folder is required before
    admitting input: an open or unreadable/unknown state stays held; a closed file holds through its modification
    time plus 60 + 1 + 20 s, converted to monotonic time. A safe closed file with an anomalous future timestamp
    instead recovers after one 60 + 1 + 20 s monotonic allowance from observation, never restarted by repeated reads.
    Open, missing, unreadable and unsafe files stay held until a safe closed state is observed. A failed `engine.status`
    reconnect scan retries at most three times, one second apart with the existing 15 s request timeout; exhaustion
    stays held until a new connection is scanned. Only the current connection's scan can release the reconnect hold
    or update its diagnostics. Status and input refusals expose scanning, attempts/error/exhaustion, recovery state,
    active window, unresolved open, fence readiness/error and remaining hold seconds. An unresolved fence has no
    finite remaining-time claim (`unresolved_open_remaining_s: null`). Agents get no page-acting engine tool or desktop input, and
    every agent `browser_cdp` call is refused `certificate_interstitial`, on every target and for every method,
    checked again just before dispatch. An HTTPS error-page navigation engages the backstop before its asynchronous
    certificate read; the engine also refuses agent CDP while any main frame is an unclassified HTTPS error page or
    confirmed certificate warning. A verified non-certificate failure clears both pending holds for that exact
    loader only; unknown and stale reads cannot release a newer document. Status and owner certificate cards show
    confirmed warnings only. Use the
    engine tools to look, leave or close the warning, or `browser_cert_accept` for an intended private-host exception.
  - **First upgrade to the fenced protocol.** Activation must follow administrator-verified draining of every
    already-running legacy broker instance, bounded by its existing 90 s runtime after service start. A process
    that loaded the old writer cannot be fenced by the new code. Queued legacy requests starting under the new
    code are refused for missing permits. This transition needs installed-service evidence, separately from a
    clean container. No worker performs the drain or activation.
  - **Limits, as facts (R12 e).** An exception trusts whichever device presents the accepted certificate on that
    host: a device that takes over the address with the same certificate is trusted. A decision covers every port and
    scheme of the host. Chromium keeps a decision about 7 days and OS re-applies it from the ledger whenever the
    warning shows again. A revoke takes effect at the next load, when the guard closes the tab: a page already open
    stays until then. Subresources and workers that load through a remembered decision are not checked; documents
    are. A page filled through an exception needs a private address Chromium reported, as plain http does.
- The OS extension receives no value from the vault: no op gives it a password, an account or a save. It reads a
  password a page submits and passes it to its own worker, which offers it to the controller while the owner holds
  control; the owner saves it in the viewer's Password Manager panel. OM Browser's policy blocks the extension's
  pages and the worker list, so no DevTools runs code beside that worker. The
  owner's fill from that panel is the controller's (`page.fill_secret` into the frame the account lists, in an owner
  mode, bound to the control epoch and the document). Save offers need owner control and the admitting epoch
  (`agent_in_control` otherwise); only a successful login can be saved. Resume preserves the page's fields, and
  browser-filled values follow the text masking rules above while their tabs are open, plus a short grace.
- The panel's live TOTP codes (`POST /api/pm/code`, the same session, CSRF, origin and owner checks as the value
  read) never put a seed in the page: the controller reads the seed through the broker as `owner_ui` (audited as
  that value read, labelled `totp_code`), computes the code and drops the seed; the answer, the logs, the journal
  and every refusal carry no seed. The panel's tab list marks the tab whose `document.visibilityState` is
  `visible` as `active`, read in the page's main world: a page's script can misreport it, so it only preselects a
  tab and grants nothing; every fill check above still applies. A tab whose read fails or runs past the listing's 3 s
  budget is unknown, and any unknown tab means no tab is marked active.
- A backup carries the key store's unlock secret (the host-key credential cannot be opened on a rebuilt
  machine), so root streams it through `age` to the owner's recovery recipient and nothing unencrypted
  reaches the disk. The recovery identity never comes to this machine: a restore decrypts only with a
  one-use transport key the owner uses for re-encryption on their workstation. Backups publish to their own `om-browser` branch
  of the state repository, never force-pushed, and leave room for OM Hermes in the LFS cap.

## Cloud credentials

The owner intentionally lets coding agents use personal Neon resources and selected DigitalOcean
and provider APIs. A readable key allows whatever that key's scope allows. Having no local `sudo`
does not mean having no ability to delete a cloud resource; the real task authorisation and the
provider's own roles still matter.

Credentials are entered at hidden prompts, stored in owner-only files, and loaded only into the
process that needs them. Raw tokens, private keys, pairing links, shell histories and audit
archives never belong in this repository. File mode 600 does not protect a secret from another
process running as the same user.

**`omctl auth check`** asks the one provider registry for live, bounded, non-interactive
authentication answers; credential presence alone never proves ready. It records only selected
sanitized facts, never raw native output. Neon keys enter only the child's environment, and checks
never start a browser login, Hermes, a model session or a credential repair. When root runs these
checks, `host check --auth` included, every provider command and GitHub credential-helper
inspection uses the protected `om_core.as_owner` drop (see
[below](#root-installs-only-a-protected-copy-of-one-commit)); the child's PATH stays
`/usr/local/bin:/usr/bin`, and credential values stay in its environment. The provider registry and
the credential setup and repair guards are authority paths.

**`omctl auth heal`** is a read-only plan. `omctl auth heal apply` refuses before probing
unless the real and effective UID are the owner, the kernel context is a direct login with
NoNewPrivileges clear, and stdin and stdout are terminals.
- It repairs one provider at a time, with umask 077 and browser opening disabled; device approvals
  happen on your workstation, without loopback callbacks.
- Healthy providers are skipped, outages and unknown states are held, and each repair and the final
  report are rechecked. A cancellation is recorded, and the next provider stays available.
- Credential values never enter argv or JSON, and subscription routes never silently fall back to
  usage-billed API keys.
- Each repair repeats the owner-terminal guard before starting its flow. Interactive login and
  repair cannot use the terminal-detached protected drop, so they refuse root. Neon wrappers also
  refuse root before loading a key or starting the CLI.

## Disclosed Orca tokens

A disclosed Orca token is not a security incident (#242). This covers the agent hook token, launch
tokens and Orca's other local tokens on this host. An agent that sees one in a transcript, a tool
result or a log does not stop work, raise an incident, ask anyone when to rotate it or schedule an
Orca restart for it: Orca replaces these tokens on its normal restarts.

Printing or copying a token value on purpose stays avoided, as the never-print rule in
`/etc/om/AGENTS.md` says. Every other secret keeps its current handling: provider keys, bot
tokens, SSH keys, Password Manager entries, `.env` contents, pairing invites and license keys.

## Fleet status output

`omctl net status` removes secrets from everything it prints or returns as JSON
(`kit/lib/om_redact.py` runs before rendering text or serialising JSON).

This is a safety net, not the main control. The main control is that commands which handle
credentials do not print them: `omctl auth status` reports only placement and permissions,
login uses hidden token prompts or device codes, and `omctl host check --auth` prints the
registry's selected authentication facts. None prints environments or credential files.

## Public previews

Previews are public HTTPS with no password, on purpose. What still applies: exact hostname, port
and lifetime checks, the application reachable only from edge, unknown hostnames rejected, and
separate expiry on both machines. Applications get a clean environment and their own home folder
instead of the owner's cloud credentials. They can read their own published project folder, so
never serve a whole checkout with a generic file server; publish built files.

A `noindex` header is not access control. The preview policy never allows publishing Orca,
internal control interfaces, secret configuration or database administration. Details are in
[PREVIEWS.md](../run/PREVIEWS.md).

## Remote access

Each registered workstation has its own separate keys for dev and edge.
Dev has separate keys for edge and each Windows workstation.
Enroll public keys individually and pin each host's key before first use. The dev → edge key (`gateway-key`) is limited to dev's address and cannot open
a terminal. Diagnose login failures from the logs, never by turning off host key checking. Being on
the tailnet does not by itself grant SSH or Orca access. See [SSH.md](../run/SSH.md).

Governed gateway release installs (`edge.release.install`) split network access and keys across
two confined units so no unit ever holds both public internet access and gateway SSH keys:

- **Step 1 (uncredentialed verifier):** a transient `DynamicUser=yes` unit with no SSH keys;
  at the network layer it denies `LOCAL_NETWORKS` and allows `127.0.0.53` plus non-local addresses,
  while its fetch commands (`curl --proto =https` and `gh attestation verify`) contact only fixed
  public GitHub HTTPS URLs to check the `j3w1/ce-edge` tag-to-commit ref, download the release
  archive, verify its card-bound SHA-256 and public build attestation bundle (`--bundle` with
  `--source-digest`), and validate archive structure before staging the verified bytes as
  `edge-archive`.
- **Step 2 (credentialed gateway executor):** the `govx` unit receives `gateway-owner-key`,
  `gateway-key`, and (for install) the staged `edge-archive` via `LoadCredential=`, with
  `IPAddressDeny=any` and `IPAddressAllow` restricted to the pinned `edge.address` only. It
  connects only to `edge.address` with the pinned `edge.host_key` and non-interactive `sudo -n`.
  `edge.release.undo` uses the same gateway-only `govx` confinement directly (no public internet
  verifier step).
- The three restricted gateway operations (`edge.health`, `edge.preview.list`, `edge.preview.remove`)
  never receive `gateway-owner-key` and remain unchanged.

## Updates and generated files

Changes to machine settings go through a plan, a lock, a rollback copy and an explicit
confirmation. Existing credentials and settings the kit does not own are kept. A hand edit to a
generated file is reported as drift and asks `REPLACE`, which nothing can answer in advance.
Anything a later root change sets can still override the kit, so the effective live settings are
checked, not assumed. The update commands are in [MAINTAIN.md](../run/MAINTAIN.md).

**A corrected source tree fixes nothing until someone installs it and checks the live settings.**

### Root installs only a protected copy of one commit

`omctl host update apply --check-only` verifies a temporary download from `j3w1/os`.
Before unpacking, it checks GitHub's archive digest and requires GitHub CLI to verify
the Cut workflow, hosted runner, main branch and tag commit. It treats the archive as
data, validates member types, paths and size limits, then checks the manifest and
release identity. It removes the temporary files and grants no installation authority.

The verified OS updater requires those same checks for each automatic install.
Before running target code, it reads two declarations as data from the verified
target’s `kit/lib/om_release.py`. The single line `INSTALL_LAYOUT = 'om'`
identifies the expected OS folders, accounts and services. An absent, different,
malformed or repeated declaration stops automatic handover. The previous updater
reads a separate data declaration in the old location and refuses this layout.

The second declaration is `LOCKED_RELEASE_BASE = True`. A missing marker
requires the [manual procedure](../run/MAINTAIN.md#first-switch-and-manual-upgrades)
with no other update running. Older updaters lack the check under the transaction lock.

Root publishes a fresh protected tree with its proof, manifest digest and starting
release identity. A shared directory lock protects it from cleanup through handover
and final readback. The child rechecks the manifest and compares the starting
identity under the transaction lock. A changed installation stops the attempt.
An unreadable installation during promotion cannot select the legacy Git path.
Selecting an older release requires both the tag and the full commit, followed by
typing the commit. A sealed card also requires the approved merge and the exact
archive selected by its plan. Admission stages its temporary file under the existing
administrator directory, where the confined verifier can read it by name.

For a manual Cut install, root must already have a protected, separately verified copy.
The updater checks the manifest first and compares the protected record's commit, tree
and path to the unpacked release. The version in `RELEASE.json` must match `VERSION`.
The record's state alone cannot establish provenance.

On legacy hosts, coding workers can write the canonical checkout on dev: its files, its refs and its `.git/config`.
A planted `core.fsmonitor` makes `git status` call a changed tree clean, and `SHA256SUMS` sits in
the same writable tree, so it proves nothing about that tree. So on dev,
`sudo omctl host update apply` (and `plan`) never runs or installs the working tree:

1. **Escalation is closed.** Owner-side commands that root runs, git among them, first enter a
   private PID namespace with a new `/proc` mount and a private mount namespace that hides
   `/run/user`, `/run/dbus` and `~/.ssh`, as every coding worker has them hidden. They then drop to
   j3w1 with `setpriv --no-new-privs`, clearing inheritable and ambient capabilities explicitly,
   because changing uid alone leaves an inherited capability set intact. A planted hook or filter
   therefore runs as j3w1 without sudo, and cannot reach the owner's systemd user manager, which
   starts processes without NoNewPrivileges and would hand it a sudo-capable one. A folder that
   exists and cannot be hidden refuses the command. The helper also mounts a private devpts
   instance, masks host tty devices, detaches its session and relays terminal output through root,
   so neither a slave path nor another process's proc/fd exposes the owner's input. Confined service
   profiles keep `PrivateDevices=yes` and bind a separately prepared devpts instance and its ptmx
   node for the same separation, because PrivateDevices alone shares devpts.
2. **The commit is read without trusting the checkout.** Root reads it through a confined,
   network-less reader running as the owner, which ignores hooks, fsmonitor, filters, replace
   objects and lazy fetch, and re-hashes every object it returns.
3. **The owner names the commit in full.** GitHub's `main` proves no review: it is unprotected, and
   coding workers hold the owner's GitHub login. So root installs only a commit the owner names,
   with `sudo omctl host update apply --commit <40 hex>` (or `plan`), or by typing the full id
   at the terminal. It first shows a summary from verified objects and root-owned code: the full id,
   the subject, GitHub's `main` (read by a confined `git ls-remote` with no git configuration a
   worker can write) and the version over the installed release. A 12-digit prefix is not enough,
   because two commits can be ground to share it. Nothing else pre-answers the question.
4. **Root installs only the copy.** Root writes that commit's files into a fresh root-owned folder
   under `/var/lib/om/release-src`, verifies them against the commit's own manifest without
   git, and hands over to the copy's updater. `release.json` records the commit and the tree id root
   verified.

The administrator's release and maintenance steps install from the same protected copies.
Distinguish governed typed enforcement from the operating rule: `dev.release.install` enforces the sealed
`oq-…` ship card, merged PR and exact merged SHA through `om-govr-…`, and by operating rule agents must use
it for post-merge `main` dev installs (working sudo in a Director Orca tab grants no direct post-merge dev
release install under the Standing Orders). Raw `sudo omctl host update apply` checks the verified archive on
OS and the exact protected checkout copy on legacy hosts. The `host admin` SSH principal guard applies separately.
`sudo omctl host admin` has no `dev.release.install` subcommand (a typed planner contract in
`om_admin_fam_dev.py` does not create an owner CLI subcommand). Separate from the Director's post-merge
`main` flow, j3w1's own owner SSH apply is `omctl host update plan` and
`sudo omctl host update apply --commit FULL_COMMIT`. Hermes cannot start `dev.release.install`.

For the Director's ship confirmation card (`dev.release.install`) on a host that installs published OS
releases, root seals the operation, repository (`j3w1/os`), published release tag, commit SHA, archive SHA-256
and manifest digest before delivery in one sealed question. Post-merge admission verifies that the tag still
points to that commit, that the commit is on GitHub's `main` (tip or ancestor via GitHub compare, failing closed
on any other status or ambiguous reply), that build attestation and checks on that exact commit pass, and that
the archive SHA-256 and manifest digest still match; all four bound values are checked again directly before
the install, and old checkout-format cards are refused. On a legacy checkout host, root seals the operation,
repository (`j3w1/os`), full candidate SHA and approved upstream `main` base before
delivery in one sealed question. Ordinary questions confer no installation authority. A tap has no
effect until the post-merge request. Post-merge admission requires an explicit full merged SHA matching
checked current `main`, an actual merged non-fork PR into `main` verified across the complete paginated PR list
(failing closed if incomplete or ambiguous), and exact two-parent Git objects
(approved base first, exact approved candidate second), with no standing duty or check
override. For a pre-merge card, the PR's canonical UTC or strict RFC-3339 `merged_at` must strictly follow the
authenticated `Ship it` tap. For an install-only card, root seals the merged SHA observed on `main` at proposal,
requires the named candidate to be its direct second parent, and checks that `merged_at` is no later than the tap.
Root spends the card once under the admin store lock bound to the operation and merged SHA (setting
`watch=True` in that same creation/spend transaction), enforces 24-hour tap freshness at every unclaimed effect
boundary, releases the `release:dev` reservation and ends a no-step operation as terminal if a definite refusal
prevents step booking while keeping the card durably spent (never releasing a booked, started or uncertain
operation), allows the asking Director to withdraw pre-dispatch ship authority via `resolve-request` even after
tap delivery and `confirm_operation` (preserving the immutable receipt, operation ID and readback while blocking
every unclaimed effect including during verification), carries the authenticated card binding/spend, operation
and epoch as a root launch proof through `om-govr-…`, records a locked verification-start claim (`verifying`)
checked atomically with Stop/epoch and tap freshness before candidate verification runs (holding no lock during
verification and conveying no finish policy), and separately rechecks all conditions under the store lock to
record the updater-dispatch claim (`dispatching`) right before the updater runs (so Stop, withdrawal or expiry
during verification prevents the updater, while Stop, withdrawal or expiry after the updater claim preserves
the existing finish policy), with `INSTALL`-only pre-answers (`REPLACE` and `DRAINED` stay with j3w1).
Exact spent-card retries are strictly read-only (never mutating the card or operation or
rearming Watch) and return the original operation to the authorized Director across retirement, Stop and expiry
without resurrecting retired authority for any new effect.

Residuals:
- **The owner's review is the control.** `main` has no branch protection, and a worker could push
  to it with the owner's login. Such a push installs nothing at the terminal unless the owner names
  that commit, and installs nothing through the Director's `dev.release.install` unit (which
  requires a `Ship it` card sealing the candidate and base, an explicit merged SHA,
  a merged non-fork PR, and exact two-parent ancestry; Hermes cannot request a
  latest-`main` install). Naming a commit the owner did not read in
  `sudo omctl host update apply --commit FULL_COMMIT` would still install it. Always review the exact commit.
- **Dev control-plane recovery** uses the [offline repair procedure](../run/MAINTAIN.md#when-omctl-itself-is-broken).
  System tools check ownership, permissions, release identity and every file before running
  the protected installer. Without a usable saved copy, start from an archive whose digest
  comes independently from the attested release. Never run a checkout script as root.
  Recovery enforces the Docker-free floor even when the installed kit is missing.

## Canonical vault retrieval

The secrets interface returns ordinary values, Infisical notes and tags through private reads by exact
DOMAIN:ENVIRONMENT:/PATH/KEY, tree reference or eligible alias. Owner and coding contexts
use the broker's pinned peer, uid, NoNewPrivileges and cgroup checks. Newly enabled reads exclude provider
credentials (provider domain, registry names, PAT and provider-prefixed key/token/secret/PAT names, Neon included),
SSH/private keys in raw or up to three nested base64/hex layers, historical-exposure-review, admin/nonexportable/held bindings,
owner-recovery, bootstrap and reserved keys, native placements and unknown or ambiguous targets. Existing
owner-only admin alias reads retain their access. Hermes uses owner.exec for ordinary reads; there is no
typed ordinary-get row. Values are consumed through private capture or pipes, never displayed, put in argv, logged
or retained as evidence. Metadata, tree and search commands never return values, notes or tags; runtime injection
retains reviewed allowlists. The machine
identity has no owner-recovery membership. [SECRETS.md](SECRETS.md) gives the exact caller/target rules.

Ordinary domains now have the validated tree and create/set/delete interface described below.
The Password Manager's vault write path remains its sync. The owner's accounts live in the root secrets
broker's local store of record, root-only files under `/var/lib/om-secrets-broker/pm` with the vault
bootstrap's protection and no encryption at rest. The `password-manager` project, bound in catalog schema 4
and addressed only through the reserved aliases `password-manager` and `password-manager-dev`, receives only
what sync writes for marked accounts: the Default as `PASSWORD`, the note as `NOTE`, the nonsecret `ACCOUNT` record,
and `TOTP_SEED` only where that account's own switch is on (off by default; whoever reads the project then has both the
password and the code). The machine
identity holds Infisical's built-in Member role there, which on that project could also delete environments,
change settings and manage identities, so the broker's call allowlist is the real policy: adoption and sync
read and write account folders and their keys, and make no other call. Sync reads and compares before it
writes and verifies by a private readback; a lost answer is reconciled by the next sync, never replayed.
Values with edges Infisical would trim, `${` or the `ce-enc:` prefix are stored base64-encoded and decoded
exactly on every read. [SECRETS.md](SECRETS.md#password-manager) has the contract.

**Ordinary domain writes (PES #148).** The owner, CE ADMIN AGENT units, Hermes typed rows, Orca
agents and coding workers can list live metadata, plan and create/set/delete exact targets only
where the owner made a Member grant and recorded it in catalog schema 5. The domain registry alone
supplies project ids. The deployment setting `secrets.main_project` names the first ordinary project.
The catalog must contain exactly that name and the four fixed ordinary names, with five distinct
project IDs. The machine settings check compares names without printing the catalog.
Unknown or ambiguous targets, reserved bootstrap keys and owner-recovery are
refused before authentication, as is a missing writable grant. The controller/owner UI, bare
om-hermes account, browser/children, relay, typed executor steps and ambiguous contexts get nothing.
Explicit ordinary get serves eligible targets and aliases privately, including notes and tags. Hermes
reveals straight to the owner. Write receipts never return the private readback value.

The broker allows only the existing Universal Auth login, folder list/create and shared secret
list/read/create/update/delete, with imports and reference expansion disabled. Member itself is
broader (project settings, environments and identities); the owner's UI readback must establish
its breadth on every granted project. Anyone holding the root-only bootstrap holds those roles.
An authorized coding context can overwrite or delete any ordinary key in a granted domain.
The shared write lock, immediate version recheck, private exact readback, version-jump detection,
durable value-free journal and root-only 30-day recovery copy provide the write contract; there is
no compare-and-swap guarantee. Unknown outcomes block their target until inspection and an explicitly
acknowledged new write, never automatic replay. Recovery's private metadata and stored value stay
in vault-recovery.json, with the bootstrap's root-only protection and no encryption at rest;
every ordinary writer can restore; early recovery purge remains limited to the owner's login shell.
Hermes's ordinary secrets.input takes an owner reply through the existing sealed-input route and
pins its canonical target before asking; Hermes never sees the value. Deletion is not provider
revocation or removal of other copies. No ordinary write creates an alias or admits runtime use.
[SECRETS.md](SECRETS.md#ordinary-domains-discover-select-plan-apply) gives the exact syntax, API
allowlist, limits, recovery and honest partial-tree behavior.

**Who reaches the Password Manager** is decided from the kernel (uid, NoNewPrivileges, the cgroup and where
systemd starts that unit, the pinned peer), never from what a request says
([the matrix](SECRETS.md#who-may-call-what)):
- The owner's login shell, and the OM Browser controller for the owner's private UI: everything, Default
  changes directly.
- CE ADMIN AGENT units (OM Hermes's `owner.exec`, admin agents), Hermes's typed rows, Orca terminals and
  agents, and coding workers: every value and every write, with no approval step (OD4, OD5), except a Default
  change, which they only propose and the broker applies only on the owner's
  [confirmation](#default-confirmations) (OD14).
- The controller performing a login: `pm.fill`, `pm.totp` and `pm.login_result`. It hands a value onward only to
  a page it fills ([OM Browser](#om-browser)).
- The Telegram relay, on its own socket: the owner's confirmation, nothing else.
- Nothing for the `om-hermes` account, the browser and its children (the native-messaging host included),
  typed executor steps (`om-govx`), any other root and ambiguous contexts. `run` never injects an account.

**Accepted risks and limits.** These follow from the owner's decisions and are facts, not defects:
- Any process in an Orca terminal or a coding worker can read and change every Password Manager password,
  note and TOTP seed, synced or not, except the Default (OD4, OD5). That includes code that runs there
  incidentally, such as a dependency's install script.
- A value that reaches Hermes or a coding agent stays in that agent's session history, the old and new values
  of a Default proposal included. Hermes's history is preserved, age-encrypted, in `j3w1/private-state`;
  Claude and Codex keep transcripts on dev; the model provider keeps its own records.
- Telegram messages, reveals and Default proposals included, are ordinary cloud messages: OS cannot erase what
  Telegram or a device keeps.
- The Default confirmation stops an agent from changing the Default by itself, including by standing another
  account in for a live one at its place (`replaces_account`, over username variants and login aliases, SSO providers and
  sign-in methods, both partitions, places and paths left in the last 30 days and restores, and logins by origin or
  path count recent holders); removed slots may be reused and named removed items purged by any writer.
  It does not hide the values, and an agent may log in with any history entry it names.
  A login on an origin whose places nobody held keeps no such history: an agent's new account there is its own.
- Removed-account protection is cooperative under the approved reuse/purge authority: an agent may remove
  and purge an account, reuse its slot, and then log in there. Purging also clears its browser ambiguity hold;
  an SSO account whose provider is gone may be repointed. Direct Default changes on live accounts still require
  j3w1's confirmation; this does not prevent the approved removal and replacement of whole accounts.
- Plain http on the LAN and its limits are under [OM Browser](#om-browser).
- The store has the bootstrap's protection: whoever has root on dev reads it. Its backups, made only when the
  owner runs `sudo omctl secrets backup apply`, are age-encrypted to the owner's recovery recipient and
  published to the `ce-password-manager` branch of the configured state repository; whoever holds the recovery identity
  reads every value in them, and the restore decrypts on dev only with a one-use transport key
  ([SECRETS.md](SECRETS.md#backups)).
- Every value read, fill, write, proposal, confirmation and refusal is in the broker's audit, without values;
  the audit is bounded (the 20,000 newest entries of each of its three streams, so reads, refusals and writes that
  changed nothing never push out the record of changes; reading it keeps only what it shows) and never blocks an
  operation.
- The store's size bound leaves the owner room an agent cannot take: agents' writes stop 1 MiB before it, and the
  owner can purge removed items at once (`secrets purge`).
