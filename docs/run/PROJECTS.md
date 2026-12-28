# Projects, tasks and agents

Where work lives on the development host, who may write where, and how to create repositories,
worktrees and agents. What these boundaries protect against is in [SECURITY.md](../secure/SECURITY.md).

## Where things live

```text
<home>/dev/REPO                           the one checkout of each registered repository
<home>/worktrees/REPO/TASK                task worktrees; branch om/TASK by default
<home>/evidence/REPO/TASK                 what agents recorded about a task; agent-writable
<home>/archive/REPO/                      inactive material and session exports; agent-writable
<home>/.cache/om/tasks/REPO/TASK          disposable scratch for one task
<home>/reference/                         read-only reference material
<home>/.local/state/om/                   the kit's own state; never task output
/etc/om/config.json                       the repository registry (root-owned)
/etc/om/AGENTS.md                         the machine rules every agent reads (root-owned)
```

- `~/dev` and `~/worktrees` belong to root, so no agent can invent a top-level project; each
  repository's folders inside them belong to the configured owner user.
- Never create a second checkout root (`~/Dev`, `~/repos`, `~/.om-systems`), and never move a
  project or worktree to make a check pass.
- `~/evidence` and `~/archive` are writable by every agent. Evidence is what an agent said, not
  proof. Archive holds owner-requested session exports such as `~/archive/pod/codex-session-<id>.md`,
  snapshots, backups and superseded copies. Access is not permission to make discretionary copies;
  these agent-writable folders provide no independent protection against loss.
- A repository's own evidence, Project Log and review rules stay where that repository says.

`/etc/om/AGENTS.md` is generated from `kit/templates/AGENTS.md`. A repository's own
`AGENTS.md` still decides how that project works; machine rules never override it.

Who may delete from `~/evidence` and `~/archive`, and what the owner keeps, is in
[Owner defaults](../agents/ROLES.md#owner-defaults), item 2.

## Working modes

Check with `omctl host context` (or `omctl agents status`) rather than guessing from the prompt.

| | Owner shell | Orca terminal or agent | `omctl agents run apply` | OS `owner.exec` |
|---|---|---|---|---|
| How you get there | SSH from your workstation as the configured owner user | Started inside Orca | From an owner shell or trusted Orca | Through OS on the owner's instruction |
| `sudo` | Yes | **Yes, the owner's full `sudo`** | No | **Yes, the owner's full `sudo`** |
| Can write | Anything the owner can | Anything the owner can | **One** project and the approved tool folders | Anything the owner can |
| SSH private keys | Readable | Readable | Hidden | Readable |
| Machine rule files | Writable with `sudo` | Writable with `sudo` | Read-only | Writable with `sudo` |
| Runs as | Your login | `orca-serve.service` as the configured owner user | `om-agent-HEX.service` | `om-admin-HEX.service` |
| Record | Shell history | Service journal | Service journal | Administrator operation and journal |

- **Orca is trusted-owner execution.** Coordinators, workers and reviewers launched in Orca have the
  same owner authority. It keeps the real HOME, intended tool configuration and native logins.
  Keep work in its assigned repository; sudo never expands the owner's instruction.
- **Confinement is explicit.** `agents run` keeps no-new-privileges, hidden SSH and one-project
  writes. Leave its nested shell with `exit` or Ctrl+D; restrictions cannot be cleared in place.
- **The public `omctl agents admin` command is retired.** Use a trusted-owner Orca terminal
  instead. OS's internal owner executor stays.
- **Password Manager policy still identifies Orca as an agent.** Agents read and write values, but
  propose Default changes for the owner to confirm. With sudo they can bypass local controls:
  this API policy is a cooperative boundary ([SECRETS.md](../secure/SECRETS.md#password-manager)).
- **OM Hermes** ([HERMES.md](../agents/HERMES.md)) is a fifth identity, `om-hermes`, which sees none of your
  home. It reads records and hands over requests. [ROLES.md](../agents/ROLES.md) owns role and
  cleanup decisions; [ADMIN.md](ADMIN.md) owns the admitted native caller and retained confined
  task runners. Historical `hermes/` and `orca/pod-…` worktree identities stay exact. Never edit
  another active task's worktree.

## Per-repository CI

Public repositories run checks on hosted CI. Use the project rules for private repositories.

## Create a project

From an owner shell, create the GitHub repository and its local checkout in one step:

```bash
omctl projects create demo-radio --private          # plan
omctl projects create demo-radio --private apply    # create with a README on main
omctl projects create demo-radio --public --empty apply
```

1. Choose `--private` or `--public`; without either it asks (private is the default answer). Add
   `--empty` for no files; a task worktree then waits for a first commit.
2. Read the plan, then add `apply`. GitHub uses your `gh` login; only the local registration uses
   `sudo`.
3. A completed `create` or `clone` adds the checkout to Orca itself, with the same code as
   `omctl host orca repos apply`. When Orca is stopped or the call fails, the project is still
   registered and one line says that `omctl host orca repos apply` is owed; run it as the configured owner user with Orca
   running. `clone --all` (a fresh machine) adds nothing; run `host orca repos apply` after it.
   Registration needs no restart. A lead or Director start refuses before creating anything while Orca
   does not list the project's checkout, naming the same command.

The console's **Projects → New project** does the same.

- **Set up access first:** `omctl auth login github apply`, and for SSH remotes a loaded key and
  GitHub's verified host key in `~/.ssh/known_hosts`. Git, `gh` and `ssh` never prompt here; a
  missing credential fails the stage at once.
- **It refuses** an existing GitHub repository, an occupied folder, or a GitHub lookup that fails.
- **A failed stage is never undone.** Whatever was created stays, and the stage prints its recovery
  steps. Each apply writes an owner-only progress record to
  `~/.local/state/om/reports/project-ACTION-NAME-….json`, before and after each stage.
- Exit codes: `2` a stage failed, `3` refused before any change, `130` interrupted (the running stage
  is marked unknown: check the repository and folder).

## Clone an existing project

```bash
omctl projects clone demo-radio            # plan
omctl projects clone demo-radio apply      # register if new, then clone alex/demo-radio
omctl projects clone --all apply         # every registered project whose folder is empty
```

Run it from an owner shell; it refuses inside Orca or a worker. Cloning never overwrites a folder
with content. The console offers it as **Clone existing**.

## Advanced registration

Names are exact local slugs such as `demo-intake`, never `alex/demo-intake`. Each command prints a
plan; end it with `apply` to act.

```bash
omctl projects list
sudo omctl projects add demo-tagging-app apply                 # register only
sudo omctl projects unregister demo-instake apply             # remove an empty registration
sudo omctl projects rename wrong-name correct-name apply     # rename an empty registration
```

- Registering an existing name again changes nothing.
- A near miss (`demo-instake` beside `demo-intake`) is refused; `--allow-similar` overrides it when
  the name really is different.
- `unregister` and `rename` refuse if a folder holds anything or a preview uses the name. Nothing
  deletes code or merges into an existing target.
- `rename` also needs Orca stopped and no OS worker running, because it moves folders under them.
  `unregister` can run beside Orca and unrelated workers. It refuses an OS worker inside either
  project folder or an Orca terminal or worktree for the project.
- A clone or create that Orca accepted is in Orca's project list at once; when its add is owed, the
  project appears there after `omctl host orca repos apply` or Orca's next start.
- `unregister` removes the local Orca setup at the exact canonical checkout path. Zero matches
  succeeds and several matches refuse. With both project folders absent or empty and no listed
  Orca terminal or worktree for the project, it can remove saved Orca workspace details.
  If Orca is stopped, unreadable or the deletion fails, the registration is still removed and the
  command prints the remaining Orca cleanup for the owner.

If Orca cleanup is still owed, recheck before retrying. A deletion that timed out may have
removed the setup.

1. As the configured owner user, run `orca project setups --host local --environment local --json`. Use a complete
   listing and look for the exact local checkout path `~/dev/PROJECT`. If there is no match,
   setup cleanup is complete. If there is exactly one match, use its current setup ID.
   Stop if the listing is incomplete or several setups match.
2. Confirm both `~/dev/PROJECT` and `~/worktrees/PROJECT` are absent or empty directories
   and neither is a symlink.
   Check `orca terminal list --environment local --limit 1000 --json` and
   `orca worktree list --environment local --limit 1000 --json`. Both inventories must cover
   the local host, report no truncation and have totals that match their rows. Confirm that no
   listed local terminal or worktree belongs to the setup or sits under either project root.
3. Run the printed deletion command with the verified setup ID. Add `--force` only to clear
   saved workspace details, after confirming both roots and both inventories as above.

### Rename a registration that holds real work

```bash
sudo omctl host orca stop apply                    # asks DRAINED
sudo omctl projects migrate old-name new-name      # plan
sudo omctl projects migrate old-name new-name apply
sudo omctl host orca start apply
```

It moves `~/dev/old-name` and `~/worktrees/old-name` together, renames matching approved tool
folders, repairs every Git worktree and checks each one from its new place.

- The target must be unused, or a registration whose folders are all empty (the plan then says
  `target_action: absorb`). Two registrations holding data are never merged.
- It refuses before moving anything if Git data is broken, a worktree is stale (remove it first with
  `omctl tasks remove PROJECT TASK apply`), or the worktree folder holds anything Git does not list.
- A failure puts back folders, registry, tool folders and Orca settings, and says whether the
  rollback and the restored Git data check out.
- A finished migration is recorded in `/var/lib/om/project-migrations.jsonl`, so running it
  again reports nothing to do. If it was interrupted, restore `/etc/om/config.json` to match
  the disk, run `sudo omctl host orca reconcile apply`, and run it again.

## Tasks and worktrees

```bash
omctl tasks list example.com
omctl tasks add example.com task-slug main                           # plan
omctl tasks add example.com task-slug main apply
omctl tasks add os example-task main --branch-prefix om apply
omctl tasks add example.com task-slug main --branch feature/topic apply
omctl tasks remove example.com task-slug apply
```

- The worktree is always `<home>/worktrees/PROJECT/TASK`; `TASK` is a flat folder name.
- The default branch is `om/TASK`. `--branch-prefix PREFIX` makes it `PREFIX/TASK`; `--branch` names it
  outright. The two are exclusive, and Git refuses bad names and shorthand such as `@{-1}`.
  Automatic starts use the short issue title without the number under `om/`. Empty titles use `om/task`.
  A name collision stops creation. The `os/` namespace is reserved for local standing roles.
- The target project's Lead worktree is the default Orca parent for verified seats and owner shells.
  The plan shows the parent and its origin. If OS cannot verify the caller or resolve the default
  parent, it refuses before creating the checkout.
- Only the target project's verified lead can use `--parent SELECTOR` or `--no-parent`.
- An owner shell or the verified Director can prepare the standing lead checkout with TASK `lead`
  and branch `os/lead` in OS or `os/PROJECT-lead` elsewhere. OS sets its name to `◆ Lead · <repo>` and its parent to ★ Director.
  The standing-role launcher sets the lead tab title when it opens the tab.
- The plan also shows the Orca name, which defaults to `Short job #N` from TASK (`sidebar-rule-654` is
  `Sidebar rule #654`). If Orca cannot confirm the metadata, OS reports a partial result and retains
  the checkout for inspection. See the [Sidebar rule](../agents/ORCA.md#sidebar).
- An existing branch is a clash, never reset. `remove` (both plan and `apply`) refuses a dirty or
  uninspectable worktree, never deletes the branch, and refuses — naming the holder, with no override
  flag — while the worktree is held by a queued or running release job (`focus`, `gate` or `install`),
  an open Pod objective whose recorded worktree is that path (whatever the folder name), or a live
  Orca terminal or chat-surface agent whose `cwd`, `worktreePath` or `worktreeId` is that path; an
  unreadable job record, Pod record or Orca terminal/agent list fails closed. End the holder first.
  When Orca lists one agent session more than once, the worktree all its rows name stays protected and
  other worktrees can still be removed. Rows that do not agree on one worktree refuse every removal.
- Use `omctl tasks add` for project tasks so OS selects and verifies their parent.
  Native Orca creation can leave a task without its lead parent.

For an os issue task, declare paths on a `Touches:` line in the issue body using comma-separated
repository-relative files. OS compares the declaration with committed paths in registered task branches.
When a branch has no changes yet, OS can use that issue's declaration. An absent declaration gives Watch
no paths until the branch changes. A shared path blocks the start and names the other task. The lead can
wait for a prerequisite to merge or fold work by closing the duplicate and filing its paths under the survivor.

## Clean up completed project work

OS has no cleanup engine, command or console action. The repository's lead follows
[Completion and evidence-led cleanup](../agents/ROLES.md#completion-and-evidence-led-cleanup).

## Run a confined worker

```bash
omctl agents test example.com apply          # prove the worker boundaries and record it
omctl agents run apply example.com claude    # a worker confined to one project
omctl agents list                             # running om-agent-* and internal om-admin-* units
omctl agents stop om-agent-4f2a91c8bd10.service apply
```

`agents test` checks inside a real worker that it can write its project but not the home root or
owner commands, cannot see `~/.ssh`, and has no-new-privileges
([what the record proves](../secure/SECURITY.md#what-the-worker-acceptance-record-proves)). It remains
separately built from Orca's trusted policy. Use ordinary Orca for owner-authorized work.

Prompt templates: [agent-task-prompt.txt](../../kit/templates/agent-task-prompt.txt) for a coding task,
[admin-deploy-prompt.txt](../../kit/templates/admin-deploy-prompt.txt) for an authorized deployment.

## The rules the commands enforce

The rules live in `kit/lib/om_project_contract.py`. Every command that could damage the layout
checks them before writing; `omctl projects check` only displays them.

| Domain | Covers |
|---|---|
| `layout` | `$HOME` entries, the two project parents, registered folders, where worktrees are, forbidden roots |
| `authority` | `/etc/om/AGENTS.md`, `/etc/om/config.json`, ownership of the project parents |
| `runtime_policy` | Orca's three generated settings files and the settings the running Orca loaded |
| `advisory` | Deep scans of tool folders and the state of each registered folder; blocks nothing |

Each finding is `PASS`, `INFO`, `WARN`, `DRIFT` (Orca's project settings no longer match the
registry; it has a specific repair), `FAIL` or `NOT_TESTED` (could not run; never a pass, blocks
nothing).

A finding blocks only an operation that would make it worse or depends on it:

| Finding | Registry mutation | Worktree mutation | Policy generation | Policy reconcile | Orca activation |
|---|---|---|---|---|---|
| `~/dev` or `~/worktrees` missing, a symlink or writable by others | block | block | block | block | block |
| A rule file missing or writable by others | block | block | block | block | block |
| Unexpected ordinary `$HOME` entry (`WARN`) | allow | allow | allow | allow | allow |
| Unregistered or missing folder, misplaced worktree, forbidden root | block | block | allow | allow | allow |
| Retired Orca restriction file (`FAIL`) | block | allow | allow | **allow: its repair** | block |
| Orca policy changed (`FAIL`) | block | allow | allow | allow | block |
| New Orca settings waiting, deep tool-folder warning | allow | allow | allow | allow | allow |

A problem never blocks its own repair, and an unrelated problem never locks the machine. The table
is the `MATRIX` in `kit/lib/om_project_contract.py`, walked by `tests/test_project_contract.py`;
change it there. Registry mutation is `projects add|rename|unregister|migrate`, worktree mutation is
`tasks add|remove`, policy generation and reconcile are
`host orca stage|reconcile`, and orca activation is `host orca activate|start|restart`. A refusal names the operation, the findings and
the repair, before anything is written.

## Check project health

```bash
omctl projects check          # findings by domain, with blocked operations
omctl projects check --json
omctl projects check --deep   # also classifies Git found in tool folders
```

The deep check reads `~/.config`, `~/.local/state` and `~/.local/share` for Git repositories and
classifies each one by layout, never by content.

A configured tool cache with that tool's ordinary layout is INFO. Today these are the Codex plugin
marketplace caches under `CODEX_HOME` and under Orca's managed Codex home. INFO means "this is where
and how that tool keeps its cache". It does not mean the content was checked, so the tool may update
the cache freely.

Anything else is a WARN that names its reason:
- an unrecognised location;
- Git metadata redirected elsewhere, or a link, foreign owner or writable folder on the way;
- Git configuration other than what `git init` writes for a tool cache: core settings, one per line
  in the form Git writes them, each with the value a tool writes;
- unreadable metadata;
- a project checkout left in OS's retired task location.

Classification runs nothing and changes nothing, so a warning is for you to inspect, not something
OS repairs.

It exits `0` when healthy, `1` for a warning, drift or something it could not check, and `2` when
the layout or a rule file is broken. The commands enforce the rules themselves, so run it to
diagnose a refusal or after changing the layout.

| Finding | Repair |
|---|---|
| A registered folder missing | `sudo omctl host update apply` recreates it |
| Orca project settings out of date | `sudo omctl host orca stage apply`, or `reconcile apply` while Orca is stopped |
| New Orca settings waiting | `sudo omctl host orca activate apply`, when nothing is running |
| A worktree in the wrong place | Create worktrees with `omctl tasks add`; move one only as a reviewed change |
| Unexpected `$HOME` entry (warning), forbidden root (failure) | Owner review; never move files to silence a check |
| A rule file or parent with the wrong owner | `sudo omctl host update apply` restores owners and modes |

Do not run `omctl projects check` as a ritual around ordinary coding; OS project and worktree commands
enforce the project rules themselves. Run it when diagnosing project state, checking a change to the folder
layout, or when an OS command refuses because of project state. ADMIN agents may repair the folder layout
when explicitly required; any new layout problem they leave is recorded by the end-of-session check.

## When an agent needs something new

A deliberately confined worker that needs a new tool folder reports the exact denied path and why,
for a narrow reviewed addition. Keep its system protection, hidden SSH and system bus intact.
An unexpected ordinary top-level home entry is a warning and does not block `tasks add` or unrelated
administration. Alternate repository roots, unsafe redirects and mutable authority still block
only their dependent operations. A warning identifies no author and grants no deletion authority.
