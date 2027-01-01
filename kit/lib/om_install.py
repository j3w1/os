"""Development host installation. Configuration conflicts are never silent."""
import argparse,ctypes,errno,hashlib,json,os,pathlib,pwd,re,shutil,stat,subprocess,sys,tempfile,time,tomllib
from om_core import (AUTHORITY,BINDIR,CONFIG,ETC,HOME,HOSTS,INSTALLED,MANIFEST_FILE,
                     ORCA_DROPINS,ORCA_UNIT,OWNER,RELEASE_FILE,REPO,ROLLBACK,
                     as_owner,atomic,capture,config,env_values,fsync_directory,name,object_id,repo_roots,run,uidgid,
                     user_dir,visible_memory_gib)
from omctl.style import echo
from om_manage import managed_write,managed_owner_write,confirm,offer
from om_policy import slice_text
KIT=pathlib.Path(__file__).resolve().parents[1]
DEST=INSTALLED
# Written by the install, into the installed tree, and never present in the repo kit. A
# comparison of the two trees must not read them as files the release deleted.
INSTALLED_ONLY=(MANIFEST_FILE,RELEASE_FILE,'VERSION')
# Kit folders a release never copies: OM Browser's engine and extension test harnesses (a fake browser,
# live tests and fixtures) are development material the machine never runs. The copy and the change list
# both skip them.
NOT_INSTALLED=('browser/engine/test','browser/extension/test')
BINARY_ASSETS = {
    'browser/ui/static/fonts/SourceCodeVF-Upright.ttf.woff2',
}
RETIRED_REPOS=('theme.wiki',)
PROFILES=['.config/pod','.local/state/pod','.local/share/pod','.local/state/claude','.local/state/codex','.local/state/j3w1-theme','.local/state/om-gd','.local/state/om/reports',
 'evidence',   # agents record their own findings; nothing here is read as authority
 'archive',    # inactive material agents keep, such as exported sessions; shared, like evidence

 '.cache','.config/orca','.config/Orca','.config/gh','.config/git','.config/neon','.config/com.vercel.cli','.config/JetBrains',
 '.local/share/orca','.local/share/Orca','.local/share/JetBrains','.local/share/pnpm','.local/share/uv',
 '.junie','.gemini','.agents','.npm','.pki']
# Grants the kit never keeps, even when an operator added them: ~/.local/state/om holds only
# the kit's own state (task output goes to ~/evidence, ~/archive or ~/.cache), and the Claude,
# Junie and Antigravity version folders hold the programs the owner runs (their self-updates are off,
# so no worker needs to write there).
RETIRED_PROFILE='.local/state/om/tasks'
RETIRED_PROFILES=(RETIRED_PROFILE,'.local/share/claude','.local/share/junie','.copilot')
RETIRED_PROFILES+=('.local/share/agy','.local/state/ce-devbox/reports')
# Withdraw old known entries from merged configuration without opening or deleting their contents.
RETIRED_HOME_ENTRIES=('.copilot',)
# .hermes held only the retired Hermes Director's profile (#403); the installer never opens or deletes it.
RETIRED_HOME_ENTRIES+=('.hermes',)
# Downloads holds OM Browser's downloads (~/Downloads/om-browser), made by `host browser setup`.
ENTRIES='dev worktrees reference archive evidence orca Downloads .oh-my-zsh .local .cache .config .ssh .npm-global .npmrc .gitconfig .bashrc .bash_profile .profile .bash_history .bash_logout .zshrc .zshenv .zprofile .zsh_history .lesshst .viminfo .wget-hsts .claude .claude.json .codex .junie .gemini .agents .npm .pki .pgpass .orca .infisical infisical-keyring AGENTS.md CLAUDE.md'.split()
# The declarations live in om_inventory, the one authoritative inventory; these names are the
# views the installer has always used.
import om_inventory as _inventory
from om_browser_instances import MAIN as BROWSER_INSTANCE
DEV_PACKAGES=_inventory.packages('dev')
ROLE_PACKAGES={'dev':DEV_PACKAGES}


def packages_for(role):
    return ROLE_PACKAGES[role]


PROVIDED=_inventory.PROVIDED
AGENT_POLICY_REFERENCE='Read '+str(AUTHORITY)+' before any task. It owns machine-level paths and deployment rules.'
# The owner and tool instruction files that must carry the reference above. They are
# owner content, not generated files: unknown text is preserved and the line is appended.
AGENT_POLICY_TARGETS=('AGENTS.md','.junie/AGENTS.md')
PROFILES_CARD=AUTHORITY.with_name('PROFILES.md')
CODEX_POLICY_BEGIN='<!-- BEGIN CE DEV STANDING ORDERS -->'
CODEX_POLICY_END='<!-- END CE DEV STANDING ORDERS -->'


def with_owner_rules(text):
    """Append only root-controlled local policy, never through a link."""
    path = ETC / 'owner-rules.md'
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ELOOP):
            return text
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            return text
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            rules = stream.read().decode('utf-8')
    finally:
        os.close(fd)
    return text.rstrip() + '\n\n' + rules if rules else text


def is_role_guide(rel):
    path = pathlib.PurePath(rel)
    return path.parent == pathlib.PurePath('templates/roles') and path.suffix == '.md'


def render_policy_identity(text):
    """Resolve the owner references in a shipped policy document."""
    import om_settings
    settings = om_settings.core_snapshot()
    defaults = om_settings.fallback_values()
    source_home = re.escape(defaults['home'])
    source_owner = re.escape(defaults['owner_name'])
    # Older guide sources spell out the default identity. Product names,
    # workboard labels and link anchors use the same spelling as identifiers.
    identity = (
        rf'(?P<home>{source_home}(?=/))'
        rf'|(?P<owner_name>(?<![\w-]){source_owner}(?![\w-]| [Tt]heme\b))'
    )
    return re.sub(identity, lambda match: settings[match.lastgroup], text)


def render_agent_policy(text):
    return with_owner_rules(render_policy_identity(text))


def source_text(rel, source):
    """Render installed role guides identically for promotion and drift comparison."""
    text = source.read_text()
    if is_role_guide(rel):
        return render_agent_policy(text)
    return text


def agent_load_set():
    """Exact source load set for providers that do not support Claude imports."""
    templates = DEST / 'templates'
    policy = render_agent_policy((templates / 'AGENTS.md').read_text())
    profiles = render_policy_identity((templates / 'PROFILES.md').read_text())
    return policy.rstrip() + '\n\n' + profiles


def not_installed(rel):
    """Whether a kit path lies in a NOT_INSTALLED folder."""
    parts=pathlib.PurePath(rel).parts
    return any(parts[:len(pathlib.PurePath(x).parts)]==pathlib.PurePath(x).parts for x in NOT_INSTALLED)


def policy_sources(kit, *, required=False):
    """The sole authored policy homes, installed beside the kit's source.

    A comparison may describe an incomplete source tree. Promotion requires
    every home and refuses aliases before touching the installed release.
    """
    directory=kit.parent/'docs'
    if directory.is_symlink():raise ValueError('Runtime policy source directory must not be a symlink.')
    out={}
    for name in _inventory.RUNTIME_POLICY_DOCUMENTS:
        source=directory/name
        if source.parent.is_symlink():
            raise ValueError('Runtime policy source directory must not be a symlink: '+str(source.parent))
        if source.is_symlink():raise ValueError('Runtime policy source must not be a symlink: docs/'+name)
        if source.is_file():out['docs/'+name]=source
        elif required:raise ValueError('Missing regular runtime policy source: docs/'+name)
    return out


def source_files(kit):
    """Installed relative names mapped to their actual authored source files."""
    out={}
    for source in kit.rglob('*'):
        rel=str(source.relative_to(kit))
        if source.is_file() and '__pycache__' not in source.parts and rel not in INSTALLED_ONLY and not not_installed(rel):
            out[rel]=source
    out.update(policy_sources(kit))
    return out


# Old-host state is reserved for the supervised retirement. Generic unit pruning
# and the managed drift ledger do not own its removal.
RETIRED_DOCKER_DAEMON = '/etc/docker/daemon.json'

# Read as data by the installed updater before it executes a candidate. Keep this
# declaration in subsequent releases. The running installed updater owns the floor.
DOCKER_FREE_DEV_KIT = True


def declares_docker_free_dev(kit):
    path = kit / 'lib/om_install.py'
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return False
        return b'DOCKER_FREE_DEV_KIT = True' in path.read_bytes().splitlines()
    except FileNotFoundError:
        return False


def require_docker_free_kit(kit, role, *, required=False):
    """Check the source floor without importing the selected release."""
    if role != 'dev':
        raise ValueError('Unknown role: ' + str(role))
    if required or KIT == DEST:
        if not declares_docker_free_dev(kit):
            raise ValueError('Update, repair or restore requires a Docker-free development kit.')


def sync_source(role, orca_recovery=False, *, identity_only=False, before_exchange=None):
    """orca_recovery: the release apply already found an incomplete Orca update and that this release leaves
    Orca's runtime policy as it is (om_release.apply), so the fixed code may install before the recovery."""
    if role != 'dev':
        raise ValueError('Unknown role: ' + str(role))
    from om_orca_update import management,lifecycle_guard
    with management():
        if not orca_recovery:
            lifecycle_guard()
        return _sync_source(role, identity_only=identity_only, before_exchange=before_exchange)


def sync_release_identity(role, orca_recovery=False, *, before_exchange=None):
    """Advance an unchanged kit's identity through the same atomic promotion as source.

    Compare every recorded field, including full commit/tree and the release manifest:
    a merge or a same-version release can have the same code and a different identity.
    """
    import om_kit
    document=release_document()
    installed=om_kit.installed_release(DEST)
    if installed['state']=='ok' and all(installed.get(k)==v for k,v in document.items()):
        return False
    sync_source(role,orca_recovery=orca_recovery,identity_only=True,before_exchange=before_exchange)
    return True


def _is_python_script(path: pathlib.Path) -> bool:
    if path.suffix == '.py':
        return True
    try:
        with path.open('rb') as stream:
            first = stream.readline(128)
    except OSError:
        return False
    return first.startswith(b'#!') and b'python' in first.lower()


def _precompile_stage(stage: pathlib.Path, dest: pathlib.Path, *, identity_only: bool = False) -> list[pathlib.Path]:
    """Compile all installed Python files under stage/lib and stage/bin (packages included) before promotion.

    Raises ValueError naming the failing file if any file cannot be compiled. Sets root-only write
    permissions (0o755 dirs, 0o644 .pyc files); old .pyc files of removed modules cannot stay because
    stage starts clean without __pycache__. On identity_only=True, valid matching .pyc files from dest
    are hard-linked to preserve inodes; missing or stale caches are compiled fresh.
    """
    import importlib.util
    import py_compile
    import struct

    as_root = os.geteuid() == 0
    compiled = []
    for top in ('lib', 'bin'):
        root = stage / top
        if not root.is_dir():
            continue
        for src in sorted(root.rglob('*')):
            if not src.is_file() or '__pycache__' in src.parts:
                continue
            if top == 'lib' and src.suffix != '.py':
                continue
            if top == 'bin' and not _is_python_script(src):
                continue
            rel = src.relative_to(stage)
            cfile = pathlib.Path(importlib.util.cache_from_source(str(src)))
            reused = False
            if identity_only:
                existing = dest / cfile.relative_to(stage)
                try:
                    info = existing.lstat()
                    if (stat.S_ISREG(info.st_mode) and not existing.parent.is_symlink()
                            and stat.S_IMODE(info.st_mode) == 0o644 and (not as_root or info.st_uid == 0)
                            and info.st_size >= 16):
                        src_st = src.stat()
                        expected_hdr = importlib.util.MAGIC_NUMBER + struct.pack(
                            '<III', 0, int(src_st.st_mtime) & 0xFFFFFFFF, src_st.st_size & 0xFFFFFFFF,
                        )
                        with existing.open('rb') as stream:
                            hdr = stream.read(16)
                        if hdr == expected_hdr:
                            cfile.parent.mkdir(exist_ok=True)
                            os.chmod(cfile.parent, 0o755)
                            os.link(existing, cfile, follow_symlinks=False)
                            reused = True
                except OSError:
                    reused = False
            if not reused:
                try:
                    py_compile.compile(
                        str(src), cfile=str(cfile), dfile=str(dest / rel), doraise=True,
                        invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP,
                    )
                except (py_compile.PyCompileError, OSError, SyntaxError, ValueError) as exc:
                    raise ValueError(f'Failed to compile installed Python file {rel.as_posix()}: {exc}') from None
                os.chmod(cfile.parent, 0o755)
                os.chmod(cfile, 0o644)
            compiled.append(cfile)
    return compiled


def fsync_tree(root: pathlib.Path) -> None:
    from om_orca_update import fsync_tree as _fsync_tree
    _fsync_tree(root)


def exchange_dirs(left: pathlib.Path, right: pathlib.Path) -> None:
    """One atomic same-filesystem directory exchange; never falls back to two renames."""
    left, right = pathlib.Path(left), pathlib.Path(right)
    if left.lstat().st_dev != right.lstat().st_dev:
        raise OSError(errno.EXDEV, 'atomic_exchange_refused')
    library = ctypes.CDLL(None, use_errno=True)
    try:
        rename = library.renameat2
    except AttributeError:
        raise OSError('atomic_exchange_unavailable') from None
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(left), -100, os.fsencode(right), 2):
        raise OSError(ctypes.get_errno(), 'atomic_exchange_refused')


def _raise_walk_error(error: OSError) -> None:
    raise error


def verify_kit_manifest(root: pathlib.Path) -> dict:
    """Verify full non-cache kit inventory against MANIFEST_FILE using an error-propagating walk."""
    root = pathlib.Path(root)
    if root.is_symlink() or not root.is_dir():
        raise ValueError('Kit root must be a real directory.')
    manifest_path = root / MANIFEST_FILE
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError('Retained prior kit copy requires a manifest.')
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    if not isinstance(manifest, dict) or not manifest:
        raise ValueError('Retained prior kit copy has an invalid manifest.')
    if RELEASE_FILE not in manifest or 'VERSION' not in manifest:
        raise ValueError('Retained prior kit copy manifest missing identity files.')
    for rel in manifest:
        p = pathlib.PurePosixPath(rel)
        if p.is_absolute() or '..' in p.parts or p.as_posix() != rel or rel == MANIFEST_FILE:
            raise ValueError('Retained prior kit copy has invalid manifest entry: ' + str(rel))
    actual = set()
    for current, dirs, files in os.walk(root, onerror=_raise_walk_error, followlinks=False):
        cur = pathlib.Path(current)
        for d in dirs:
            if (cur / d).is_symlink():
                raise ValueError('Retained prior kit copy contains symlink: ' + d)
        dirs[:] = [d for d in dirs if d != '__pycache__']
        for name_ in files:
            item = cur / name_
            if not stat.S_ISREG(item.lstat().st_mode):
                raise ValueError('Retained prior kit copy contains non-regular file: ' + name_)
            rel = item.relative_to(root).as_posix()
            if rel != MANIFEST_FILE:
                actual.add(rel)
    if actual != set(manifest):
        raise ValueError('Retained prior kit copy manifest inventory mismatch.')
    for rel, expected in manifest.items():
        if hashlib.sha256((root / rel).read_bytes()).hexdigest() != expected:
            raise ValueError('Retained prior kit copy digest mismatch: ' + rel)
    return manifest


def _verify_retained_copy(source: pathlib.Path, copy: pathlib.Path) -> None:
    for meta in (RELEASE_FILE, MANIFEST_FILE, 'VERSION'):
        src_meta, dst_meta = source / meta, copy / meta
        if (src_meta.is_symlink() or not src_meta.is_file()
                or dst_meta.is_symlink() or not dst_meta.is_file()
                or dst_meta.read_bytes() != src_meta.read_bytes()):
            raise ValueError('Retained prior kit copy failed metadata verification: ' + meta)
    verify_kit_manifest(copy)


def _retain_prior(retired: pathlib.Path, backup: pathlib.Path) -> pathlib.Path | None:
    """Keep the exchanged-out prior tree in ROLLBACK; flush new parents and verify cross-fs copies before removing retired."""
    try:
        verify_kit_manifest(retired)
    except (OSError, ValueError):
        return None
    missing = []
    cur = backup.parent
    while not cur.exists():
        missing.append(cur)
        cur = cur.parent
    if missing:
        backup.parent.mkdir(parents=True, exist_ok=True)
    dev = backup.parent.lstat().st_dev
    cur = backup.parent
    while True:
        fsync_directory(cur)
        parent = cur.parent
        if parent == cur or parent.lstat().st_dev != dev:
            break
        cur = parent
    if retired.lstat().st_dev == backup.parent.lstat().st_dev:
        os.rename(retired, backup)
        fsync_directory(backup.parent)
        fsync_directory(retired.parent)
        return backup
    copy_stage = backup.parent / ('.kit-copy-' + backup.name)
    try:
        shutil.copytree(retired, copy_stage, symlinks=True, ignore=shutil.ignore_patterns('__pycache__'))
        fsync_tree(copy_stage)
        _verify_retained_copy(retired, copy_stage)
        os.rename(copy_stage, backup)
        fsync_directory(backup.parent)
    except BaseException:
        if copy_stage.exists():
            shutil.rmtree(copy_stage)
        raise
    shutil.rmtree(retired)
    fsync_directory(retired.parent)
    return backup


def _sync_source(role, *, identity_only=False, before_exchange=None):
    require_docker_free_kit(KIT, role, required=True)
    if KIT==DEST:
        raise ValueError('Install from a verified repository checkout, not from the installed source directory.')
    policies=policy_sources(KIT,required=True)
    if DEST.is_symlink():raise ValueError('Unexpected installed source symlink; inspect before replacing it.')
    if DEST.exists():
        if not DEST.is_dir():raise ValueError('Installed source path is not a directory.')
        if DEST.lstat().st_dev != DEST.parent.lstat().st_dev:
            raise ValueError('Installed source and its parent directory must be on the same filesystem.')
    if identity_only:
        if (DEST/'docs').is_symlink():
            raise ValueError('Installed source must not contain symlinks.')
        # Reusing bytes must never bless installed drift or omit a real source change.
        import om_kit
        failures,_=om_kit.integrity(DEST)
        source_bad=[f for f in failures if not f.startswith('Managed configuration changed')]
        if source_bad:raise ValueError('Installed source failed integrity: '+'; '.join(source_bad[:5]))
        if any(changed_paths(KIT).values()):raise ValueError('Release source changed; cannot update only its identity.')
    if DEST.exists():
        confirm('Replace installed kit SOURCE with this reviewed release? Previous source is retained; /etc configuration, credentials and /var/lib runtime data are not deleted.','INSTALL')
    DEST.parent.mkdir(parents=True,exist_ok=True)
    stage=pathlib.Path(tempfile.mkdtemp(prefix='.om-stage-',dir=DEST.parent))
    stage_st=stage.lstat()
    stage_ident=(stage_st.st_dev,stage_st.st_ino)
    exchanged=False
    backup=None
    try:
        os.chmod(stage,0o755)
        for src in KIT.rglob('*'):
            rel=src.relative_to(KIT)
            if '__pycache__' in rel.parts or not_installed(rel):continue
            if src.is_symlink():raise ValueError('Source release must not contain symlinks.')
            target=stage/rel
            if identity_only and (DEST/rel).is_symlink():raise ValueError('Installed source must not contain symlinks.')
            if src.is_dir():target.mkdir(exist_ok=True);os.chmod(target,0o755)
            elif src.is_file():
                # Installed source is immutable. Linking its checked bytes retains the
                # inodes; only VERSION, release.json and their manifest get new bytes.
                if identity_only:os.link(DEST/rel,target,follow_symlinks=False)
                elif rel.as_posix() in BINARY_ASSETS:
                    from om_admin_store import write_atomic
                    write_atomic(target,src.read_bytes(),0o644)
                else:atomic(target,source_text(rel,src),0o755 if rel.parts[0] in ('bin','orca-terminal') or src.suffix=='.sh' else 0o644)
        (stage/'docs').mkdir(exist_ok=True)
        os.chmod(stage/'docs',0o755)
        for rel,src in policies.items():
            target=stage/rel
            target.parent.mkdir(parents=True,exist_ok=True);os.chmod(target.parent,0o755)
            # The installed policy copies are retained the same way: changed_paths above proved them identical.
            if identity_only:
                if (DEST/rel).is_symlink() or (DEST/rel).parent.is_symlink():raise ValueError('Installed source must not contain symlinks.')
                os.link(DEST/rel,target,follow_symlinks=False)
            else:atomic(target,src.read_text(),0o644)
        # The full identity, written before the manifest is computed so the installed tree's
        # own answer to "what am I" sits inside the integrity contract rather than beside it.
        # release_document refuses a source tree with no usable VERSION, which stops the
        # install here with the stage discarded and DEST untouched. That is deliberate: a
        # release that cannot say what it is must not become the thing every other check is
        # measured against. VERSION rides along beside it, as derived data like the manifest.
        document=release_document()
        atomic(stage/'VERSION',document['version']+'\n',0o644)
        atomic(stage/RELEASE_FILE,json.dumps(document,indent=2,sort_keys=True)+'\n',0o644)
        manifest={str(p.relative_to(stage)):hashlib.sha256(p.read_bytes()).hexdigest() for p in stage.rglob('*') if p.is_file()}
        atomic(stage/MANIFEST_FILE,json.dumps(manifest,indent=2)+'\n')
        _precompile_stage(stage, DEST, identity_only=identity_only)
        fsync_tree(stage)
        if before_exchange is not None:
            before_exchange(stage)
        if DEST.exists():
            exchange_dirs(stage, DEST)
            exchanged = True
            fsync_directory(DEST.parent)
            retired = DEST.with_name('.om-old-' + str(time.time_ns()))
            stage.rename(retired)
            fsync_directory(DEST.parent)
            backup = _retain_prior(retired, ROLLBACK / ('kit-' + str(time.time_ns())))
            if backup is None and retired.exists():
                print(
                    f'⚠ Prior kit copy failed manifest verification and was left at {retired}; '
                    f'rollback retention will pin prior copies until you inspect and remove {retired}.',
                    flush=True,
                )
        else:
            stage.rename(DEST)
            exchanged = True
            fsync_directory(DEST.parent)
    finally:
        if not exchanged:
            try:
                cur = stage.lstat()
            except OSError:
                cur = None
            if cur is not None and (cur.st_dev, cur.st_ino) == stage_ident:
                shutil.rmtree(stage)
    # Aliases only, never independent executable copies.
    for name_ in ALIASES:
        dest=BINDIR/name_;target=DEST/'bin'/name_
        if not target.exists():continue
        if dest.exists() and not dest.is_symlink():
            confirm('Replace non-symlink command '+str(dest)+' with a managed alias?','REPLACE')
        temp=dest.with_name('.'+name_+'.new');temp.unlink(missing_ok=True);temp.symlink_to(target);os.replace(temp,dest)
    return backup


# omctl is the only installed command. /usr/local/bin holds a
# symlink into the installed tree for each name here and nothing else from this kit.
ALIASES=('omctl',)


def write_completions():
    """Generated from the command registry, so completion cannot drift from it."""
    from omctl.completion import script
    managed_write('/usr/local/share/zsh/site-functions/_omctl',script('zsh'))
    managed_write('/etc/bash_completion.d/omctl',script('bash'))


def settings_preflight(path=None):
    """Validate deployment inputs without applying display preferences to the host."""
    import om_settings
    data = om_settings.load(om_settings.SETTINGS_PATH if path is None else path,
                            allow_missing=False, owner_uid=0,
                            check_mode=True, check_machine=True)
    om_settings.check_not_invented(data)


def require_host(host):
    """Foundation, release and recovery share the same read-only admission checks."""
    import om_core
    settings_preflight()
    om_core.require_host(host)


def owner_and_mount(role, maintenance=True):
    if role != 'dev':
        raise ValueError('Unknown role: ' + str(role))
    require_host(HOSTS[role])
    if not pathlib.Path('/etc/arch-release').exists():raise ValueError('Arch Linux required.')
    pwd.getpwnam(OWNER)
    if role=='dev':
        rc,out=capture(['findmnt','-n','-o','SOURCE,FSTYPE','--mountpoint','/home'])
        if rc or not out.endswith('ext4') or shutil.disk_usage('/home').total<600_000_000_000:
            raise ValueError('Prepare the dedicated 620-GiB /home disk first; no package changes made.')
        # Only a maintenance transaction (foundation -Syu) needs a drained Orca.
        # Hot source updates promote atomically; running agents keep the old inodes.
        if maintenance and capture(['systemctl','is-active',ORCA_UNIT])[0]==0:
            raise ValueError('Orca is running. Drain jobs and stop it before installing/upgrading foundation. No automatic restart.')
        rc,out=capture(['swapon','--noheadings','--show'])
        if rc or out:raise ValueError('Unexpected/uninspectable swap; inspect before continuing.')


# Generated files whose content is fixed text. Written here and rendered by
# om_release.generated_documents for the plan, from this one table.
STATIC_DOCUMENTS={
 '/etc/sudoers.d/10-om-editor':'Defaults editor=/usr/bin/vim\n',
 '/etc/profile.d/om-editor.sh':'export EDITOR=/usr/bin/vim\nexport VISUAL=/usr/bin/vim\nexport SUDO_EDITOR=/usr/bin/vim\n',
 '/etc/sudoers.d/20-om-owner':OWNER+' ALL=(ALL:ALL) NOPASSWD: ALL\n',
 '/etc/systemd/journald.conf.d/om.conf':'[Journal]\nStorage=persistent\nSystemMaxUse=2G\nSystemKeepFree=8G\nMaxRetentionSec=14day\n',
 '/etc/sysctl.d/60-om.conf':'fs.inotify.max_user_watches=1048576\nfs.inotify.max_user_instances=2048\nnet.ipv4.ip_forward=0\nnet.ipv6.conf.all.forwarding=0\n',
}
JOURNALD='/etc/systemd/journald.conf.d/om.conf'
SYSCTL='/etc/sysctl.d/60-om.conf'
BASE_SERVICES=_inventory.BASE_SERVICES


def system_documents(role):
    """The journald and sysctl files for a role."""
    if role != 'dev':
        raise ValueError('Unknown role: ' + str(role))
    return {p:STATIC_DOCUMENTS[p] for p in (JOURNALD,SYSCTL)}


def sysctl_values(text):
    """{key: value} of a sysctl.d file."""
    pairs=(ln.split('=',1) for ln in text.splitlines() if '=' in ln and not ln.lstrip().startswith(('#',';')))
    return {k.strip().lstrip('-'):v.strip() for k,v in pairs}


def non_symlink_aliases(kit=None) -> list[str]:
    """Installed command paths that would trigger the non-symlink alias REPLACE prompt."""
    found=[]
    source=DEST if kit is None else pathlib.Path(kit)
    for name_ in ALIASES:
        dest=BINDIR/name_;target=source/'bin'/name_
        if not target.exists():continue
        try:
            info=os.lstat(dest)
        except FileNotFoundError:
            continue
        if not stat.S_ISLNK(info.st_mode):
            found.append(str(dest))
    return found


def apply_sysctl_file(path,text,proc=pathlib.Path('/proc/sys'),*,identity=None,check=None):
    """Apply ONLY the exact reviewed sysctl file and verify ONLY its keys against /proc/sys."""
    from om_delivery import sealed
    from om_manage import read_regular_stable
    expected=text.encode('utf-8')
    before,raw=read_regular_stable(path,require_single_link=True)
    if before is None or raw!=expected or (identity is not None and (before.st_dev,before.st_ino)!=identity):
        raise ValueError('Reviewed sysctl file changed before load: '+str(path))
    fd=sealed(expected)
    try:
        if check is not None:
            check()
        rc,out=capture(['sysctl','--load',f'/proc/{os.getpid()}/fd/{fd}'],timeout=60)
    finally:
        os.close(fd)
    wrong=[]
    for key,want in sysctl_values(text).items():
        try:
            have=(proc/key.replace('.','/')).read_text().strip()
        except OSError as e:
            have=type(e).__name__
        if have.split()!=want.split():wrong.append(key+'='+have+' (wanted '+want+')')
    if wrong:
        raise ValueError('sysctl did not take effect: '+', '.join(wrong)+('; sysctl --load said: '+out[-300:] if rc else ''))
    if rc:
        raise ValueError('sysctl --load failed for '+str(path)+': '+out[-300:])
    after,raw=read_regular_stable(path,require_single_link=True)
    if after is None or (after.st_dev,after.st_ino)!=(before.st_dev,before.st_ino) or raw!=expected:
        raise ValueError('Reviewed sysctl file changed during load: '+str(path))


def apply_sysctl(text,proc=pathlib.Path('/proc/sys')):
    """Load every sysctl.d file, then prove CE's own keys read what CE wrote.

    The verdict is the kernel's value, not sysctl's exit status: a key another package sets
    may be refused (a container mounts most of /proc/sys read-only) while CE's keys already
    hold their values; a CE key that does not is a failure."""
    rc,out=capture(['sysctl','--system'],timeout=60)
    wrong=[]
    for key,want in sysctl_values(text).items():
        try:
            have=(proc/key.replace('.','/')).read_text().strip()
        except OSError as e:
            have=type(e).__name__
        if have.split()!=want.split():wrong.append(key+'='+have+' (wanted '+want+')')
    if wrong:
        raise ValueError('sysctl did not take effect: '+', '.join(wrong)+('; sysctl --system said: '+out[-300:] if rc else ''))
    if rc:
        refused=[ln for ln in out.splitlines() if 'sysctl:' in ln]
        print("Note: sysctl --system could not set some keys; OS's own keys read their intended values. "
              'It said: '+'; '.join(refused)[:300])


def quiet(args,**kw):
    """A setup step whose success needs no words: `visudo -c`, `php -v`, `git lfs install`.

    Their own banners ("parsed OK", the PHP copyright, "Git LFS initialized.") used to
    run through the middle of the update report. On success nothing is printed; on
    failure everything the step said is printed before the error is raised, so the
    evidence is the same as before and only the noise is gone."""
    try:
        return run(args,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,**kw)
    except subprocess.CalledProcessError as e:
        if e.output: print(str(e.output).rstrip(),file=sys.stderr)
        raise


def write_sudoers(path):
    """A sudoers fragment is validated by visudo before it is written, never after."""
    text=STATIC_DOCUMENTS[path]
    tmp=pathlib.Path(path).with_name('.om-sudoers-check');atomic(tmp,text,0o440)
    try:quiet(['visudo','-cf',str(tmp)])
    finally:tmp.unlink(missing_ok=True)
    managed_write(path,text,0o440)


def configure_editor():
    # visudo is retained for validation; editing itself uses Vim.
    write_sudoers('/etc/sudoers.d/10-om-editor')
    managed_write('/etc/profile.d/om-editor.sh',STATIC_DOCUMENTS['/etc/profile.d/om-editor.sh'])


THEME_PROFILE='/etc/profile.d/om-theme.sh'


def configure_theme():
    """The j3w1 terminal palette for every login shell, on dev.

    Generated by tools/gen-theme.py from the vendored theme; it themes only an
    interactive shell on a terminal, so scripts, pipes and units never see it."""
    managed_write(THEME_PROFILE,(DEST/'templates/om-theme.sh').read_text())


def owner_target(path):
    """The file an owner path names: an in-HOME symlink resolves to its target, one escaping HOME is refused."""
    path=pathlib.Path(path)
    if path.is_symlink():
        actual=path.resolve(strict=True)
        if not actual.is_relative_to(HOME):raise ValueError('Owner configuration escapes HOME: '+str(path))
        path=actual
    return path


def append_owner(path,text,marker):
    path=owner_target(path)
    old=path.read_text() if path.exists() else ''
    if marker in old:return False
    atomic(path,(old+'\n' if old else '')+text+'\n',0o600,owner=uidgid())
    return True


def remove_owner_line(path,text):
    """Remove the whole line `text` that the kit once appended to an owner file.

    Every other byte stays, an emptied file stays in place, and a file without the line is
    neither created nor rewritten. Returns whether the file changed."""
    path=owner_target(path)
    if not path.exists():return False
    with open(path,newline='') as f:old=f.read() # No newline translation: a \r stays a \r.
    lines=old.split('\n')
    new=''.join(line+end for line,end in zip(lines,['\n']*(len(lines)-1)+['']) if line!=text)
    if new==old:return False
    atomic(path,new,0o600,owner=uidgid())
    return True


def keep_one_owner_line(path,text,*,marker=None):
    """Make `text` appear exactly once as a whole line of an owner file; every other byte stays.

    A near match (the same text with more on its line) is not the line: it neither counts nor is
    touched unless it starts with an explicit managed marker. A missing line is appended as
    append_owner does; a repeated one is kept once, the first.
    Returns whether the file changed."""
    path=owner_target(path)
    old=''
    if path.exists():
        with open(path,newline='') as f:old=f.read() # No newline translation: a \r stays a \r.
    lines=old.split('\n')
    kept,seen=[],False
    for line,end in zip(lines,['\n']*(len(lines)-1)+['']):
        if line==text or marker and line.startswith(marker):
            if seen:continue
            seen=True
            if line!=text:line=text+('\r' if line.endswith('\r') else '')
        kept.append(line+end)
    new=''.join(kept)
    if not seen:new=(new+'\n' if new else '')+text+'\n'
    if new==old:return False
    atomic(path,new,0o600,owner=uidgid())
    return True


# Claude reads the user-global memory in CLAUDE_CONFIG_DIR (env_values) in every session, a
# confined `agents run` one included, so the convention is imported there once. ~/CLAUDE.md is
# read too, as a parent of every ~/dev and ~/worktrees path: the import the kit once added there
# loaded the convention twice, so it is removed.
CLAUDE_POLICY_IMPORT='@'+str(AUTHORITY)
CLAUDE_PROFILE_IMPORT='@'+str(PROFILES_CARD)
CLAUDE_POLICY_TARGET='.local/state/claude/CLAUDE.md'
CLAUDE_RETIRED_TARGET='CLAUDE.md'


def claude_policy_import(home=None):
    """Keep one import per OS policy file in Claude’s user-global memory.

    The import is added before the retired copy is removed, so a refused target leaves one, and a
    ~/CLAUDE.md that is the user-global file under another name (a link) keeps it."""
    home=HOME if home is None else pathlib.Path(home)
    kept,retired=home/CLAUDE_POLICY_TARGET,home/CLAUDE_RETIRED_TARGET
    changed=[]
    imports=(CLAUDE_POLICY_IMPORT,CLAUDE_PROFILE_IMPORT)
    for line in imports:
        if keep_one_owner_line(kept,line) and kept not in changed:
            changed.append(kept)
    if retired.exists() and os.path.samefile(retired,kept):
        return changed
    for line in imports:
        if remove_owner_line(retired,line) and retired not in changed:
            changed.append(retired)
    return changed


# Antigravity (agy) ignores ~/.gemini/GEMINI.md (Gemini CLI only) and loads global rules from
# machine-local plugins under ~/.gemini/config/plugins/<name>/{plugin.json,rules/AGENTS.md}.
AGY_PLUGIN_DIR='.gemini/config/plugins/om'
AGY_PLUGIN_MANIFEST=AGY_PLUGIN_DIR+'/plugin.json'
AGY_PLUGIN_RULES=AGY_PLUGIN_DIR+'/rules/AGENTS.md'
AGY_SETTINGS_PATH='.gemini/antigravity-cli/settings.json'
AGY_SETTINGS_MAX_BYTES=2*1024*1024
AGY_PLUGIN_MANIFEST_TEXT=json.dumps({
    'name':'omctl',
    'description':'OS standing orders and profiles from '+str(AUTHORITY)+' and '+str(PROFILES_CARD)+'.',
},indent=2)+'\n'


def _ensure_owner_dir(path,home):
    """Create missing directories under `home`, refusing symlinks that escape `home`."""
    base=home.resolve()
    cur=home
    for part in path.relative_to(home).parts:
        cur=cur/part
        if cur.is_symlink():
            actual=cur.resolve(strict=True)
            if not actual.is_relative_to(base):
                raise ValueError('Owner configuration escapes HOME: '+str(cur))
            cur=actual
        elif not cur.exists():
            cur.mkdir(mode=0o755)
            os.chown(cur,*uidgid())


def agy_policy_plugin(home=None):
    """Install the machine-local Antigravity global standing-orders plugin; returns changed paths.

    Writes ~/.gemini/config/plugins/om/plugin.json and rules/AGENTS.md (plain markdown,
    no frontmatter) carrying the standing orders and profile card.
    """
    home=HOME if home is None else pathlib.Path(home)
    manifest=owner_target(home/AGY_PLUGIN_MANIFEST)
    rules=owner_target(home/AGY_PLUGIN_RULES)
    _ensure_owner_dir((home/AGY_PLUGIN_RULES).parent,home)
    changed=[]
    for target,text in ((manifest,AGY_PLUGIN_MANIFEST_TEXT),(rules,agent_load_set())):
        old=target.read_text() if target.exists() else None
        if old==text:continue
        atomic(target,text,0o600,owner=uidgid())
        changed.append(target)
    return changed


def _agy_settings_stat_key(info):
    return (info.st_dev,info.st_ino,info.st_mtime_ns,info.st_size)


def agy_survey_setting(home=None):
    """Set showFeedbackSurvey: false in ~/.gemini/antigravity-cli/settings.json only when missing.

    Preserves owner, mode, and every existing key (including an explicit showFeedbackSurvey: true).
    Never fails the install: missing, unreadable, non-object, or concurrently rewritten files are
    left untouched with one log line. Returns whether the file was updated.
    """
    from om_agent_questions import unique

    home=HOME if home is None else pathlib.Path(home)
    raw_target=home/AGY_SETTINGS_PATH
    try:
        base=home.resolve()
        cur=home
        for part in raw_target.relative_to(home).parts[:-1]:
            cur=cur/part
            if cur.is_symlink():
                actual=cur.resolve(strict=True)
                if not actual.is_relative_to(base):
                    echo(f'Skipping {raw_target}: parent escapes HOME.')
                    return False
                cur=actual
        target=cur/raw_target.name
    except OSError as error:
        echo(f'Skipping {raw_target}: {error.strerror or error}.')
        return False

    for attempt in range(2):
        try:
            fd=os.open(target,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC)
        except FileNotFoundError:
            echo(f'Skipping {target}: file not present.')
            return False
        except OSError as error:
            echo(f'Skipping {target}: unreadable ({error.strerror or error}).')
            return False
        try:
            with os.fdopen(fd,'rb') as stream:
                info=os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode):
                    echo(f'Skipping {target}: not a regular file.')
                    return False
                if info.st_size>AGY_SETTINGS_MAX_BYTES:
                    echo(f'Skipping {target}: file too large.')
                    return False
                raw=stream.read(AGY_SETTINGS_MAX_BYTES+1)
        except OSError as error:
            echo(f'Skipping {target}: unreadable ({error.strerror or error}).')
            return False
        if len(raw)>AGY_SETTINGS_MAX_BYTES:
            echo(f'Skipping {target}: file too large.')
            return False
        try:
            doc=json.loads(raw.decode('utf-8'),object_pairs_hook=unique)
        except (UnicodeDecodeError,ValueError):
            echo(f'Skipping {target}: not a valid JSON object.')
            return False
        if not isinstance(doc,dict):
            echo(f'Skipping {target}: not a JSON object.')
            return False
        if 'showFeedbackSurvey' in doc:
            return False

        updated=dict(doc,showFeedbackSurvey=False)
        text=json.dumps(updated,indent=2,ensure_ascii=False)+'\n'
        mode=stat.S_IMODE(info.st_mode)
        owner_uid,owner_gid=info.st_uid,info.st_gid
        before=_agy_settings_stat_key(info)

        tmp_path=None
        try:
            tmp_fd,tmp_name=tempfile.mkstemp(prefix='.settings.json.om-',dir=target.parent)
            tmp_path=pathlib.Path(tmp_name)
            try:
                with os.fdopen(tmp_fd,'w',encoding='utf-8') as out:
                    out.write(text)
                    out.flush()
                    os.fchown(out.fileno(),owner_uid,owner_gid)
                    os.fchmod(out.fileno(),mode)
                    os.fsync(out.fileno())
            except BaseException:
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
                raise
            current=os.lstat(target)
            if not stat.S_ISREG(current.st_mode) or _agy_settings_stat_key(current)!=before:
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
                tmp_path=None
                if attempt==0:
                    continue
                echo(f'Skipping {target}: file changed while updating; left untouched.')
                return False
            os.replace(tmp_path,target)
            tmp_path=None
            return True
        except OSError as error:
            if tmp_path is not None:
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            echo(f'Skipping {target}: could not update ({error.strerror or error}).')
            return False
    return False


def agent_policy_references(home=None):
    """Make every owner and tool instruction file carry the live-policy reference.

    These files are owner content, not generated configuration: whatever they say is
    preserved, and the one reference line is appended when it is missing. Returns the
    paths that were changed.
    """
    home=HOME if home is None else pathlib.Path(home)
    changed=[]
    for rel in AGENT_POLICY_TARGETS:
        p=home/rel
        if append_owner(p,AGENT_POLICY_REFERENCE,'Read '+str(AUTHORITY)):changed.append(p)
    return changed


def codex_load_set(old, load_set):
    """Replace only the fenced block and legacy managed instruction lines."""
    from om_agent_questions import CODEX_MARKER

    lines = old.splitlines(keepends=True)
    begins = [i for i, line in enumerate(lines) if line.rstrip('\r\n') == CODEX_POLICY_BEGIN]
    ends = [i for i, line in enumerate(lines) if line.rstrip('\r\n') == CODEX_POLICY_END]
    if begins or ends:
        if len(begins) != 1 or len(ends) != 1 or begins[0] >= ends[0]:
            raise ValueError('Malformed OS Codex policy fence; preserved without writing.')
        before, after = lines[:begins[0]], lines[ends[0]+1:]
    else:
        before, after = lines, []

    def owner(part):
        return ''.join(line for line in part if not line.startswith(CODEX_MARKER)
                       and line.rstrip('\r\n') not in (AGENT_POLICY_REFERENCE,
                           AGENT_POLICY_REFERENCE.replace('/etc/om/', '/etc/ce-dev/')))

    prefix = owner(before)
    if prefix and not prefix.endswith(('\n', '\r')):
        prefix += '\n'
    return prefix + CODEX_POLICY_BEGIN + '\n' + load_set + CODEX_POLICY_END + '\n' + owner(after)


def agent_question_policy():
    """Reconcile Claude’s question hook and the Codex load set while preserving owner configuration."""
    from om_agent_questions import COMMAND_MARKER, PREVIOUS_MARKER, LEGACY_COMMAND, mail_settings, settings, unique
    claude=owner_target(HOME/'.local/state/claude/settings.json')
    codex=owner_target(HOME/'.local/state/codex/AGENTS.md')
    for path in (claude,codex):
        if not path.resolve().is_relative_to(HOME.resolve()) or path.exists() and not path.is_file():
            raise ValueError('Unsafe agent question configuration target.')
    old_codex=codex.read_bytes().decode('utf-8') if codex.exists() else ''
    new_codex=codex_load_set(old_codex,agent_load_set())
    old=json.loads(claude.read_text(),object_pairs_hook=unique) if claude.exists() else {}
    if not isinstance(old,dict) or old.get('disableAllHooks') is True:
        raise ValueError('Claude settings are invalid or disable all hooks; inspect them before installing the question hook.')
    hooks=old.get('hooks',{})
    if not isinstance(hooks,dict) or not isinstance(hooks.get('PreToolUse',[]),list):
        raise ValueError('Invalid Claude hook settings; preserved without writing.')
    groups=[]
    for group in hooks.get('PreToolUse',[]):
        if (not isinstance(group,dict) or not isinstance(group.get('hooks'),list)
                or any(not isinstance(handler,dict) for handler in group['hooks'])):
            raise ValueError('Invalid Claude PreToolUse settings; preserved without writing.')
        kept=[]
        for handler in group['hooks']:
            command=handler.get('command')
            if not isinstance(command,str) or command!=LEGACY_COMMAND and not command.startswith((COMMAND_MARKER, PREVIOUS_MARKER)):
                kept.append(handler)
        if kept or not group['hooks']:groups.append(dict(group,hooks=kept))
    env=old.get('env',{})
    if not isinstance(env,dict):
        raise ValueError('Invalid Claude env settings; preserved without writing.')
    # Another value j3w1 chose stays. A running session keeps the folder it started with.
    if env.get('CLAUDE_CODE_TMPDIR') == str(HOME/'.cache/ce-dev/claude'):
        env = {key: value for key, value in env.items() if key != 'CLAUDE_CODE_TMPDIR'}
    env={'CLAUDE_CODE_TMPDIR':str(HOME/'.cache/om/claude'),**env}
    updated=dict(old,env=env,hooks=dict(hooks,PreToolUse=groups+[mail_settings(),settings()]))
    for path in (claude,codex):path.parent.mkdir(parents=True,exist_ok=True)
    if updated!=old:
        atomic(claude,json.dumps(updated,indent=2,ensure_ascii=False)+'\n',0o600,owner=uidgid())
    if new_codex!=old_codex:
        atomic(codex,new_codex,0o600,owner=uidgid())


ZSH='/usr/bin/zsh'


def shells_target() -> dict[str,str]:
    """Read-only exact /etc/shells target matching configure_shell()'s REPLACE call site."""
    import om_manage
    if not pathlib.Path(ZSH).exists():
        return {}
    info,raw=om_manage.read_regular_stable('/etc/shells')
    listed=raw.decode('utf-8').splitlines() if info is not None else []
    if ZSH in listed:
        return {}
    return {'/etc/shells':'\n'.join(listed+[ZSH]).strip()+'\n'}


def php_ini_target() -> tuple[pathlib.Path,str]:
    """Read-only exact PHP extension INI target matching dev_configure()'s REPLACE call site."""
    import re
    extensions='bcmath curl gd intl mbstring mysqli pdo_mysql pdo_pgsql pdo_sqlite pgsql sqlite3 sockets zip'.split()
    ini=pathlib.Path('/etc/php/conf.d/60-om.ini')
    candidates=[pathlib.Path('/etc/php/php.ini')]+(
        [p for p in sorted(ini.parent.glob('*.ini')) if p!=ini] if ini.parent.is_dir() else []
    )
    other='\n'.join(p.read_text(errors='replace') for p in candidates if p.is_file())
    needed=[x for x in extensions if pathlib.Path('/usr/lib/php/modules',x+'.so').exists()
            and not re.search(r'^\s*extension\s*=\s*[\'"]?'+x+r'(?:\.so)?[\'"]?\s*$',other,re.M)]
    return ini,'; Managed OS development extensions\n'+''.join('extension='+x+'\n' for x in needed)


def configure_shell():
    """Own the owner's zsh configuration: generated .zshrc, oh-my-zsh layout, login shell.

    The generated file is written through managed_owner_write, so a hand edit is
    detected and must be reviewed rather than silently replaced."""
    user_dir(HOME/'.config/om')
    user_dir(HOME/'.cache/zsh')
    managed_owner_write(HOME/'.zshrc',(DEST/'templates/zshrc').read_text(),0o644)
    local=HOME/'.config/om/zshrc.local'
    if not local.exists():
        atomic(local,'# Your zsh configuration. Sourced last by the generated ~/.zshrc\n'
                     '# and never regenerated, so anything here survives a kit update.\n',0o644)
        os.chown(local,*uidgid())
    ensure_login_shell()


def ensure_login_shell():
    """Make zsh the owner's login shell, idempotently.

    chsh refuses a shell that is not listed in /etc/shells, so register it first.
    Orca and om-agent are unaffected either way: orca-serve execs its own bash
    wrappers and om-agent resolves tools through env_values()['PATH']."""
    if not pathlib.Path(ZSH).exists():
        echo('zsh is not installed; leaving the login shell unchanged.');return
    shells=pathlib.Path('/etc/shells')
    listed=shells.read_text().splitlines() if shells.exists() else []
    if ZSH not in listed:
        managed_write('/etc/shells','\n'.join(listed+[ZSH]).strip()+'\n')
    rc,out=capture(['getent','passwd',OWNER])
    if rc!=0:
        echo('Could not read the owner passwd entry; login shell unchanged.');return
    if out.strip().rsplit(':',1)[-1]==ZSH:return
    run(['chsh','-s',ZSH,OWNER])
    echo('Login shell for '+OWNER+' set to '+ZSH+'. It applies to the next login, not this session.')


def profile_text(env):
    """The generated /etc/profile.d/om.sh, as one testable string.

    zsh and bash write incompatible history formats. A single exported HISTFILE made zsh
    append its own format into bash_history, so the file is picked per shell here; the
    systemd EnvironmentFile cannot hold a conditional and keeps the bash value.

    The value is a default, not an override. A host that hands a terminal its own history
    file owns that choice: Orca exports HISTFILE per pty under ~/.config/orca, which its
    hardened unit can write, and overwriting that pointed zsh at a path ProtectHome keeps
    read-only — one `locking failed ... read-only file system` warning per terminal, for
    history Orca discarded at its first prompt anyway. Only an absent value, or the other
    shell's CE default, is replaced, so neither shell can inherit the other's format.
    """
    zsh_hist=str(HOME/'.local/state/om/zsh_history')
    return ('\n'.join('export '+k+'="'+v+'"' for k,v in env.items() if k!='HISTFILE')+'\n'
            +'# Keep OS command adapters available when an agent shell resets PATH.\n'
            +'if [ -n "${ORCA_TERMINAL_HANDLE:-}" ] || [ -n "${ORCA_AGENT_SESSION_ID:-}" ] '
            +'|| [ -n "${ORCA_STRUCTURED_SESSION:-}" ] || [ "${OM_CONTEXT:-}" = coding ] '
            +'|| [ "${CE_CONTEXT:-}" = coding ] || [ -n "${OM_AGENT_UNIT:-}" ] '
            +'|| [ -n "${CE_AGENT_UNIT:-}" ]; then\n'
            +f'  export PATH="{INSTALLED / "orca-terminal"}:$PATH"\n'
            +f'  if [ -n "${{BASH_ENV:-}}" ] && [ "${{BASH_ENV}}" != "{INSTALLED / "templates" / "orca-bash-env.sh"}" ]; then\n'
            +'    export OM_SEND_GUARD_ORIG_BASH_ENV="${BASH_ENV}"\n'
            +'  fi\n'
            +f'  export BASH_ENV="{INSTALLED / "templates" / "orca-bash-env.sh"}"\n'
            +'fi\n'
            +'# ${ZSH_VERSION:-} because installers source this under `set -u`.\n'
            +'if [ -n "${ZSH_VERSION:-}" ]; then\n'
            +'  om_histfile="'+zsh_hist+'"; om_other_histfile="'+env['HISTFILE']+'"\n'
            +'else\n'
            +'  om_histfile="'+env['HISTFILE']+'"; om_other_histfile="'+zsh_hist+'"\n'
            +'fi\n'
            +'# Keep a history file the host already chose for this terminal; replace only\n'
            +'# an absent one or the other shell\'s OS default. See profile_text().\n'
            +'if [ -z "${HISTFILE:-}" ] || [ "${HISTFILE:-}" = "$om_other_histfile" ]; then\n'
            +'  export HISTFILE="$om_histfile"\n'
            +'fi\n'
            +'unset om_histfile om_other_histfile\n')


DROPINS=ORCA_DROPINS


def dev_config_document():
    """The config.json this release would write, without writing it.

    Separate from dev_configure so an update can ask what its *own* policy will be
    before installing it. Orca's write set is derived from this document, so drift
    has to be measured against the version about to be written, not the one being
    replaced.
    """
    old=config() if CONFIG.exists() else {}
    # Drop retired registrations and grants by name while keeping operator additions.
    repos=[r for r in old.get('repos',[]) if r not in RETIRED_REPOS]
    kept=[p for p in old.get('writable_profiles',[]) if p not in RETIRED_PROFILES]
    entries=[p for p in old.get('home_entries',[]) if p not in RETIRED_HOME_ENTRIES]
    return {'version':2,'owner':OWNER,'repos':list(dict.fromkeys(repos)),
            'writable_profiles':list(dict.fromkeys(kept+PROFILES)),
            'home_entries':list(dict.fromkeys(entries+ENTRIES))}


def prepare_owner_dirs(c):
    """The owner's home layout: every folder the tools and agents expect, owned as foundation
    leaves them. Files only; nothing here touches a service, a sysctl or /etc."""
    for p in ['dev','worktrees','reference','archive','.local/bin','.local/share','.local/state','.config','.npm-global','.ssh','.config/doctl']+c['writable_profiles']:
        user_dir(HOME/p)
    for r in c['repos']:
        name(r,REPO)
        for p in repo_roots(r):user_dir(p)
    for parent in [HOME/'dev',HOME/'worktrees']:os.chown(parent,0,0);os.chmod(parent,0o755)
    # The folder itself is root's on a fresh install: anything the owner's processes keep there needs its own folder.
    # Claude's scratch on disk (#1281). An existing parent keeps its mode.
    for p in ('.cache','.cache/om'):
        if not (HOME/p).exists():user_dir(HOME/p)
    user_dir(HOME/'.cache/om/claude')
    for sub in ['installers','reports','benchmarks']:user_dir(HOME/'.local/state/om'/sub)
    for alias,target in [('.claude','.local/state/claude'),('.codex','.local/state/codex')]:
        p=HOME/alias
        if not p.exists() and not p.is_symlink():p.symlink_to(target)
        elif p.resolve()!=(HOME/target).resolve():raise ValueError('Existing '+str(p)+' is noncanonical; migrate deliberately, never overwrite credentials.')


def codex_updates_disabled(source):
    """Disable the root startup setting while preserving other TOML and comments."""
    key = 'check_for_update_on_startup'
    settings = tomllib.loads(source)
    if settings.get(key) is False:
        return source
    if key not in settings:
        return key + ' = false\n' + source
    # Comparing parsed values distinguishes the setting from similarly named
    # table keys, quoted keys with escapes and text in multiline strings.
    assignments = re.finditer(r"""(?m)^[ \t]*(?:[A-Za-z0-9_-]+|"(?:[^"\\\n]|\\.)*"|'[^'\n]*')[ \t]*=[ \t]*(true)(?=[ \t]*(?:#|\r?$))""",
                              source)
    for match in assignments:
        start, end = match.span(1)
        candidate = source[:start] + 'false' + source[end:]
        if tomllib.loads(candidate).get(key) is False:
            return candidate
    raise ValueError('Expected a top-level boolean for ' + key + ' in the Codex config.')


def configure_codex_updates(path, *, seed=False):
    """Apply the startup setting with the same guarded file primitives as REPLACE."""
    from om_browser import _write_new
    from om_manage import MAX_MANAGED_BYTES, _open_parent_nofollow, _read_regular_at, _renameat2_exchange
    import uuid
    try:
        dir_fd = _open_parent_nofollow(path)
    except FileNotFoundError:
        if not seed:
            return
        raise

    stage = '.config.toml.om-' + uuid.uuid4().hex
    discard_stage = True
    try:
        original, raw = _read_regular_at(dir_fd, path.name, path, require_single_link=True)
        if original is None and not seed:
            return
        source = '# Canonical Codex configuration.\n' if raw is None else raw.decode('utf-8')
        if seed and not source.strip():
            raise ValueError('Blank Codex source configuration; inspect/preserve managed settings first.')
        updated = codex_updates_disabled(source)
        if updated == source:
            return
        if len(updated.encode('utf-8')) > MAX_MANAGED_BYTES:
            raise ValueError('Updated Codex configuration exceeds maximum inspectable size: ' + str(path))
        _write_new(dir_fd, stage, updated, uidgid())
        if original is None:
            os.link(stage, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
            return
        # Exchange at commit so even a last-instant save survives at the staging path.
        _renameat2_exchange(dir_fd, stage, path.name)
        discard_stage = False
        displaced = path.with_name(stage)
        os.fsync(dir_fd)
        try:
            before, saved = _read_regular_at(dir_fd, stage, displaced, require_single_link=True)
        except (OSError, ValueError) as error:
            raise ValueError(f'Cannot verify the displaced Codex configuration preserved at {displaced}') from error
        if before is None or (before.st_dev, before.st_ino) != (original.st_dev, original.st_ino) or saved != raw:
            raise ValueError(f'Codex configuration changed during reconciliation. Concurrent save preserved at {displaced}')
        discard_stage = True
    finally:
        try:
            if discard_stage:
                os.unlink(stage, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
        finally:
            os.close(dir_fd)


def dev_configure():
    c=dev_config_document()
    from om_policy import agent_paths
    agent_paths(c,HOME) # Reject dangerous inherited profiles before writing.
    atomic(CONFIG,json.dumps(c,indent=2)+'\n')
    prepare_owner_dirs(c)
    codex=HOME/'.local/state/codex/config.toml'
    managed=HOME/'.config/orca/codex-runtime-home/home/config.toml'
    if not os.path.lexists(codex) and os.path.lexists(managed):
        raise ValueError('Codex source missing but Orca managed config exists. Recover its intended user settings before seeding a new source.')
    configure_codex_updates(codex, seed=True)
    configure_codex_updates(managed)
    env=env_values()
    managed_write(str(ETC/'environment'),'\n'.join(k+'="'+v+'"' for k,v in env.items())+'\n')
    managed_write('/etc/profile.d/om.sh',profile_text(env))
    line='[ -r /etc/profile.d/om.sh ] && . /etc/profile.d/om.sh'
    # .zshrc is generated in full below and sources this itself; appending here too
    # would leave the line twice in a file the kit already owns end to end.
    for f in ('.bashrc','.profile','.bash_profile','.zprofile'):append_owner(HOME/f,line,line)
    configure_shell()
    policy=render_agent_policy((DEST/'templates/AGENTS.md').read_text());managed_write(str(AUTHORITY),policy)
    managed_write(str(PROFILES_CARD), render_policy_identity((DEST/'templates/PROFILES.md').read_text()))
    agent_policy_references()
    claude_policy_import()
    agy_policy_plugin()
    agy_survey_setting()
    agent_question_policy()
    managed_write('/etc/systemd/system/om-workloads.slice',slice_text(visible_memory_gib()))
    for path,text in system_documents('dev').items():
        managed_write(path,text)
    apply_sysctl(system_documents('dev')[SYSCTL])
    # Dedicated INI: no fragile double-quoted sed or duplicate extension loads.
    run(['php','-m'],stdout=subprocess.PIPE)
    ini,ini_text=php_ini_target()
    managed_write(ini,ini_text)
    quiet(['php','-v'])
    write_completions()
    configure_units()
    reconcile_browser_settings()
    # One mechanism for dropping to the owner, so these inherit the same HOME, XDG and
    # PATH that git and gh need rather than a thinner hand-rolled environment.
    for cmd in [['npm','config','set','prefix',str(HOME/'.npm-global')],['git','lfs','install'],['git','config','--global','init.defaultBranch','main'],['git','config','--global','fetch.prune','true']]:
        quiet(as_owner(cmd))
    run(['systemctl','restart','systemd-journald'])


def reconcile_browser_settings():
    """Update the exact stale pre-rename extension path in existing OM Browser settings."""
    import om_browser
    return om_browser.reconcile_settings()


#: The sockets `udevadm control` talks to (systemd 258+ names it io.systemd.Udev; `control` is the older link).
UDEV_CONTROL_SOCKETS = (pathlib.Path('/run/udev/io.systemd.Udev'), pathlib.Path('/run/udev/control'))


def reload_udev_rules():
    """Tell a running udev daemon to reread its rules.

    A udev that is not running (a container, or a machine before its first
    boot) has nobody to notify: it reads every rules file when it starts. So only a listening udev is asked, and
    a failed reload of a listening udev still fails the install."""
    if not any(path.exists() for path in UDEV_CONTROL_SOCKETS):
        echo('udev is not running here; it reads the new rules when it starts.')
        return False
    quiet(['udevadm', 'control', '--reload-rules'])
    return True


def reconcile_browser_download_cap_loop_discard():
    """Apply the device-scoped loop discard guard to main OM Browser's already-mounted loop, if present.

    Safe no-op on unmigrated/unmounted hosts; never creates a mount, migrates files, restarts the
    browser, or touches unrelated loop devices or global fstrim policy.
    """
    import om_browser_download_cap as download_cap
    res = download_cap.disable_mounted_loop_discard()
    if res.get('state') == 'failed':
        echo('⚠ Could not disable discard on active browser download staging loop: ' + str(res.get('detail')))
    return res


def configure_units():
    """Managed units, the OM Hermes account, and the one enable of the always-on services.

    Nothing Hermes is enabled or started here: sudo omctl host hermes start apply does
    that, once the owner chooses to. A test holds this argv, because the release harness
    mocks the whole reconcile and an accidental enable --now would otherwise go unnoticed.
    OM Browser likewise: its units, slice, group and folders are written, and only
    sudo omctl host browser setup apply enables them."""
    for stem in ['om-preview-local-expire','om-project-audit','om-disk-hygiene','om-root-hygiene']:
        for ext in ['service','timer']:managed_write('/etc/systemd/system/'+stem+'.'+ext,(DEST/'templates'/f'{stem}.{ext}').read_text())
    # Installed dormant (never enabled or started here); BOOT_RESUME_ENABLED defaults False.
    managed_write('/etc/systemd/system/'+RELEASE_RECOVERY_UNIT,(DEST/'templates'/RELEASE_RECOVERY_UNIT).read_text())
    changed={dest for dest,text in hermes_documents(DEST/'templates').items() if managed_write(dest,text)}
    for dest,text in secrets_documents(DEST/'templates').items():managed_write(dest,text)
    admin_changed={dest for dest,text in admin_documents(DEST/'templates').items() if managed_write(dest,text)}
    browser=browser_documents(DEST/'templates',visible_memory_gib())
    for dest,text in browser.items():managed_write(dest,text)
    managed_write(str(CERT_WINDOW),CERT_WINDOW_CLOSED,force=True)
    cleanup_stale_units('dev')
    run(['systemctl','daemon-reload'])
    quiet(['systemd-sysusers',HERMES_SYSUSERS]);quiet(['systemd-tmpfiles','--create',HERMES_TMPFILES])
    quiet(['systemd-sysusers',ADMIN_SYSUSERS,RELAY_SYSUSERS]);quiet(['systemd-tmpfiles','--create',ADMIN_TMPFILES])
    quiet(['/usr/bin/python3','-I',str(DEST/'bin/om-admin-settle'),'--init'])
    for dest in sorted(browser):
        if dest.startswith('/etc/sysusers.d/'):quiet(['systemd-sysusers',dest])
    for dest in sorted(browser):
        if dest.startswith('/etc/tmpfiles.d/'):quiet(['systemd-tmpfiles','--create',dest])
    if any(dest.startswith('/etc/udev/rules.d/') for dest in browser):
        reload_udev_rules()
    reconcile_browser_download_cap_loop_discard()
    # Chromium reads the native-messaging manifest and OM Browser's policy as the owner: their folders end
    # world-readable, whatever root's umask made them when the files were written. The managed-policy folder is
    # only the empty mount point om-browser.service binds BROWSER_POLICIES onto, so no other Chromium gets a policy.
    quiet(['install','-d','-m','0755',str(NATIVE_MESSAGING_HOSTS.parent),str(NATIVE_MESSAGING_HOSTS),
           str(CHROMIUM_POLICIES.parent),str(CHROMIUM_POLICIES),str(BROWSER_POLICIES)])
    if HERMES_BROKER_SOCKET in changed:
        # The broker now requires each message's own credentials (PassCredentials=yes). A listener
        # created before that attaches none, so a running socket is re-created once; requests in
        # flight finish on their own instances, and nothing new is enabled or started.
        quiet(['systemctl','try-restart','om-hermes-broker.socket'])
    if OM_COMMS_SERVICE in admin_changed:
        # Reload a running resident comms tailer when its unit changes; a stopped unit stays stopped.
        quiet(['systemctl','try-restart','om-comms.service'])
    if OM_PROJECTION_PATH in admin_changed:
        # Reload an active projection path watcher when its watched paths change; a stopped unit stays stopped.
        quiet(['systemctl','try-restart','om-projection.path'])
    run(['systemctl','enable','--now',*_inventory.SERVICES['dev']])
    # Register the report for Orca’s next start without starting either unit.
    run(['systemctl','enable','om-orca-restart-report.service'])


SYSTEMD_DIR=pathlib.Path('/etc/systemd/system')
STALE_UNIT_SUFFIXES=('.service','.timer','.socket','.path')
STALE_DROPIN_SUFFIXES=('.service.d','.socket.d','.timer.d')
_STALE_UNIT_ORDER=('.timer','.path','.socket','.service')
# Optional setup-managed dev units.
OPTIONAL_DEV_UNITS=frozenset(('om-postgresql-dev.service','om-mariadb-dev.service'))
HERMES_UNITS=('om-hermes-broker.socket','om-hermes-broker@.service','om-hermes-env.path',
              'om-hermes-env.service','om-hermes-boundary.service','om-hermes.service')
SECRETS_UNITS=('om-secrets-broker.socket','om-secrets-broker@.service','om-secrets-relay.socket',
               'om-secrets-relay@.service','om-pm-adopt.service')


def _preview_dev_units(preview_reg=None):
    """Registered local preview services (`om-preview-<id>.service`) on dev.

    Raises OSError/ValueError if the registry directory exists but cannot be read or contains
    malformed records, so cleanup_stale_units can fail closed rather than delete live previews.
    """
    import om_core as _core
    reg=_core.LOCAL_REG if preview_reg is None else pathlib.Path(preview_reg)
    if not reg.exists():return frozenset()
    if not reg.is_dir():raise OSError('Preview registry is not a directory: '+str(reg))
    units=set()
    for entry in sorted(reg.iterdir()):
        if entry.suffix!='.json':continue
        row=json.loads(entry.read_text())
        if not isinstance(row,dict) or not isinstance(row.get('id'),str) or not row['id']:
            raise ValueError('Malformed preview record: '+str(entry))
        _core.name(row['id'])
        units.add('om-preview-'+row['id']+'.service')
    return frozenset(units)


def managed_units(role,templates=None,preview_reg=None):
    """The set of om-*.{service,timer,socket,path} unit filenames that `role` owns in SYSTEMD_DIR."""
    templates=DEST/'templates' if templates is None else pathlib.Path(templates)
    units=set()
    if role=='dev':
        for stem in ('om-preview-local-expire','om-project-audit','om-disk-hygiene','om-root-hygiene'):
            for ext in ('service','timer'):units.add(stem+'.'+ext)
        for name_ in (*HERMES_UNITS,*SECRETS_UNITS,*ADMIN_UNITS,RELEASE_RECOVERY_UNIT):
            if name_.startswith('om-') and name_.endswith(STALE_UNIT_SUFFIXES):
                units.add(name_)
        prefix='/etc/systemd/system/'
        for dest in browser_documents(templates):
            if dest.startswith(prefix):
                name_=dest[len(prefix):]
                if '/' not in name_ and name_.startswith('om-') and name_.endswith(STALE_UNIT_SUFFIXES):
                    units.add(name_)
        units.update(OPTIONAL_DEV_UNITS)
        units.update(_preview_dev_units(preview_reg))
    else:
        raise ValueError('Unknown role: '+str(role))
    return frozenset(units)


def _stale_unit_rank(name_):
    for idx,suffix in enumerate(_STALE_UNIT_ORDER):
        if name_.endswith(suffix):return idx
    return len(_STALE_UNIT_ORDER)


_STALE_HANDLED=None  # optional set[str] populated during om_release.reconcile_config


def _stop_and_disable_unit(name_, *, check=None, verify=False):
    def command(*words):
        if check is not None: check()
        rc,out=capture(['systemctl',*words])
        if verify and rc:
            raise ValueError('systemctl '+words[0]+' could not be verified for '+name_)
        return out

    template='@.' in name_
    if template:
        pattern=name_.replace('@.','@*.',1)
        command('stop',pattern)
    command('disable',*(() if template and verify else ('--now',)),name_)
    if not template or not verify:
        command('stop',name_)
    if verify:
        # is-enabled has a nonzero exit for disabled and indirect even when the
        # read succeeds. Require its exact positive state, never an empty error.
        rc,state=capture(['systemctl','is-enabled',name_])
        if rc not in (0,1) or state not in ('disabled','static','indirect'):
            raise ValueError('Unit disable readback did not match for '+name_)
        if template:
            live=command('list-units',pattern,'--state=active,activating,deactivating,reloading,failed',
                         '--no-legend','--plain','--no-pager')
            if live:
                raise ValueError('Retired unit instances still present for '+name_)
        elif command('show',name_,'-p','ActiveState','--value') != 'inactive':
            raise ValueError('Unit stop readback did not match for '+name_)


def cleanup_stale_units(role,unit_dir=None,templates=None,preview_reg=None):
    """Disable, stop and remove installed om-*.{service,timer,socket,path} units and
    om-*.{service,socket,timer}.d drop-in directories no longer managed for `role`.

    Non-om-* units, active units/drop-ins still shipped for `role`, and live registered local
    preview units (`om-preview-<id>.service` and their drop-ins) are left untouched. If the
    local preview registry or managed file ledger cannot be read, cleanup fails closed and
    removes nothing. Recorded stale units and recorded drop-in files reconcile through
    `om_manage.managed_retire` so hand edits honor REPLACE and keep-on-decline.
    Timers, paths and sockets are disabled and stopped before services so an activator
    cannot restart a unit being removed; stale drop-in directories are removed afterwards
    only when empty so unrecorded owner drop-in files are preserved.
    Returns the removed filenames in cleanup order.
    """
    if role != 'dev':
        raise ValueError('Unknown role: '+str(role))
    directory=SYSTEMD_DIR if unit_dir is None else pathlib.Path(unit_dir)
    if not directory.is_dir():return []
    try:
        expected=managed_units(role,templates,preview_reg=preview_reg)
    except (OSError,ValueError) as exc:
        echo('Skipping stale-unit cleanup: cannot read managed unit set ('+str(exc)+').')
        return []
    stale_units=[]
    stale_dropins=[]
    for entry in directory.iterdir():
        name_=entry.name
        if not name_.startswith('om-'):continue
        if name_.endswith(STALE_UNIT_SUFFIXES):
            if entry.is_dir() and not entry.is_symlink():continue
            if name_ in expected:continue
            stale_units.append(entry)
        elif name_.endswith(STALE_DROPIN_SUFFIXES):
            if not entry.is_dir() or entry.is_symlink():continue
            if name_[:-2] in expected:continue
            stale_dropins.append(entry)
    if not stale_units and not stale_dropins:
        return []
    import om_manage
    try:
        ledger=json.loads(om_manage.STATE.read_text()) if om_manage.STATE.exists() else {}
        if not isinstance(ledger,dict):
            raise ValueError('Managed file ledger is not a JSON object: '+str(om_manage.STATE))
    except (OSError,ValueError) as exc:
        echo('Skipping stale-unit cleanup: cannot read managed file ledger ('+str(exc)+').')
        return []
    stale_units.sort(key=lambda e:(_stale_unit_rank(e.name),e.name))
    stale_dropins.sort(key=lambda e:e.name)
    removed=[]
    retained_units=set()
    for entry in stale_units:
        key=str(entry)
        if key in ledger:
            outcome=om_manage.managed_retire(
                entry,
                before_unlink=lambda n=entry.name: _stop_and_disable_unit(n),
            )
            if _STALE_HANDLED is not None:
                _STALE_HANDLED.add(key)
            if outcome=='retained':
                retained_units.add(entry.name)
            elif outcome=='removed':
                removed.append(entry.name)
            continue
        _stop_and_disable_unit(entry.name)
        entry.unlink(missing_ok=True)
        removed.append(entry.name)
    for entry in stale_dropins:
        prefix=str(entry)+os.sep
        recorded_children=sorted(k for k in ledger if k.startswith(prefix))
        dropin_retained=False
        for key in recorded_children:
            outcome=om_manage.managed_retire(key)
            if _STALE_HANDLED is not None:
                _STALE_HANDLED.add(key)
            if outcome=='retained':
                dropin_retained=True
        if dropin_retained or entry.name[:-2] in retained_units:
            continue
        try:
            entry.rmdir()
            removed.append(entry.name)
        except OSError as exc:
            if exc.errno in (errno.ENOTEMPTY,errno.EEXIST):
                echo('Keeping non-empty stale drop-in '+entry.name+': contains unrecorded files.')
            elif exc.errno!=errno.ENOENT:
                echo('Could not remove stale drop-in '+entry.name+': '+str(exc))
    if removed:echo('Removed stale unit(s): '+', '.join(removed))
    return removed


HERMES_SYSUSERS='/etc/sysusers.d/om-hermes.conf'
HERMES_TMPFILES='/etc/tmpfiles.d/om-hermes.conf'
HERMES_BROKER_SOCKET='/etc/systemd/system/om-hermes-broker.socket'
ADMIN_SYSUSERS='/etc/sysusers.d/om-admin.conf'
RELAY_SYSUSERS='/etc/sysusers.d/om-telegram.conf'
ADMIN_TMPFILES='/etc/tmpfiles.d/om-admin.conf'
OM_COMMS_SERVICE='/etc/systemd/system/om-comms.service'
OM_PROJECTION_PATH='/etc/systemd/system/om-projection.path'
#: Dormant boot-resume unit for interrupted release restores (#168); installed, never enabled by ordinary install.
RELEASE_RECOVERY_UNIT='om-release-recover.service'
#: The CE administrator's units. Every release writes them; none enables them:
#: sudo omctl host admin setup apply does, once.
ADMIN_UNITS=('om-gov.slice','om-gov-admission.socket','om-gov-admission@.service','om-owner-requests.socket','om-owner-requests@.service','om-gov-credential.socket',
             'om-gov-credential@.service','om-gov-reconcile.service','om-telegram-relay.service',
             'om-monitor.service','om-monitor.timer','om-projection.service','om-projection.timer','om-projection.path',
             'om-projection-inputs.service','om-projection-inputs.timer','om-comms.service',
             'om-orca-restart-report.service')


def admin_documents(templates):
    """The CE administrator's group, state folders and units, all inactive until setup."""
    docs={ADMIN_SYSUSERS:(templates/'om-admin.sysusers').read_text(),
          ADMIN_TMPFILES:(templates/'om-admin.tmpfiles').read_text(),
          RELAY_SYSUSERS:(templates/'om-telegram.sysusers').read_text()}
    for name in ADMIN_UNITS:
        docs['/etc/systemd/system/'+name]=(templates/name).read_text()
    return docs


def hermes_documents(templates):
    """The generated OM Hermes files: the account, its directories, its units and its slice.

    One explicit table: the stem loops above pair every service with a timer, and Hermes
    has a socket, a template unit and a slice instead."""
    import om_hermes_paths as hp
    docs={HERMES_SYSUSERS:(templates/'om-hermes.sysusers').read_text(),
          HERMES_TMPFILES:(templates/'om-hermes.tmpfiles').read_text(),
          '/etc/systemd/system/om-hermes.slice':hp.slice_text()}
    # The gateway unit carries the administrator mode (env protection, relay mode). An update renders
    # it from the same state, so it never reverts a set-up unit; with no state it is the template,
    # byte for byte. The env units ship inactive; setup's bring-up enables them.
    for name in HERMES_UNITS[:-1]:
        docs['/etc/systemd/system/'+name]=(templates/name).read_text()
    docs['/etc/systemd/system/om-hermes.service']=hp.service_unit_text((templates/'om-hermes.service').read_text(),
                                                                      hermes_admin_state())
    return docs


def hermes_admin_state():
    """The activation state the gateway unit is rendered with: root reads the state file; anyone
    else (a plan) the marker of the installed unit. A malformed state refuses, never reverts."""
    import om_hermes_paths as hp
    return hp.read_admin_state() if os.geteuid()==0 else hp.installed_admin_state()


# Source paths the running Hermes gateway loaded when it started; a change takes effect at
# its next restart. The broker is socket-activated per request and always runs new code.
# Release-bound policy copies under /usr/local/lib/om/docs/ are read on demand (not
# bind-mounted or loaded at gateway startup), so updating them takes effect without a restart.
HERMES_AFFECTING={'templates/om-hermes.service','templates/hermes-managed.yaml','bin/om-hermes-guard',
                  'templates/om-hermes-boundary.service', 'bin/om-hermes-boundary',
                  'bin/om-hermes-build',
                  'bin/om-hermes-mcp','lib/om_hermes_paths.py','lib/om_hermes.py','lib/om_hermes_update.py',
                  # The CE guide and skin are seeded into the Hermes home by a start or restart.
                  'lib/om_hermes_state.py','templates/hermes-inert/jobs.json',
                  'templates/hermes-seed/skills/ce-operator/SKILL.md',
                  'templates/hermes-seed/skins/j3w1.yaml',
                  # OM Browser's MCP adapter: Hermes starts it at gateway start (the managed om-browser server).
                  'bin/om-browser-mcp'}


# Source paths whose content only takes effect when orca-serve next starts.
# Everything else in the kit is hot: commands are re-read per invocation.
ORCA_AFFECTING={'templates/orca-serve.service','lib/om_policy.py','bin/orca-serve-start'}


def release_document(root=None):
    """The identity of the release being installed, for the installed tree to keep.

    Written once, by the install, from the tree being installed. Status never rebuilds it
    from the canonical checkout: reading a checkout to answer "what is installed" is the
    defect this record exists to end.

    A release archive carries no Git metadata, so commit and tree are null there rather
    than invented, and the digest of the reviewed manifest stands in as a tree identity
    that an archive can always produce.
    """
    root=KIT.parent if root is None else pathlib.Path(root)
    version_file=root/'VERSION'
    if not version_file.is_file():raise ValueError('Release source has no VERSION: '+str(version_file))
    version=version_file.read_text().strip()
    if not version:raise ValueError('Release source has an empty VERSION: '+str(version_file))
    sums=root/'SHA256SUMS'
    digest=hashlib.sha256(sums.read_bytes()).hexdigest() if sums.is_file() else None
    import om_kit
    protected=om_kit.protected_identity(root)
    if protected is not None:
        # A protected copy (#62 F-1) has no Git: its root-owned record names the commit, and
        # the tree id root verified object by object when it made the copy.
        return {'schema_version':1,'version':version,'manifest_digest':digest,
                'source_commit':protected['commit'],'source_tree':protected['source_tree']}
    ids={}
    for key,rev in (('source_commit','HEAD'),('source_tree','HEAD^{tree}')):
        rc,out=capture(as_owner(['git','-C',str(root),'rev-parse','--verify','--end-of-options',rev]))
        ids[key]=object_id(out) if rc==0 else None
    return {'schema_version':1,'version':version,'manifest_digest':digest,**ids}


def installed_manifest():
    p=DEST/MANIFEST_FILE
    return json.loads(p.read_text()) if p.is_file() else {}


def changed_paths(kit=KIT, manifest=None):
    """Kit and authored runtime policy versus the installed manifest. Pure comparison."""
    man=installed_manifest() if manifest is None else manifest
    new,changed=[],[]
    sources=source_files(kit)
    for rel,src in sorted(sources.items()):
        content = source_text(rel, src).encode() if is_role_guide(rel) else src.read_bytes()
        digest=hashlib.sha256(content).hexdigest()
        if rel not in man:new.append(rel)
        elif man[rel]!=digest:changed.append(rel)
    removed=[r for r in sorted(man) if r not in INSTALLED_ONLY and not sources.get(r,kit/r).is_file()]
    return {'new':new,'changed':changed,'removed':removed}


def docker_package_absent():
    """Prove absence from a successful local inventory containing package names only."""
    rc, output = capture(['pacman', '-Qq'])
    packages = output.splitlines()
    return (rc == 0 and bool(packages) and 'docker' not in packages
            and all(re.fullmatch(r'[A-Za-z0-9@._+-]+', name) for name in packages))


def missing_packages(role):
    """pacman -T prints the requested packages that are NOT installed.

    It exits 127 for unsatisfied dependencies, which collides with the 127 that
    capture() reports for a missing/timed-out command. Disambiguate by only
    accepting tokens that are actually in the requested set. A pacman that could
    not answer raises ValueError: it proves neither 'all present' nor 'missing'.
    """
    provided=PROVIDED.get(role,{})
    wanted=packages_for(role)+list(provided)
    rc,out=capture(['pacman','-T']+wanted,timeout=120,stdin=subprocess.DEVNULL)
    if rc==0:return []
    requested=set(wanted)
    found=[provided.get(x,x) for x in out.split() if x in requested]
    if rc!=127 or not found:
        raise ValueError('pacman -T could not say which declared packages are installed: '+(out.splitlines() or [''])[0][:160])
    return found


def dropins_drifted(cfg=None):
    """Whether Orca policy staging is needed, including removal of legacy restrictions.

    Keep the prospective-config interface for release planning. Trusted Orca no longer
    derives a writable-path list from the registry; confined worker policy still does.
    """
    try:
        from om_policy import RETIRED_ORCA_DROPINS, orca_dropins
        wanted=orca_dropins(cfg if cfg is not None else config(),HOME)
    except (OSError,ValueError,KeyError):
        return False
    drop=DROPINS
    if any((drop/n).exists() or (drop/n).is_symlink() for n in RETIRED_ORCA_DROPINS):return True
    for n,text in wanted.items():
        f=drop/n
        try:
            if not f.is_file() or f.read_text()!=text:return True
        except OSError:
            return True
    return False


def verified_source(root,purpose=''):
    """Verify the checkout against its release manifest, self-healing only a stale manifest.

    SHA256SUMS is derived data, not a source of trust in its own right: every path it
    lists is git-tracked, so a clean working tree already attests those exact bytes. When
    the tree is clean, a verification failure therefore means the committed manifest is
    out of date with the committed source, and regenerating it blesses nothing that git
    was not already vouching for. When the tree is dirty, the same regeneration would
    silently certify whatever the working tree happens to contain, so it is refused.

    The manifest-is-a-subset-of-tracked property is what makes this safe, so it is
    checked rather than assumed. `purpose` names which check this is, on the verdict's
    own line: an update verifies twice (before the handover, and the bytes it installs).

    A protected copy (#62 F-1) is judged as root against its own manifest, without git: it
    holds exactly one commit's files, so there is no working tree to ask and nothing to
    regenerate.
    """
    import om_kit
    if om_kit.protected_identity(root) is not None:
        ok,text=om_kit.verify_tree(root)
        echo(text+(' ('+purpose+')' if purpose and ok else ''))
        return ok
    check=[sys.executable,str(root/'tools/verify-release.py')]
    rc,out=capture(as_owner(check),timeout=120)
    if rc==0:
        echo(out.strip()+(' ('+purpose+')' if purpose else ''));return True
    echo(out.strip())
    # An unpacked release has nothing to regenerate from: its
    # manifest is the release's own, so a failure is final, not a stale derived file.
    if capture(as_owner(['git','-C',str(root),'rev-parse','--is-inside-work-tree']))[0]!=0:
        echo('Not a Git checkout, so the manifest cannot be regenerated; copy a fresh release.');return False
    dirty=capture(as_owner(['git','-C',str(root),'status','--porcelain']))[1].strip()
    if dirty:
        echo('Refusing to regenerate the manifest: the checkout has uncommitted changes.')
        echo('Rewriting it now would certify unreviewed source. Commit or revert them, then rerun.')
        return False
    rc,tracked=capture(as_owner(['git','-C',str(root),'ls-files']))
    if rc!=0:
        echo('Cannot list tracked files; not regenerating the manifest.');return False
    listed={l.split('  ',1)[1] for l in (root/'SHA256SUMS').read_text().splitlines() if '  ' in l}
    untracked=sorted(listed-set(tracked.split()))
    if untracked:
        echo('Refusing to regenerate: the manifest covers files git does not track '
              '('+', '.join(untracked[:5])+'). A clean tree does not attest those bytes.')
        return False
    echo('\nRelease manifest is stale, but the checkout is clean and every manifest path is')
    echo('git-tracked, so the source is already attested. Regenerating derived manifest...')
    run(as_owner([sys.executable,str(root/'tools/make-manifest.py')]),timeout=120)
    rc,out=capture(as_owner(check),timeout=120)
    echo(out.strip())
    if rc!=0:
        echo('Manifest still does not verify after regeneration; not installing.');return False
    # tests/run.sh is the whole development gate: syntax, suite, secrets scan and the
    # generated-content checks.
    rc,out=capture(as_owner(['bash',str(root/'tests/run.sh')]),timeout=900)
    if rc!=0:
        echo('FAIL development gate after regenerating the manifest; not installing.')
        echo(out.strip()[-2000:]);return False
    echo('PASS development gate')
    echo('Continuing update.\n')
    echo('The regenerated SHA256SUMS is an uncommitted change; commit it with the release.')
    return True


def unreviewed_changes(root):
    """What the checkout holds beyond its reviewed commit, as `git status --short` lines.

    None when the checkout is not a Git work tree: an archive has no history,
    and verify-release checks those files on its own. Tracked changes and untracked files
    anywhere count, and so do ignored files under kit/ other than __pycache__, because
    _sync_source copies every file under kit/ while the release manifest attests only the
    tracked ones: any of them would otherwise be installed as root, unreviewed."""
    git=as_owner(['git','-C',str(root)])
    if capture(git+['rev-parse','--is-inside-work-tree'])[0]!=0:return None
    # NUL-separated and unstripped: capture() strips its output, which eats the leading
    # space of the first ' M path' entry and shifts every column after it.
    try:
        p=run(git+['status','--porcelain','-z','--ignored','--untracked-files=all'],check=False,
              timeout=60,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    except (OSError,subprocess.TimeoutExpired) as e:
        p=None;detail=type(e).__name__
    if p is None or p.returncode!=0:
        detail=detail if p is None else (p.stderr.strip() or 'git exit '+str(p.returncode))
        raise ValueError('Cannot inspect the checkout at '+str(root)+' ('+detail[:160]+'); nothing was pulled or installed.')
    found,tokens,i=[],p.stdout.split('\0'),0
    while i<len(tokens):
        entry=tokens[i];i+=1
        if not entry:continue
        code,path=entry[:2],entry[3:]
        if code[0] in 'RC':i+=1          # a rename or copy is followed by its source path
        if code=='!!' and (not path.startswith('kit/') or '__pycache__' in path.split('/')):continue
        found.append(code+' '+path)
    return found


def pull_checkout(root, assume_yes=False):
    """Fast-forward the reviewed checkout. Returns True when it actually moved.

    Deliberately not automatic: a pull changes the code the rest of this run installs,
    and origin/main has moved under this machine before without anyone noticing. Only a
    clean tree is fast-forwarded, and a diverged branch is reported, never merged."""
    # Every git invocation here goes through as_owner: under `sudo omctl host update apply` the
    # process is root, and root has neither j3w1's credential helper nor gh's token, so
    # a bare `git fetch` prompts for a GitHub password that HTTPS no longer accepts.
    # GIT_TERMINAL_PROMPT=0 so a missing credential fails immediately instead of
    # blocking an unattended update on a prompt nobody is there to answer.
    git=as_owner(['env','GIT_TERMINAL_PROMPT=0','git','-C',str(root)])
    if capture(git+['rev-parse','--git-dir'])[0]!=0:
        echo('Not a git checkout; skipping the source update.');return False
    if capture(git+['status','--porcelain'])[1].strip():
        echo('Checkout has uncommitted changes; not pulling. Review them first.');return False
    if capture(git+['fetch','--quiet','origin'],timeout=120)[0]!=0:
        echo('Could not fetch origin as j3w1; continuing with the current checkout.')
        echo('If this is an authentication failure, check `gh auth status` in your own shell.')
        return False
    rc,counts=capture(git+['rev-list','--left-right','--count','origin/main...HEAD'])
    if rc!=0 or not counts.strip():
        echo('Could not compare against origin/main; continuing with the current checkout.');return False
    behind,ahead=(int(x) for x in counts.split())
    if behind==0:
        echo('Checkout is up to date with origin/main.');return False
    if ahead:
        echo('Checkout has diverged from origin/main ('+str(ahead)+' ahead, '+str(behind)+' behind). Resolve it deliberately; nothing was pulled.')
        return False
    echo('\norigin/main has '+str(behind)+' new commit(s):')
    # Subjects are whoever pushed them: no terminal control sequences reach the owner's screen (#62 review m-2).
    echo(''.join(ch for ch in capture(git+['log','--oneline','--no-decorate','HEAD..origin/main'])[1].rstrip()
                 if ch=='\n' or ch.isprintable()))
    if not assume_yes and not offer('\nFast-forwarding changes what this update will install.','PULL',
                                    'Type PULL to fast-forward, or press Enter to install the current checkout: '):
        echo('Not pulled; installing the current checkout.');return False
    run(git+['merge','--ff-only','origin/main'],timeout=120)
    echo('Fast-forwarded to origin/main; restarting with the updated source.')
    return True


def main(argv=None):
    """`install.sh ROLE foundation`: the fresh-machine bootstrap.

    A full package transaction, then the same release primitives every later
    `omctl host update apply` uses, then the reviewed developer tools and the first
    Orca release from the pins. Provider logins, access commit and the Orca start
    are separate explicit steps afterwards, all through omctl.
    """
    ap=argparse.ArgumentParser(prog='install.sh',description=__doc__);ap.add_argument('role',choices=('dev',))
    ap.add_argument('--yes',action='store_true',help='pre-answer INSTALL and INSTALL-PACKAGES')
    a=ap.parse_args(argv)
    from om_manage import authorize
    if a.yes:authorize('INSTALL','INSTALL-PACKAGES','PACKAGES')
    # Foundation runs a package transaction, so it needs a drained Orca; every later
    # release does not, because promotion is atomic and policy is only staged.
    require_docker_free_kit(KIT, a.role, required=True)
    owner_and_mount(a.role, maintenance=True)
    from om_network import query
    if not query()['healthy']:
        raise ValueError('Default recursive DNS failed. Use the source kit/bin/omctl link dns check and fix-dns plan before a package transaction; no packages changed.')
    packages=packages_for(a.role)
    confirm('Full Arch package transaction on '+a.role+'. Review package prompts. Existing services may need a planned reboot.','PACKAGES')
    from om_manage import pacman_answers
    run(['pacman','-Syu','--needed']+pacman_answers()+packages,timeout=None)
    import om_release
    sync_source(a.role)
    om_release.reconcile_config(a.role)
    import om_machine_update
    incomplete=[]
    if a.role=='dev':
        om_machine_update.install_pinned(KIT)
        pod_drift = om_release.installed_pod_capacity_drift()
        if pod_drift:
            echo('Delivery policy: ' + pod_drift)
        import om_orca
        om_orca.write_policy()
        # Hermes is staged now (built, not started), so nothing declared waits for a later update.
        staged=om_release.stage_hermes(set())
        # Only a build that exists counts; a release without the pin has nothing to stage.
        hermes_state=staged.get('state')
        if hermes_state not in ('staged','current','promoted','newer-installed','not-pinned'):
            incomplete.append('OM Hermes release not staged ('+str(hermes_state)+': '+str(staged.get('detail'))[:200]+'); retry with sudo omctl host update apply')
    try:
        found=om_machine_update.missing_components(KIT,a.role)
    except (OSError,ValueError) as e:
        found={'packages':[],'tools':[],'conflicts':[],'not_inspectable':['the declared components ('+str(e)[:200]+')']}
    incomplete+=(['packages '+' '.join(found['packages'])] if found['packages'] else [])+(['tools '+', '.join(found['tools'])] if found['tools'] else [])
    incomplete+=found['conflicts']+['not inspectable: '+x for x in found['not_inspectable']]
    if incomplete:
        echo('Foundation INCOMPLETE. Everything else is installed; these are not:')
        for line in incomplete:echo('  - '+line)
        echo('Resume with '+om_machine_update.MISSING_COMMAND+' once the reasons are resolved.')
        return 1
    if a.role=='dev':
        echo('Foundation complete: every declared component is installed. Orca policy is written and the service is not started; '
             +('this release pins no OM Hermes.' if hermes_state=='not-pinned' else 'OM Hermes is staged and stopped.'))
        echo('Next: sudo omctl link access dev plan, provider logins (omctl auth login), then sudo omctl host orca start apply.')
    echo('See what is left: omctl host rebuild status')
    return 0


#: The Password Manager extension's native-messaging host (#137). Chromium looks for its manifest in the
#: profile's own NativeMessagingHosts folder before this one, and the owner's account can write the profile, so
#: the managed policy below turns those user-level hosts off: only this root-owned manifest is used. The
#: controller serves only the CE BROWSER cgroup, so another Chromium on the machine that finds it gains nothing.
NATIVE_MESSAGING_HOSTS=pathlib.Path('/etc/chromium/native-messaging-hosts')
NATIVE_MESSAGING_MANIFEST=NATIVE_MESSAGING_HOSTS/'com.example.om_browser.json'
#: OM Browser's managed Chromium policy (kit/templates/chromium-policy-om-browser.json) is staged in a CE folder,
#: never in /etc/chromium/policies, so it reaches no other Chromium on dev (agents' headless renders, Playwright runs).
#: om-browser.service alone binds this folder read-only onto CHROMIUM_POLICIES, where its Chromium and the launcher's
#: check (om_browser_launch.CHROMIUM_POLICY) read it; the release only makes CHROMIUM_POLICIES as an empty mount point.
BROWSER_POLICIES=BROWSER_INSTANCE.policies
BROWSER_POLICY=BROWSER_POLICIES/'om-browser.json'
#: The certificate policy window beside it (PES #149 R12 c, om_pm_api.CERT_WINDOW_FILE): runtime state the secrets
#: broker writes for at most CERT_WINDOW_S while the controller applies an accepted exception. Every release writes it
#: closed, so no window outlives an install; it is not a reviewed generated file (the plan does not list it), so a
#: window the broker had open is replaced without REPLACE.
CERT_WINDOW=BROWSER_POLICIES/'ce-cert-window.json'
CERT_WINDOW_CLOSED='{"SSLErrorOverrideAllowedForOrigins":[]}\n'
CHROMIUM_POLICIES=pathlib.Path('/etc/chromium/policies/managed')


def browser_documents(templates, visible_gib=None):
    """OM Browser's slice, units, group and folders: every kit/templates/om-browser* unit, slice, sysusers
    and tmpfiles file, all inactive until sudo omctl host browser setup apply enables them. The slice
    is sized from `visible_gib`, and left out when that is unknown (a plan that cannot read the host).
    Also the native-messaging manifest of the Password Manager extension, which only names the host, and CE
    Browser's managed Chromium policy, which keeps a manifest in the profile from replacing it.
    The dev phone uses its own units and state directory. Only its on-demand socket is enabled."""
    import om_browser
    from om_core import VIEWER_NAME
    docs=om_browser.documents(templates, visible_gib)
    docs[str(NATIVE_MESSAGING_MANIFEST)]=(templates/'chromium-native-messaging-host.json').read_text()
    policy=json.loads((templates/'chromium-policy-om-browser.json').read_text())
    policy['URLBlocklist']=[entry.replace('@WEB_ADDRESS@', VIEWER_NAME)
                            for entry in policy['URLBlocklist'] if VIEWER_NAME or entry != '.@WEB_ADDRESS@']
    docs[str(BROWSER_POLICY)]=om_browser.instances.browser_policy(json.dumps(policy), om_browser.instances.MAIN)
    for unit in ('om-phone.service', 'om-phone.socket'):
        docs['/etc/systemd/system/'+unit]=(templates/unit).read_text()
    docs['/etc/tmpfiles.d/om-phone.conf']=(templates/'om-phone.tmpfiles').read_text()
    docs['/etc/sysusers.d/om-phone.conf']=(templates/'om-phone.sysusers').read_text()
    return docs


def secrets_documents(templates):
    """Stage the inactive broker units; only explicit vault configure enables the sockets, and adoption runs only
    when the release, the owner or a new binding starts it. The units: the broker's socket and request service, the
    Telegram relay's confirmation socket and service (the same broker program in relay mode), and the Password
    Manager adoption oneshot (PES #149)."""
    return {'/etc/systemd/system/'+name:(templates/name).read_text()
            for name in SECRETS_UNITS}
