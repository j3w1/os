# Host traps

Facts about this host's tools that cost hours when rediscovered. They are habits, not policy: the rules are in
/etc/om/AGENTS.md and the role Standing Orders. Read the group for the tool you are about to use.

## Shell (the agent shell is zsh)

- An unquoted heredoc or a double-quoted argument runs every backtick and `$(…)` inside it. It has run real commands, with sudo. Write message bodies and result text with `<<'EOF'` into a file and pass `"$(cat file)"`.
- zsh does not word-split an unquoted variable: `python3 -m unittest $ids` got one argument and ran the whole suite. Use an array (`"${ids[@]}"`) or `${=var}`.
- `echo =====` fails in zsh (`=word` is a command lookup); quote it. An unmatched glob is an error.
- `pkill -f PATTERN` can kill the shell that runs it (exit 144) and other sessions' identical commands.
- A wait started with a trailing `&` is untracked, loses its output and never notifies; a background job is always its own tool call.
- The host clock, file times and Orca's "done H:MM" follow the machine's system time zone (for example, UTC-5). Report times in the time zone of the owner (setting `time_zone`).
- Gate a commit on the gate's exit code, never `cmd; echo; git commit`.
- A structural layout fault (a forbidden root, an unregistered checkout or a misplaced worktree) blocks dependent operations such as `omctl tasks add`; ordinary loose files in the home folder only warn. Importing Hermes code from your own shell can leave a stray `~/.hermes` skeleton; `omctl projects check` says whether something blocks.

## Orca

- Read Run mail directly with `orca orchestration check` on Orca's wake, without a mail-reader script or watcher. The exception is OS's [lead mail preview](#lead-mail-preview), which only peeks. The ordinary check marks the returned batch read, oldest first. After a restart run `orca orchestration run-use --id RUN` in the new tab, drain to zero and read the last page first.
- Coordinators send lead questions with `orca orchestration send --to run:RUN --type question`. Workers use `orca orchestration ask` for their own coordinator. A `decision_gate` needs an active Dispatch. Keep the raw send result so a refusal stays visible.
- `--to` with a bare Run id is read as a terminal; write `run:<id>`. Use `--body=` for text that may start with `-`.
- Mail to a terminal handle never wakes its tab; mail to a Run does (Orca 1.4.246 and later). A message that arrives one second after a turn ended can sit unread for hours.
- A screen read returns Claude's grey prompt suggestion as plain text after the prompt; only a non-empty `draft` field proves typed text.
- `orca terminal send` has no key option. A raw ESC cancels a question dialog; never send text plus Enter while a dialog is open (Enter picks option 1). A send to a busy tab can return accepted with only `input_accepted` and be lost.
- Chat-style agent sessions are invisible to `orca terminal list/send/show` and have no Run mailbox.
- A shell tab opened in a role worktree makes the role inventory incomplete and can block other agents' starts.
- A Claude background session started from an Orca tab lives in Orca's service group, counts as a busy agent and blocks Orca maintenance; `claude daemon stop --any` ends it.
- `terminal close` deletes resume records; closing a tab with several panes closes them all. See [Orca restart and reboot recovery](../agents/ROLES.md#orca-restart-and-reboot-recovery) for restored tabs.
- Input typed from outside into a worker tab marks it as kept by a person, which then protects its worktree from cleanup; do not rename or type into Pod 0.22 worker tabs.
- A new terminal's worktree may be unknown to `orca worktree show --worktree path:` for about 20 seconds.

### Lead mail preview

The os Claude lead can see unread Run questions after a tool round and on Orca's exact wake.
Questions still unread can reappear after compaction or resume. Run Orca's ordinary check on every wake
to read the mail. Watch reports a restored launch with missing hooks on the lead's Run.

## Claude and Codex sessions

- A resumed Claude session can run beside its still-live original; both write the same worktree. Tell-tales: an empty `ORCA_TERMINAL_HANDLE`, an unexplained change to shared state.
- `codex exec` without `< /dev/null` waits on stdin and times out with zero events.
- A Codex tab can sit silent on an account notice, "Selected model is at capacity" or an update menu while Orca shows it working.
- One prompt passing Codex's classifier does not prove Daybreak access; the account has none.
- Claude's folder-trust prompt is keyed on the main checkout and appears for the first worktree of a never-trusted repository.
- Typing `/effort` in a Claude tab changes the saved global default.

## Pod 0.22

- Pod reads the candidate from the current worktree's HEAD, not from the recorded branch: run Pod commands from the branch's own worktree with `-o ID`.
- `pod record --check` binds to a commit only when the worktree has no untracked files.
- Set the Pod target when opening the objective. It cannot be changed later.
- A cleanup sweep that checks only worktrees can delete the branch of an open objective; check `pod status --all --json` for both the worktree and the branch.
- `git update-ref` followed by `git reset --keep` to the same commit leaves the files at the old content; use a plain `git reset --keep NEW` from the old head.

## OS commands

- A "No current exact role record matches this native sender" refusal can mean the role record is parked, not an identity problem; read the record's state first.
- `omctl tasks result` requires `ORCA_TERMINAL_HANDLE` and `ORCA_PANE_KEY` from a running Director or Lead pane and rejects empty, oversized (>3500 chars), or secret-shaped text.
- `omctl host admin status --json` exits 1 whenever an operation is UNKNOWN; read the JSON fields, not the exit code.
- `host update apply --commit X --no-pull` refuses unless the canonical checkout is at X.
- While Node 24 is installed, Hermes planning blocks releases that require Node 26. Run a fresh Hermes plan after the [Node 26 package swap](MAINTAIN.md#move-dev-to-node-26-and-hermes-v0236).
- Installs preserve the configured repositories. A project migration moves no role, Pod or Orca records.
- Read omctl output as data with `--json` where a command's help lists it, or `omctl help ... --json` for help itself. Text output is coloured only on a terminal; set `NO_COLOR=1` when you need plain text from one.

## Tests and CI

Hosted checks run on the candidate. Preserve any failure evidence, and regenerate generated files
from their sources after resolving conflicts. Pull request text can close an issue automatically.

## Hermes, services and browsers

- Never run or import Hermes from your own shell without `HOME` and `HERMES_HOME` pointing at scratch; its cgroup cleanup kills every process in the caller's group.
- Never run a Hermes chat beside the gateway; `host hermes chat` pauses Telegram until it ends; stop a leftover `om-hermes-chat-*` unit by name.
- Hermes ignores an MCP server's instructions; put rules for it in tool descriptions, result fields or the loaded skill. Hermes keeps each conversation's system prompt until `/new`.
- Telegram protected prompts expire after 10 minutes.
- `sudo omctl host browser restart apply` restarts only Chromium; a broken controller needs its own service restart. Units with a private `/tmp` lose the X socket bind after about ten days while the doctor still says PASS.
- The viewer answers 403 to OS's own hosts by design; after a controller restart old viewer tabs get 403 until reloaded. On Android, Tailscale split tunnelling must include the browser.
- `browser_snapshot` prints password values (accepted, not an incident). An in-flight desktop type can land in a later window.
- systemd: `Conflicts=` orders nothing without `After=`; a refused `ExecStartPre` loops every 5 seconds (use `ExecCondition=`); never set `RuntimeDirectory=om-browser` in a second unit; `sudo -n` refuses inside a NoNewPrivileges unit.
- GitHub never frees Git LFS objects on a history rewrite; never force-move the Hermes state repository back without resetting its local preserve copy.
