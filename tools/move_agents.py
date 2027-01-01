#!/usr/bin/env python3 -IB
"""One-time, field-level changes for the layout move. Never store agent documents in the journal."""
import hashlib
from functools import partial
import json
import os
from pathlib import Path
import re
import secrets
import stat
import time
import tomllib

import om_agent_questions as hooks
import om_browser_agents as browser
import om_install as install
import om_manage as managed

OLD = '/usr/local/lib/ce-dev/bin/ce-browser-mcp'
NEW = browser.ADAPTER
CLAUDE = '.local/state/claude/settings.json'
CODEX_RUNTIME_CONFIG = '.config/orca/codex-runtime-home/home/config.toml'
POD_CONFIG = '.config/pod/config.yaml'
POD_VERIFIER_OLD = b'/usr/local/lib/ce-dev/bin/ce-pod-verifier'
POD_VERIFIER_NEW = b'/usr/local/lib/om/bin/om-pod-verifier'
NEON_WRAPPERS = ('.local/bin/neon', '.local/bin/neon-account', '.local/bin/neon-org')
FILES = (CLAUDE, '.local/state/claude/.claude.json', '.local/state/codex/config.toml',
         CODEX_RUNTIME_CONFIG, '.gemini/config/mcp_config.json')
PLUGIN = '.gemini/config/plugins/ce-dev'
POLICY_LINES = {
    'AGENTS.md': ((install.AGENT_POLICY_REFERENCE.replace('/etc/om/', '/etc/ce-dev/'), install.AGENT_POLICY_REFERENCE),),
    '.junie/AGENTS.md': ((install.AGENT_POLICY_REFERENCE.replace('/etc/om/', '/etc/ce-dev/'), install.AGENT_POLICY_REFERENCE),),
    '.local/state/claude/CLAUDE.md': (
        (install.CLAUDE_POLICY_IMPORT.replace('/etc/om/', '/etc/ce-dev/'), install.CLAUDE_POLICY_IMPORT),
        (install.CLAUDE_PROFILE_IMPORT.replace('/etc/om/', '/etc/ce-dev/'), install.CLAUDE_PROFILE_IMPORT),
    ),
}
CODEX_POLICY = '.local/state/codex/AGENTS.md'
POLICY_FILES = (*POLICY_LINES, CODEX_POLICY)
PROJECT_FILES = ('.local/state/claude/.claude.json', '.local/state/codex/config.toml', CODEX_RUNTIME_CONFIG)
ETC = Path('/etc/ce-dev')
TEMPLATES = Path(__file__).resolve().parents[1] / 'kit/templates'
OLD_PATH = re.compile(r'/(?:usr/local/lib|etc|var/(?:cache|lib)|\.cache)/ce-dev(?:box)?/')
TOML_PROJECT = re.compile(r'^(\s*\[projects\.)("(?:[^"\\\n]|\\.)*"|\'[^\'\n]*\')(\]\s*)(#.*)?$')
MARKERS = (hooks.COMMAND_MARKER, hooks.PREVIOUS_MARKER)


def read(path, uid):
    info, raw = managed.read_regular_stable(path, require_single_link=True)
    if info and (info.st_uid != uid or info.st_mode & 0o022):
        raise ValueError('unsafe settings')
    return info, raw


def stat_key(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
            info.st_uid, info.st_gid, info.st_mode)


def checked_parent(path, check):
    """Pin each real directory from / and pass its descriptor metadata to the mover."""
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError(f'Invalid managed path: {path}')
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open('/', flags)
    try:
        for folder in reversed(path.parents):
            if folder != Path('/'):
                try:
                    child = os.open(folder.name, flags, dir_fd=fd)
                except NotADirectoryError as exc:
                    raise ValueError(f'Unsafe return parent: {folder}, expected a real directory.') from exc
                os.close(fd)
                fd = child
            check(folder, os.fstat(fd))
        return fd
    except BaseException:
        os.close(fd)
        raise


def write(path, before, raw, text, *, create=None, on_temp=None, parent_fd=managed._open_parent_nofollow):
    data = text if isinstance(text, bytes) else text.encode()
    if data == raw:
        return
    uid, gid, mode = create or (before.st_uid, before.st_gid, stat.S_IMODE(before.st_mode))
    parent = parent_fd(path)
    temp = '.layout-' + secrets.token_hex(12)
    opened = None
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        with os.fdopen(fd, 'wb') as stream:
            opened = os.fstat(fd)
            if on_temp:
                on_temp(path.with_name(temp), opened, hashlib.sha256(data).hexdigest())
            stream.write(data)
            stream.flush()
            os.fchown(fd, uid, gid)
            os.fchmod(fd, mode)
            os.fsync(fd)
            ready = os.fstat(fd)
        if not create:
            current, latest = read(path, uid)
            if (current is None or stat_key(current) != stat_key(before) or latest != raw
                    or stat_key(os.lstat(path.name, dir_fd=parent)) != stat_key(before)):
                raise ValueError('settings changed')
        if stat_key(os.lstat(temp, dir_fd=parent)) != stat_key(ready):
            raise ValueError('temporary settings changed')
        if create:
            managed._renameat2(parent, temp, path.name, managed._RENAME_NOREPLACE)
        else:
            os.replace(temp, path.name, src_dir_fd=parent, dst_dir_fd=parent)
        opened = None
        os.fsync(parent)
    finally:
        try:
            if opened and os.path.samestat(opened, os.lstat(temp, dir_fd=parent)):
                os.unlink(temp, dir_fd=parent)
                os.fsync(parent)
        except FileNotFoundError:
            pass
        finally:
            os.close(parent)


def old_hooks():
    variants = []
    for group, prefix in ((hooks.settings(), ''), (hooks.mail_settings(), ': mail-check; ')):
        command = hooks.LEGACY_COMMAND
        if prefix:
            command = command.replace('ce-agent-question-hook; fi', 'ce-agent-question-hook --mail-check; fi')
        for marker in (*MARKERS, ''):
            value = marker + prefix + command
            if marker == hooks.PREVIOUS_MARKER:
                value = value.replace('/ce-dev/', '/ce-devbox/')
            variants.append(dict(group, hooks=[dict(group['hooks'][0], command=value)]))
    return variants


def check_permissions(doc):
    permissions = doc.get('permissions', {})
    for bucket in ('allow', 'ask', 'deny'):
        rules = permissions.get(bucket, [])
        count = sum(isinstance(rule, str) and rule.startswith(('mcp__ce-browser', 'mcp__om-browser'))
                    for rule in rules)
        if count:
            raise ValueError(f'Browser permission rules prevent the move: {bucket} ({count})')


def check_before_access(state):
    if CLAUDE in state.get('agent_fields', {}):
        _, raw = read(Path(state['home']) / CLAUDE, state['uid'])
        if raw is None:
            raise ValueError('missing required .local/state/claude/settings.json')
        check_permissions(json.loads(raw, object_pairs_hook=hooks.unique))


def claude(doc, home, fields, back, warn):
    if not back:
        check_permissions(doc)
    env = doc.get('env', {})
    key = 'CLAUDE_CODE_TMPDIR'
    old, new = (str(home / '.cache' / folder / 'claude') for folder in ('ce-dev', 'om'))
    if back:
        if fields.get('temp'):
            if env.get(key) == new:
                env[key] = old
            elif env.get(key) != old:
                warn(key)
    elif env.get(key) == old:
        fields['temp'] = True
        env[key] = new
    groups = doc.get('hooks', {}).get('PreToolUse', [])
    previous = old_hooks()
    current = [hooks.mail_settings(), hooks.settings()]
    if back:
        if fields.get('hooks'):
            if all(groups.count(item) == 1 for item in current):
                groups[:] = [item for item in groups if item not in current]
                for index, kind in fields['hooks']:
                    groups.insert(index, previous[kind])
            elif not all(previous[kind] in groups for _, kind in fields['hooks']):
                warn('PreToolUse')
    else:
        matches = [[index, previous.index(item)] for index, item in enumerate(groups) if item in previous]
        if matches:
            if any(item in groups for item in current):
                raise ValueError('new hooks already present')
            fields['hooks'] = matches
            groups[:] = [row for row in groups if row not in previous] + current



def servers(doc, text, toml, fields, back, warn):
    entries = doc.get('mcp_servers' if toml else 'mcpServers', {})
    src, dst = ('om-browser', 'ce-browser') if back else ('ce-browser', 'om-browser')
    before, after = (NEW, OLD) if back else (OLD, NEW)
    remaining = set(fields.get('servers', []))
    for name, entry in list(entries.items()):
        if not isinstance(entry, dict):
            raise ValueError('invalid server')
        args = entry.get('args', [])
        tag = 'main' if name == src else hashlib.sha256(name.encode()).hexdigest()
        if back and tag not in remaining:
            continue
        if not isinstance(args, list) or args[:2] != ['-I', before]:
            continue
        external = len(args) == 4 and args[2] == '--instance' and re.fullmatch('[a-z][a-z0-9-]{0,62}', args[3])
        managed_entry = (entry.get('command') == browser.COMMAND and not entry.get('env')
                         and entry.get('type', 'stdio') == 'stdio' and not entry.get('disabled', False)
                         and entry.get('enabled', True) is True
                         and set(entry) <= {'command','args','type','enabled','disabled','env'})
        if not managed_entry or (not external and (name != src or len(args) != 2 or dst in entries)):
            if back:
                continue
            raise ValueError('unknown browser entry')
        target = name if external else dst
        if toml:
            header = re.compile(r'(?m)^\s*\[mcp_servers\.(["\x27]?)' + re.escape(name) + r'\1\]\s*(?:#.*)?$')
            match = header.search(text)
            if not match:
                raise ValueError('unknown server table')
            start = match.start()
            end = re.search(r'(?m)^[ \t]*\[', text[match.end():])
            limit = match.end() + end.start() if end else len(text)
            section = text[start:limit].replace('mcp_servers.' + name + ']', 'mcp_servers.' + target + ']', 1)
            section = section.replace('"' + name + '"]', '"' + target + '"]', 1)
            section = section.replace("'" + name + "']", "'" + target + "']", 1)
            if section.count(before) != 1:
                raise ValueError('ambiguous adapter')
            text = text[:start] + section.replace(before, after) + text[limit:]
        entries[target] = entries.pop(name)
        args[1] = after
        if back:
            remaining.remove(tag)
        else:
            fields.setdefault('servers', []).append(tag)
    if back and remaining:
        for name, entry in entries.items():
            args = entry.get('args', []) if isinstance(entry, dict) else []
            tag = 'main' if name == dst else hashlib.sha256(name.encode()).hexdigest()
            if tag in remaining and isinstance(args, list) and args[:2] == ['-I', after]:
                remaining.discard(tag)
    if remaining:
        warn('browser adapter')
    if toml and tomllib.loads(text) != doc:
        raise ValueError('unexpected TOML edit')
    return text


def allowed_project_key(key, home):
    if not isinstance(key, str):
        return False
    for prefix in (str(home / '.cache/ce-dev') + '/', str(home / '.cache/ce-devbox') + '/'):
        if key.startswith(prefix):
            rest = key[len(prefix):]
            return bool(rest) and '..' not in Path(rest).parts and not OLD_PATH.search(rest)
    return False


def kept_project_keys(doc, text, home, toml):
    projects = doc.get('projects')
    if not isinstance(projects, dict):
        return 0, bool(OLD_PATH.search(text))
    scrubbed = {}
    kept = 0
    for key, value in projects.items():
        if allowed_project_key(key, home):
            kept += 1
            scrubbed[f'kept-{kept}'] = value
        else:
            scrubbed[key] = value
    check_doc = dict(doc, projects=scrubbed)
    if OLD_PATH.search(json.dumps(check_doc, ensure_ascii=False, default=str)):
        return kept, True
    if toml:
        for line in text.splitlines():
            match = TOML_PROJECT.match(line)
            if match:
                key = tomllib.loads('k = ' + match.group(2))['k']
                if allowed_project_key(key, home) and key in projects:
                    if OLD_PATH.search(match.group(4) or ''):
                        return kept, True
                    continue
            if OLD_PATH.search(line):
                return kept, True
    return kept, False


def transform(path, home, raw, fields, back, warn):
    text = raw.decode()
    toml = path.suffix == '.toml'
    doc = tomllib.loads(text) if toml else json.loads(text, object_pairs_hook=hooks.unique)
    if path == home / CLAUDE:
        claude(doc, home, fields, back, warn)
    else:
        text = servers(doc, text, toml, fields, back, warn)
    if not toml and doc != json.loads(raw):
        text = json.dumps(doc, ensure_ascii=False, indent=2) + '\n'
    if not back:
        if any(path == home / rel for rel in PROJECT_FILES):
            kept, bad = kept_project_keys(doc, text, home, toml)
            if bad:
                raise ValueError('unknown old path')
            if kept:
                fields['kept_projects'] = kept
        elif OLD_PATH.search(text):
            raise ValueError('unknown old path')
    return text


def expected_installed_plugin():
    import om_settings
    defaults = om_settings.fallback_values()
    settings_path = ETC / 'settings.toml'
    settings = om_settings.load(settings_path, check_machine=False) if settings_path.is_file() else defaults
    source_home = re.escape(defaults['home'])
    source_owner = re.escape(defaults['owner_name'])
    ident = re.compile(rf'(?P<home>{source_home}(?=/))|(?P<owner_name>(?<![\w-]){source_owner}(?![\w-]| [Tt]heme\b))')
    render = lambda text: ident.sub(lambda match: settings[match.lastgroup], text)
    policy = render((TEMPLATES / 'AGENTS.md').read_text())
    info, raw = managed.read_regular_stable(ETC / 'owner-rules.md', require_single_link=True)
    if info and info.st_uid == 0 and not info.st_mode & 0o022 and raw:
        policy = policy.rstrip() + '\n\n' + raw.decode('utf-8')
    profiles = render((TEMPLATES / 'PROFILES.md').read_text())
    return {'plugin.json': install.AGY_PLUGIN_MANIFEST_TEXT, 'rules/AGENTS.md': policy.rstrip() + '\n\n' + profiles}


def old_etc_policy():
    return (ETC / 'AGENTS.md').read_text().rstrip() + '\n\n' + (ETC / 'PROFILES.md').read_text()


def move_agent_aside(path, state, on_aside=None):
    if not os.path.lexists(path):
        return
    target_name = f'.os-back-aside-{path.name}-{time.time_ns()}'
    dest = path.with_name(target_name)
    if on_aside is not None:
        return on_aside(path, dest)
    entry = [str(path), str(dest)]
    aside = state.setdefault('aside', [])
    if entry not in aside:
        aside.append(entry)
    fd = managed._open_parent_nofollow(path)
    try:
        managed._renameat2(fd, path.name, target_name, managed._RENAME_NOREPLACE)
        os.fsync(fd)
    finally:
        os.close(fd)


def policy_lines(home, rel, uid, fields, mode, state, warn, on_aside, writer=write):
    path, pairs = home / rel, POLICY_LINES[rel]
    if mode == 'plan':
        if not os.path.lexists(path):
            fields['absent'] = True
            return
        _, raw = read(path, uid)
        if b'\r' in raw:
            raise ValueError('policy file must use LF')
        lines = raw.decode('utf-8').splitlines(keepends=True)
        if any(ln.rstrip('\r\n') == new_l for _, new_l in pairs for ln in lines):
            raise ValueError('new policy reference already present')
        fields['had'] = [i for i, (old_l, _) in enumerate(pairs) if any(ln.rstrip('\r\n') == old_l for ln in lines)]
        return
    if mode == 'installed':
        return
    if fields.get('absent'):
        if mode == 'back':
            move_agent_aside(path, state, on_aside)
        return
    info, raw = read(path, uid)
    if raw is None:
        if mode == 'back' and fields.get('had'):
            warn(rel)
        return
    if mode == 'forward' and b'\r' in raw:
        raise ValueError('policy file contains CR')
    lines = raw.decode('utf-8').splitlines(keepends=True)
    had = set(fields.get('had', ()))
    if mode == 'forward':
        repl = {old_l: new_l for i, (old_l, new_l) in enumerate(pairs) if i in had}
        out = [repl[ln.rstrip('\r\n')] + ln[len(ln.rstrip('\r\n')):] if ln.rstrip('\r\n') in repl else ln for ln in lines]
        writer(path, info, raw, ''.join(out))
        return
    text = ''.join(lines)
    for i, (old_l, new_l) in reversed(list(enumerate(pairs))):
        if i in had:
            cur = text.splitlines(keepends=True)
            if any(ln.rstrip('\r\n') == new_l for ln in cur):
                text = ''.join((old_l + ln[len(ln.rstrip('\r\n')):]) if ln.rstrip('\r\n') == new_l else ln for ln in cur)
            elif not any(ln.rstrip('\r\n') == old_l for ln in cur):
                warn(rel)
        else:
            if text == new_l + '\n':
                text = ''
            elif text.endswith('\n' + new_l + '\n'):
                text = text[:-len('\n' + new_l + '\n')]
            else:
                text = ''.join(ln for ln in text.splitlines(keepends=True) if ln.rstrip('\r\n') != new_l)
    writer(path, info, raw, text)


def split_codex_fence(text):
    lines = text.splitlines(keepends=True)
    begins = [i for i, ln in enumerate(lines) if ln.rstrip('\r\n') == install.CODEX_POLICY_BEGIN]
    ends = [i for i, ln in enumerate(lines) if ln.rstrip('\r\n') == install.CODEX_POLICY_END]
    if not begins and not ends:
        return text, None, ''
    if len(begins) != 1 or len(ends) != 1 or begins[0] >= ends[0]:
        raise ValueError('malformed codex fence')
    return ''.join(lines[:begins[0]]), ''.join(lines[begins[0] + 1:ends[0]]), ''.join(lines[ends[0] + 1:])


def codex_policy(home, uid, fields, mode, state, warn, on_aside, writer=write):
    path = home / CODEX_POLICY
    if mode == 'plan':
        if not os.path.lexists(path):
            fields['absent'] = True
            return
        _, raw = read(path, uid)
        if b'\r' in raw or (raw and not raw.endswith(b'\n')):
            raise ValueError('codex policy file must use LF and end with a newline')
        _, body, _ = split_codex_fence(raw.decode('utf-8'))
        if body is None:
            fields.update(had_fence=False)
        else:
            if body != old_etc_policy():
                raise ValueError('unrecognized codex policy fence')
            fields.update(had_fence=True, old_sha=hashlib.sha256(body.encode('utf-8')).hexdigest())
        return
    if fields.get('absent'):
        if mode == 'back':
            move_agent_aside(path, state, on_aside)
        return
    if mode == 'forward':
        return
    info, raw = read(path, uid)
    if raw is None:
        if mode == 'back' and fields.get('had_fence'):
            warn(CODEX_POLICY)
        return
    before, body, after = split_codex_fence(raw.decode('utf-8'))
    if mode == 'installed':
        if body is not None:
            fields['new_sha'] = hashlib.sha256(body.encode('utf-8')).hexdigest()
        return
    if body is None:
        if fields.get('had_fence'):
            warn(CODEX_POLICY)
        return
    digest = hashlib.sha256(body.encode('utf-8')).hexdigest()
    if fields.get('had_fence') and digest == fields['old_sha']:
        return
    if digest != fields.get('new_sha') and body != expected_installed_plugin()['rules/AGENTS.md']:
        warn(CODEX_POLICY)
        return
    if fields.get('had_fence'):
        old_policy = old_etc_policy()
        if hashlib.sha256(old_policy.encode('utf-8')).hexdigest() != fields['old_sha']:
            raise ValueError('restored etc policy mismatch')
        writer(path, info, raw, before + install.CODEX_POLICY_BEGIN + '\n' + old_policy + install.CODEX_POLICY_END + '\n' + after)
        return
    writer(path, info, raw, before + after)


def plugin(home, uid, fields, mode, state=None, on_aside=None, writer=write, parent_fd=managed._open_parent_nofollow):
    import sys
    old = home / PLUGIN
    new = home / install.AGY_PLUGIN_DIR
    if mode == 'plan' and os.path.lexists(new):
        raise ValueError('plugin target exists')
    if mode == 'plan' and not os.path.lexists(old):
        fields['absent'] = True
        return
    if fields.get('absent'):
        if mode == 'back':
            move_agent_aside(new, state, on_aside)
        return
    path = new if mode == 'back' else old
    if not os.path.lexists(path):
        if mode == 'back' and not os.path.lexists(old):
            print(f'Plugin missing at both {old} and {new}. '
                  'The next ordinary update of the old release will recreate it.', file=sys.stderr, flush=True)
        return
    if path.resolve() != path:
        raise ValueError('unknown plugin')
    if mode == 'back':
        for folder, pat in (
            (path, re.compile(r'^(?:\.plugin\.json\.[A-Za-z0-9_-]{8}|\.layout-[0-9a-f]{24})\Z')),
            (path / 'rules', re.compile(r'^(?:\.AGENTS\.md\.[A-Za-z0-9_-]{8}|\.layout-[0-9a-f]{24})\Z')),
        ):
            if folder.is_dir() and not folder.is_symlink():
                for item in list(folder.iterdir()):
                    if not pat.fullmatch(item.name):
                        continue
                    st = item.lstat()
                    if (stat.S_ISREG(st.st_mode) and not stat.S_ISLNK(st.st_mode)
                            and st.st_nlink == 1 and st.st_uid in (0, uid)):
                        dest = path.with_name(f'.os-back-aside-{item.name}-{time.time_ns()}')
                        fd = parent_fd(item)
                        try:
                            if not os.path.samestat(st, os.lstat(item.name, dir_fd=fd)):
                                raise ValueError('plugin sibling changed')
                            managed._renameat2(fd, item.name, os.path.relpath(dest, folder), managed._RENAME_NOREPLACE)
                            os.fsync(fd)
                            managed._sync_parent(dest)
                        finally:
                            os.close(fd)
                        print(f'Preserved plugin sibling {item} at {dest}', file=sys.stderr, flush=True)
    if sorted(p.name for p in path.iterdir()) != ['plugin.json', 'rules']:
        raise ValueError('unknown plugin')
    if sorted(p.name for p in (path / 'rules').iterdir()) != ['AGENTS.md']:
        raise ValueError('unexpected plugin rules')
    manifest = install.AGY_PLUGIN_MANIFEST_TEXT.replace('/etc/om/', '/etc/ce-dev/')
    policy = old_etc_policy()
    expected_new = None
    for name, prior in (('plugin.json', manifest), ('rules/AGENTS.md', policy)):
        info, raw = read(path / name, uid)
        if mode == 'plan' and raw != prior.encode():
            raise ValueError('unrecognized plugin file')
        if mode == 'back' and raw != prior.encode():
            if hashlib.sha256(raw).hexdigest() != fields.get(name):
                if expected_new is None:
                    expected_new = expected_installed_plugin()
                if raw != expected_new[name].encode():
                    raise ValueError('changed plugin field')
            writer(path / name, info, raw, prior)
    if mode == 'plan':
        fields['plugin'] = True
    else:
        fd = parent_fd(path)
        try:
            managed._renameat2(fd, path.name, (old if mode == 'back' else new).name, managed._RENAME_NOREPLACE)
            os.fsync(fd)
        finally:
            os.close(fd)


def pod_config(home, uid, fields, mode, warn, writer=write):
    path = home / POD_CONFIG
    info, raw = read(path, uid)
    if raw is None:
        if mode == 'plan' and path.parent.is_dir():
            raise ValueError('missing pod/config.yaml')
        return
    if stat.S_IMODE(info.st_mode) != 0o600:
        raise ValueError('pod/config.yaml mode must be 0600')
    old_n, new_n = raw.count(POD_VERIFIER_OLD), raw.count(POD_VERIFIER_NEW)
    if mode == 'plan':
        if old_n != 1 or new_n != 0:
            raise ValueError('pod/config.yaml verifier mismatch')
        fields['pod_sha'] = hashlib.sha256(raw).hexdigest()
        return
    if mode == 'forward':
        if old_n != 1 or new_n != 0 or hashlib.sha256(raw).hexdigest() != fields.get('pod_sha'):
            raise ValueError('pod/config.yaml changed')
        writer(path, info, raw, raw.replace(POD_VERIFIER_OLD, POD_VERIFIER_NEW, 1))
        return
    if mode == 'back':
        if new_n == 1 and old_n == 0:
            restored = raw.replace(POD_VERIFIER_NEW, POD_VERIFIER_OLD, 1)
            if hashlib.sha256(restored).hexdigest() != fields.get('pod_sha'):
                warn('pod_config')
            writer(path, info, raw, restored)
        elif not (old_n == 1 and new_n == 0):
            warn('pod_config')


def neon_text(rel, marker, library, module):
    scope = 'org' if rel.endswith('-org') else 'account'
    return f"""#!/usr/bin/env python3
# Managed by {marker}. API key is loaded for this process only.
import sys
sys.path.insert(0,'/usr/local/lib/{library}/lib')
from {module} import neon_exec
try: neon_exec({scope!r},sys.argv[1:])
except Exception as e: print('ERROR: '+str(e),file=sys.stderr);sys.exit(2)
"""


def neon_wrapper(home, rel, uid, fields, mode, warn, state=None, on_aside=None, writer=write):
    path = home / rel
    info, raw = read(path, uid)
    updated = neon_text(rel, 'omctl', 'om', 'om_auth')
    if mode == 'plan':
        if raw is None or raw == updated.encode():
            return
        variants = (('omctl', 'ce-dev'), ('ce-devbox', 'ce-devbox'), ('ce-devctl', 'ce-dev'))
        if raw not in (neon_text(rel, marker, lib, 'ce_auth').encode() for marker, lib in variants):
            if len(raw) > 512 or b'/ce-dev' in raw or b'ce_auth' in raw:
                raise ValueError('Unrecognized old Neon launcher')
            return
        fields.update(neon_sha=hashlib.sha256(raw).hexdigest(), neon_orig=raw.decode(),
                      neon_mode=stat.S_IMODE(info.st_mode), neon_gid=info.st_gid)
        return
    orig = fields['neon_orig']
    if mode == 'forward':
        if raw is None or hashlib.sha256(raw).hexdigest() != fields['neon_sha']:
            raise ValueError('neon wrapper changed')
        writer(path, info, raw, updated)
    elif mode == 'back' and raw != orig.encode():
        if raw == updated.encode():
            writer(path, info, raw, orig)
        else:
            if raw is not None:
                if on_aside is None:
                    raise ValueError('Changed Neon launcher needs the mover to preserve it outside the scan')
                move_agent_aside(path, state, on_aside)
            writer(path, None, None, orig, create=(uid, fields['neon_gid'], fields['neon_mode']))


def resume_temp(state, home, on_aside, parent_fd):
    name, dev, ino, digest = state['agent_temp']
    path = Path(name)
    if not path.is_relative_to(home) or '..' in path.parts or not re.fullmatch(r'\.layout-[0-9a-f]{24}', path.name):
        raise ValueError('invalid pending agent file')
    if not os.path.lexists(path):
        return
    info, raw = managed.read_regular_stable(path, require_single_link=True)
    if (info.st_dev, info.st_ino) != (dev, ino) or hashlib.sha256(raw).hexdigest() != digest:
        move_agent_aside(path, state, on_aside)
        return
    fd = parent_fd(path)
    try:
        if stat_key(os.lstat(path.name, dir_fd=fd)) != stat_key(info):
            raise ValueError('pending agent file changed')
        os.unlink(path.name, dir_fd=fd)
        os.fsync(fd)
    finally:
        os.close(fd)


def main(state, mode, on_aside=None, checkpoint=None, check=None):
    def on_temp(path, info, digest):
        state['agent_temp'] = [str(path), info.st_dev, info.st_ino, digest]
        if checkpoint:
            checkpoint(state, 'back-agents' if mode == 'back' else 'agents', 'pending')
    parent_fd = partial(checked_parent, check=check) if check else managed._open_parent_nofollow
    writer = partial(write, on_temp=on_temp, parent_fd=parent_fd)
    home, uid = Path(state['home']), state['uid']
    if mode == 'back' and 'agent_temp' in state:
        resume_temp(state, home, on_aside, parent_fd)
        state.pop('agent_temp')
    plan = state.setdefault('agent_fields', {})
    issues = []
    for rel in (*FILES, *POLICY_LINES, CODEX_POLICY, PLUGIN, POD_CONFIG, *NEON_WRAPPERS):
        if mode != 'plan' and rel not in plan:
            continue
        fields = {} if mode == 'plan' else (plan.get(rel, {}) if (mode in ('back', 'installed') or rel not in FILES) else {})
        try:
            warn = lambda field, r=rel: issues.append(f'{r} ({field})')
            if rel == PLUGIN:
                if mode == 'installed':
                    if not fields.get('absent'):
                        for name in ('plugin.json', 'rules/AGENTS.md'):
                            plan[rel][name] = hashlib.sha256(read(home / install.AGY_PLUGIN_DIR / name, uid)[1]).hexdigest()
                    continue
                plugin(home, uid, fields, mode, state, on_aside, writer=writer, parent_fd=parent_fd)
            elif rel == POD_CONFIG:
                if mode != 'installed':
                    pod_config(home, uid, fields, mode, warn, writer=writer)
            elif rel in NEON_WRAPPERS:
                if mode != 'installed':
                    neon_wrapper(home, rel, uid, fields, mode, warn, state, on_aside, writer=writer)
            elif rel in POLICY_LINES:
                policy_lines(home, rel, uid, fields, mode, state, warn, on_aside, writer=writer)
            elif rel == CODEX_POLICY:
                codex_policy(home, uid, fields, mode, state, warn, on_aside, writer=writer)
            elif mode != 'installed':
                info, raw = read(home / rel, uid)
                if raw is None and mode == 'plan':
                    if rel == '.local/state/claude/settings.json':
                        raise ValueError('missing required .local/state/claude/settings.json')
                    continue
                text = transform(home / rel, home, raw, fields, mode == 'back', warn)
                if mode == 'plan' and rel == '.local/state/claude/settings.json':
                    if not (fields.get('temp') and fields.get('hooks')):
                        raise ValueError('claude settings.json missing managed CLAUDE_CODE_TMPDIR or hooks')
                if mode != 'plan':
                    if mode == 'forward' and fields != plan[rel]:
                        raise ValueError('agent field changed')
                    writer(home / rel, info, raw, text)
            if mode == 'plan' and fields:
                plan[rel] = fields
        except (OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError) as exc:
            if type(exc) is ValueError and str(exc):
                issues.append(f'{rel} (ValueError: {exc})')
            else:
                lineno = getattr(exc, 'lineno', None)
                if lineno is None and type(exc).__name__ == 'TOMLDecodeError':
                    hit = re.search(r'\bline (\d+)\b', str(exc))
                    lineno = int(hit.group(1)) if hit else None
                detail = f'{type(exc).__name__} line {lineno}' if isinstance(lineno, int) else type(exc).__name__
                issues.append(f'{rel} ({detail})')
    if mode in ('forward', 'back'):
        state.pop('agent_temp', None)
    if mode == 'plan':
        kept = {rel: row['kept_projects'] for rel, row in plan.items() if row.get('kept_projects')}
        if kept:
            state['kept_project_keys'] = kept
    if issues:
        detail = 'Agent fields require attention: ' + ', '.join(issues)
        if mode != 'back':
            raise ValueError(detail) from None
        print(detail, file=__import__('sys').stderr)
    return issues

