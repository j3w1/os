# j3w1/os

`j3w1/os` is an operating model for software delivery: you and your coding agents, working on your own Arch Linux server. It is not an operating system. It asks you before the big decisions.

Full guide: [j3w1.github.io/os](https://j3w1.github.io/os/)

## How it works

1. **Ask**: you write what you want.
2. **Build**: an agent makes the change.
3. **Check**: another agent reviews it, and GitHub runs the tests.
4. **Go live**: it is installed on your server.

You get back a change reviewed by an agent that did not write it, green tests, and a record of what you asked and who decided.

## Is it for you?

- **Yes**, if the server is yours alone, runs Arch Linux, and agents may have your rights on it.
- **No**, if you want an operating system (this is not one), or people who do not trust each other share the machine.

It also needs Tailscale for private access and Orca for the agent sessions.

## Not ready yet

**Installing on a fresh machine is not ready yet.** Setup changes packages, services, remote login and the firewall. Read the [rebuild guide](docs/build/REBUILD.md) first.

## Look first, install nothing

Paste this into your own agent:

```text
Look at https://github.com/j3w1/os. Tell me in plain words what it would do on my server, what it could reach there, and which decisions stay with me. Do not install or change anything.
```

## Links

- [Command reference](docs/reference/COMMANDS.md)
- [Security model](docs/secure/SECURITY.md)
- [Report vulnerabilities privately](SECURITY.md)
- [MIT license](LICENSE) and [third-party notices](NOTICE.md)

Changes come as pull requests. They need an independent review and passing GitHub checks.
