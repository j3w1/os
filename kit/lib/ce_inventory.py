"""Every component a CE role declares, and how each is installed, kept, verified and set up.

This table adds only what the other declarations do not say. Versions and digests live in
templates/toolchain.json (`pins` names its keys), the Arch package set in ce_install
DEV_PACKAGES, the npm lock in templates/npm-tools and noVNC's PROVENANCE.json. docs/reference/SOURCES.md renders this table; tools/render-inventory.py --check
keeps them in step, and tests hold every pin and package to a component here.
"""
from __future__ import annotations

DEV = ALL = 'dev'
REQUIRED, OPTIONAL = 'required', 'optional'

# How a component can arrive, named once. Replay installs reviewed inputs and resolves nothing;
# only maintenance (--system, --orca) looks upstream, and update pins publishes what it verified.
FOUNDATION = 'install.sh ROLE foundation'
MISSING = 'host update apply --missing'
SYSTEM = 'host update apply --system'
RELEASE = 'host update apply'

COMPONENTS = (
    dict(name='OS kit', kind='source', role=ALL, need=REQUIRED, pins=(), identity='git commit and SHA256SUMS',
         locked='n/a', source='this repository (reviewed release)', path='/usr/local/lib/ce-dev (root); /usr/local/bin/omctl',
         install=FOUNDATION + '; ' + RELEASE, verify='host update integrity; SHA256SUMS', setup='none'),
    dict(name='Arch packages (dev)', kind='package-set', role=DEV, need=REQUIRED, pins=(), identity='names in PACKAGES[dev] (below); versions follow the rolling release and are recorded',
         locked='pacman (signed repositories)', source='Arch official repositories', path='/usr (root)',
         install=FOUNDATION + ' (pacman -Syu); ' + MISSING + ' (absent ones, nothing upgraded); ' + SYSTEM + ' (upgrade)',
         verify='pacman -T; host check', setup='gh and doctl logins (omctl auth login)'),
    dict(name='Node.js major', kind='tool', role=DEV, need=REQUIRED, pins=('node_major',), identity='major version',
         locked='pacman', source='Arch extra/nodejs', path='/usr/bin/node (root)',
         install='with the Arch packages', verify='/usr/bin/node --version', setup='none'),
    dict(name='npm tools: pnpm, Codex, Vercel CLI, neonctl', kind='tool', role=DEV, need=REQUIRED,
         pins=('pnpm', 'npm_packages'), identity='exact versions; every transitive dependency in templates/npm-tools/package-lock.json',
         locked='npm lockfile with integrity hashes', source='npm registry',
         path='~/.npm-global/ce-tools/<lock> (owner, not worker-writable); launchers ~/.npm-global/bin',
         install=FOUNDATION + ' and ' + MISSING + ': a clean install of the reviewed lock; ' + SYSTEM + ' (fresh lock, recorded for review)',
         verify='each launcher run by its path; versions against the lock', setup='codex login, vercel login, Neon API keys'),
    dict(name='Claude Code', kind='tool', role=DEV, need=REQUIRED, pins=('claude', 'claude_sha256'),
         identity='version and linux-x64 binary sha256', locked='n/a (one binary)',
         source="Anthropic release channel, pinned native binary",
         path='~/.local/share/claude/versions/<v> (not worker-writable); ~/.local/bin/claude',
         install=FOUNDATION + '; ' + MISSING + '; ' + SYSTEM, verify='published digest before, installed binary digest after; run', setup='claude auth login --claudeai'),
    dict(name='Junie', kind='tool', role=DEV, need=OPTIONAL, pins=('junie_build', 'junie_sha256'),
         identity='build and linux-amd64 release zip sha256', locked='n/a (one release zip)',
         source='JetBrains GitHub releases',
         path='~/.local/share/junie/versions/<build> (not worker-writable); ~/.local/bin/junie',
         install='Skipped, the checked installer for Junie comes later', verify='report existing version if present', setup='owner-selected Junie account/token mode; docs/agents/PROVIDERS.md#junie'),
    dict(name='Antigravity CLI (agy)', kind='tool', role=DEV, need=REQUIRED,
         pins=('agy', 'agy_url', 'agy_sha512', 'agy_sha256'),
         identity='version, official linux-x64 tarball URL/sha512 and binary sha256', locked='n/a (one release tarball)',
         source='Google Antigravity CLI release manifest (no vendored shell installer)',
         path='~/.local/share/agy/versions/<v>/agy (not worker-writable); ~/.local/bin/agy',
         install=FOUNDATION + '; ' + MISSING + '; ' + SYSTEM, verify='tarball sha512 and binary sha256; run',
         setup='Google sign-in in owner SSH/Orca terminal; docs/agents/PROVIDERS.md#antigravity-agy'),
    dict(name='Oh My Zsh', kind='tool', role=DEV, need=REQUIRED, pins=('oh_my_zsh',), identity='commit (detached checkout)',
         locked='n/a', source='github.com/ohmyzsh/ohmyzsh', path='~/.oh-my-zsh (owner, not worker-writable)',
         install=FOUNDATION + '; ' + MISSING + '; ' + SYSTEM, verify='HEAD equals the pin', setup='none'),
    dict(name='Orca', kind='tool', role=DEV, need=REQUIRED, pins=('orca', 'orca_sha256', 'orca_size'),
         identity='AppImage version, SHA-256 and byte count',
         locked='n/a (one AppImage)', source='github.com/stablyai/orca releases; downloads.orca.dev when unavailable',
         path='/opt/orca/releases (root); launchers in /usr/local/bin and ~/.local/bin',
         install=FOUNDATION + '; ' + MISSING + '; host update apply --orca (drained)', verify='size and digest, then ELF/asar/--version agree',
         setup='pairing and orca-ide account add'),
    dict(name='Orca skills (orca-cli, orchestration)', kind='tool', role=DEV, need=OPTIONAL, pins=(), identity='the ones bundled with the Orca release',
         locked='n/a', source='the installed Orca release', path='~/.agents/skills (worker-writable)',
         install='omctl host orca skills apply', verify='orca-ide skills installed', setup='none'),
    dict(name='Pod', kind='tool', role=DEV, need=REQUIRED, pins=('pod',), identity='commit, version and bundle digest',
         locked="Pod's own installer (pinned skills CLI; runs on the system Python, no packages)", source='github.com/j3w1/pod',
         path='~/.local/bin/pod (owner); code in ~/.agents/skills/pod, install record in ~/.local/share/pod (worker-writable)',
         install=FOUNDATION + '; ' + MISSING + ' (local archive of the pinned commit, its own installer)',
         verify="actual authored bundle bytes match the pinned digest; native install record agrees (never execute worker-writable code as root)",
         setup='none'),
    dict(name='OM Hermes (Hermes Agent)', kind='service', role=DEV, need=OPTIONAL, pins=('hermes',),
         identity='tag, peeled commit and CPython version',
         locked='upstream uv.lock (--frozen --no-build); pnpm-lock.yaml (TUI build, --ignore-scripts)',
         source='github.com/NousResearch/hermes-agent', path='/opt/ce-hermes/releases (root, sealed)',
         install=RELEASE + ' stages; sudo omctl host hermes start|restart apply activates', verify='seal, interpreter and hermes --version; boundary probe',
         setup='Codex sign-in inside a chat, the Telegram bot token, preservation recipient and state repository'),
    dict(name='OM Browser (Chromium workstation)', kind='service', role=DEV, need=OPTIONAL, pins=(),
         identity='Arch packages chromium, tigervnc, openbox, gnome-keyring, xdotool, xclip, xorg-xwd, xorg-server-xephyr and, for the Password '
                  'Manager\'s TOTP codes, python-pyotp; noto-fonts-cjk and noto-fonts-emoji (CJK and emoji fonts) (in DEV_PACKAGES); '
                  'the automation engine by its npm lock in kit/browser/engine',
         locked='pacman; the engine: npm lockfile with integrity hashes', source='Arch official repositories; npm registry (engine)',
         path='units ce-browser* in /etc/systemd/system; profile ~/.local/share/ce-browser; engine ~/.npm-global/ce-browser-engine/<lock> (owner, not worker-writable)',
         install='with the Arch packages; ' + MISSING + '; ' + RELEASE + ' stages the units inactive and installs the engine '
                 'when its lock changed; sudo omctl host browser setup apply enables ordinary units; viewer TLS is opt-in',
         verify='omctl host browser doctor; the launcher preflight',
         setup='sudo omctl host browser setup apply (key store credential, profile)'),
    dict(name='dev phone', kind='service', role=DEV, need=OPTIONAL, pins=(),
         identity='Digest-pinned Android 15 x86_64 image; Arch packages podman, passt, bubblewrap and android-tools',
         locked='Android input by OCI digest; Arch packages by pacman', source='ReDroid and Arch official repositories',
         path='/home/ce-dev-phone (root); ce-dev-phone.service and ce-dev-phone.socket',
         install=FOUNDATION + ' and ' + RELEASE + ' stage the units and enable the on-demand socket',
         verify='Android UI test through the private keyed ADB route', setup='none'),
    dict(name='noVNC 1.7.0 (OM Browser viewer)', kind='source', role=DEV, need=OPTIONAL, pins=(),
         identity='release 1.7.0 (tag object 9e7def8703ac) with upstream 7834e6673 and 9b06d725d in core/util/browser.js; '
                  'the tarball sha256, every vendored file\'s sha256 and the patches in kit/browser/ui/vendor/novnc/PROVENANCE.json',
         locked='PROVENANCE.json, checked by tests/test_browser_ui.py', source='github.com/novnc/noVNC release 1.7.0 '
                '(MPL-2.0; vendor/pako MIT; core/crypto/des.js BSD-style)',
         path='kit/browser/ui/vendor/novnc, installed with the kit (root)', install=RELEASE + ' (part of the kit)',
         verify='VendorTests; SHA256SUMS', setup='none'),
    dict(name='OM Browser private-name TLS', kind='service', role=DEV, need=OPTIONAL, pins=(),
         identity='kit/lib/ce_browser_tls.py and ce-browser-tls* units (Python standard library)',
         locked='SHA256SUMS', source='this repository (reviewed release)',
         path='ce-browser-ui-tls.socket and ce-browser-tls* in /etc/systemd/system; certificates /var/lib/ce-browser-tls (root)',
         install=RELEASE + ' stages inactive; browser setup enables ui-tls.socket only; viewer enable apply in name mode '
                 'enables the terminator and renewal timer',
         verify='host browser viewer status; mocked TLS transport tests',
         setup='host browser viewer enable apply (names in browser-ui.json; tailnet-only DNS record)'),
    dict(name='Hermes preservation tools (age, zstd, Git LFS)', kind='prerequisite', role=DEV, need=REQUIRED, pins=(),
         identity='Arch packages (in DEV_PACKAGES)', locked='pacman', source='Arch official repositories', path='/usr (root)',
         install='with the Arch packages; ' + MISSING, verify='pacman -T', setup='age recipient in hermes.json'),
    dict(name='polkit (pkcheck)', kind='prerequisite', role=DEV, need=REQUIRED, pins=(), identity='Arch package (in DEV_PACKAGES)',
         locked='pacman', source='Arch official repositories', path='/usr/bin/pkcheck (root)',
         install='with the Arch packages; ' + MISSING, verify='pacman -T; the observation bus guard', setup='none'),
    dict(name='MariaDB server', kind='package-set', role=DEV, need=OPTIONAL, pins=(), identity='Arch package mariadb (not installed by default)',
         locked='pacman', source='Arch official repositories', path='/usr (root)',
         install='a reviewed pacman -Syu --needed mariadb, then omctl host db mariadb setup apply', verify='host db mariadb status',
         setup='none'),
    dict(name='Neon wrappers', kind='tool', role=DEV, need=REQUIRED, pins=(), identity='generated by the kit', locked='n/a',
         source='kit (ce_auth)', path='~/.local/bin/neon, neon-account, neon-org (owner)',
         install='omctl auth login neon-*', verify='host check --auth', setup='Neon API keys'),

)

# ---------- the authoritative, machine-readable declarations ----------
# The installer and generated inventory use these declarations.
PACKAGES = {
    DEV: tuple('base-devel git git-lfs github-cli doctl inetutils openssh nftables tailscale '
           'open-vm-tools networkmanager sudo curl wget rsync vim bind jq ripgrep fd bat fzf tree '
           'unzip zip zstd tmux zsh btop htop ncdu lsof strace man-db man-pages which less python '
           'python-pip python-pipx python-yaml python-pyotp python-pillow python-markdown-it-py uv nodejs npm pnpm '
           'php php-gd php-intl php-pgsql php-sqlite composer postgresql mariadb-clients sqlite '
           'xorg-server-xvfb fuse2 squashfs-tools gtk3 nss alsa-lib libxss libxkbcommon mesa libxdamage '
           'libxcomposite libxrandr chromium tigervnc openbox gnome-keyring xdotool xclip xorg-xwd xorg-server-xephyr tesseract tesseract-data-chi_sim tesseract-data-eng '
           'ttf-dejavu ttf-liberation fontconfig noto-fonts-cjk noto-fonts-emoji fio sysbench '
           'stress-ng parted age polkit passt catatonit podman runc bubblewrap android-tools oxipng '.split()),

}
#: Requirements met by any package that provides them (pacman -T resolves provides); a machine
#: without one gets the package named here.
PROVIDED = {}
#: The always-on units of every role, then each role's own timers.
BASE_SERVICES = ('NetworkManager', 'vmtoolsd', 'tailscaled', 'sshd', 'fstrim.timer')
SERVICES = {DEV: BASE_SERVICES + ('ce-preview-local-expire.timer', 'ce-project-audit.timer', 'ce-disk-hygiene.timer',
                                 'ce-root-hygiene.timer', 'ce-dev-phone.socket')}
#: Optional Browser transport units staged inactive by foundation. Setup enables ui-tls.socket;
#: viewer enable owns the terminator and timer in name mode. The verifier checks the foundation state.
BROWSER_VIEWER_UNITS = {'ce-browser-ui-tls.socket': 'disabled', 'ce-browser-tls.socket': 'disabled',
                        'ce-browser-tls.service': 'static', 'ce-browser-tls-renew.service': 'static',
                        'ce-browser-tls-renew.timer': 'disabled'}
#: Every tool CE verifies on dev, in the order it is reported: the toolchain.json path of its reviewed
#: identity, whether it is required, and how it arrives: `pinned` (CE installs it at the pin; --missing
#: restores it), `package` (an Arch package above) or `release` (built by the release, optional).
TOOLS = {
    'oh-my-zsh': {'pin': ('oh_my_zsh', 'commit'), 'need': REQUIRED, 'via': 'pinned'},
    'orca': {'pin': ('orca',), 'need': REQUIRED, 'via': 'pinned'},
    'claude': {'pin': ('claude',), 'need': REQUIRED, 'via': 'pinned'},
    'junie': {'pin': ('junie_build',), 'need': OPTIONAL, 'via': 'unmanaged'},
    'agy': {'pin': ('agy',), 'need': REQUIRED, 'via': 'pinned'},
    'pnpm': {'pin': ('pnpm',), 'need': REQUIRED, 'via': 'pinned'},
    'codex': {'pin': ('npm_packages', '@openai/codex'), 'need': REQUIRED, 'via': 'pinned'},
    'vercel': {'pin': ('npm_packages', 'vercel'), 'need': REQUIRED, 'via': 'pinned'},
    'neonctl': {'pin': ('npm_packages', 'neonctl'), 'need': REQUIRED, 'via': 'pinned'},
    'node': {'pin': ('node_major',), 'need': REQUIRED, 'via': 'package'},
    'hermes': {'pin': ('hermes',), 'need': OPTIONAL, 'via': 'release'},
    'pod': {'pin': ('pod', 'version'), 'need': REQUIRED, 'via': 'pinned'},
}
#: What only the owner can do after installation. None of it is missing software: installed is not
#: authenticated. Auth setup is derived from the one provider registry.
from ce_auth_registry import PROVIDERS as AUTH_PROVIDERS
SETUP = tuple(dict(id=p.setup_id, role=DEV, title=p.title + ' authenticated',
                   how='omctl auth login ' + p.login + ' apply' if p.login else ' '.join(p.repair.argv),
                   credential_paths=p.credential_paths)
              for p in AUTH_PROVIDERS if p.setup_id) + (
    dict(id='orca-pairing', role=DEV, title='Registered workstations and phone paired with Orca', how='omctl host orca pair desktop'),
    dict(id='hermes-telegram', role=DEV, title='OM Hermes Telegram bot token stored', how='sudo omctl host hermes telegram apply'),
    dict(id='hermes-recipient', role=DEV, title='Hermes recovery recipient set', how='age_recipient in /etc/ce-dev/hermes.json'),
    dict(id='browser-setup', role=DEV, title='OM Browser profile set up', how='sudo omctl host browser setup apply'),
    dict(id='preservation-deploy-key', role=DEV, title='Preservation deploy key registered with GitHub',
         how='sudo omctl host hermes preserve apply (prints the gh command)'),
)
#: Installer inputs and runtime policy guides.
RUNTIME_POLICY_DOCUMENTS = ('agents/ROLES.md', 'run/ADMIN.md', 'agents/HERMES.md', 'site/BROWSER.md',
                            'agents/MODEL-STRATEGY.md', 'run/PROJECTS.md', 'run/MAINTAIN.md',
                            'run/PREVIEWS.md', 'secure/SECRETS.md', 'run/TRAPS.md', 'agents/ORCA.md')
INSTALL_SENSITIVE = ('install.sh', 'kit/**',
                     *('docs/' + name for name in RUNTIME_POLICY_DOCUMENTS))


def packages(role) -> list:
    return list(PACKAGES[role])


def pin_value(doc, path):
    """The value at a toolchain.json path, or None when it is not there."""
    for key in path:
        if not isinstance(doc, dict) or key not in doc:
            return None
        doc = doc[key]
    return doc


def pinned_tools(need=REQUIRED) -> dict:
    """{tool: pin path} for the tools CE installs at their pins."""
    return {tool: d['pin'] for tool, d in TOOLS.items() if d['via'] == 'pinned' and d['need'] == need}


def setup(role) -> tuple:
    return tuple(s for s in SETUP if s['role'] == role)


# toolchain.json keys that are metadata, not pins of any component.
PIN_METADATA = ('schema_version', 'validated_source_date', 'note')


def rows(role=None):
    return [c for c in COMPONENTS if role is None or role in c['role']]
