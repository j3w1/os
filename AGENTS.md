# Repository rules

This repository contains the development host kit. The optional gateway has a separate release and a restricted client interface.

Before changing anything, read this file. Then read only the section of
[docs/secure/SECURITY.md](docs/secure/SECURITY.md) or [docs/run/MAINTAIN.md](docs/run/MAINTAIN.md) that covers what you
change, and run `omctl help COMMAND --json` for any command you will run.

## What must always hold

- **The source lives in `kit/lib`.** Everything under `/usr/local/lib/om` and the one
  `/usr/local/bin/omctl` link are installed copies. Change the repository, never the machine.
- **No secrets, ever.** Never add credentials, pairing links, private keys, raw audit archives or
  live database contents to this repository.
- **A failing check is fixed, never silenced.** Do not make a check pass by removing the security
  condition it tests.
- **Keep previews temporary.** A reviewed deployment manifest, a successful plan and explicit apply are required. The gateway grants the hostname and target.
- **Registry changes stay in their lane.** Adding or renaming a repository must not rewrite the
  fixed security and runtime policy files. Registering an existing name again changes nothing.
- **Nothing is renamed or deleted silently.** Never rename paths without saying so, and never
  delete a project that is dirty or not empty, except as [Owner defaults](docs/agents/ROLES.md#owner-defaults)
  says; finished work goes by [completion and cleanup](docs/agents/ROLES.md#completion-and-evidence-led-cleanup).
  Dirty, active, shared or unique unpublished work is left in place.
- **Keep source changes and generated-file changes separate** in the code, so a release can say
  which one it is doing.
- **Every risky lifecycle change gets a regression test**, and a failure must leave enough state
  behind to diagnose it.
- **Declare special release changes in `kit/special-changes.json`.** PR authors and `review-deep`
  must check whether a change requires a reboot, irreversible layout change, spending, password
  change, or data-loss risk, and append a new entry if so (never remove or edit existing entries).

## How this repository delivers

For the private preparation on a shared host, use `--jobs 4` at most for focused checks and `--jobs 2` at most when the full gate holds the lock. Once the repository is public, run checks only on hosted CI.

Work on a task branch based on main. Use a pull request and require the hosted checks and independent review on the proposed change. Ordinary pull requests leave `SHA256SUMS` alone; Cut release generates a fresh one for each published archive. A passing fixture cannot demonstrate a working installation or a live service.

Commits name only the agents that wrote part of them, and the squash text on `main` keeps these lines:
- Claude uses its existing `Co-Authored-By:` trailer; Codex uses `Co-authored-by: Codex <noreply@openai.com>`.
- Antigravity uses `Assisted-by: Antigravity (<model>)` (for example `Assisted-by: Antigravity (Gemini 4 Neon)`), naming the model actually used and omitting any email address because an unowned address can belong to someone else's account.

## Documentation is part of the product

Agents read `/etc/om/AGENTS.md` (generated from `kit/templates/AGENTS.md`) and the guides
before they act, so a stale instruction is a broken machine. When a command changes, update the
guides with the real command syntax in the same change. The command table inside
`docs/reference/COMMANDS.md` is generated from the command registry;
edit the registry, then run `python3 tools/render-command-reference.py`.

## Outside this repository

Do not create or change cloud resources, and do not push to another repository, unless the owner
asks for it.
