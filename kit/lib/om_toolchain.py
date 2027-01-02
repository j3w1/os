"""Compare the machine's installed tools against this repository's reviewed pins.

The contract is one-directional: `kit/templates/toolchain.json` is the authority and
the machine is brought to it. Nothing here asks upstream what the newest version is,
because discovering a newer release is a reviewed pin bump, not an install-time event.
"""
from __future__ import annotations
import errno, json, os, pathlib, re
import hashlib
import subprocess
from om_core import HOME, ORCA_ROOT, as_owner, capture, pod_bin

CURRENT, DRIFTED, MISSING, UNKNOWN = 'current', 'drifted', 'missing', 'unknown'


def pins(kit: pathlib.Path) -> dict:
    """`kit` is the kit directory (…/kit), matching om_install.KIT."""
    return json.loads((kit / 'templates/toolchain.json').read_text())


def _kit_version(kit: pathlib.Path):
    f = kit.parent / 'VERSION'
    return f.read_text().strip() if f.is_file() else None


# Root-owned directories only, so a probe never depends on what the owner PATH holds this time
# (it began with worker-writable pnpm folders until 2.24.0); every npm launcher is `#!/usr/bin/env node`.
ROOT_PATH = '/usr/local/bin:/usr/bin'
AGY_NO_UPDATE = 'AGY_CLI_DISABLE_AUTO_UPDATE=true'
VERSION = r'(\d+\.\d+\.\d+(?:\.\d+)?(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?)'
NPM_PREFIX = HOME / '.npm-global'
# Where each tool is installed, so it is read at its own path, never through a PATH lookup that
# could find another copy first.
LAUNCHERS = {'claude': HOME / '.local/bin/claude', 'junie': HOME / '.local/bin/junie',
             'agy': HOME / '.local/bin/agy',
             'pnpm': NPM_PREFIX / 'bin/pnpm', 'codex': NPM_PREFIX / 'bin/codex',
             'vercel': NPM_PREFIX / 'bin/vercel',
             'neonctl': NPM_PREFIX / 'bin/neonctl', 'node': pathlib.Path('/usr/bin/node')}
NPM_PACKAGES = {'pnpm': 'pnpm', 'codex': '@openai/codex', 'vercel': 'vercel',
                'neonctl': 'neonctl'}


def seen(value, source, reason=''):
    return {'state': 'present', 'value': value, 'source': source, 'reason': reason}


def missing(reason):
    return {'state': 'missing', 'value': None, 'source': 'metadata', 'reason': reason}


def unknown(reason):
    return {'state': 'unknown', 'value': None, 'source': 'metadata', 'reason': reason[:200]}


def _entry(path: pathlib.Path):
    """(target, None) for an installed launcher, or (None, observation) when it proves nothing
    or proves absence. Absent means the directory could be read and the entry, or the file a
    link points to, is not there; a directory that cannot be read proves nothing."""
    try:
        path.lstat()
    except FileNotFoundError:
        try:
            path.parent.stat()
            if os.access(path.parent, os.R_OK | os.X_OK):
                return None, missing(str(path) + ' is absent')
        except FileNotFoundError:
            # A sandbox's home can be an empty tmpfs: there a missing directory proves nothing.
            return None, (unknown(str(path.parent) + ' is not visible here') if _restricted()
                          else missing(str(path.parent) + ' is absent'))
        except OSError as e:
            return None, unknown(str(path.parent) + ' not inspectable here: ' + type(e).__name__)
        return None, unknown(str(path.parent) + ' not readable here')
    except OSError as e:
        return None, unknown(str(path) + ' not inspectable here: ' + type(e).__name__)
    try:
        target = path.resolve(strict=True)
    except FileNotFoundError:
        return None, missing(str(path) + ' is a broken link')
    except RuntimeError:
        return None, missing(str(path) + ' is a link loop')
    except OSError as e:
        if e.errno == errno.ELOOP:
            return None, missing(str(path) + ' is a link loop')
        return None, unknown(str(path) + ' does not resolve here: ' + type(e).__name__)
    return target, None


def agy_version_path(target: pathlib.Path) -> str | None:
    versions = (HOME / '.local/share/agy/versions').resolve()
    version = re.fullmatch(VERSION, target.parent.name)
    if version and target.name in ('agy', 'launch-agy') and target.parent.parent == versions:
        return version.group(1)
    return None


def _metadata(tool):
    """The installed identity from files alone; nothing the tool ships is executed."""
    if tool == 'orca':
        marker = ORCA_ROOT / 'VERSION'
        try:
            return seen(marker.read_text().strip(), 'marker')
        except FileNotFoundError:
            return missing(str(marker) + ' is absent')
        except OSError as e:
            return unknown('Orca marker not readable: ' + type(e).__name__)
    if tool == 'hermes':
        # The root-owned release marker, never the Hermes program: a version probe would
        # create a profile for whoever runs it.
        try:
            import om_hermes_update
            identity = om_hermes_update.installed_identity()
            return seen(identity, 'marker') if identity else missing('no Hermes release is installed')
        except (ImportError, OSError, ValueError) as e:
            return unknown('Hermes marker not readable: ' + type(e).__name__)
    if tool == 'pod':
        try:
            material = pod_material()
        except FileNotFoundError:
            return missing('Pod bundle/install record is absent')
        except (OSError, ValueError) as e:
            return unknown('Pod bundle identity is not verified: ' + str(e))
        managed = material.get('managed_by') == 'os'
        out = dict(seen(material['version'], 'verified OS-managed bundle bytes' if managed else 'verified bundle bytes'),
                   bundle_digest=material['bundle_digest'])
        if managed:
            out.update(managed_by='os', os_release=material.get('os_release'))
        return out
    if tool == 'oh-my-zsh':
        git = HOME / '.oh-my-zsh/.git'
        try:
            head = (git / 'HEAD').read_text().strip()
            if head.startswith('ref: '):
                ref = head[5:]
                refs = dict(reversed(line.split(' ', 1)) for line in (git / 'packed-refs').read_text().splitlines()
                            if line and line[0] not in '#^') if (git / 'packed-refs').is_file() else {}
                head = (git / ref).read_text().strip() if (git / ref).is_file() else refs.get(ref, '')
            return seen(head, 'metadata') if re.fullmatch('[0-9a-f]{40}', head) else unknown('HEAD is not a commit')
        except FileNotFoundError:
            return missing(str(git) + ' is absent')
        except OSError as e:
            return unknown('Oh My Zsh checkout not readable here: ' + type(e).__name__)
    if tool == 'node':
        # Root-owned, so running it here is safe from any context.
        rc, out = capture(['/usr/bin/node', '--version'], timeout=20)
        m = re.match(r'v?(\d+)\.', out or '')
        if rc == 0 and m:
            return seen(m.group(1), 'executable')
        return missing('/usr/bin/node is absent') if not pathlib.Path('/usr/bin/node').exists() else \
            unknown('/usr/bin/node did not answer')
    target, verdict = _entry(LAUNCHERS[tool])
    if verdict:
        return verdict
    if tool == 'claude':
        m = re.fullmatch(VERSION, target.name)
        return seen(m.group(1), 'metadata') if m and target.parent.name == 'versions' else \
            unknown('the claude launcher points at ' + str(target))
    if tool == 'junie':
        current, verdict = _entry(HOME / '.local/share/junie/current')
        if verdict:
            return missing('incomplete Junie installation: ' + verdict['reason']) if verdict['state'] == 'missing' else verdict
        return seen(current.name, 'metadata')
    if tool == 'agy':
        version = agy_version_path(target)
        if version is None:
            return unknown('the agy launcher points at ' + str(target))
        if target.name == 'launch-agy':
            binary = target.with_name('agy')
            resolved, verdict = _entry(binary)
            if verdict:
                return verdict
            if resolved != binary:
                return unknown('the agy binary points outside its version: ' + str(resolved))
        return seen(version, 'metadata')
    # The package the launcher resolves into, in the locked tree or an older global install.
    for folder in target.parents:
        if folder == NPM_PREFIX or NPM_PREFIX not in folder.parents:
            break
        package = folder / 'package.json'
        try:
            meta = json.loads(package.read_text())
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as e:
            return unknown(str(package) + ' not readable: ' + type(e).__name__)
        if isinstance(meta, dict) and meta.get('name') == NPM_PACKAGES[tool]:
            version = meta.get('version')
            return seen(version, 'metadata') if isinstance(version, str) else unknown(str(package) + ' has no version')
    return missing('incomplete npm installation: ' + str(LAUNCHERS[tool]) + ' resolves outside a ' + NPM_PACKAGES[tool]
                   + ' package')


PATTERNS = {'junie': r'\(([\d.]+)\)'}
#: The tools whose own launcher an executing observation runs: the owner-installed ones. Orca, Hermes and Pod
#: are read from their markers, Oh My Zsh from its checkout, and node is root's own package.
EXECUTED = ('claude', 'agy', 'pnpm', 'codex', 'vercel', 'neonctl')


def observe(tool, execute=False, confined=False):
    """One tool: present, missing or unknown, with its source and a bounded reason.

    Identity comes from files. With execute, the launcher is also run by its absolute path as
    the owner, and must agree: that is what `update pins` publishes. Only an owner context may
    execute (a no-new-privileges sandbox never runs owner-installed code here). `confined` is CE's own
    verification unit (om_maintenance_inputs `versions`): there the unit's properties are the confinement,
    so the launcher runs although no new privileges are allowed."""
    found = _metadata(tool)
    if not execute or found['state'] != 'present' or tool not in EXECUTED:
        return found
    if _restricted() and not confined:
        # What must have run cannot be answered here: never pass the files off as a run.
        return unknown(tool + ' files show ' + str(found['value']) + '; not executed in this restricted context')
    env = ['/usr/bin/env', 'PATH=' + ROOT_PATH]
    if tool == 'agy':
        env.append(AGY_NO_UPDATE)
    rc, out = capture(as_owner([*env, str(LAUNCHERS[tool]), '--version']), timeout=20)
    m = re.search(PATTERNS.get(tool, VERSION), out or '') if rc == 0 else None
    if not m:
        return unknown(tool + ' did not run: exit ' + str(rc) + ' ' + (out or '').strip()[:120])
    if m.group(1) != found['value']:
        if tool == 'agy':
            return unknown(f"agy may have updated itself in place: runs {m.group(1)}, "
                           f"installed folder says {found['value']}. Repair with sudo omctl host update apply --only agy.")
        return unknown(tool + ' runs ' + m.group(1) + ' but its files say ' + str(found['value']))
    return seen(found['value'], 'executable')


def _restricted() -> bool:
    try:
        return any(line.split()[1] == '1' for line in pathlib.Path('/proc/self/status').read_text().splitlines()
                   if line.startswith('NoNewPrivs:'))
    except (OSError, IndexError):
        return True


import om_inventory as _inventory
TOOLS = tuple(_inventory.TOOLS)


def observations(execute=False) -> dict:
    return {tool: observe(tool, execute) for tool in TOOLS}


def installed_versions(execute=True) -> dict:
    """Each managed tool's identity, None where it is missing or could not be read. `update pins`
    publishes from this, so by default every tool must also have run and agreed."""
    return {tool: o['value'] for tool, o in observations(execute).items()}


def hermes_identity(doc):
    """The reviewed Hermes pin as its scalar identity, or None when the release pins none."""
    value = doc.get('hermes') if isinstance(doc, dict) else None
    return value['tag'] + '+' + value['commit'] if isinstance(value, dict) else None


def kit_row(reviewed: str | None, installed: str | None) -> dict:
    """The kit's own row: the installed release against the reviewed one."""
    verdict = (UNKNOWN if installed is None or reviewed is None else
               CURRENT if installed == reviewed else DRIFTED)
    return {'tool': 'kit', 'reviewed': reviewed, 'installed': installed, 'verdict': verdict}


def pin_entries(doc):
    """All supported reviewed pin paths, including both pnpm entries."""
    entries = [(('oh_my_zsh', 'commit'), 'oh-my-zsh', doc['oh_my_zsh']['commit']),
               (('orca',), 'orca', doc['orca']), (('claude',), 'claude', doc['claude']),
               (('junie_build',), 'junie', doc['junie_build']),
               (('agy',), 'agy', doc['agy']),
               (('pnpm',), 'pnpm', doc['pnpm']), (('node_major',), 'node', str(doc['node_major']))]
    names = {'pnpm': 'pnpm', '@openai/codex': 'codex',
             'vercel': 'vercel', 'neonctl': 'neonctl'}
    for package, value in doc['npm_packages'].items():
        if package not in names:
            raise ValueError('No installed-version probe for pinned package ' + package)
        entries.append((('npm_packages', package), names[package], value))
    if doc.get('hermes') is not None:
        # One atomic pin: tag, peeled commit and interpreter move together.
        entries.append((('hermes',), 'hermes', hermes_identity(doc)))
    if doc.get('pod') is not None:
        entries.append((('pod',), 'pod', doc['pod']['version']))
    return entries


def version_key(value):
    """Numeric releases/builds with SemVer prerelease ordering; never lexical version order."""
    match = re.fullmatch(r'v?(\d+(?:\.\d+)*)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?', str(value))
    if not match:
        raise ValueError('Unrecognized version ' + repr(value))
    numbers = tuple(int(n) for n in match[1].split('.'))
    numbers = numbers + (0,) * max(0, 4 - len(numbers))
    pre = match[2]
    parts = pre.split('.') if pre else []
    if any(not part or (part.isdigit() and len(part) > 1 and part.startswith('0')) for part in parts):
        raise ValueError('Invalid prerelease version ' + repr(value))
    return numbers, pre is None, tuple((0, int(n)) if n.isdigit() else (1, n) for n in parts)


def version_order(installed, reviewed, tool):
    """-1 older, 0 equal, 1 newer; an unanswerable comparison raises."""
    if installed is None or reviewed is None:
        raise ValueError('installed or reviewed version is unreadable')
    if tool == 'oh-my-zsh':
        if not all(re.fullmatch(r'[0-9a-f]{40}', str(v)) for v in (installed, reviewed)):
            raise ValueError('oh-my-zsh: expected full commit IDs')
        if installed == reviewed:
            return 0
        args = ['git', '-C', str(HOME / '.oh-my-zsh'), 'merge-base', '--is-ancestor']
        forward = capture(as_owner([*args, reviewed, installed]), timeout=20)[0]
        backward = capture(as_owner([*args, installed, reviewed]), timeout=20)[0]
        if forward == 0 and backward == 1:
            return 1
        if backward == 0 and forward == 1:
            return -1
        raise ValueError('oh-my-zsh: commits diverge or ancestry is unavailable; inspect/update the checkout first')
    if tool == 'hermes':
        (itag, _, icommit), (rtag, _, rcommit) = str(installed).partition('+'), str(reviewed).partition('+')
        import om_hermes_paths as hp
        if bool(hp.CALENDAR_TAG.fullmatch(itag)) != bool(hp.CALENDAR_TAG.fullmatch(rtag)):
            raise ValueError('hermes: calendar and semantic release tags require a reviewed migration; '
                             'their numeric values do not establish upgrade order')
        left, right = version_key(itag), version_key(rtag)
        if left == right and icommit != rcommit:
            raise ValueError('hermes: tag ' + rtag + ' names another commit than the one installed; a moved tag is '
                             'reviewed, never published')
        return (left > right) - (left < right)
    left, right = version_key(installed), version_key(reviewed)
    return (left > right) - (left < right)


def is_tool_digest_error(error: str) -> bool:
    """Whether an inspect_pins error is a per-tool digest/verification block (not a probe/integrity error)."""
    tool, sep, rest = str(error).partition(': ')
    return bool(sep and tool and tool != 'digests' and rest.startswith('digests: '))


def inspect_pins(doc):
    """Fresh snapshot plus directional pin differences; inspect every pin before deciding."""
    details = observations(execute=True)
    observed = {tool: observation['value'] for tool, observation in details.items()}
    newer, older, errors = [], [], []
    for path, name, reviewed in pin_entries(doc):
        if name == 'junie':
            continue  # deliberately unmanaged until the checked installer is available
        value = observed.get(name)
        if name == 'hermes':
            # Hermes is optional and activated on its own: not installed, or a staged newer pin
            # waiting for `host hermes restart apply`, is neither an error nor a maintenance
            # offer, and never holds back the other tools' pins. A moved tag still is an error.
            try:
                if value is None or version_order(value, reviewed, name) < 0:
                    continue
            except ValueError:
                pass
        try:
            if name == 'agy' and value is None and details.get(name):
                raise ValueError(details[name]['reason'])
            if name == 'pod':
                material = pod_material()
                if material.get('managed_by') == 'os':
                    continue
                if material['version'] != value:
                    raise ValueError('Pod changed during pin inspection')
            order = version_order(value, reviewed, name)
            if name == 'pod':
                if not order and material['bundle_digest'] != doc['pod']['bundle_digest']:
                    raise ValueError('same-version Pod bytes differ from the reviewed bundle; review, do not repin')
            if order:
                pin = {'path': list(path), 'reviewed': int(reviewed) if name == 'node' else reviewed,
                       'candidate': int(value) if name == 'node' else value}
                if name == 'hermes':
                    # The pin is written back whole, from the installed release's own marker.
                    import om_hermes_update
                    candidate = om_hermes_update.installed_pin()
                    if candidate is None or hermes_identity({'hermes': candidate}) != value:
                        raise ValueError('the installed Hermes marker changed during inspection')
                    pin.update(reviewed=doc['hermes'], candidate=candidate)
                if name == 'pod' and order > 0:
                    try:
                        pin.update(reviewed=doc['pod'], candidate=published_pod_pin(value, doc['pod']['repo']))
                    except (OSError, ValueError) as error:
                        errors.append('pod: digests: ' + str(error)[:200])
                        continue
                elif name == 'pod':
                    pin['reviewed'] = doc['pod']
                (newer if order > 0 else older).append(pin)
        except (OSError, ValueError) as error:
            errors.append(name + ': ' + str(error))
    extra, failed = derived_pins(doc, newer)
    if failed:
        if any(not is_tool_digest_error(err) for err in failed):
            newer, extra = [], []
        else:
            from om_machine_update import pin_label
            blocked_tools = {err.partition(': ')[0] for err in failed}
            newer = [pin for pin in newer if pin_label(pin['path']) not in blocked_tools]
    return observed, newer + extra, older, errors + failed


def pin_report(doc, observed, newer, older, errors):
    from om_machine_update import pin_label
    changed = {pin_label(pin['path']) for pin in newer}
    behind = {pin_label(pin['path']) for pin in older}
    rows, seen_names = [], set()
    for _, name, reviewed in pin_entries(doc):
        if name in seen_names:
            continue
        seen_names.add(name)
        value = observed.get(name)
        failures = [error for error in errors if error.startswith(name + ':')]
        if name in changed:
            failures += [error for error in errors if error.startswith('digests:')]
        if failures:
            state, reason = 'blocked', '; '.join(failures)
        elif name in changed:
            state, reason = 'included', 'newer installed material verified for publication'
        elif name in behind:
            state, reason = 'blocked', 'installed version is older; maintenance is required'
        elif name == 'hermes' and value != reviewed:
            state, reason = 'skipped', 'optional service is absent or awaiting activation'
        elif name == 'pod' and value is not None and _pod_is_managed():
            state, reason = 'skipped', 'managed by OS release; pin publication disabled'
        elif value == reviewed:
            state, reason = 'unchanged', 'matches reviewed pins'
        else:
            state, reason = 'blocked', 'installed identity cannot be established'
        rows.append({'tool': name, 'state': state, 'installed': value, 'reviewed': reviewed, 'reason': reason})
    return rows


def _pod_is_managed() -> bool:
    import om_pod_install
    return om_pod_install.is_os_managed(HOME, env={})


def verify_pod_pin(pin):
    material = pod_material()
    if material['version'] != pin['version'] or material['bundle_digest'] != pin['bundle_digest']:
        raise ValueError('Installed Pod bytes differ from the selected version and bundle digest')
    return {'version': material['version'], 'digest': material['bundle_digest']}


#: Pod 0.22's installer derives its bundle from the directory itself (installer.bundle_files): VERSION and every
#: file with one of these suffixes, in every directory but __pycache__. Nothing is listed by hand any more.
POD_BUNDLE_SUFFIXES = ('.py', '.md', '.json', '.yaml')
#: What a Pod bundle cannot be without: the installer's own minimum, the package and the launcher's script.
POD_BUNDLE_REQUIRED = frozenset({'VERSION', 'SKILL.md', '__init__.py', 'scripts/pod.py'})


def pod_bundle_name(name):
    """Whether this path inside the bundle is one Pod's installer digests: the same rule as its directory walk."""
    parts = name.split('/')
    return '__pycache__' not in parts[:-1] and (parts[-1] == 'VERSION' or parts[-1].endswith(POD_BUNDLE_SUFFIXES))


def pod_material():
    """Read only data from the installed bundle; never import or run owner-writable Pod.

    The file list is the one Pod 0.22's installer walks, read here through directory descriptors that never
    follow a link; any link in the bundle is refused. The digest is the installer's own formula, and the
    native install record must name exactly this version and digest."""
    import hashlib
    import stat
    root = HOME / '.agents/skills/pod'
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC

    def opened(path):
        """A descriptor of this directory, every component opened without following a link."""
        parent = os.open('/', flags)
        try:
            for part in path.parts[1:]:
                child = os.open(part, flags, dir_fd=parent)
                os.close(parent)
                parent = child
        except BaseException:
            os.close(parent)
            raise
        return parent

    def read(path, limit=2 * 1024 * 1024):
        parent = opened(path.parent)
        try:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
        finally:
            os.close(parent)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                raise ValueError('unsafe/oversized Pod material')
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError('oversized Pod material')
        return data

    version = read(root / 'VERSION', 128).decode('ascii').strip()
    try:
        version_key(version)
    except ValueError as error:
        raise ValueError('malformed Pod version') from error
    names, pending, entries = [], [('', opened(root))], 0
    try:
        while pending:
            prefix, fd = pending.pop()
            try:
                with os.scandir(fd) as listing:
                    for entry in listing:
                        entries += 1
                        if entries > 4096:
                            raise ValueError('Pod bundle directory exceeds the inspection limit')
                        name = prefix + entry.name
                        if entry.is_symlink():
                            raise ValueError('unsafe Pod material: ' + name + ' is a link')
                        if entry.is_dir(follow_symlinks=False):
                            if entry.name == '__pycache__':
                                continue
                            if name.count('/') >= 8:
                                raise ValueError('Pod bundle directory exceeds the inspection depth')
                            pending.append((name + '/', os.open(entry.name, flags, dir_fd=fd)))
                        elif pod_bundle_name(name):
                            names.append(name)
            finally:
                os.close(fd)
    finally:
        for _, fd in pending:
            os.close(fd)
    if not 1 <= len(names) <= 512 or not POD_BUNDLE_REQUIRED <= set(names):
        raise ValueError('unsafe/incomplete Pod bundle names')
    digest, blobs, total = hashlib.sha256(), {}, 0
    for name in sorted(names):
        data = read(root / name)
        total += len(data)
        if total > 32 * 1024 * 1024:
            raise ValueError('Pod bundle exceeds the aggregate inspection limit')
        if name == 'VERSION' and data.decode('ascii').strip() != version:
            raise ValueError('Pod bundle version changed during inspection')
        digest.update(name.encode() + b'\0' + len(data).to_bytes(8, 'big') + data)
        blobs['skills/pod/' + name] = hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest()
    identity = digest.hexdigest()
    import om_pod_install
    record = json.loads(read(HOME / '.local/share/pod/install.json', 65536))
    schema = record.get('schema') if isinstance(record, dict) else None
    managed = (schema == om_pod_install.RECEIPT_SCHEMA and record.get('managed_by') == 'os'
               and om_pod_install._valid_os_release(record.get('os_release')))
    if (not isinstance(record, dict) or (schema != 'pod-install/v1' and not managed)
            or record.get('status') != 'installed' or not isinstance(record.get('target'), dict)
            or record['target'] != {'version': version, 'digest': identity}):
        raise ValueError('Pod install marker does not match the actual installed bundle')
    out = {'version': version, 'bundle_digest': identity, 'blobs': blobs}
    if managed:
        out.update(managed_by='os', os_release=record['os_release'])
    return out


#: The most published Pod commits one pin lookup inspects, published main included.
POD_PIN_CANDIDATES = 400


def published_pod_pin(version, repo):
    """Find the exact installed bundle in retained published main, then verify its SHA256 bytes.

    A published commit holds the bundle only when its skills/pod files, selected as Pod's installer selects
    them, are exactly the installed ones with the same blob ids. Current published main is inspected first,
    then the commits that changed the bundle or the root VERSION its skills/pod/VERSION link names, the two
    histories newest first in turn. A release that changed only the root VERSION never appears in the
    bundle's own path history. Each commit is inspected once, each history is read to four pages at most,
    and at most POD_PIN_CANDIDATES commits are inspected in all, published main included; past either bound
    nothing is published."""
    import itertools
    import om_machine_update as mu
    from om_project_create import origin_matches
    if not origin_matches(repo, 'pod'):
        raise ValueError('Pod pin repository is not the registered GitHub identity')
    material = pod_material()
    if material['version'] != version:
        raise ValueError('Pod changed during pin inspection')
    published = json.loads(mu._command(['gh', 'api', 'repos/j3w1/pod/commits/main']))
    head = published.get('sha') if isinstance(published, dict) else None
    if not isinstance(head, str) or not re.fullmatch(r'[0-9a-f]{40}', head):
        raise ValueError('Pod published main identity is malformed')

    def pin_at(commit):
        """The pin when this published commit holds exactly the installed bundle, else None."""
        tree = json.loads(mu._command(['gh', 'api', 'repos/j3w1/pod/git/trees/' + commit + '?recursive=1']))
        if not isinstance(tree, dict) or tree.get('truncated') is not False or not isinstance(tree.get('tree'), list):
            raise ValueError('Pod published tree coverage is incomplete')
        blobs, paths, modes = {}, set(), {}
        for entry in tree['tree']:
            if (not isinstance(entry, dict) or entry.get('type') not in ('blob', 'tree', 'commit')
                    or not isinstance(entry.get('path'), str)
                    or entry['path'] in paths or not isinstance(entry.get('sha'), str)
                    or not re.fullmatch(r'[0-9a-f]{40}', entry['sha'])):
                raise ValueError('Pod published tree identities are malformed/duplicated')
            paths.add(entry['path'])
            modes[entry['path']] = entry.get('mode')
            if entry['type'] == 'blob':
                if entry['path'] in material['blobs'] and entry.get('mode') not in ('100644', '100755'):
                    import hashlib
                    link = b'../../VERSION'
                    link_oid = hashlib.sha1(b'blob ' + str(len(link)).encode() + b'\0' + link).hexdigest()
                    if (entry['path'] != 'skills/pod/VERSION' or entry.get('mode') != '120000'
                            or entry['sha'] != link_oid):
                        raise ValueError('Pod published bundle member is not a regular file')
                blobs[entry['path']] = entry['sha']
        if modes.get('skills/pod/VERSION') == '120000':
            if modes.get('VERSION') not in ('100644', '100755') or 'VERSION' not in blobs:
                raise ValueError('Pod published VERSION link target is not a regular file')
            blobs['skills/pod/VERSION'] = blobs['VERSION']
        # Pod derives its file list from the directory, so a published commit with one more bundle file is
        # another bundle even when every installed file matches.
        listed = {path for path in blobs if path.startswith('skills/pod/')
                  and pod_bundle_name(path.removeprefix('skills/pod/'))}
        if listed != set(material['blobs']) or not all(blobs.get(path) == oid
                                                       for path, oid in material['blobs'].items()):
            return None
        verify_pod_archive(mu.fetch('https://codeload.github.com/j3w1/pod/tar.gz/' + commit,
                                    limit=32 * 1024 * 1024), material)
        pin = {'repo': repo, 'commit': commit, 'version': version, 'bundle_digest': material['bundle_digest']}
        verify_pod_published(pin)
        return pin

    pin = pin_at(head)
    if pin:
        return pin
    seen, histories = {head}, ['skills%2Fpod', 'VERSION']
    for page in range(1, 5):
        listed = []
        for path in histories:
            rows = json.loads(mu._command(['gh', 'api',
                                          'repos/j3w1/pod/commits?sha=' + head
                                          + '&path=' + path + '&per_page=100&page=' + str(page)]))
            if not isinstance(rows, list) or len(rows) > 100:
                raise ValueError('Pod published commit coverage is unavailable')
            commits = [row.get('sha') if isinstance(row, dict) else None for row in rows]
            if not all(isinstance(commit, str) and re.fullmatch(r'[0-9a-f]{40}', commit) for commit in commits):
                raise ValueError('Pod published commit identity is malformed')
            listed.append((path, commits))
        for commit in itertools.chain.from_iterable(itertools.zip_longest(*(commits for _, commits in listed))):
            if commit is None or commit in seen:
                continue
            if len(seen) >= POD_PIN_CANDIDATES:
                raise ValueError('Pod published bundle candidates exceed the bounded inspection coverage of '
                                 + str(POD_PIN_CANDIDATES) + ' commits')
            seen.add(commit)
            pin = pin_at(commit)
            if pin:
                return pin
        histories = [path for path, commits in listed if len(commits) == 100]
        if not histories:
            break
        if page == 4:
            raise ValueError('Pod published bundle history exceeds the bounded inspection coverage')
    raise ValueError('Installed Pod bytes do not match a retained published main bundle; no pin will be published')


def verify_pod_published(pin):
    from om_machine_update import _command
    from om_project_create import origin_matches
    if not origin_matches(pin.get('repo'), 'pod') or not re.fullmatch(r'[0-9a-f]{40}', str(pin.get('commit'))):
        raise ValueError('Pod publication identity is malformed')
    comparison = json.loads(_command(['gh', 'api', 'repos/j3w1/pod/compare/' + pin['commit'] + '...main']))
    if (not isinstance(comparison, dict) or comparison.get('status') not in ('ahead', 'identical')
            or not isinstance(comparison.get('merge_base_commit'), dict)
            or comparison['merge_base_commit'].get('sha') != pin['commit']):
        raise ValueError('Pod source commit is not retained in current published main')


def verify_pod_archive(raw, material):
    import hashlib
    import io
    import tarfile
    wanted, contents, total = material['blobs'], {}, 0
    seen, version_link = set(), False
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode='r|gz') as archive:
            for index, member in enumerate(archive):
                total += member.size
                if index >= 10000 or total > 64 * 1024 * 1024:
                    raise ValueError('Pod published archive exceeds the inspection limit')
                path = member.name.partition('/')[2]
                if path not in wanted and path != 'VERSION':
                    if (path.startswith('skills/pod/') and not member.isdir()
                            and pod_bundle_name(path.removeprefix('skills/pod/'))):
                        raise ValueError('Pod published bundle holds a file the installed bundle lacks')
                    continue
                if path in seen or not 0 <= member.size <= 2 * 1024 * 1024:
                    raise ValueError('Pod published bundle member is unsafe')
                seen.add(path)
                if path == 'skills/pod/VERSION' and member.issym() and member.linkname == '../../VERSION':
                    version_link = True
                    continue
                if not member.isfile():
                    raise ValueError('Pod published bundle member is unsafe')
                stream = archive.extractfile(member)
                if stream is None:
                    raise ValueError('Pod published bundle member is unreadable')
                contents[path] = stream.read(member.size + 1)
    except (tarfile.TarError, EOFError) as error:
        raise ValueError('Pod published archive is malformed') from error
    if version_link:
        if 'VERSION' not in contents:
            raise ValueError('Pod published VERSION link target is missing')
        contents['skills/pod/VERSION'] = contents['VERSION']
    contents.pop('VERSION', None)
    if set(contents) != set(wanted):
        raise ValueError('Pod published bundle is incomplete')
    digest = hashlib.sha256()
    for path, data in sorted(contents.items()):
        name = path.removeprefix('skills/pod/')
        digest.update(name.encode() + b'\0' + len(data).to_bytes(8, 'big') + data)
    if digest.hexdigest() != material['bundle_digest']:
        raise ValueError('Pod published bundle SHA256 differs from installed material')


def derived_pins(doc, newer):
    """The digest pins that move with a newer version pin, each verified independently before it is offered:
    a version is never published without the exact bytes a replay will demand, and one tool's digest
    verification failure blocks only that tool."""
    import om_machine_update as mu
    moved = {tuple(p['path']): p['candidate'] for p in newer}
    out, errors = [], []
    if ('claude',) in moved:
        version = moved[('claude',)]
        installed = mu._owner_file_sha256(HOME / '.local/share/claude/versions' / version)
        if installed is None:
            errors.append('claude: the installed Claude ' + version + ' cannot be read as a regular file of the owner')
        else:
            try:
                digest = mu.claude_digest(version)
            except (OSError, ValueError, KeyError, TypeError) as error:
                errors.append('claude: digests: ' + str(error)[:200])
            else:
                if installed != digest:
                    errors.append('claude: the installed Claude ' + version + ' is not the binary Anthropic publishes')
                else:
                    out.append({'path': ['claude_sha256'], 'reviewed': doc.get('claude_sha256'), 'candidate': digest})
    if ('junie_build',) in moved:
        try:
            out.append({'path': ['junie_sha256'], 'reviewed': doc.get('junie_sha256'),
                        'candidate': mu.junie_published(moved[('junie_build',)])['sha256']})
        except (OSError, ValueError, KeyError, TypeError) as error:
            errors.append('junie: digests: ' + str(error)[:200])
    if ('agy',) in moved:
        version = moved[('agy',)]
        installed = mu._owner_file_sha256(HOME / '.local/share/agy/versions' / version / 'agy')
        if installed is None:
            errors.append('agy: the installed agy ' + version + ' cannot be read as a regular file of the owner')
        else:
            try:
                published = mu.agy_published()
                if published['version'] != version:
                    raise ValueError('Google publishes Antigravity CLI ' + published['version'] + ', not ' + version)
                url, sha512 = published['url'], published['sha512']
            except (OSError, ValueError, KeyError, TypeError) as error:
                errors.append('agy: digests: ' + str(error)[:200])
            else:
                out.extend([
                    {'path': ['agy_url'], 'reviewed': doc.get('agy_url'), 'candidate': url},
                    {'path': ['agy_sha512'], 'reviewed': doc.get('agy_sha512'), 'candidate': sha512},
                    {'path': ['agy_sha256'], 'reviewed': doc.get('agy_sha256'), 'candidate': installed},
                ])
    if ('orca',) in moved:
        try:
            import om_orca_update
            selected = om_orca_update.published_release(moved[('orca',)])
            orca_pins = [{'path': [key], 'reviewed': doc.get(key), 'candidate': selected[field]}
                         for key, field in (('orca_sha256', 'sha256'), ('orca_size', 'size'))]
            out.extend(orca_pins)
        except (OSError, ValueError, KeyError, TypeError) as error:
            errors.append('orca: digests: ' + str(error)[:200])
    return out, errors


def _profile_map(value):
    profiles = value.get('profiles') if isinstance(value, dict) else None
    if isinstance(profiles, dict) and all(isinstance(spec, str) for spec in profiles.values()):
        return profiles
    return None


def _profile_digest(profiles):
    encoded = json.dumps(profiles, sort_keys=True, separators=(',', ':')).encode()
    return hashlib.sha256(encoded).hexdigest()


def _pod_profile_row(kit):
    """Compare the whole profile, including its ordered refusal routes, against the installed seed."""
    from om_pod_reads import successful_status

    row = dict(tool='pod-profiles', reviewed=None, installed=None, verdict=UNKNOWN,
               source='pod config --json', reason='Installed Pod profile seed unavailable')
    try:
        expected = _profile_map(successful_status(0, (kit / 'templates/pod-profiles.json').read_bytes()))
    except OSError:
        return row
    if expected is None:
        return row
    row['reviewed'] = _profile_digest(expected)
    if _restricted():
        row['reason'] = 'Pod config is not executed in a restricted context'
        return row
    command = as_owner(['/usr/bin/env', '-i', 'HOME=' + str(HOME), 'PATH=' + ROOT_PATH,
                        pod_bin(HOME), 'config', '--json'])
    rc, output = capture(command, timeout=5, stdin=subprocess.DEVNULL)
    document = successful_status(rc, output)
    actual = _profile_map(document) if document and document.get('status') == 'ok' else None
    if actual is None:
        row['reason'] = 'Pod config profiles unavailable'
        return row
    row.update(installed=_profile_digest(actual), verdict=CURRENT if actual == expected else DRIFTED,
               reason='' if actual == expected else 'Profile names, scope or ordered normal/refusal routes differ')
    return row


def compare(kit: pathlib.Path, installed_kit: str | None = None,
            reviewed_kit: str | None = None, execute=False, observed=None, profile_drift=False) -> list[dict]:
    """One row per pinned tool: reviewed value, installed value, verdict.

    The kit's installed value is supplied by the caller, from the installed tree's own
    release record, never copied from the reviewed value: a row that can only read
    CURRENT hides exactly the drift it exists to show. A caller that cannot name the
    installed kit gets UNKNOWN, not a pass. `observed` replaces this process's observation of those
    tools (the confined verification unit's checked answer).
    `profile_drift` adds the owner-facing report row using the installed kit and a live Pod config read.
    """
    p = pins(kit)
    seen_ = observations(execute)
    seen_.update(observed or {})
    observed = {tool: o['value'] for tool, o in seen_.items()}
    reviewed = [('kit', _kit_version(kit) if reviewed_kit is None else reviewed_kit)]
    for tool, d in _inventory.TOOLS.items():
        value = _inventory.pin_value(p, d['pin'])
        if tool == 'hermes':
            if value is not None:
                reviewed.append((tool, hermes_identity(p)))
        elif tool == 'pod':
            if seen_.get('pod', {}).get('managed_by') == 'os':
                reviewed.append((tool, 'managed by OS'))
            elif p.get('pod') is not None:
                reviewed.append((tool, value))
        else:
            reviewed.append((tool, str(value) if tool == 'node' else value))
    rows = [(name, value, installed_kit if name == 'kit' else observed.get(name)) for name, value in reviewed]
    out = []
    for name, reviewed, installed in rows:
        if name == 'kit' and installed is None:
            verdict = UNKNOWN             # nothing could say what release is installed
            out.append({'tool': name, 'reviewed': reviewed, 'installed': installed, 'verdict': verdict})
            continue
        o = seen_.get(name, {'state': 'present', 'source': 'marker', 'reason': ''})
        if name == 'pod' and o.get('managed_by') == 'os':
            verdict = CURRENT
            o = dict(o, reason='managed by OS')
        elif reviewed is None:
            verdict = UNKNOWN
        elif installed is None:
            # Absent only when that was proven; a probe that could not answer is not a verdict.
            verdict = MISSING if o['state'] == 'missing' else UNKNOWN
        elif installed == reviewed:
            verdict = CURRENT
            if name == 'pod':
                digest = o.get('bundle_digest')
                verdict = UNKNOWN if digest is None else CURRENT if digest == p['pod']['bundle_digest'] else DRIFTED
        else:
            verdict = DRIFTED
        row = {'tool': name, 'reviewed': reviewed, 'installed': installed, 'verdict': verdict}
        if name != 'kit':
            row.update(source=o['source'], reason=o['reason'])
        out.append(row)
        if name == 'pod' and profile_drift:
            out.append(_pod_profile_row(kit))
    return out


def drifted(rows) -> list[dict]:
    """The tools a maintenance run could bring into line.

    Never the kit: machine maintenance does not install one, so listing it here would name a
    remedy that cannot work. A kit difference is reported beside the tools, under the
    release, and it is `update apply` that resolves it.
    """
    # Pod is installed from its pin and then maintained by Pod itself; --missing restores it.
    return [r for r in rows if r['tool'] not in ('kit', 'pod', 'pod-profiles', 'junie') and r['verdict'] in (DRIFTED, MISSING)]


VERDICT_ROLE = {CURRENT: 'ok', DRIFTED: 'warn', MISSING: 'error', UNKNOWN: 'muted'}


def render(rows, style=None) -> str:
    """One aligned row per tool; the verdict is coloured when `style` is styled."""
    if not rows:
        return 'No pinned tools could be compared.'
    width = max(len(r['tool']) for r in rows)
    lines = []
    for r in rows:
        shown = r['installed'] or '-'
        if r['tool'] == 'oh-my-zsh':
            shown = shown[:7]
        if r['tool'] == 'hermes':
            shown = shown.split('+')[0]
        note = r['verdict']
        if r['verdict'] == UNKNOWN and r.get('reason'):
            note = 'not tested: ' + r['reason'][:60]
        if r['verdict'] == DRIFTED:
            note = 'drifted (reviewed ' + ((r['reviewed'] or '?').split('+')[0] if r['tool'] == 'hermes'
                                           else (r['reviewed'] or '?')[:12]) + ')'
        if r['tool'] == 'junie':
            note = 'not installed' if r['verdict'] == MISSING else 'left unchanged' if r['installed'] else 'unknown'
        if style is not None:
            note = style.paint(note, 'muted' if r['tool'] == 'junie' else VERDICT_ROLE.get(r['verdict'], ''))
        lines.append('%-*s  %-12s  %s' % (width, r['tool'], shown[:12], note))
    return '\n'.join(lines)
