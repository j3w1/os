"""OM Hermes: the fixed names, paths, pin shape and unit properties every Hermes module shares.

Shared data and helpers. Hermes is optional: no module
outside the ce_hermes* family imports this one at load time, so a release without the
Hermes pin leaves CE administration, Pod and Orca whole.

The unit properties live here, not in ce_policy: ce_policy is Orca-affecting source, and
editing it would announce an Orca policy activation for drop-ins that did not change.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import subprocess

from ce_core import GITHUB_USER, HOME as OWNER_HOME, OWNER
from ce_roles_thin import browser_server_env

USER = GROUP = 'ce-hermes'
HOME = pathlib.Path('/home/ce-hermes')
HERMES_HOME = HOME / '.hermes'
WORKSPACE = HOME / 'workspace'
PRESERVE = pathlib.Path('/home/ce-hermes-preserve')
ROOT = pathlib.Path('/opt/ce-hermes')
RELEASES = ROOT / 'releases'
CURRENT = ROOT / 'current'
STAGED = ROOT / 'staged'
MARKER = 'VERSION.json'
BUILD_CACHE = pathlib.Path('/var/cache/ce-hermes-build')
MANAGED_DIR = pathlib.Path('/etc/hermes')
MANAGED = MANAGED_DIR / 'config.yaml'
#: Hermes's managed .env: applied last, over its own .env, at every load (and every turn).
MANAGED_ENV = MANAGED_DIR / '.env'
SETTINGS = pathlib.Path('/etc/ce-dev/hermes.json')
KEYS = pathlib.Path('/etc/ce-dev/hermes')
DEPLOY_KEY = KEYS / 'deploy_key'
#: The Telegram bot token, root-only, loaded into ce-hermes.service with EnvironmentFile=.
TELEGRAM_ENV = KEYS / 'telegram.env'
STATE = pathlib.Path('/var/lib/ce-dev/hermes')
JOURNAL = STATE / 'update'
SCOPES = STATE / 'scopes'
LEDGER = STATE / 'tasks.json'
PRESERVATIONS = STATE / 'preservations.jsonl'
BOUNDARY = STATE / 'boundary.json'
#: The activation state of CE's administrator mode, root-owned. Absent: every rendering below is
#: exactly the 2.29.3 one. Written only by the owner's activation (docs/agents/HERMES.md).
ADMIN_STATE = STATE / 'admin-mode.json'
#: The protected environment: Hermes edits user.env; root renders effective.env from it, which the
#: units bind read-only over Hermes's own .env (and empty.env over .op.env).
USER_ENV = HERMES_HOME / 'user.env'
ENV_DIR = STATE / 'env'
EFFECTIVE_ENV = ENV_DIR / 'effective.env'
EMPTY_ENV = ENV_DIR / 'empty.env'
REFUSED_ENV = ENV_DIR / 'refused.json'
ENV_PATH_UNIT = 'ce-hermes-env.path'
ENV_SERVICE_UNIT = 'ce-hermes-env.service'
#: The unit file the install writes, rendered from the template and the activation state.
INSTALLED_UNIT = pathlib.Path('/etc/systemd/system') / 'ce-hermes.service'
LOCK = '/run/ce-hermes-management.lock'
SOCKET = pathlib.Path('/run/ce-hermes/broker.sock')
UNIT = 'ce-hermes.service'
SLICE = 'ce-hermes.slice'
BROKER_SOCKET = 'ce-hermes-broker.socket'
BROKER_UNIT = 'ce-hermes-broker@.service'
UNITS = (UNIT, SLICE, BROKER_SOCKET, BROKER_UNIT)
PREFIX = {'chat': 'ce-hermes-chat-', 'task': 'ce-hermes-task-', 'build': 'ce-hermes-build-',
          'probe': 'ce-hermes-probe-', 'snapshot': 'ce-hermes-snap-', 'observe': 'ce-hermes-observe-',
          'investigate': 'ce-hermes-investigate-'}
CHAT_UNIT = re.compile(r'ce-hermes-chat-[a-f0-9]{12}\.service\Z')
#: Historical investigation-unit recognition only; the model-free monitor starts no new Hermes investigator.
INVESTIGATE_UNIT = re.compile(r'ce-hermes-investigate-[0-9a-f]{8}\.service\Z')
UPSTREAM = 'https://github.com/NousResearch/hermes-agent.git'
UPSTREAM_API = 'https://api.github.com/repos/NousResearch/hermes-agent/releases/latest'
# GitHub's published SSH host key (api.github.com/meta), pinned for the state repository.
GITHUB_HOST_KEY = 'github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl'
INSTALLED = pathlib.Path('/usr/local/lib/ce-dev')
INSTALLED_TEMPLATES = INSTALLED / 'templates'
#: The empty jobs store (cron/jobs.py's own shape) bound read-only over Hermes's cron/jobs.json
#: while protection is active.
INERT_JOBS = INSTALLED_TEMPLATES / 'hermes-inert/jobs.json'
#: That store's text: cron/jobs.py load_jobs accepts {"jobs": [...]} as its canonical form.
INERT_JOBS_TEXT = '{"jobs": []}\n'

# ---------- the pin ----------

PIN_KEYS = ('repo', 'tag', 'commit', 'version', 'python')
CALENDAR_TAG = re.compile(r'v(\d{4})\.(\d{1,2})\.(\d{1,2})\Z')
TAG = re.compile(r'v(?:\d{4}\.\d{1,2}\.\d{1,2}|(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*))\Z')
COMMIT = re.compile(r'[0-9a-f]{40}\Z')
SEMVER = re.compile(r'\d+\.\d+\.\d+\Z')
# Retain the older reviewed interpreters for rollback; the semantic release line uses 3.14.
PYTHON = re.compile(r'3\.1[1-4]\.\d+\Z')


def validate_pin(value) -> dict:
    """The one Hermes pin shape: an exact upstream tag, its peeled commit and the interpreter."""
    if not isinstance(value, dict) or set(value) != set(PIN_KEYS):
        raise ValueError('The Hermes pin must hold exactly ' + ', '.join(PIN_KEYS) + '.')
    if value['repo'] != UPSTREAM:
        raise ValueError('The Hermes pin must name ' + UPSTREAM + '; a repository change is a review, not an update.')
    checks = (('tag', TAG), ('commit', COMMIT), ('version', SEMVER), ('python', PYTHON))
    for key, pattern in checks:
        if not isinstance(value[key], str) or not pattern.fullmatch(value[key]):
            raise ValueError('Invalid Hermes pin ' + key + ': ' + repr(value[key]))
    return value


def pin_of(doc) -> dict | None:
    """The reviewed Hermes pin in a toolchain document, or None when the release carries none."""
    value = doc.get('hermes') if isinstance(doc, dict) else None
    return None if value is None else validate_pin(value)


def identity(value) -> str:
    """The scalar that rows, the machine lock and comparisons use: tag+commit."""
    return value['tag'] + '+' + value['commit']


#: CE's build recipe for a Hermes release, beside its pin. A release built with an older recipe is
#: rebuilt beside it by the next update and activated by restart apply. 2 (2.29.1): the Telegram
#: adapter's locked requirements, which upstream's `all` leaves out. 3: receipt-first recovery/activity.
#: 4: inbound-first startup and steer-context receipts. 5: relay-owned queue and native delivery receipts.
#: 6: reviewed Python 3.14 migration and native externally-managed install identity.
#: 7: upstream's locked TUI bundle, load-checked offline without build dependencies.
#: 8: pristine upstream; durable owner-input custody lives in external CE relay glue.
#: 9: the TUI bundle is readable by the owner, who runs the Director (upstream stages it 0700).
BUILD = 9


def release_name(value, build=BUILD) -> str:
    return value['tag'] + '-' + value['commit'][:12] + ('-b' + str(build) if build > 1 else '')


def display(value) -> str:
    return 'v' + value['version'] + ' (' + value['tag'] + ', ' + value['commit'][:12] + ')'


# ---------- host settings ----------

SETTINGS_DEFAULT = {
    'schema_version': 1,
    'model_id': 'gpt-6.2-sol',      # Concierge default (#950, #1288); a nonempty owner override wins
    'effort': 'low',                # Concierge default
    'telegram_enabled': False,      # true once the bot token is stored (host hermes telegram apply)
    'telegram_user_id': '',         # the owner's numeric Telegram user ID: the only account answered
    'state_repo': '',
    'branch': 'main',
    'age_recipient': '',
    'lfs_cap_bytes': None,          # set after confirming the account's LFS budget
    'task_network': {},             # project -> true lets its tasks reach the network
    # Owner preferences (PREFERENCES): choices, not boundaries; each renders into the managed file.
    'busy_messages': 'queue',
    'memory_notifications': 'verbose',
    'scheduling': True,
    'loop_max_ticks': 48,
    'loop_min_interval_seconds': 300,
    'goal_max_turns': 20,
    'kanban_dispatch': False,
    'model_catalog': False,
    'mcp_servers': {},
}
#: Reviewed MODEL-STRATEGY fallback routes for Hermes. Empty on purpose: j3w1 wants no Hermes backup (#1288), so a
#: second sign-in never enables one.
FALLBACK_ROUTES = ()


def _has_auth_entry(entry) -> bool:
    if isinstance(entry, dict):
        return any(bool(v) for v in entry.values())
    if isinstance(entry, list):
        return any(bool(item) for item in entry)
    return bool(entry)


def signed_in_providers(auth_path=None) -> frozenset[str]:
    """Provider IDs with a non-empty entry in Hermes's auth.json (never logs or exposes tokens)."""
    path = (HERMES_HOME / 'auth.json') if auth_path is None else pathlib.Path(auth_path)
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, UnicodeDecodeError):
        return frozenset()
    if not isinstance(data, dict):
        return frozenset()
    found = set()
    for section in ('providers', 'credential_pool'):
        block = data.get(section)
        if isinstance(block, dict):
            for provider, entry in block.items():
                if isinstance(provider, str) and provider.strip() and _has_auth_entry(entry):
                    found.add(provider.strip())
    return frozenset(found)


def effective_fallback_providers(signed_in=None) -> list[dict]:
    """Reviewed fallback providers from FALLBACK_ROUTES that are currently signed in."""
    present = signed_in or ()
    return [{'provider': r['provider'], 'model': r['model']} for r in FALLBACK_ROUTES if r['provider'] in present]
#: The owner's preferences: (allowed values or (low, high) range, what it decides). Each is rendered into
#: the managed configuration, so the start check proves it is in force; dev.hermes.configure changes one
#: on the owner's request. Security boundaries are not here: they are fixed in the managed template.
PREFERENCES = {
    'busy_messages': (('queue',),
                      'OS keeps covered owner inputs durably and offers one between turns; Hermes uses its native queue.'),
    'memory_notifications': (('verbose', 'on', 'off'),
                             'Memory and profile changes: verbose says what was added, changed or removed.'),
    'scheduling': ((True, False), 'Hermes may schedule the jobs you ask for (its cron tool).'),
    'loop_max_ticks': ((1, 500), 'How many ticks a /loop runs before it pauses.'),
    'loop_min_interval_seconds': ((60, 86400), 'The shortest interval between /loop ticks.'),
    'goal_max_turns': ((1, 100), 'How many continuation turns a /goal takes.'),
    'kanban_dispatch': ((True, False), 'The gateway dispatches Kanban work (not in use).'),
    'model_catalog': ((True, False), 'Hermes fetches the upstream model catalogue (not in use: routes are pinned).'),
    'mcp_servers': ((), 'MCP servers you declare, started beside OS\'s own: {name: {command, args}}.'),
}
MCP_NAME = re.compile(r'[a-z][a-z0-9_-]{0,31}\Z')
MCP_COMMAND = re.compile(r'/(?:usr|opt)/[A-Za-z0-9._/-]{1,200}\Z')
MODEL_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}\Z')
EFFORT = re.compile(r'(?:|minimal|low|medium|high|xhigh)\Z')
TELEGRAM_USER = re.compile(r'[1-9]\d{4,15}\Z')
TELEGRAM_TOKEN = re.compile(r'\d{5,15}:[A-Za-z0-9_-]{30,64}\Z')
STATE_REPO = re.compile(re.escape(GITHUB_USER) + r'/[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z')
BRANCH = re.compile(r'[A-Za-z0-9][A-Za-z0-9._/-]{0,79}\Z')
AGE_RECIPIENT = re.compile(r'age1[02-9ac-hj-np-z]{58}\Z')


def classic_age_keygen(executable: str = 'age-keygen', *, env: dict | None = None) -> list[str]:
    """Build a key generation command for the classic recipients recovery accepts."""
    # age 1.4 defaults to PQ. Versions without the flag already default to X25519.
    help_text = subprocess.run([executable, '--help'], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, env=env, check=True, timeout=60).stdout
    if re.search(rb'(?m)^[ \t]+-pq(?:=false)?[ \t]', help_text):
        return [executable, '-pq=false']
    return [executable]


def recipient_sha256(recipient: str) -> str:
    """Identify the public recovery recipient used to encrypt a preservation."""
    return hashlib.sha256(recipient.encode('ascii')).hexdigest()


def validate_settings(data, repos=None) -> dict:
    """Owner-edited, non-secret settings. Unknown keys are refused so a typo is never ignored."""
    if not isinstance(data, dict):
        raise ValueError(str(SETTINGS) + ' must hold a JSON object.')
    unknown = set(data) - set(SETTINGS_DEFAULT)
    if unknown:
        raise ValueError(str(SETTINGS) + ': unknown keys ' + ', '.join(sorted(unknown)))
    d = {**SETTINGS_DEFAULT, **data}
    # Older generated settings used blank to mean the native default. Give that
    # unset route the Concierge baseline; preserve every explicit nonblank choice.
    for key in ('model_id', 'effort'):
        if d[key] == '':
            d[key] = SETTINGS_DEFAULT[key]
    if d['schema_version'] != 1:
        raise ValueError(str(SETTINGS) + ': schema_version must be 1.')
    for key, pattern, blank in (('model_id', MODEL_ID, True), ('effort', EFFORT, True),
                                ('telegram_user_id', TELEGRAM_USER, True), ('state_repo', STATE_REPO, True),
                                ('branch', BRANCH, False), ('age_recipient', AGE_RECIPIENT, True)):
        value = d[key]
        if not isinstance(value, str) or (value == '' and not blank) or (value and not pattern.fullmatch(value)):
            raise ValueError(str(SETTINGS) + ': invalid ' + key + '.')
    if type(d['telegram_enabled']) is not bool:
        raise ValueError(str(SETTINGS) + ': telegram_enabled must be true or false.')
    if d['telegram_enabled'] and not d['telegram_user_id']:
        raise ValueError(str(SETTINGS) + ': telegram_enabled needs telegram_user_id, the only account Hermes answers.')
    cap = d['lfs_cap_bytes']
    if cap is not None and (type(cap) is not int or cap <= 0):
        raise ValueError(str(SETTINGS) + ': lfs_cap_bytes must be a positive integer or null.')
    network = d['task_network']
    if not isinstance(network, dict) or any(type(v) is not bool or (repos is not None and k not in repos)
                                             for k, v in network.items()):
        raise ValueError(str(SETTINGS) + ': task_network maps registered projects to true or false.')
    for key, (allowed, _) in PREFERENCES.items():
        value = d[key]
        if key == 'mcp_servers':
            validate_mcp_servers(value)
        elif len(allowed) == 2 and all(type(v) is int for v in allowed) and allowed != (True, False):
            if type(value) is not int or not allowed[0] <= value <= allowed[1]:
                raise ValueError(str(SETTINGS) + ': ' + key + ' must be an integer in ' + str(allowed[0]) + '..'
                                 + str(allowed[1]) + '.')
        elif allowed == (True, False):
            if type(value) is not bool:
                raise ValueError(str(SETTINGS) + ': ' + key + ' must be true or false.')
        elif value not in allowed:
            raise ValueError(str(SETTINGS) + ': ' + key + ' must be one of ' + ', '.join(allowed) + '.')
    return d


#: Every control around OM Hermes, by purpose: a boundary protects identity, credentials, code or the
#: release and is not a setting; a safeguard keeps operations reliable; a preference is the owner's choice
#: (PREFERENCES, changed with dev.hermes.configure). docs/agents/HERMES.md "Controls" is generated from this.
CONTROLS = (
    ('Owner-only Telegram: allowlist and the relay\'s owner DM', 'boundary',
     'Only the owner instructs Hermes; forwarded messages and other people\'s words are information.'),
    ('The bot token stays in the relay', 'boundary',
     'Hermes cannot message anyone else, take over the bot or read the token.'),
    ('Model routes pinned to the Codex subscription, no fallbacks', 'boundary',
     'The sign-in goes to one endpoint, and nothing starts spending elsewhere.'),
    ('Protected environment names', 'boundary',
     'An environment file cannot redirect code, interpreters, the network or credentials.'),
    ('No plugins, hooks or secrets helper in Hermes\'s home', 'boundary',
     'Unreviewed code would run inside the process that holds the OS tools, before any check could judge it.'),
    ('MCP servers: OS\'s own and those the owner declares', 'boundary',
     'A server starts with Hermes\'s identity, so only root-installed commands the owner named run.'),
    ('No runtime installs, self-update or workspace probe', 'boundary',
     'What runs is the installed, verified release.'),
    ('The owner\'s home is hidden from Hermes (ProtectHome=tmpfs)', 'boundary',
     'Hermes cannot read the owner\'s files wholesale (except what OM Browser\'s DevTools shows through desktop '
     'input; see docs/site/BROWSER.md Limits); owner.file.send delivers the ones asked for.'),
    ('One profile with Telegram polling', 'boundary',
     'One bot through the relay. On dev the Hermes service may have one IPv4 loopback TCP listener.'),
    ('One process on the Hermes home', 'boundary',
     'A chat or an OS investigation pauses the Telegram gateway: no other process of the same account shares the '
     'owner\'s terminal or the relay token with a running model.'),
    ('OS\'s guide is read-only; Hermes keeps its own notes', 'boundary',
     'The guide is the installed release\'s text; a note never grants authority or overrides an OS refusal.'),
    ('No borrowed logins', 'boundary', 'Hermes never adopts the owner\'s provider logins; nothing is imported silently.'),
    ('GitHub attribution', 'boundary',
     'GitHub text is the owner\'s instruction only when GitHub attributes it to the owner\'s account and it is unchanged.'),
    ('Owner files to Telegram (owner.file.send)', 'boundary',
     'Only files under the shared folders, with one name and no links, at most 50 MB, never named or holding like a '
     'credential.'),
    ('Task worktrees', 'boundary',
     'Direct edits stay in ~/worktrees/<project>/<task> on hermes/<task>, with network only where task_network allows.'),
    ('Credential literals refused in commands and published text', 'safeguard',
     'A token written into a request would be stored, published or run.'),
    ('A consequence for a destructive command', 'safeguard',
     'A command that looks destructive says what it ends, and OS sends that to the owner before it runs.'),
    ('Orca drain gate', 'safeguard',
     'Orca restarts only when nothing is busy, or when j3w1\'s verified drain card matches the exact live sessions at the stop.'),
    ('REPLACE for a hand-edited generated file', 'safeguard',
     'An owner edit is never overwritten until the owner has read the difference.'),
    ('Locks, client_ref and unknown outcomes', 'safeguard',
     'No action runs twice, and an uncertain one is checked before anything retries it.'),
    ('/ce_stop', 'safeguard', 'Stops OS administration without the model.'),
    ('Limits on acting on an older instruction', 'safeguard',
     'A change cites the owner input OS last handed Hermes (within the hour), a named one at most a day old, an issue or pull '
     'request created at most a day ago, or a comment or review last edited at most a day ago; OS cannot tell a '
     'scheduled turn from a live one, so these limits are the bound.'),
    ('Resource slices and timeouts', 'safeguard', 'Hermes and its jobs cannot starve Orca or the coding agents.'),
    ('Browser tool', 'not in this build',
     'Hermes\'s own browser toolset is not installed (it is not a security rule); Hermes uses the owner\'s OM Browser '
     'through OS\'s CE-Browser MCP server instead.'),
)

#: Preferences dev.hermes.configure changes on request (mcp_servers is edited in hermes.json itself).
CONFIGURABLE = tuple(k for k in PREFERENCES if k != 'mcp_servers')


def preference_value(setting: str, text: str):
    """One preference's value from the words Hermes passes (dev.hermes.configure), checked against its
    allowed values. ValueError names what is allowed."""
    if setting not in CONFIGURABLE:
        raise ValueError(setting + ' is not a preference OS changes on request.')
    allowed, _ = PREFERENCES[setting]
    word = str(text).strip().lower()
    if allowed == (True, False):
        if word in ('true', 'on', 'yes', '1'):
            return True
        if word in ('false', 'off', 'no', '0'):
            return False
        raise ValueError(setting + ' is on or off.')
    if all(type(v) is int for v in allowed):
        if not word.isdigit() or not allowed[0] <= int(word) <= allowed[1]:
            raise ValueError(setting + ' is a whole number from ' + str(allowed[0]) + ' to ' + str(allowed[1]) + '.')
        return int(word)
    if word not in allowed:
        raise ValueError(setting + ' is one of ' + ', '.join(allowed) + '.')
    return word


#: CE's own MCP servers in the managed file, by lowercase name: an owner-declared server never takes one of these names.
MANAGED_MCP = ('ce', 'ce-browser')
#: OM Browser's MCP adapter (kit/bin/ce-browser-mcp): a thin client of the browser controller's socket.
BROWSER_MCP = INSTALLED / 'bin/ce-browser-mcp'
BROWSER_MCP_ENVS = {
    'CE-Browser': browser_server_env('hermes', 'ce-browser'),
}

#: Programs that run whatever code they are pointed at: an MCP server command is the server itself.
MCP_LAUNCHERS = re.compile(r'(?:env|npx|npm|pnpm|yarn|bunx?|deno|uvx?|pipx|node(?:js)?[0-9.]*|python[0-9.]*|pypy[0-9.]*|'
                           r'perl[0-9.]*|ruby[0-9.]*|php[0-9.]*|lua[0-9.]*|luajit|java|tclsh[0-9.]*|wish|osascript|'
                           r'(?:ba|da|z|fi|k|tc|c|mk|yash|oil)?sh|sudo|doas|su|runuser|setpriv|setsid|nsenter|unshare|'
                           r'chroot|systemd-run|busybox|toybox|xargs|nohup|nice|ionice|chrt|taskset|stdbuf|timeout|'
                           r'flock|script|strace|ltrace|gdb|valgrind|watch|parallel|awk|gawk|mawk|nawk|sed|find|git|make|'
                           r'ld-linux.*|ld\.so.*|ld-musl.*)\Z')


def validate_mcp_servers(value):
    """Owner-declared MCP servers: a root-installed server program and its arguments, nothing else. No env
    (an added environment could preload code), no interpreter or package runner as the command, and no
    argument into a home folder, where Hermes or a coding agent could write the code it would run; no
    server named like CE's own."""
    if not isinstance(value, dict) or len(value) > 8:
        raise ValueError(str(SETTINGS) + ': mcp_servers maps up to eight names to {command, args}.')
    for name, server in value.items():
        if not isinstance(name, str) or not MCP_NAME.fullmatch(name) or name.lower() in MANAGED_MCP:
            raise ValueError(str(SETTINGS) + ': mcp_servers names are short lowercase words other than ' + ', '.join(MANAGED_MCP) + '.')
        if not isinstance(server, dict) or set(server) - {'command', 'args'} or 'command' not in server:
            raise ValueError(str(SETTINGS) + ': mcp_servers.' + name + ' holds exactly command and optional args.')
        if not isinstance(server['command'], str) or not MCP_COMMAND.fullmatch(server['command']) \
                or '..' in server['command'].split('/'):
            raise ValueError(str(SETTINGS) + ': mcp_servers.' + name + '.command must be a program under /usr or /opt.')
        if MCP_LAUNCHERS.fullmatch(server['command'].rsplit('/', 1)[-1]):
            raise ValueError(str(SETTINGS) + ': mcp_servers.' + name + '.command must be the server program itself, '
                             'not an interpreter or package runner.')
        args = server.get('args', [])
        if not isinstance(args, list) or len(args) > 32 or any(not isinstance(a, str) or len(a) > 400 or '\x00' in a
                                                                for a in args):
            raise ValueError(str(SETTINGS) + ': mcp_servers.' + name + '.args is a list of short strings.')
        if any(re.search(r'(?:^|[=:,\s])(?:~|/home/|/root/|/tmp/|/var/tmp/|/dev/shm/|/run/user/)', a) or '$' in a
               or '..' in a.split('/') or re.search(r'(?:^|[=:,\s])[^/\s=:,-][^\s=:,]*/', a) for a in args):
            raise ValueError(str(SETTINGS) + ': mcp_servers.' + name + '.args may not name a home, temporary or '
                             'relative path, a variable or "..": only absolute paths of installed files.')


def read_settings(repos=None) -> dict:
    """The settings, defaults when the file is absent. Root-only: 0600 root."""
    try:
        text = SETTINGS.read_text()
    except FileNotFoundError:
        return dict(SETTINGS_DEFAULT)
    data = json.loads(text)
    # Stored legacy modes are read as the retired setting's replacement. Only activation
    # writes the migration; explicit new preference requests still pass strict validation.
    if isinstance(data, dict) and data.get('busy_messages', 'queue') != 'queue':
        data = dict(data, busy_messages='queue')
    return validate_settings(data, repos)


#: The folder of the Hermes home a release tree fills, where it is not skills/. Hermes itself writes its
#: scripts/whatsapp-bridge over the copy in its home whenever it looks for the bridge
#: (gateway/platforms/whatsapp_common.py, resolve_whatsapp_bridge_dir).
SOURCE_PLACE = {'hermes-scripts': 'scripts/'}


def link_target(home, link) -> str:
    """Where a link of the Hermes home points, as a path in the home when it is inside; nothing is opened."""
    path = os.path.normpath(os.path.join(home, os.path.dirname(link['path']), str(link['target'])))
    return os.path.relpath(path, home) if path.startswith(str(home) + os.sep) else path


def source_sub(source, rel) -> str:
    """`rel`, a path in the Hermes home, relative to the release tree `source`; '' when that tree does not fill it."""
    place = SOURCE_PLACE.get(str(source), 'skills/')
    return rel[len(place):] if isinstance(rel, str) and rel.startswith(place) else ''


def restore_repository_option(repo=None) -> str:
    """Render the owner-side export option with a placeholder when unavailable."""
    if not repo:
        try:
            repo = read_settings().get('state_repo')
        except (OSError, ValueError):
            repo = None
    if repo:
        return ' -Repository ' + repo + ' -Apply\n'
    return (' -Repository "<your state repository>" -Apply\n'
            '  Replace the repository placeholder with state_repo from /etc/ce-dev/hermes.json.\n')


# ---------- the administrator mode's activation state ----------

#: The Telegram relay's Bot API facade on loopback (ce_core.RELAY_PORT), as Hermes addresses it.
RELAY_URL = re.compile(r'http://127\.0\.0\.1:([1-9]\d{0,4})/bot\Z')
RELAY_FILE_URL = re.compile(r'http://127\.0\.0\.1:([1-9]\d{0,4})/file/bot\Z')
ADMIN_KEYS = ('schema', 'env_protection', 'relay')
#: The marker line a rendered ce-hermes.service carries, so a chat (run by the owner, who cannot
#: read the root-only state) gets exactly the gateway's protection.
UNIT_MARKER = '# CE admin mode: '


def validate_admin_state(doc) -> dict | None:
    """The activation state, or None when nothing is active (the 2.29.3 rendering). Raises on
    anything else: a state that cannot be read must never fall back to an unprotected start.

    {"schema": 1, "env_protection": true|false, "relay": {"base_url": …, "base_file_url": …}|null}"""
    if not isinstance(doc, dict) or set(doc) != set(ADMIN_KEYS) or doc['schema'] != 1 \
            or type(doc['env_protection']) is not bool:
        raise ValueError(str(ADMIN_STATE) + ' must hold exactly schema 1, env_protection (true or false) and relay.')
    relay = doc['relay']
    if relay is not None:
        if not isinstance(relay, dict) or set(relay) != {'base_url', 'base_file_url'} \
                or not all(isinstance(v, str) for v in relay.values()):
            raise ValueError(str(ADMIN_STATE) + ': relay must be null or hold exactly base_url and base_file_url.')
        url, files = RELAY_URL.fullmatch(relay['base_url']), RELAY_FILE_URL.fullmatch(relay['base_file_url'])
        if not url or not files or url.group(1) != files.group(1) or int(url.group(1)) > 65535:
            raise ValueError(str(ADMIN_STATE) + ': the relay must be OS\'s loopback facade, '
                             'http://127.0.0.1:PORT/bot and http://127.0.0.1:PORT/file/bot.')
    if not doc['env_protection'] and relay is None:
        return None
    return {'schema': 1, 'env_protection': doc['env_protection'],
            'relay': None if relay is None else {'base_url': relay['base_url'], 'base_file_url': relay['base_file_url']}}


def read_admin_state(path: pathlib.Path | None = None) -> dict | None:
    """The activation state from its root-owned file; None when it is absent. Root only: the state
    folder is 0700. A link, a file others can write, or one root does not own is refused."""
    import os
    import stat as st
    path = ADMIN_STATE if path is None else path
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except PermissionError:
        raise                            # not root: the caller says so; never "no state"
    except OSError as e:
        raise ValueError(str(path) + ' cannot be read safely (' + type(e).__name__ + ').') from None
    try:
        info = os.fstat(fd)
        if not st.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022 or info.st_size > 4096:
            raise ValueError(str(path) + ' must be a small root-owned file nobody else can write.')
        text = os.read(fd, 4097).decode('utf-8')
    finally:
        os.close(fd)
    try:
        doc = json.loads(text)
    except ValueError:
        raise ValueError(str(path) + ' is not JSON.') from None
    return validate_admin_state(doc)


def env_protection(admin) -> bool:
    return bool(admin and admin.get('env_protection'))


def relay(admin) -> dict | None:
    return admin.get('relay') if admin else None


def unit_admin_state(unit_text: str) -> dict | None:
    """The activation state a rendered ce-hermes.service was rendered with (its marker line)."""
    for line in unit_text.splitlines():
        if line.startswith(UNIT_MARKER):
            try:
                return validate_admin_state(json.loads(line[len(UNIT_MARKER):]))
            except ValueError:
                raise ValueError(str(INSTALLED_UNIT) + ' carries an unreadable admin-mode marker.') from None
    return None


def installed_admin_state(path: pathlib.Path | None = None) -> dict | None:
    """The activation state of the installed gateway unit, readable by anyone: what an owner-run
    chat must match. A unit others can write is refused; no unit is no state."""
    import os
    import stat as st
    path = INSTALLED_UNIT if path is None else path
    try:
        info = os.lstat(path)
        if not st.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError(str(path) + ' must be a root-owned file nobody else can write.')
        return unit_admin_state(path.read_text())
    except FileNotFoundError:
        return None


# ---------- the protected environment ----------
#
# What no file Hermes can write may make take effect while env protection is active, and what its
# start check refuses from those files before. One definition: ce_hermes_state imports it.
#
# The rule: a variable is protected when it chooses Hermes's code, home, managed scope or Python;
# whom its gateway answers or which server it talks to; which network it trusts (proxies, CA
# bundles); where credentials or tool configuration are read from; or an inference endpoint or key
# other than the managed openai-codex route (any of them would open a route the managed config
# closes). Everything else, tool API keys such as FIRECRAWL_API_KEY or TAVILY_API_KEY included,
# stays ordinary: the owner sets it in user.env without sudo.

#: The variables 2.29 already refused from Hermes's .env, .op.env and exported config scalars. Still
#: the start check's set while protection is not active, so an install changes nothing.
LEGACY_PREFIXES = ('HERMES_', 'GATEWAY_', 'TELEGRAM_', 'PYTHON', 'PYTEST_', 'LD_')
LEGACY_EXACT = frozenset({'VIRTUAL_ENV', 'PATH', 'HOME'})
LEGACY_ANY_CASE = re.compile(r'((HTTPS?|ALL|FTP|NO)_PROXY|SSL_CERT_(FILE|DIR)|REQUESTS_CA_BUNDLE|CURL_CA_BUNDLE)\Z',
                             re.IGNORECASE)
#: Written by Hermes's own setup and harmless OAuth client identifiers: allowed before protection.
#: (TELEGRAM_BOT_TOKEN left this list in 3.0.0: a .env copy that differs from the unit's token is
#: a second bot, and is refused.)
LEGACY_ALLOWED = frozenset({'HERMES_SPOTIFY_CLIENT_ID', 'HERMES_SPOTIFY_REDIRECT_URI', 'HERMES_DASHBOARD_OAUTH_CLIENT_ID'})

#: Inference provider keys the pinned Hermes resolves (v0.21.5: hermes_cli/auth.py _REGISTRY_ROWS
#: and plugins/model-providers/*), besides those the prefixes below already cover (OPENAI_*,
#: ANTHROPIC_*, OPENROUTER_*, COPILOT_*, GH_*, GITHUB_*, AWS_*). Endpoints are covered by *_BASE_URL.
INFERENCE_KEYS = frozenset({
    'ACTUAL_API_KEY', 'AI_GATEWAY_API_KEY', 'ALIBABA_CODING_PLAN_API_KEY', 'ALIBABA_CODING_PLAN_CN_API_KEY',
    'ALIBABA_TOKEN_PLAN_API_KEY', 'ALIBABA_TOKEN_PLAN_CN_API_KEY', 'ARCEEAI_API_KEY', 'AZURE_FOUNDRY_API_KEY',
    'CLAUDE_CODE_OAUTH_TOKEN', 'COMMANDCODE_API_KEY', 'DASHSCOPE_API_KEY', 'DEEPINFRA_API_KEY', 'DEEPSEEK_API_KEY',
    'FIREWORKS_API_KEY', 'GEMINI_API_KEY', 'GLM_API_KEY', 'GMI_API_KEY', 'GOOGLE_API_KEY', 'HF_TOKEN',
    'KILOCODE_API_KEY', 'KIMI_API_KEY', 'KIMI_CN_API_KEY', 'KIMI_CODING_API_KEY', 'LM_API_KEY', 'META_API_KEY',
    'META_MODEL_API_KEY', 'MINIMAX_API_KEY', 'MINIMAX_CN_API_KEY', 'MODEL_API_KEY', 'NEBIUS_API_KEY',
    'NEBIUS_TOKEN_FACTORY_API_KEY', 'NOUS_API_KEY', 'NOVITA_API_KEY', 'NVIDIA_API_KEY', 'OLLAMA_API_KEY',
    'OPENCODE_GO_API_KEY', 'OPENCODE_ZEN_API_KEY', 'QWEN_API_KEY', 'RAMP_ROUTER_API_KEY', 'ROUTER_API_KEY',
    'STEPFUN_API_KEY', 'TOKENHUB_API_KEY', 'TOKENPLAN_API_KEY', 'UPSTAGE_API_KEY', 'XAI_API_KEY', 'XIAOMI_API_KEY',
    'ZAI_API_KEY', 'Z_AI_API_KEY'})
PROTECTED_PREFIXES = LEGACY_PREFIXES + (
    'GH_', 'GITHUB_', 'COPILOT_', 'SSH_', 'GIT_', 'XDG_', 'AWS_',       # credential and config pointers
    'OPENAI_', 'ANTHROPIC_', 'OPENROUTER_',                             # inference endpoints and keys
    'CE_')                                                              # CE's own runtime controls
PROTECTED_SUFFIXES = ('_CONFIG_DIR', '_BASE_URL', '_API_BASE')
PROTECTED_EXACT = LEGACY_EXACT | INFERENCE_KEYS | frozenset({
    'USER', 'LOGNAME', 'SHELL', 'MESSAGING_CWD',
    # Other interpreters' code and startup files, as PYTHON* and LD_* are Python's and the loader's.
    'NODE_OPTIONS', 'NODE_PATH', 'BASH_ENV', 'ENV', 'PERL5LIB', 'PERL5OPT', 'PERLLIB', 'RUBYOPT', 'RUBYLIB',
    'GCONV_PATH',
    # Credential pointers: Codex's own login (hermes_cli/auth_codex.py reads CODEX_HOME), Vertex's
    # service account, the netrc HTTP clients read.
    'CODEX_HOME', 'GOOGLE_APPLICATION_CREDENTIALS', 'NETRC'})
PROTECTED_ANY_CASE = re.compile(r'(.*_PROXY|SSL_CERT_.*|REQUESTS_CA_BUNDLE|CURL_CA_BUNDLE|NODE_EXTRA_CA_CERTS)\Z',
                                re.IGNORECASE)


def env_name_protected(name, protected: bool = True) -> bool:
    """Whether a variable is in the protected subset (protection active), or in the smaller set the
    2.29 start check already refused (protected=False)."""
    name = str(name)
    if not protected:
        return name not in LEGACY_ALLOWED and (name.startswith(LEGACY_PREFIXES) or name in LEGACY_EXACT
                                               or bool(LEGACY_ANY_CASE.match(name)))
    return (name.startswith(PROTECTED_PREFIXES) or name.endswith(PROTECTED_SUFFIXES) or name in PROTECTED_EXACT
            or bool(PROTECTED_ANY_CASE.match(name)))


# ---------- user.env, read as data, and the effective .env CE renders from it ----------
#
# Hermes reads its .env with two parsers that must agree on every line CE renders: python-dotenv
# (hermes_cli/env_loader.py _load_dotenv_with_fallback, into os.environ, `${VAR}` interpolated in
# every value, single quotes included) and its own tokenizer (agent/secret_scope.py load_env_file,
# which cron's secret scope reads before os.environ). CE accepts only the subset both read the
# same way, refuses anything else, and renders canonical lines, so neither parser has to guess.

USER_ENV_LIMIT = 64 * 1024
ENV_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*\Z')
_BOM = chr(0xfeff)
#: In a value CE renders: line breaks for either parser (str.splitlines also breaks at \v \f
#: \x1c-\x1e \x85 and the Unicode line and paragraph separators), other control characters, and
#: blanks other than a space or a tab.
_UNSAFE = re.compile('[\x00-\x08\x0a-\x1f\x7f\x85' + chr(0x2028) + chr(0x2029) + ']')
_OTHER_SPACE = re.compile(r'[^\S \t]')

# python-dotenv 1.2.2 (dotenv/parser.py), which Hermes's loader feeds into os.environ: the same
# patterns, read the same way. A quoted key or value is matched against the rest of the file, so
# it can run onto later lines.
_D_WS_ANY = re.compile(r'\s*', re.MULTILINE)
_D_WS = re.compile(r'[^\S\r\n]*')
_D_EXPORT = re.compile(r'(?:export[^\S\r\n]+)?')
_D_QUOTED_KEY = re.compile(r"'([^']+)'")
_D_KEY = re.compile(r'([^=\#\s]+)')
_D_EQUAL = re.compile(r'(=[^\S\r\n]*)')
_D_QUOTED = {"'": (re.compile(r"'((?:\\'|[^'])*)'"), re.compile(r"\\[\\']")),
             '"': (re.compile(r'"((?:\\"|[^"])*)"'), re.compile(r'\\[\\\'"abfnrtv]'))}
_D_VALUE = re.compile(r'([^\r\n]*)')
_D_COMMENT = re.compile(r'(?:[^\S\r\n]*#[^\r\n]*)?')
_D_END = re.compile(r'[^\S\r\n]*(?:\r\n|\n|\r|$)')
_D_REST = re.compile(r'[^\r\n]*(?:\r|\n|\r\n)?')


class _NoMatch(Exception):
    pass


def _d_read(pattern, text, pos):
    m = pattern.match(text, pos)
    if m is None:
        raise _NoMatch(pos)
    return m


def _dotenv_bindings(text: str):
    """(key, value, line) for each binding python-dotenv reads, value None for a key without '=';
    (None, None, line) for a statement it cannot parse."""
    import codecs
    pos = 0
    while pos < len(text):
        pos = _D_WS_ANY.match(text, pos).end()
        if pos >= len(text):
            return
        line = text.count('\n', 0, pos) + 1
        try:
            pos = _D_EXPORT.match(text, pos).end()
            if text[pos:pos + 1] == '#':
                key = None
            else:
                m = _d_read(_D_QUOTED_KEY if text[pos:pos + 1] == "'" else _D_KEY, text, pos)
                key, pos = m.group(1), m.end()
            pos = _D_WS.match(text, pos).end()
            value = None
            if text[pos:pos + 1] == '=':
                pos = _D_EQUAL.match(text, pos).end()
                char = text[pos:pos + 1]
                if char in _D_QUOTED:
                    pattern, escapes = _D_QUOTED[char]
                    m = _d_read(pattern, text, pos)
                    pos = m.end()
                    value = escapes.sub(lambda e: codecs.decode(e.group(0), 'unicode-escape'), m.group(1))
                elif char in ('', '\n', '\r'):
                    value = ''
                else:
                    m = _D_VALUE.match(text, pos)
                    pos = m.end()
                    value = re.sub(r'\s+#.*', '', m.group(1)).rstrip()
            pos = _D_COMMENT.match(text, pos).end()
            pos = _d_read(_D_END, text, pos).end()
            if key is not None:
                yield key, value, line
        except _NoMatch as e:
            pos = _D_REST.match(text, e.args[0]).end()
            yield None, None, line


def _scope_comment(value: str) -> str:
    """agent/secret_scope.py _strip_inline_comment (Hermes v0.21.5)."""
    value = value.strip()
    if not value:
        return value
    quote = value[0]
    if quote in ("'", '"'):
        i = 1
        while i < len(value):
            ch = value[i]
            if quote == '"' and ch == '\\':
                i += 2
                continue
            if ch == quote:
                return value[: i + 1] if value[i + 1:].lstrip().startswith('#') else value
            i += 1
        return value
    return re.split(r'\s+#', value, maxsplit=1)[0].strip()


def _scope_value(raw: str) -> str:
    """agent/secret_scope.py _parse_env_value (Hermes v0.21.5)."""
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        quoted, parsed, i = value[1:-1], [], 0
        while i < len(quoted):
            escaped = quoted[i] == '\\' and quoted[i + 1:i + 2] in ('"', '\\')
            parsed.append(quoted[i + 1] if escaped else quoted[i])
            i += 2 if escaped else 1
        return ''.join(parsed)
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1]
    return value


def _scope_bindings(text: str):
    """(key, value, line) as agent/secret_scope.py _parse_env_text reads them: the tokenizer cron's
    secret scope reads Hermes's .env with, before os.environ."""
    for number, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('export '):
            line = line[len('export '):].lstrip()
        key, sep, value = line.partition('=')
        key = key.strip()
        if sep and key:
            yield key, _scope_value(_scope_comment(value)), number


def env_line(name: str, value: str) -> str | None:
    """One canonical line both of Hermes's parsers read as exactly (name, value), or None when there is
    none: no quoting both undo alike holds a backslash and a blank, or both kinds of quote."""
    if '${' in value or _UNSAFE.search(value) or _OTHER_SPACE.search(value):
        return None
    if not re.search(r'[ \t]', value) and value[:1] not in ("'", '"'):
        return name + '=' + value + '\n'          # unquoted: neither parser decodes anything in it
    if '\\' in value:
        return None
    for quote in ("'", '"'):
        if quote not in value:
            return name + '=' + quote + value + quote + '\n'
    return None


def parse_user_env(text: str) -> tuple[dict, list]:
    """(assignments, refusals) of a user.env, read as data by both of Hermes's parsers. A name is
    assigned only when both read the same final value for it (the last definition wins in each), it is
    not protected, the value is not interpolated (python-dotenv expands ${VAR}, quoted or not) and CE
    can render it; assignments keep python-dotenv's order. Refusals are (name, or "line N" when no
    usable name was read, reason): 'protected', 'value' (read apart, interpolated or not renderable)
    or 'malformed' (one parser reads no value). Never carries a value."""
    if text.startswith(_BOM):
        text = text[1:]
    dotenv, scope, refused = {}, {}, {}
    lines = {}
    for key, value, line in _dotenv_bindings(text):
        if key is None:
            refused['line ' + str(line)] = 'malformed'
            continue
        dotenv[key] = value
        lines.setdefault(key, line)
    for key, value, line in _scope_bindings(text):
        scope[key] = value
        lines.setdefault(key, line)
    assigned = {}
    for name in dict.fromkeys(list(dotenv) + list(scope)):
        value, other = dotenv.get(name), scope.get(name)
        if not ENV_NAME.match(name):
            refused['line ' + str(lines[name])] = 'malformed'
        elif env_name_protected(name):
            refused[name] = 'protected'
        elif value is None or other is None:
            refused[name] = 'malformed'
        elif value != other or env_line(name, value) is None:
            refused[name] = 'value'
        else:
            assigned[name] = value
    return assigned, list(refused.items())


EFFECTIVE_HEADER = ('# Rendered by CE from user.env; read-only. Edit ' + str(USER_ENV) + ' instead: protected\n'
                    '# names are refused there and listed in ' + str(REFUSED_ENV) + ' (docs/agents/HERMES.md).\n')
USER_ENV_HEADER = ('# Hermes settings the owner may change without sudo (docs/agents/HERMES.md, "Protected environment").\n'
                   '# CE renders them into the read-only .env Hermes loads; protected names are refused.\n')


def render_effective_env(user_env_text: str) -> tuple[str, list]:
    """(effective .env text, refused names) for a user.env. Pure. A refused line is named by its
    number, never by its content."""
    assigned, refused = parse_user_env(user_env_text)
    return EFFECTIVE_HEADER + ''.join(map(env_line, assigned, assigned.values())), [name for name, _ in refused]


def split_env(env_text: str) -> tuple[str, list]:
    """Activation's migration of Hermes's own .env: (user.env text with the ordinary keys,
    [(name or "line N", reason)] for everything left out). Pure."""
    assigned, refused = parse_user_env(env_text)
    return USER_ENV_HEADER + ''.join(map(env_line, assigned, assigned.values())), refused


# ---------- the managed configuration Hermes itself enforces ----------

def home_channel(settings: dict):
    """The one Telegram home channel CE allows: the owner's direct messages, as Hermes's HomeChannel
    writes it (a DM's chat ID is the user's ID). Pinned while Telegram is off too, like allow_from:
    a null would not replace the mapping /sethome left. None without an owner."""
    owner = settings['telegram_user_id']
    if not owner:
        return None
    return {'platform': 'telegram', 'chat_id': owner, 'name': 'Owner', 'thread_id': None, 'user_id': owner,
            'scope_id': None}


def managed_env_text(settings: dict) -> str:
    """/etc/hermes/.env. Hermes's /sethome also writes TELEGRAM_HOME_CHANNEL* into its own .env, which
    cron delivery reads; the managed layer, applied last, keeps them the owner's DM."""
    home = home_channel(settings) or {}
    return ('# Written by CE from hermes.json. Hermes applies this file last, over its own .env:\n'
            '# the Telegram home channel is always the owner\'s direct messages.\n'
            'TELEGRAM_HOME_CHANNEL=' + home.get('chat_id', '') + '\n'
            'TELEGRAM_HOME_CHANNEL_THREAD_ID=\n'
            'TELEGRAM_HOME_CHANNEL_NAME=' + home.get('name', '') + '\n')


#: Where the Telegram adapter connects (plugins/platforms/telegram/adapter.py reads extra.base_url
#: and extra.base_file_url, the file URL defaulting to the base URL). Only CE's relay, in relay mode.
RELAY_ENDPOINT_KEYS = ('base_url', 'base_file_url')


def relay_lines(admin, indent: str) -> str:
    """The managed relay endpoints at one level of the telegram block; empty in direct mode."""
    endpoints = relay(admin)
    if not endpoints:
        return ''
    note = (indent + '# Relay mode: the Bot API is OS\'s relay on loopback, which alone holds the real bot token.\n'
            if indent == '  ' else '')
    return note + ''.join(indent + key + ': ' + json.dumps(endpoints[key]) + '\n' for key in RELAY_ENDPOINT_KEYS)


def managed_text(template: str, settings: dict, admin=None, *, signed_in=None) -> str:
    """Render /etc/hermes/config.yaml. Every substituted value has passed validate_settings (and the
    relay endpoints validate_admin_state); with no activation state the 2.29.3 rendering, plus the
    route and inert-job pins the template carries for everyone."""
    model = ('  default: ' + json.dumps(settings['model_id']) + '\n') if settings['model_id'] else ''
    allow = json.dumps([settings['telegram_user_id']] if settings['telegram_user_id'] else [])
    if home_channel(settings) is None:      # no owner, so Telegram is off: nothing to pin
        template = template.replace('  telegram:\n    home_channel: @@HOME_CHANNEL@@\n', '')
    # Pinned twice, like the policy keys: an `extra:` in Hermes's own config.yaml wins over the
    # managed top-level keys of the block (gateway/config_loader.py _bridged_keys).
    template = (template.replace('@@RELAY_ENDPOINTS@@\n', relay_lines(admin, '  '))
                .replace('@@RELAY_EXTRA_ENDPOINTS@@\n', relay_lines(admin, '    ')))
    text = (template.replace('@@MODEL_DEFAULT@@\n', model)
            .replace('@@FALLBACK_PROVIDERS@@', json.dumps(effective_fallback_providers(signed_in)))
            .replace('@@TELEGRAM_ENABLED@@', 'true' if settings['telegram_enabled'] else 'false')
            .replace('@@ALLOW_FROM@@', allow)
            .replace('@@HOME_CHANNEL@@', json.dumps(home_channel(settings)))
            .replace('@@MCP@@', str(INSTALLED / 'bin/ce-hermes-mcp'))
            .replace('@@BROWSER_MCP@@', str(BROWSER_MCP)))
    for name, env in BROWSER_MCP_ENVS.items():
        text = text.replace(f'@@{name}_ENV@@', json.dumps(env))
    for path, value in preference_pins(settings).items():
        text = text.replace('@@' + '.'.join(path) + '@@', json.dumps(value))
    text = text.replace('@@MCP_EXTRA@@\n', ''.join(
        '  ' + name + ': ' + json.dumps({'command': server['command'], 'args': server.get('args', []), 'timeout': 300})
        + '\n' for name, server in sorted(settings['mcp_servers'].items())))
    if '@@' in text:
        raise ValueError('Unrendered placeholder in the Hermes managed template.')
    if settings['effort']:
        text = text.replace('agent:\n', 'agent:\n  reasoning_effort: ' + json.dumps(settings['effort']) + '\n', 1)
    return text


def busy_input_mode(settings: dict) -> str:
    """The native queue is a safety net for a race with CE's between-turn offers."""
    return settings['busy_messages']


def preference_pins(settings: dict) -> dict:
    """The managed keys the owner's preferences decide, with the values they render."""
    return {('display', 'busy_input_mode'): busy_input_mode(settings),
            ('display', 'memory_notifications'): settings['memory_notifications'],
            ('agent', 'disabled_toolsets'): (['browser'] if settings['scheduling'] else ['cronjob', 'browser']),
            ('cron', 'allow_agent_scheduling'): settings['scheduling'],
            ('kanban', 'dispatch_in_gateway'): settings['kanban_dispatch'],
            ('loops', 'max_ticks'): settings['loop_max_ticks'],
            ('loops', 'min_interval_seconds'): settings['loop_min_interval_seconds'],
            ('loops', 'self_paced_floor_seconds'): settings['loop_min_interval_seconds'],
            ('loops', 'self_paced_ceiling_seconds'): 86400,
            ('goals', 'max_turns'): settings['goal_max_turns'],
            ('model_catalog', 'enabled'): settings['model_catalog']}


#: Leaf keys the startup guard requires in the parsed managed file, with their values.
#: Hermes fails open on an unreadable managed file, so the guard is what makes it hold.
REQUIRED_MANAGED = {
    ('model', 'provider'): 'openai-codex', ('fallback_providers',): [], ('fallback_model',): [],
    ('delegation', 'fallback_providers'): [], ('auxiliary', 'vision', 'provider'): 'main',
    ('sessions', 'auto_prune'): False, ('compression', 'in_place'): True,
    ('web', 'keyless_fallback'): False, ('web', 'keyless_rescue'): False,
    ('auth', 'adopt_external_logins'): False, ('unauthorized_dm_behavior',): 'ignore',
    ('telegram', 'dm_policy'): 'allowlist', ('telegram', 'unauthorized_dm_behavior'): 'ignore',
    ('telegram', 'group_policy'): 'allowlist', ('telegram', 'group_allow_from'): [],
    ('telegram', 'drop_pending_on_cold_boot'): False,
    # Hermes's own writable config.yaml can set telegram.extra, which wins over the keys above.
    ('telegram', 'extra', 'dm_policy'): 'allowlist', ('telegram', 'extra', 'unauthorized_dm_behavior'): 'ignore',
    ('telegram', 'extra', 'group_policy'): 'allowlist', ('telegram', 'extra', 'group_allow_from'): [],
    ('telegram', 'extra', 'drop_pending_on_cold_boot'): False, ('whatsapp', 'enabled'): False,
    ('agent', 'environment_probe'): False, ('platforms', 'api_server', 'enabled'): False,
    ('platforms', 'webhook', 'enabled'): False, ('updates', 'check'): False,
    ('security', 'allow_lazy_installs'): False,
    ('skills', 'auto_load'): ['ce-operator', 'ce-operator-notes'], ('display', 'skin'): 'j3w1',
    ('mcp_servers', 'CE', 'command'): '/usr/bin/python3',
    ('mcp_servers', 'CE', 'args'): ['-I', str(INSTALLED / 'bin/ce-hermes-mcp')],
    ('mcp_servers', 'CE-Browser', 'command'): '/usr/bin/python3',
    ('mcp_servers', 'CE-Browser', 'args'): ['-I', str(INSTALLED / 'bin/ce-browser-mcp')],
    ('mcp_servers', 'CE-Browser', 'env'): BROWSER_MCP_ENVS['CE-Browser'],
}

#: The openai-codex route's own endpoint (hermes_cli/auth_constants.py DEFAULT_CODEX_BASE_URL, which
#: `hermes auth` writes as model.base_url). Any other model.base_url is the Codex OAuth route's proxy
#: override (hermes_cli/runtime_provider.py _pool_entry_mode_and_url) and would receive its token.
CODEX_BASE_URL = 'https://chatgpt.com/backend-api/codex'
#: Every auxiliary task of the pinned release (hermes_cli/config_defaults.py auxiliary). A task's own
#: base_url routes it (conversation included, for compression) to any endpoint; each is pinned to
#: the main route, the managed openai-codex, with no endpoint of its own.
AUXILIARY_TASKS = ('vision', 'compression', 'skills_hub', 'approval', 'review', 'mcp', 'title_generation',
                   'memory_query_rewrite', 'tts_audio_tags', 'triage_specifier', 'kanban_decomposer',
                   'profile_describer', 'goal_judge', 'curator', 'monitor', 'background_review',
                   'moa_reference', 'moa_aggregator')
#: The one Mixture-of-Agents slot shape allowed: the subscription. Upstream's default preset names
#: OpenRouter for one advisor and the aggregator (hermes_cli/moa_config.py DEFAULT_MOA_*).
MOA_SLOT = {'provider': 'openai-codex', 'model': 'gpt-5.5'}
#: The model and side routes: everything on the managed openai-codex subscription.
ROUTE_PINS = {
    ('model', 'base_url'): CODEX_BASE_URL,
    ('delegation', 'provider'): '', ('delegation', 'base_url'): '',     # empty: subagents inherit the main route
    **{('auxiliary', task, 'provider'): 'main' for task in AUXILIARY_TASKS},
    **{('auxiliary', task, 'base_url'): '' for task in AUXILIARY_TASKS},
    ('moa', 'active_preset'): '', ('moa', 'default_preset'): 'default',
    ('moa', 'presets', 'default', 'reference_models'): [MOA_SLOT],
    ('moa', 'presets', 'default', 'aggregator', 'provider'): MOA_SLOT['provider'],
    ('moa', 'presets', 'default', 'aggregator', 'model'): MOA_SLOT['model'],
}
REQUIRED_MANAGED.update(ROUTE_PINS)


def _valid_unreadable_fallbacks(actual) -> bool:
    """True when actual is [] or an ordered subset of effective_fallback_providers from FALLBACK_ROUTES."""
    if not isinstance(actual, list):
        return False
    if not all(isinstance(item, dict) and set(item) == {'provider', 'model'}
               and isinstance(item['provider'], str) and isinstance(item['model'], str) for item in actual):
        return False
    return actual == effective_fallback_providers({item['provider'] for item in actual})


def managed_violations(doc, settings=None, admin=None, *, signed_in=None, auth_unreadable=False) -> list[str]:
    """The reviewed keys that do not hold; with the settings, also the ones they decide (whether
    Telegram is on, the one account it answers, and its home channel). The Telegram endpoints are
    CE's relay in relay mode and absent otherwise."""
    wants = dict(REQUIRED_MANAGED)
    check_unreadable_fallbacks = False
    if signed_in is not None:
        wants[('fallback_providers',)] = effective_fallback_providers(signed_in)
    elif auth_unreadable:
        wants.pop(('fallback_providers',), None)
        check_unreadable_fallbacks = True
    endpoints = relay(admin) or {}
    for key in RELAY_ENDPOINT_KEYS:
        wants[('telegram', key)] = wants[('telegram', 'extra', key)] = endpoints.get(key)
    wants.update(preference_pins(settings if settings is not None else SETTINGS_DEFAULT))
    if settings is not None:
        allow = [settings['telegram_user_id']] if settings['telegram_user_id'] else []
        wants.update({('telegram', 'enabled'): settings['telegram_enabled'],
                      ('telegram', 'allow_from'): allow, ('telegram', 'extra', 'allow_from'): allow,
                      ('platforms', 'telegram', 'home_channel'): home_channel(settings)})
        if settings['model_id']:
            wants[('model', 'default')] = settings['model_id']
        if settings['effort']:
            wants[('agent', 'reasoning_effort')] = settings['effort']
    errors = []
    if check_unreadable_fallbacks:
        actual = doc.get('fallback_providers') if isinstance(doc, dict) else None
        if not _valid_unreadable_fallbacks(actual):
            errors.append('fallback_providers must be [] or reviewed fallback routes')
    for path, want in wants.items():
        value = doc
        for key in path:
            value = value.get(key) if isinstance(value, dict) else None
        if value != want:
            errors.append('.'.join(path) + ' must be ' + json.dumps(want))
    return errors


# ---------- unit properties ----------

def hardening() -> list[str]:
    """The confinement every Hermes-owned unit shares. /home is an empty tmpfs; each unit
    binds back exactly what it may see."""
    return ['NoNewPrivileges=yes', 'ProtectSystem=strict', 'ProtectHome=tmpfs', 'PrivateTmp=yes',
            'RestrictSUIDSGID=yes', 'ProtectKernelTunables=yes', 'ProtectKernelModules=yes',
            'ProtectControlGroups=yes', 'RestrictNamespaces=~cgroup', 'LockPersonality=yes',
            'InaccessiblePaths=-/run/user -/run/dbus -/root', 'UMask=0077']


def protection_mounts() -> list[tuple[str, bool]]:
    """(path, read-only) of every mount env protection puts in a Hermes unit, as its own start check
    finds them in /proc/self/mountinfo."""
    home = str(HERMES_HOME)
    return [(home, False), (home + '/cron', False), (home + '/.env', True), (home + '/.op.env', True),
            (home + '/profiles', True)]


def protection_props(admin) -> list[str]:
    """The mounts of env protection, in every unit where Hermes code loads; none before activation.

    Hermes's loaders read ~/.hermes/.env with override, and hermes_cli.managed_scope reads
    HERMES_MANAGED_DIR from the environment at every call, so a value written there would also move
    the managed layer that is applied last: the .env Hermes reads is CE's rendering, bound read-only
    (and .op.env an empty file). profiles/ is an empty read-only folder (one bot, one profile); the
    jobs Hermes keeps in cron/jobs.json are the owner's (the scheduling preference), and restored ones
    never return (restore makes them inert). Hermes's home and its cron folder are bound onto themselves:
    a mount point cannot be renamed or removed, so neither can be moved aside and rebuilt beside
    the read-only files. Activation creates every mount point as ce-hermes first (migrate-env)."""
    if not env_protection(admin):
        return []
    home = str(HERMES_HOME)
    return ['BindPaths=' + home + ' ' + home + '/cron',
            'BindReadOnlyPaths=' + str(EFFECTIVE_ENV) + ':' + home + '/.env ' + str(EMPTY_ENV) + ':' + home + '/.op.env',
            'TemporaryFileSystem=' + home + '/profiles:ro,mode=0755']


#: Concierge guide and legacy mount/key compatibility; historical operator text is migration data only.
GUIDE_SOURCE = INSTALLED / 'templates/hermes-seed/skills/ce-operator'
GUIDE_TARGET = HERMES_HOME / 'skills/ce-operator'


def guide_line(source=None) -> str:
    """The last line of CE's guide: 'CE guide for omctl X', X being the guide's own `version:` (the release
    that last changed its text). A stored prompt without it predates the current guide.

    The guide's version, not the kit's: 4.1.0-4.1.5 tied it to VERSION, so every release had to edit the guide,
    and a pin release (pin data only) could never pass the gate (2026-10-06, `host update pins` refused).
    A trailing YAML comment on that line is allowed and ignored."""
    path = pathlib.Path(source or GUIDE_SOURCE) / 'SKILL.md'
    try:
        head = path.read_text(encoding='utf-8').split('---\n', 2)[1]
    except (OSError, IndexError, UnicodeDecodeError):
        head = ''
    found = re.search(r'^version:\s*([0-9][0-9.]*)\s*(?:#.*)?$', head, re.M)
    return 'CE guide for omctl ' + (found.group(1) if found else 'unknown')


def guide_props() -> list[str]:
    """CE's guide, read-only over Hermes's skill folder: authoritative at load time, never a copy Hermes
    edits (its notes go to ce-operator-notes). The folder is an empty mount point the seeding leaves."""
    return ['BindReadOnlyPaths=-' + str(GUIDE_SOURCE) + ':' + str(GUIDE_TARGET)]


def service_props(admin=None, guide=True) -> list[str]:
    """ce-hermes.service and the owner-launched chat unit: its own home, nothing of j3w1's; with env
    protection active, its mounts too (the same props for every unit where Hermes code loads). Helper
    units (seeding, inventory, capture, restore, probes) run without the guide's mount (guide=False):
    they read and move the home itself, and CE's guide is not part of it."""
    return (hardening() + ['BindPaths=' + str(HOME), 'RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK']
            + (guide_props() if guide else []) + protection_props(admin))


#: Before Hermes runs, in its own unit: what it will actually load must carry every managed setting.
EFFECTIVE_CHECK = str(CURRENT / 'venv/bin/python') + ' -I ' + str(INSTALLED / 'bin/ce-assist-state') + ' effective'


def guarded(release, argv) -> list:
    """argv, a Hermes command CE runs as ce-hermes, behind the home and .env checks it needs first."""
    return [str(pathlib.Path(release) / 'venv/bin/python'), '-I', str(INSTALLED / 'bin/ce-assist-state'), 'guarded',
            *map(str, argv)]


#: Set in every protected unit: CE's start and guarded checks then require the mounts above and
#: refuse the whole protected subset. Read from the unit's own environment, before any .env loads.
PROTECTION_ENV = 'CE_HERMES_ENV_PROTECTION'


def service_env(release=CURRENT, admin=None) -> dict[str, str]:
    venv = str(pathlib.Path(release) / 'venv')
    # HERMES_MANAGED_DIR is pinned because Hermes also takes it from its own .env files; .op.env
    # cannot override a set value, and the start check refuses a .env that does. PYTHONNOUSERSITE:
    # every Python Hermes starts (its start-up probe runs the system pip) would otherwise import
    # HOME's ~/.local, which is Hermes's to write.
    env = {'HOME': str(HOME), 'HERMES_HOME': str(HERMES_HOME), 'HERMES_MANAGED_DIR': str(MANAGED_DIR),
           'PYTHONNOUSERSITE': '1',
           'USER': USER, 'LOGNAME': USER,
           'HERMES_SUPERVISED_CHILD': '1', 'HERMES_DISABLE_LAZY_INSTALLS': '1',
           'MESSAGING_CWD': str(WORKSPACE), 'VIRTUAL_ENV': venv, 'LANG': 'C.UTF-8',
           'PATH': venv + '/bin:/usr/local/bin:/usr/bin'}
    if env_protection(admin):
        env[PROTECTION_ENV] = '1'
    if relay(admin):
        # The relay is the one endpoint: no DNS-over-HTTPS discovery of Telegram addresses, and no
        # fallback transport (plugins/platforms/telegram/adapter.py).
        env['HERMES_TELEGRAM_DISABLE_FALLBACK_IPS'] = '1'
    return env


def service_unit_text(template: str, admin=None) -> str:
    """/etc/systemd/system/ce-hermes.service: the template itself before activation; with an active
    state, its environment and mounts added and a marker line naming the state."""
    if not admin:
        return template
    added_env = {k: v for k, v in service_env(CURRENT, admin).items() if k not in service_env(CURRENT)}
    anchors = ('[Service]\n', 'Environment=PATH=' + service_env(CURRENT)['PATH'] + '\n', 'BindPaths=' + str(HOME) + '\n',
               '[Unit]\n')
    if any(template.count(anchor) != 1 for anchor in anchors):
        raise ValueError('The ce-hermes.service template lost a line the admin-mode rendering needs.')
    marker = UNIT_MARKER + json.dumps(admin, sort_keys=True, separators=(',', ':')) + '\n'
    return (template.replace(anchors[0], anchors[0] + marker)
            .replace(anchors[1], anchors[1] + ''.join('Environment=' + k + '=' + v + '\n' for k, v in added_env.items()))
            .replace(anchors[2], anchors[2] + ''.join(prop + '\n' for prop in protection_props(admin)))
            # A gateway that fails for good starts a prompt monitor sweep (idle while monitoring is off).
            .replace(anchors[3], anchors[3] + 'OnFailure=ce-monitor.service\n'))


def slice_text() -> str:
    """A sibling of ce-workloads.slice, so the gateway is never OOM-killed with the workers.

    Idle gateway measured at about 210 MB RSS and 14 tasks (Phase 0); the limits leave room
    for the Telegram gateway and agent turns and are re-measured after live acceptance."""
    return ('[Unit]\nDescription=OM Hermes budget\n'
            '[Slice]\nMemoryAccounting=yes\nTasksAccounting=yes\nCPUWeight=100\n'
            'MemoryHigh=3G\nMemoryMax=4G\nTasksMax=1024\n')


def task_props(canonical, worktree, scratch, network=False) -> list[str]:
    """A ce-hermes-task unit, run as j3w1: the one worktree and its cache writable, the
    canonical Git metadata read-only, owner credentials absent by construction."""
    from ce_policy import owner_terminal_props
    props = hardening() + ['BindPaths=' + str(worktree) + ' ' + str(scratch),
                           'PrivatePIDs=yes', 'PrivateDevices=yes', 'CapabilityBoundingSet=', 'AmbientCapabilities=',
                           # Deeper mounts win: the worktree's .git pointer and the shared
                           # metadata stay read-only inside the writable worktree.
                           'BindReadOnlyPaths=' + str(worktree / '.git') + ' ' + str(canonical / '.git'),
                           f'BindReadOnlyPaths=-{OWNER_HOME / ".npm-global"} -{OWNER_HOME / ".local/share/pnpm"}',
                           'KillMode=control-group', 'TimeoutStopSec=15']
    if not network:
        props.append('PrivateNetwork=yes')
    return props + owner_terminal_props()


def task_env(scratch) -> dict[str, str]:
    """Every path a tool writes points into the task cache; the pnpm store is never shared."""
    s = str(scratch)
    return {'HOME': s + '/home', 'USER': OWNER, 'LOGNAME': OWNER, 'LANG': 'C.UTF-8',
            'XDG_CONFIG_HOME': s + '/config', 'XDG_CACHE_HOME': s + '/cache',
            'XDG_DATA_HOME': s + '/data', 'XDG_STATE_HOME': s + '/state',
            'npm_config_cache': s + '/cache/npm', 'npm_config_store_dir': s + '/cache/pnpm-store',
            'PIP_CACHE_DIR': s + '/cache/pip', 'UV_CACHE_DIR': s + '/cache/uv',
            'PLAYWRIGHT_BROWSERS_PATH': s + '/cache/ms-playwright', 'PNPM_HOME': s + '/data/pnpm',
            'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_TERMINAL_PROMPT': '0',
            'PATH': f'{OWNER_HOME / ".npm-global/bin"}:/usr/local/bin:/usr/bin'}


def build_props(release, cache) -> list[str]:
    """The build of an upstream release, run as ce-hermes: only the release directory and the
    build cache are writable, and nothing of any home is visible."""
    return ['NoNewPrivileges=yes', 'ProtectSystem=strict', 'ProtectHome=tmpfs', 'PrivateTmp=yes',
            'PrivateDevices=yes', 'RestrictSUIDSGID=yes', 'ProtectKernelTunables=yes',
            'ProtectKernelModules=yes', 'ProtectControlGroups=yes',
            'InaccessiblePaths=-/run/user -/run/dbus -/root',
            'ReadWritePaths=' + str(release) + ' ' + str(cache), 'UMask=0022',
            'MemoryMax=8G', 'TasksMax=4096']


# ---------- the broker contract: one fixed action table ----------

#: Where the gateway and every owner-launched chat live; a caller anywhere else is refused.
CGROUP_PREFIX = '/ce.slice/ce-hermes.slice/'
REQUEST_LIMIT = 2 * 1024**2
REPLY_LIMIT = 512 * 1024
_S = {'type': 'string'}
_PT = {'project': dict(_S, description='A registered OS project.'),
       'task': dict(_S, description='Task slug; the worktree is ~/worktrees/<project>/<task> on hermes/<task>.')}
#: action -> (description, JSON schema properties, required). Nothing here publishes, pushes,
#: opens a pull request, merges, deploys or deletes.
ACTIONS = {
    'observe.update_status': ('OS release, configuration, policy and tool-pin status (omctl host update status).', {}, ()),
    'observe.projects': ('Registered projects and their on-disk state.', {}, ()),
    'observe.tasks': ('Task worktrees of one project.', {'project': _PT['project']}, ('project',)),
    'observe.previews': ('Local and edge preview registries.', {}, ()),
    'observe.evidence': ('Recorded evidence and OS reports (redacted listing).', {}, ()),
    'observe.orca': ('Orca service, policy and runtime status as OS sees it.', {}, ()),
    'observe.host_check': ('Machine health as this confined observer sees it (root-only rows read NOT_TESTED); '
                           'admin_request dev.host.check is the full check. Slow; not for every question.', {}, ()),
    'observe.net': ('OS Network overview across dev and edge. Slow; not for every question.', {}, ()),
}


def tool_name(action: str) -> str:
    return action.replace('.', '_')
