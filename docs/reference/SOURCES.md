# Upstream references and third-party code

The upstream documentation the kit's behaviour relies on, and every piece of third-party code it
installs. These references describe outside tools, not the machines; checking the machines is in
[the rebuild guide](../build/REBUILD.md).

## Upstream documentation

| Topic | Reference | What the kit relies on |
|---|---|---|
| systemd units | [systemd.unit](https://www.freedesktop.org/software/systemd/man/latest/systemd.unit.html), [systemd.exec](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html) | Generated drop-ins stay separate; a path-list reset must not erase security or runtime settings |
| No new privileges | [PR_SET_NO_NEW_PRIVS](https://man7.org/linux/man-pages/man2/PR_SET_NO_NEW_PRIVS.2const.html) | Inherited by children; not a whole-sandbox guarantee |
| NetworkManager | [nmcli](https://networkmanager.dev/docs/api/latest/nmcli.html) | DNS changes use the active connection's UUID and reapply, keeping rollback properties |
| Orca remote server and skills | Orca **v1.4.321**, bundled `orca-ide serve --help` and `orca-ide skills --help` | Headless runtime and profile, distinct desktop and mobile pairing, and detected-agent skill targeting |
| Orca release | [GitHub release metadata when available](https://api.github.com/repos/stablyai/orca/releases/tags/v1.4.321), [vendor AppImage](https://downloads.orca.dev/latest/orca-linux.AppImage) | The pinned version, byte count and SHA-256 must all agree with the downloaded asset |
| Claude Code | [setup](https://code.claude.com/docs/en/setup) | The selected native binary must match both the release manifest and the pinned digest before it runs. |
| Junie | [JetBrains/junie](https://github.com/JetBrains/junie) | The version and ZIP checksum remain pinned. Existing installations stay unchanged. The checked installer for Junie comes later. |
| Antigravity CLI (`agy`) | `https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests/linux_amd64.json` | Direct release manifest URL, tarball sha512 and binary sha256; no vendored shell installer |
| Codex | [authentication](https://developers.openai.com/codex/auth) | Device-code login on the server; a client's login is not transferred |
| Neon | [CLI install](https://neon.com/docs/reference/cli-install), [CLI API keys](https://neon.com/blog/just-landed-in-the-neon-cli) | Account authorization is separate from the organization a query targets |
| DigitalOcean | [doctl](https://docs.digitalocean.com/reference/doctl/how-to/install/) | Named contexts and API tokens |
| lego **v5** | [flags](https://go-acme.github.io/lego/references/ref-flags/), [Namecheap](https://go-acme.github.io/lego/dns/namecheap/) | `lego run` obtains or renews with chosen recursive resolvers; Namecheap API user, key and propagation settings |
| Let's Encrypt | [DNS-01](https://letsencrypt.org/docs/challenge-types/) | A wildcard is authorized by TXT records, not by the wildcard A record |
| Terminal colour | [NO_COLOR](https://no-color.org), [CLICOLOR](https://bixense.com/clicolors/) | `NO_COLOR` wins over `CLICOLOR_FORCE` and `FORCE_COLOR`; `COLORTERM=truecolor` selects 24-bit colour (`kit/lib/ce_dev/style.py`) |
| VMware snapshots | [best practices](https://knowledge.broadcom.com/external/article/318825/best-practices-for-using-vmware-snapshot.html) | Snapshots are short-lived rollback points, not backups |

## Installed third-party code

[Owner defaults](../agents/ROLES.md#owner-defaults) prohibit downstream source patches to every
third-party tool, Hermes included. Use official upgrades, configuration and supported plugins,
hooks or extensions. Existing provenance below records what is present, not permission to add
or renew a downstream patch; raise an upstream contribution only for a gap blocking authorized work.

The table below lists everything a role installs. This repository includes noVNC's RFB client library in `kit/browser/ui/vendor/novnc`,
pinned by its `PROVENANCE.json` (row below). The Workboard is OS's own code: its renovation template, stylesheets and ES modules
(`renovation/site.html`, `ce-ui.css`, `ce-ui.js`, `ce-site.js` and its page adapters) load only
same-origin assets.

- **Exact where OS chooses the version.** Every tool is pinned in `kit/templates/toolchain.json`;
  the Claude binary, the Junie zip and the Orca AppImage by sha256; every npm dependency by
  `kit/templates/npm-tools/package-lock.json` with integrity hashes; Pod, Oh My Zsh and Hermes by
  commit (Hermes from its own `uv.lock`). An install resolves nothing, and a changed or missing
  artifact stops that component rather than being re-pinned to fit.
- **Declared, not pinned, where Arch chooses.** The Arch packages per role come from the signed
  official repositories and follow the rolling release; the machine lock records what was
  installed. Two installs on different days get the same packages, not the same versions.
- **Not reproducible:** Pod's installer fetches `skills@1.7.0` with `npx` and `PyYAML==6.0.3` with
  pip, without locked dependencies; Hermes's Python download is checked by uv's own checksums; a
  vendor download that disappears upstream stops the install.
- **Newer versions** arrive only through maintenance ([MAINTAIN.md](../run/MAINTAIN.md#land-tool-versions)).

<!-- BEGIN GENERATED INVENTORY -->

_Generated by `tools/render-inventory.py` from `kit/lib/ce_inventory.py`. Edit that table, not this block._

| Component | Kind | Role | Need | Pinned identity (toolchain.json keys) | Locked | Source | Lives in | Installed by | Verified by | Setup after install |
|---|---|---|---|---|---|---|---|---|---|---|
| OS kit | source | dev | required | git commit and SHA256SUMS | n/a | this repository (reviewed release) | /usr/local/lib/ce-dev (root); /usr/local/bin/omctl | install.sh ROLE foundation; host update apply | host update integrity; SHA256SUMS | none |
| Arch packages (dev) | package-set | dev | required | names in PACKAGES[dev] (below); versions follow the rolling release and are recorded | pacman (signed repositories) | Arch official repositories | /usr (root) | install.sh ROLE foundation (pacman -Syu); host update apply --missing (absent ones, nothing upgraded); host update apply --system (upgrade) | pacman -T; host check | gh and doctl logins (omctl auth login) |
| Node.js major | tool | dev | required | major version (`node_major`) | pacman | Arch extra/nodejs | /usr/bin/node (root) | with the Arch packages | /usr/bin/node --version | none |
| npm tools: pnpm, Codex, Vercel CLI, neonctl | tool | dev | required | exact versions; every transitive dependency in templates/npm-tools/package-lock.json (`pnpm`, `npm_packages`) | npm lockfile with integrity hashes | npm registry | ~/.npm-global/ce-tools/<lock> (owner, not worker-writable); launchers ~/.npm-global/bin | install.sh ROLE foundation and host update apply --missing: a clean install of the reviewed lock; host update apply --system (fresh lock, recorded for review) | each launcher run by its path; versions against the lock | codex login, vercel login, Neon API keys |
| Claude Code | tool | dev | required | version and linux-x64 binary sha256 (`claude`, `claude_sha256`) | n/a (one binary) | Anthropic release channel, pinned native binary | ~/.local/share/claude/versions/<v> (not worker-writable); ~/.local/bin/claude | install.sh ROLE foundation; host update apply --missing; host update apply --system | published digest before, installed binary digest after; run | claude auth login --claudeai |
| Junie | tool | dev | optional | build and linux-amd64 release zip sha256 (`junie_build`, `junie_sha256`) | n/a (one release zip) | JetBrains GitHub releases | ~/.local/share/junie/versions/<build> (not worker-writable); ~/.local/bin/junie | Skipped, the checked installer for Junie comes later | report existing version if present | owner-selected Junie account/token mode; docs/agents/PROVIDERS.md#junie |
| Antigravity CLI (agy) | tool | dev | required | version, official linux-x64 tarball URL/sha512 and binary sha256 (`agy`, `agy_url`, `agy_sha512`, `agy_sha256`) | n/a (one release tarball) | Google Antigravity CLI release manifest (no vendored shell installer) | ~/.local/share/agy/versions/<v>/agy (not worker-writable); ~/.local/bin/agy | install.sh ROLE foundation; host update apply --missing; host update apply --system | tarball sha512 and binary sha256; run | Google sign-in in owner SSH/Orca terminal; docs/agents/PROVIDERS.md#antigravity-agy |
| Oh My Zsh | tool | dev | required | commit (detached checkout) (`oh_my_zsh`) | n/a | github.com/ohmyzsh/ohmyzsh | ~/.oh-my-zsh (owner, not worker-writable) | install.sh ROLE foundation; host update apply --missing; host update apply --system | HEAD equals the pin | none |
| Orca | tool | dev | required | AppImage version, SHA-256 and byte count (`orca`, `orca_sha256`, `orca_size`) | n/a (one AppImage) | github.com/stablyai/orca releases; downloads.orca.dev when unavailable | /opt/orca/releases (root); launchers in /usr/local/bin and ~/.local/bin | install.sh ROLE foundation; host update apply --missing; host update apply --orca (drained) | size and digest, then ELF/asar/--version agree | pairing and orca-ide account add |
| Orca skills (orca-cli, orchestration) | tool | dev | optional | the ones bundled with the Orca release | n/a | the installed Orca release | ~/.agents/skills (worker-writable) | omctl host orca skills apply | orca-ide skills installed | none |
| Pod | tool | dev | required | commit, version and bundle digest (`pod`) | Pod's own installer (pinned skills CLI; runs on the system Python, no packages) | github.com/j3w1/pod | ~/.local/bin/pod (owner); code in ~/.agents/skills/pod, install record in ~/.local/share/pod (worker-writable) | install.sh ROLE foundation; host update apply --missing (local archive of the pinned commit, its own installer) | actual authored bundle bytes match the pinned digest; native install record agrees (never execute worker-writable code as root) | none |
| OM Hermes (Hermes Agent) | service | dev | optional | tag, peeled commit and CPython version (`hermes`) | upstream uv.lock (--frozen --no-build); pnpm-lock.yaml (TUI build, --ignore-scripts) | github.com/NousResearch/hermes-agent | /opt/ce-hermes/releases (root, sealed) | host update apply stages; sudo omctl host hermes start\|restart apply activates | seal, interpreter and hermes --version; boundary probe | Codex sign-in inside a chat, the Telegram bot token, preservation recipient and state repository |
| OM Browser (Chromium workstation) | service | dev | optional | Arch packages chromium, tigervnc, openbox, gnome-keyring, xdotool, xclip, xorg-xwd, xorg-server-xephyr and, for the Password Manager's TOTP codes, python-pyotp; noto-fonts-cjk and noto-fonts-emoji (CJK and emoji fonts) (in DEV_PACKAGES); the automation engine by its npm lock in kit/browser/engine | pacman; the engine: npm lockfile with integrity hashes | Arch official repositories; npm registry (engine) | units ce-browser* in /etc/systemd/system; profile ~/.local/share/ce-browser; engine ~/.npm-global/ce-browser-engine/<lock> (owner, not worker-writable) | with the Arch packages; host update apply --missing; host update apply stages the units inactive and installs the engine when its lock changed; sudo omctl host browser setup apply enables ordinary units; viewer TLS is opt-in | omctl host browser doctor; the launcher preflight | sudo omctl host browser setup apply (key store credential, profile) |
| dev phone | service | dev | optional | Digest-pinned Android 15 x86_64 image; Arch packages podman, passt, bubblewrap and android-tools | Android input by OCI digest; Arch packages by pacman | ReDroid and Arch official repositories | /home/ce-dev-phone (root); ce-dev-phone.service and ce-dev-phone.socket | install.sh ROLE foundation and host update apply stage the units and enable the on-demand socket | Android UI test through the private keyed ADB route | none |
| noVNC 1.7.0 (OM Browser viewer) | source | dev | optional | release 1.7.0 (tag object 9e7def8703ac) with upstream 7834e6673 and 9b06d725d in core/util/browser.js; the tarball sha256, every vendored file's sha256 and the patches in kit/browser/ui/vendor/novnc/PROVENANCE.json | PROVENANCE.json, checked by tests/test_browser_ui.py | github.com/novnc/noVNC release 1.7.0 (MPL-2.0; vendor/pako MIT; core/crypto/des.js BSD-style) | kit/browser/ui/vendor/novnc, installed with the kit (root) | host update apply (part of the kit) | VendorTests; SHA256SUMS | none |
| OM Browser private-name TLS | service | dev | optional | kit/lib/ce_browser_tls.py and ce-browser-tls* units (Python standard library) | SHA256SUMS | this repository (reviewed release) | ce-browser-ui-tls.socket and ce-browser-tls* in /etc/systemd/system; certificates /var/lib/ce-browser-tls (root) | host update apply stages inactive; browser setup enables ui-tls.socket only; viewer enable apply in name mode enables the terminator and renewal timer | host browser viewer status; mocked TLS transport tests | host browser viewer enable apply (names in browser-ui.json; tailnet-only DNS record) |
| Hermes preservation tools (age, zstd, Git LFS) | prerequisite | dev | required | Arch packages (in DEV_PACKAGES) | pacman | Arch official repositories | /usr (root) | with the Arch packages; host update apply --missing | pacman -T | age recipient in hermes.json |
| polkit (pkcheck) | prerequisite | dev | required | Arch package (in DEV_PACKAGES) | pacman | Arch official repositories | /usr/bin/pkcheck (root) | with the Arch packages; host update apply --missing | pacman -T; the observation bus guard | none |
| MariaDB server | package-set | dev | optional | Arch package mariadb (not installed by default) | pacman | Arch official repositories | /usr (root) | a reviewed pacman -Syu --needed mariadb, then omctl host db mariadb setup apply | host db mariadb status | none |
| Neon wrappers | tool | dev | required | generated by the kit | n/a | kit (ce_auth) | ~/.local/bin/neon, neon-account, neon-org (owner) | omctl auth login neon-* | host check --auth | Neon API keys |

**Declared per role** (`PACKAGES`, `PROVIDED`, `SERVICES`):

| Role | Arch packages | Provided by | Always-on units |
|---|---|---|---|
| dev | base-devel git git-lfs github-cli doctl inetutils openssh nftables tailscale open-vm-tools networkmanager sudo curl wget rsync vim bind jq ripgrep fd bat fzf tree unzip zip zstd tmux zsh btop htop ncdu lsof strace man-db man-pages which less python python-pip python-pipx python-yaml python-pyotp python-pillow python-markdown-it-py uv nodejs npm pnpm php php-gd php-intl php-pgsql php-sqlite composer postgresql mariadb-clients sqlite xorg-server-xvfb fuse2 squashfs-tools gtk3 nss alsa-lib libxss libxkbcommon mesa libxdamage libxcomposite libxrandr chromium tigervnc openbox gnome-keyring xdotool xclip xorg-xwd xorg-server-xephyr tesseract tesseract-data-chi_sim tesseract-data-eng ttf-dejavu ttf-liberation fontconfig noto-fonts-cjk noto-fonts-emoji fio sysbench stress-ng parted age polkit passt catatonit podman runc bubblewrap android-tools oxipng | — | NetworkManager vmtoolsd tailscaled sshd fstrim.timer ce-preview-local-expire.timer ce-project-audit.timer ce-disk-hygiene.timer ce-root-hygiene.timer ce-dev-phone.socket |

**Tools OS verifies** (`TOOLS`; `pinned` ones are installed at their pin and restored by `update apply --missing`):

| Tool | toolchain.json path | Need | Arrives |
|---|---|---|---|
| oh-my-zsh | `oh_my_zsh.commit` | required | pinned |
| orca | `orca` | required | pinned |
| claude | `claude` | required | pinned |
| junie | `junie_build` | optional | unmanaged |
| agy | `agy` | required | pinned |
| pnpm | `pnpm` | required | pinned |
| codex | `npm_packages.@openai/codex` | required | pinned |
| vercel | `npm_packages.vercel` | required | pinned |
| neonctl | `npm_packages.neonctl` | required | pinned |
| node | `node_major` | required | package |
| hermes | `hermes` | optional | release |
| pod | `pod.version` | required | pinned |

**Setup after installation** (`SETUP`; owner authority, never missing software):

| Id | Role | What | How |
|---|---|---|---|
| github-auth | dev | GitHub authenticated | `omctl auth login github apply` |
| codex-auth | dev | Codex authenticated | `omctl auth login codex apply` |
| vercel-auth | dev | Vercel authenticated | `omctl auth login vercel apply` |
| doctl-auth | dev | DigitalOcean authenticated | `omctl auth login doctl apply` |
| neon-keys | dev | Neon account authenticated | `omctl auth login neon-account apply` |
| hermes-codex | dev | Hermes Codex authenticated | `omctl host hermes chat -- auth add openai-codex` |
| orca-pairing | dev | Registered workstations and phone paired with Orca | `omctl host orca pair desktop` |
| hermes-telegram | dev | OM Hermes Telegram bot token stored | `sudo omctl host hermes telegram apply` |
| hermes-recipient | dev | Hermes recovery recipient set | `age_recipient in /etc/ce-dev/hermes.json` |
| browser-setup | dev | OM Browser profile set up | `sudo omctl host browser setup apply` |
| preservation-deploy-key | dev | Preservation deploy key registered with GitHub | `sudo omctl host hermes preserve apply (prints the gh command)` |

<!-- END GENERATED INVENTORY -->

Notes:

- **Launchers are not worker-writable.** The owner PATH is
  `~/.local/bin:~/.npm-global/bin:/usr/local/bin:/usr/bin`. The Claude and Junie version folders
  are out of workers' reach and their self-updates are off. The Claude binary is checked in a private staging folder before installation and checked again afterwards.
- **Oh My Zsh** is a detached checkout with its updater off and only bundled plugins enabled. It is
  not in `writable_profiles`, so no sandboxed agent can plant code that runs in the owner's shell.
- **Hermes Agent** is built by `sudo omctl host update apply` in a sandboxed unit as
  `ce-hermes`, from locked wheels only (`uv sync --frozen --no-build`), then sealed root-owned and
  checked by an empty-environment version probe. Upstream's installer, PyPI resolution and
  self-update are not used ([HERMES.md](../agents/HERMES.md)).
- **age** encrypts OM Hermes history to the owner's recipient for preservation.
- **Pod's code** lives in agent-writable skill folders by Pod's design, and so does its install
  record (`~/.local/share/pod/install.json`): a `current` Pod reading is what that record claims.
  The install checks it straight after Pod's own installer runs.
