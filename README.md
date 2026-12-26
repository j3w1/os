# OS

OS is a kit for running a development server where people and coding agents work on the same projects.
Its `omctl` command and web interface let you manage worktrees, follow tasks and open temporary previews.

## Current state

OS runs on one server. **Fresh installation is not ready yet**, and the public test suite has yet to pass on GitHub.
The examples contain invented hostnames, addresses and account identifiers. Review them before using any configuration.

## What it needs

The current setup uses Arch Linux, Tailscale for private access and Orca for agent sessions.
Public previews also need a separate [gateway](https://github.com/j3w1/ce-edge).
See the [command reference](docs/reference/COMMANDS.md) and [security model](docs/secure/SECURITY.md).

## Changes

Work on a branch from `main`. Open a pull request explaining the problem, the change and how to check it.
Changes need independent review and passing GitHub checks. GitHub runs the full suite on `main`.

Report vulnerabilities [privately](SECURITY.md). OS uses the [MIT license](LICENSE).
[Third-party notices](NOTICE.md) cover the bundled components.
