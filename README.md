# j3w1/os

`j3w1/os` is an operating model for software delivery: you and your coding agents, working on your own Arch Linux server. It is not an operating system. It asks you before the big decisions.

Full guide: [j3w1.github.io/os](https://j3w1.github.io/os/)

## How it works

1. **Ask** — you write what you want.
2. **Build** — an agent makes the change in its own worktree.
3. **Check** — another agent reviews it, and GitHub runs the tests.
4. **Go live** — you install the release on your server.

You get back a change reviewed by an agent that did not write it, green tests, and a record of what you asked and who decided.

## Is it for you?

- **Yes**, if the server is yours alone, runs Arch Linux, and agents may have your rights on it.
- **No**, if you want an operating system (this is not one), or people who do not trust each other share the machine.

## Not ready yet

**Installing on a fresh machine is not ready yet.** Setup changes packages, services, remote login and the firewall. Read the [rebuild guide](docs/build/REBUILD.md) first.

## Links

- [Documentation site](https://j3w1.github.io/os/)
- [Command reference](docs/reference/COMMANDS.md)
- [Security model](docs/secure/SECURITY.md)
- [Rebuild guide](docs/build/REBUILD.md)
- [Report vulnerabilities privately](SECURITY.md)
- [MIT license](LICENSE) and [third-party notices](NOTICE.md)
