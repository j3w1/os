"""Every component a CE role declares, and how each is installed, kept, verified and set up.

This table adds only what the other declarations do not say. Versions and digests live in
templates/toolchain.json (`pins` names its keys), the Arch package set in ce_install
DEV_PACKAGES, the npm lock in templates/npm-tools and noVNC's PROVENANCE.json. docs/reference/SOURCES.md renders this table; tools/render-inventory.py --check
keeps them in step, and tests hold every pin and package to a component here.
"""
from __future__ import annotations

import fnmatch
import os
import pathlib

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


# Informational install split, reviewed against C7. These closed lists are installed policy DATA.
# Unknown/new/deleted/renamed/mode/type changes always escalate before exemptions.
# INSTALL_SENSITIVE above keeps its complete legacy meaning: the bypass is not active.
INSTALL_STRUCTURE_EXACT = (
    'docs/run/ADMIN.md',
    'docs/site/BROWSER.md',
    'docs/agents/HERMES.md',
    'docs/run/MAINTAIN.md',
    'docs/agents/MODEL-STRATEGY.md',
    'docs/run/PREVIEWS.md',
    'docs/run/PROJECTS.md',
    'docs/agents/ROLES.md',
    'docs/secure/SECRETS.md',
    'docs/run/TRAPS.md',
    'install.sh',
    'kit/lib/ce_install.py',
    'kit/lib/ce_inventory.py',
    'tools/verify-release.py',
)

INSTALL_STRUCTURE_GLOBS = (
    'kit/00-*',
    'kit/templates/**',
)

INSTALLED_RUNTIME_EXCLUDES = (
    'kit/browser/engine/test/**',
    'kit/browser/extension/test/**',
)

_INSTALLED_ONLY_KIT = frozenset(('MANIFEST.json', 'release.json', 'VERSION'))


def installed_runtime_paths(root=None) -> tuple[str, ...]:
    """Derive installed runtime paths under kit/ from the repository or installed tree.

    Excludes non-installed test harnesses, structural installer inputs, installed-only
    metadata and Python bytecode caches so adding or removing runtime modules never
    requires hand-editing a static path list.
    """
    kit = pathlib.Path(root) / 'kit' if root is not None else pathlib.Path(__file__).resolve().parents[1]
    if not kit.is_dir():
        return ()
    excluded_globs = INSTALL_STRUCTURE_GLOBS + INSTALLED_RUNTIME_EXCLUDES
    out = []
    for folder, dirs, files in os.walk(kit):
        dirs[:] = sorted(d for d in dirs if d != '__pycache__')
        for name in sorted(files):
            if name.endswith(('.pyc', '.pyo', '.pyd')):
                continue
            kit_rel = pathlib.Path(folder, name).relative_to(kit).as_posix()
            if kit_rel in _INSTALLED_ONLY_KIT or kit_rel.startswith('docs/'):
                continue
            rel = 'kit/' + kit_rel
            if rel in INSTALL_STRUCTURE_EXACT:
                continue
            if any(fnmatch.fnmatchcase(rel, pat) for pat in excluded_globs):
                continue
            out.append(rel)
    return tuple(sorted(out))


INSTALLED_RUNTIME_PATHS = installed_runtime_paths()

NONINSTALLED_PATHS = (
    '.gitattributes',
    '.gitignore',
    'AGENTS.md',
    'CLAUDE.md',
    'SHA256SUMS',
    'VERSION',
    'docs/agents/ORCA.md',
    'docs/agents/PROVIDERS.md',
    'docs/build/ESXI-ARCH.md',
    'docs/build/NETWORK.md',
    'docs/build/REBUILD.md',
    'docs/images/browser-viewer-desktop.svg',
    'docs/images/browser-viewer-more.svg',
    'docs/images/browser-viewer-passwords.svg',
    'docs/images/browser-viewer-phone-landscape.svg',
    'docs/images/browser-viewer-phone.svg',
    'docs/images/browser-viewer-request.svg',
    'docs/images/browser-viewer-takeover.svg',
    'docs/reference/COMMANDS.md',
    'docs/reference/SOURCES.md',
    'docs/run/MAINTAIN.md',
    'docs/run/PREVIEWS.md',
    'docs/run/PROJECTS.md',
    'docs/run/SSH.md',
    'docs/secure/SECRETS.md',
    'docs/secure/SECURITY.md',
    'docs/site/BROWSER-UI.md',
    'kit/browser/engine/test/certs.test.js',
    'kit/browser/engine/test/describe.test.js',
    'kit/browser/engine/test/downloads.test.js',
    'kit/browser/engine/test/extensions.test.js',
    'kit/browser/engine/test/index.js',
    'kit/browser/engine/test/live.test.js',
    'kit/browser/engine/test/live/certificate-controller.py',
    'kit/browser/engine/test/live/certificate-guard.py',
    'kit/browser/engine/test/live/certificates.js',
    'kit/browser/engine/test/live/fixture-server.js',
    'kit/browser/engine/test/live/fixtures/ext/manifest.json',
    'kit/browser/engine/test/live/fixtures/ext/options.html',
    'kit/browser/engine/test/live/fixtures/ext/popup.html',
    'kit/browser/engine/test/live/fixtures/ext/sw.js',
    'kit/browser/engine/test/live/launcher.js',
    'kit/browser/engine/test/live/support.js',
    'kit/browser/engine/test/mcp.test.js',
    'kit/browser/engine/test/modules.test.js',
    'kit/browser/engine/test/pages.test.js',
    'kit/browser/engine/test/password-output.test.js',
    'kit/browser/engine/test/protocol.test.js',
    'kit/browser/engine/test/refusals.test.js',
    'kit/browser/engine/test/secrets.test.js',
    'kit/browser/engine/test/support/fake-cdp.js',
    'kit/browser/engine/test/support/harness.js',
    'kit/browser/engine/test/support/redaction-clock.js',
    'kit/browser/extension/test/background.test.js',
    'kit/browser/extension/test/common.test.js',
    'kit/browser/extension/test/content.test.js',
    'kit/browser/extension/test/fields.test.js',
    'kit/browser/extension/test/fixtures/forms.json',
    'kit/browser/extension/test/index.js',
    'kit/browser/extension/test/manifest.test.js',
    'kit/browser/extension/test/native.test.js',
    'kit/browser/extension/test/offers.test.js',
    'machines/windows/Export-BrowserRestore.ps1',
    'machines/windows/Export-HermesRestore.ps1',
    'tests/browser_internal_page_live.cjs',
    'tests/celive.py',
    'tests/durations.json',
    'tests/fake_telegram.py',
    'tests/fixtures/auth_check.json',
    'tests/fixtures/orca-4.6.5/10-ce-security.conf',
    'tests/fixtures/orca-orchestration-1.4.251.json',
    'tests/fixtures/orca-screen-1.4.248.json',
    'tests/fixtures/pod-readiness/closed.json',
    'tests/fixtures/pod-readiness/closed_evidence.json',
    'tests/fixtures/pod-readiness/closed_external.json',
    'tests/fixtures/pod-readiness/continued.json',
    'tests/fixtures/pod-readiness/coordinator_lost_blocked.json',
    'tests/fixtures/pod-readiness/coordinator_lost_claim.json',
    'tests/fixtures/pod-readiness/coordinator_lost_handoff.json',
    'tests/fixtures/pod-readiness/coordinator_lost_lead.json',
    'tests/fixtures/pod-readiness/finalizing.json',
    'tests/fixtures/pod-readiness/pod-0.12.0-closed.json',
    'tests/fixtures/pod-readiness/retired.json',
    'tests/fixtures/pod-readiness/unavailable.json',
    'tests/fixtures/pod-readiness/waiting.json',
    'tests/fixtures/pod-readiness/working.json',
    'tests/fixtures/retired-tool-references.json',
    'tests/fixtures/ui-v3/agent-map.json',
    'tests/fixtures/ui-v3/fixtures.json',
    'tests/fixtures/ui-v3/frames/agent-1440x900.png',
    'tests/fixtures/ui-v3/frames/agent-390x844.png',
    'tests/fixtures/ui-v3/frames/agent-411x793.png',
    'tests/fixtures/ui-v3/frames/agent-750x665.png',
    'tests/fixtures/ui-v3/frames/agents-1440x900.png',
    'tests/fixtures/ui-v3/frames/agents-390x844.png',
    'tests/fixtures/ui-v3/frames/agents-411x793.png',
    'tests/fixtures/ui-v3/frames/agents-750x665.png',
    'tests/fixtures/ui-v3/frames/browser-1440x900.png',
    'tests/fixtures/ui-v3/frames/browser-390x844.png',
    'tests/fixtures/ui-v3/frames/browser-411x793.png',
    'tests/fixtures/ui-v3/frames/browser-750x665.png',
    'tests/fixtures/ui-v3/frames/files-1440x900.png',
    'tests/fixtures/ui-v3/frames/files-390x844.png',
    'tests/fixtures/ui-v3/frames/files-411x793.png',
    'tests/fixtures/ui-v3/frames/files-750x665.png',
    'tests/fixtures/ui-v3/frames/machine-1440x900.png',
    'tests/fixtures/ui-v3/frames/machine-390x844.png',
    'tests/fixtures/ui-v3/frames/machine-411x793.png',
    'tests/fixtures/ui-v3/frames/machine-750x665.png',
    'tests/fixtures/ui-v3/frames/passwords-1440x900.png',
    'tests/fixtures/ui-v3/frames/passwords-390x844.png',
    'tests/fixtures/ui-v3/frames/passwords-411x793.png',
    'tests/fixtures/ui-v3/frames/passwords-750x665.png',
    'tests/fixtures/ui-v3/frames/phone-1440x900.png',
    'tests/fixtures/ui-v3/frames/phone-390x844.png',
    'tests/fixtures/ui-v3/frames/phone-411x793.png',
    'tests/fixtures/ui-v3/frames/phone-750x665.png',
    'tests/fixtures/ui-v3/frames/previews-1440x900.png',
    'tests/fixtures/ui-v3/frames/previews-390x844.png',
    'tests/fixtures/ui-v3/frames/previews-411x793.png',
    'tests/fixtures/ui-v3/frames/previews-750x665.png',
    'tests/fixtures/ui-v3/frames/releases-1440x900.png',
    'tests/fixtures/ui-v3/frames/releases-390x844.png',
    'tests/fixtures/ui-v3/frames/releases-411x793.png',
    'tests/fixtures/ui-v3/frames/releases-750x665.png',
    'tests/fixtures/ui-v3/frames/state-browser-takeover-1440x900.png',
    'tests/fixtures/ui-v3/frames/state-browser-takeover-411x793.png',
    'tests/fixtures/ui-v3/frames/state-browser-takeover-750x665.png',
    'tests/fixtures/ui-v3/frames/state-browser-takeover-quickfill-1440x900.png',
    'tests/fixtures/ui-v3/frames/state-browser-takeover-quickfill-411x793.png',
    'tests/fixtures/ui-v3/frames/state-browser-takeover-quickfill-750x665.png',
    'tests/fixtures/ui-v3/frames/state-passwords-removal-gate-1440x900.png',
    'tests/fixtures/ui-v3/frames/state-passwords-removal-gate-411x793.png',
    'tests/fixtures/ui-v3/frames/state-passwords-removal-gate-750x665.png',
    'tests/fixtures/ui-v3/frames/step-1440x900.png',
    'tests/fixtures/ui-v3/frames/step-390x844.png',
    'tests/fixtures/ui-v3/frames/step-411x793.png',
    'tests/fixtures/ui-v3/frames/step-750x665.png',
    'tests/fixtures/ui-v3/frames/steps-1440x900.png',
    'tests/fixtures/ui-v3/frames/steps-390x844.png',
    'tests/fixtures/ui-v3/frames/steps-411x793.png',
    'tests/fixtures/ui-v3/frames/steps-750x665.png',
    'tests/fixtures/ui-v3/frames/system-1440x900.png',
    'tests/fixtures/ui-v3/frames/system-390x844.png',
    'tests/fixtures/ui-v3/frames/system-411x793.png',
    'tests/fixtures/ui-v3/frames/system-750x665.png',
    'tests/fixtures/ui-v3/frames/usage-1440x900.png',
    'tests/fixtures/ui-v3/frames/usage-390x844.png',
    'tests/fixtures/ui-v3/frames/usage-411x793.png',
    'tests/fixtures/ui-v3/frames/usage-750x665.png',
    'tests/fixtures/ui-v3/frames/work-1440x900.png',
    'tests/fixtures/ui-v3/frames/work-390x844.png',
    'tests/fixtures/ui-v3/frames/work-411x793.png',
    'tests/fixtures/ui-v3/frames/work-750x665.png',
    'tests/fixtures/ui-v3/index.json',
    'tests/hermes_pristine_fixture.py',
    'tests/native_guard.py',
    'tests/run.sh',
    'tests/support.py',
    'tests/test_admin.py',
    'tests/test_admin_activate.py',
    'tests/test_admin_binding.py',
    'tests/test_admin_callers.py',
    'tests/test_admin_capabilities.py',
    'tests/test_admin_capabilities_pm.py',
    'tests/test_admin_cli.py',
    'tests/test_admin_dev.py',
    'tests/test_admin_edge.py',
    'tests/test_admin_git.py',
    'tests/test_admin_github.py',
    'tests/test_admin_idempotency.py',
    'tests/test_admin_mcp.py',
    'tests/test_admin_mcp_concierge.py',
    'tests/test_admin_migrate.py',
    'tests/test_admin_owner.py',
    'tests/test_admin_pod.py',
    'tests/test_admin_setup.py',
    'tests/test_admin_store_publication.py',
    'tests/test_admin_vault.py',
    'tests/test_agent.py',
    'tests/test_auth.py',
    'tests/test_auth_heal.py',
    'tests/test_auth_registry.py',
    'tests/test_browser_agents.py',
    'tests/test_browser_certs.py',
    'tests/test_browser_commands.py',
    'tests/test_browser_controller.py',
    'tests/test_browser_ctl_failures.py',
    'tests/test_browser_engine_suite.py',
    'tests/test_browser_facade.py',
    'tests/test_browser_host.py',
    'tests/test_browser_instances.py',
    'tests/test_browser_internal_page.py',
    'tests/test_browser_launch.py',
    'tests/test_browser_login.py',
    'tests/test_browser_mcp_adapter.py',
    'tests/test_browser_native.py',
    'tests/test_browser_native_ctl.py',
    'tests/test_browser_password_policy.py',
    'tests/test_browser_passwords.py',
    'tests/test_browser_presence.py',
    'tests/test_browser_presence_corrections.py',
    'tests/test_browser_preserve.py',
    'tests/test_browser_process_view.py',
    'tests/test_browser_screen_focus.py',
    'tests/test_browser_sharing.py',
    'tests/test_browser_tls.py',
    'tests/test_browser_ui.py',
    'tests/test_browser_ui_identity.py',
    'tests/test_browser_ui_layout.py',
    'tests/test_browser_ui_proxy.py',
    'tests/test_browser_ui_rfb.py',
    'tests/test_browser_ui_system.py',
    'tests/test_browser_ui_theme.py',
    'tests/test_browser_ui_usage.py',
    'tests/test_browser_ui_v3.py',
    'tests/test_browser_viewer.py',
    'tests/test_ci_pipeline.py',
    'tests/test_claude_usage.py',
    'tests/test_cli.py',
    'tests/test_codex_clipboard.py',
    'tests/test_coordinator_launch.py',
    'tests/test_core.py',
    'tests/test_decisions.py',
    'tests/test_delivery.py',
    'tests/test_docs.py',
    'tests/test_doctor.py',
    'tests/test_evidence.py',
    'tests/test_hermes.py',
    'tests/test_hermes_boundary.py',
    'tests/test_hermes_broker.py',
    'tests/test_hermes_env.py',
    'tests/test_hermes_preserve.py',
    'tests/test_hermes_recovery.py',
    'tests/test_hermes_update.py',
    'tests/test_install.py',
    'tests/test_inventory.py',
    'tests/test_lead_tasks.py',
    'tests/test_machine_update.py',
    'tests/test_maintenance_inputs.py',
    'tests/test_manage.py',
    'tests/test_monitor.py',
    'tests/test_native_guard.py',
    'tests/test_network.py',
    'tests/test_orca.py',
    'tests/test_orca_maintenance.py',
    'tests/test_orca_projects.py',
    'tests/test_orca_update.py',
    'tests/test_orca_window.py',
    'tests/test_owner_pts.py',
    'tests/test_owner_requests.py',
    'tests/test_password_manager.py',
    'tests/test_pins.py',
    'tests/test_pm_api.py',
    'tests/test_pm_certs.py',
    'tests/test_pm_cli.py',
    'tests/test_pm_csv.py',
    'tests/test_pm_integration.py',
    'tests/test_pm_integration_admin.py',
    'tests/test_pm_preserve.py',
    'tests/test_pm_store.py',
    'tests/test_pm_sync.py',
    'tests/test_policy.py',
    'tests/test_polkit.py',
    'tests/test_preview.py',
    'tests/test_project_contract.py',
    'tests/test_project_create.py',
    'tests/test_project_git.py',
    'tests/test_project_migrate.py',
    'tests/test_projects.py',
    'tests/test_protected_install.py',
    'tests/test_protected_tree.py',
    'tests/test_rebuild.py',
    'tests/test_redact.py',
    'tests/test_release_identity.py',
    'tests/test_release_transaction.py',
    'tests/test_report.py',
    'tests/test_request_retirement.py',
    'tests/test_retired_tools.py',
    'tests/test_secrets.py',
    'tests/test_secrets_admission.py',
    'tests/test_secrets_broker.py',
    'tests/test_secrets_setup.py',
    'tests/test_style.py',
    'tests/test_system_view.py',
    'tests/test_tasks_ask.py',
    'tests/test_telegram_relay.py',
    'tests/test_toolchain.py',
    'tests/test_tools.py',
    'tests/test_trusted_orca.py',
    'tests/test_update.py',
    'tests/test_vault.py',
    'tests/test_vault_cli.py',
    'tests/test_verification_tiers.py',
    'tests/test_viewer_contract.py',
    'tests/test_viewer_name_integration.py',
    'tests/test_windows.py',
    'tests/test_worktree.py',
    'tests/test_ws.py',
    'tests/ui/align-check-v3.2.14.mjs',
    'tests/ui/align-check.mjs',
    'tests/ui/escape-check-v3.2.14.mjs',
    'tests/ui/harness.mjs',
    'tests/ui/layout-check-v3.2.14.mjs',
    'tests/ui/layout-check.mjs',
    'tests/ui/live-alignment.mjs',
    'tests/ui/parity-export-v3.2.14.mjs',
    'tests/ui/parity-test-v3.2.14.mjs',
    'tests/ui/parity-test.mjs',
    'tests/ui/slice-s.mjs',
    'tests/ui/system.mjs',
    'tests/ui/usage.mjs',
    'theme.lock.json',
    'tools/check-command-guidance.py',
    'tools/check-secrets.py',
    'tools/check-syntax.py',
    'tools/ci-plan.py',
    'tools/gen-theme.py',
    'tools/hermes-pristine-acceptance.py',
    'tools/make-manifest.py',
    'tools/render-capabilities.py',
    'tools/render-command-reference.py',
    'tools/render-inventory.py',
    'tools/render-workflow.py',
    'tools/run-tests.py',
    'vendor/j3w1-theme/LICENSE.md',
    'vendor/j3w1-theme/agents/consume.md',
    'vendor/j3w1-theme/exports/components/alert.json',
    'vendor/j3w1-theme/exports/components/badge.json',
    'vendor/j3w1-theme/exports/components/button.json',
    'vendor/j3w1-theme/exports/components/card.json',
    'vendor/j3w1-theme/exports/components/chart.json',
    'vendor/j3w1-theme/exports/components/checkbox.json',
    'vendor/j3w1-theme/exports/components/command-palette.json',
    'vendor/j3w1-theme/exports/components/dialog.json',
    'vendor/j3w1-theme/exports/components/empty-state.json',
    'vendor/j3w1-theme/exports/components/file-input.json',
    'vendor/j3w1-theme/exports/components/icon-button.json',
    'vendor/j3w1-theme/exports/components/link.json',
    'vendor/j3w1-theme/exports/components/list.json',
    'vendor/j3w1-theme/exports/components/loading-indicator.json',
    'vendor/j3w1-theme/exports/components/progress.json',
    'vendor/j3w1-theme/exports/components/radio-group.json',
    'vendor/j3w1-theme/exports/components/search-field.json',
    'vendor/j3w1-theme/exports/components/select.json',
    'vendor/j3w1-theme/exports/components/sidebar-nav.json',
    'vendor/j3w1-theme/exports/components/switch.json',
    'vendor/j3w1-theme/exports/components/table.json',
    'vendor/j3w1-theme/exports/components/tabs.json',
    'vendor/j3w1-theme/exports/components/text-field.json',
    'vendor/j3w1-theme/exports/components/textarea.json',
    'vendor/j3w1-theme/exports/components/toast.json',
    'vendor/j3w1-theme/exports/components/toolbar.json',
    'vendor/j3w1-theme/exports/digests.json',
    'vendor/j3w1-theme/exports/theme.compact.md',
    'vendor/j3w1-theme/exports/tokens.css',
    'vendor/j3w1-theme/schemas/json/theme.lock.schema.json',
)
