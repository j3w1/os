"""Managed Git pre-push and GitHub CLI write checks."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import unquote

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from om_privacy import LIMIT, Refused, Scan, guarded

UNKNOWN = 'Unknown repository visibility. Check GitHub access and name the repository explicitly.'
OPAQUE = 'Cannot inspect this write, use explicit repository, title and body or notes with the full gh command.'
SLUG = r'[\w.-]+/[\w.-]+'
URL = r'(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)(' + SLUG + r')'
READS = """repo.view repo.list repo.clone repo.deploy-key.list issue.view issue.list issue.status
    pr.view pr.list pr.status pr.diff pr.checks pr.checkout release.view release.list release.download
    release.verify release.verify-asset workflow.view workflow.list run.view run.list run.watch run.download
    search.code search.issues search.prs search.repos search.commits label.list cache.list alias.list
    config.get config.list auth.status attestation.verify""".split()
LOCAL = 'auth.login auth.setup-git auth.git-credential'.split()
TEXT = """issue.create issue.comment issue.edit issue.close issue.reopen pr.create pr.edit pr.comment pr.review
    pr.close pr.reopen pr.merge pr.ready release.create release.edit repo.create repo.edit workflow.run run.rerun api""".split()
FILES = {'--input', '--body-file', '--notes-file'}
RELEASE_FILES = (('release', 'upload'), ('release', 'create'), ('release', 'delete-asset'))


def read_gh(gh, args, error=UNKNOWN):
    try:
        env = dict(os.environ, NO_COLOR='1', GH_PAGER='cat')
        return subprocess.check_output([gh, *args], stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       timeout=15, text=True, env=env).strip()
    except (OSError, UnicodeError, subprocess.SubprocessError):
        raise Refused(error) from None


def private(gh, repo):
    if repo and (not re.fullmatch(SLUG, repo) or set(repo.split('/')) & {'.', '..'}):
        raise Refused(UNKNOWN)
    value = read_gh(gh, ['api', '--hostname', 'github.com', '--cache', '30s',
                         'repos/' + (repo or '{owner}/{repo}'), '--jq', '.visibility'])
    if value not in ('public', 'private'):
        raise Refused(UNKNOWN)
    return value == 'private'


def remote(url):
    match = re.fullmatch(URL + '/?', url)
    if not match:
        raise Refused(UNKNOWN)
    return match[1].removesuffix('.git')


def public_bases(gh, repo):
    try:
        raw = read_gh(gh, ['api', '--hostname', 'github.com', '--cache', '30s',
                           f'repos/{repo}/git/matching-refs/heads', '--jq', '.[].object.sha'])
    except Refused:
        return []
    shas = list(dict.fromkeys(s for s in raw.splitlines() if re.fullmatch(r'[0-9a-f]{40}', s)))
    if not shas:
        return []
    out = subprocess.run(
        ['/usr/bin/git', '--no-replace-objects', '--no-lazy-fetch', 'cat-file', '--batch-check=%(objectname) %(objecttype)'],
        input='\n'.join(shas) + '\n', capture_output=True, text=True, timeout=15).stdout
    return [line.split()[0] for line in out.splitlines() if line.endswith(' commit')]


def push(gh, url, lines):
    if os.path.isabs(url) and os.path.samefile(url, '.'):
        return  # om_pins compares and swaps a local ref within the same repository.
    lines = list(lines)
    for line in lines:
        local, tip, target, base = line.split()
        if local.startswith('refs/heads/os/') or target.startswith('refs/heads/os/'):
            raise Refused('Standing role branches stay local.')
    repo = remote(url)
    if private(gh, repo):
        return
    scan, known = Scan(), None
    for line in lines:
        local, tip, target, base = line.split()
        if tip.strip('0') and not base.strip('0') and known is None:
            known = public_bases(gh, repo)
        scan.update('.', local, tip, target, base, known or ())
    scan.require_clean()


def content(path):
    """Pin exactly the bytes we check, including piped input, until gh reads them."""
    if path != '-' and not Path(path).is_file():
        raise Refused('Unreadable input file.')
    from contextlib import nullcontext
    with (open(path, 'rb') if path != '-' else nullcontext(sys.stdin.buffer)) as stream:
        data = stream.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise Refused('Privacy input limit reached.')
    return data.decode()


def snapshot(text):
    fd = os.memfd_create('gh-input')
    with os.fdopen(fd, 'wb', closefd=False) as stream:
        stream.write(text.encode())
    os.lseek(fd, 0, 0)
    os.set_inheritable(fd, True)
    return '/proc/self/fd/' + str(fd)


def flag_table(gh, command):
    """Use the delegate's own value types and inherited flags. Never probe an alias."""
    error = Refused('Cannot read gh --help for this command, so the write was stopped.')
    help_text = read_gh(gh, [*command, '--help'], str(error))
    table = {}
    for block in re.findall(r'(?m)^(?:INHERITED )?FLAGS\n([^\n]+(?:\n[^\n]+)*)', help_text):
        for row in block.splitlines():
            spec = re.split('  +', row.strip(), maxsplit=1)[0]
            match = re.fullmatch(r'(?:(-\w), )?(--[\w-]+)(\[=true\|false\]| \S+)', spec)
            if not match:
                raise error
            short, name, kind = match.groups()
            for key in filter(None, (short, name)):
                if key in table:
                    raise error
                table[key] = name, kind.startswith(' ')
    if 'INHERITED FLAGS' not in help_text.splitlines() or '--help' not in table:
        raise error
    return table


def bad_flag(key):
    name = key.partition('=')[0] if key.startswith('--') else key[:2]
    safe = name if re.fullmatch(r'--?[\w-]{1,60}', name) else 'flag'
    scan = Scan()
    scan.text('flag', safe)
    scan.require_clean()
    raise Refused(f'Cannot verify {safe}, use explicit flags listed by gh --help.')


def options(table, args):
    pairs, words = [], []
    it = iter(args)
    for arg in it:
        if arg == '--':
            words.extend(it)
            break
        if not arg.startswith('-') or arg == '-':
            words.append(arg)
            continue
        while arg:
            key = arg.partition('=')[0] if arg.startswith('--') else arg[:2]
            if key not in table:
                bad_flag(key)
            name, takes_value = table[key]
            rest = arg[len(key):]
            if takes_value or rest.startswith('='):
                value = rest.removeprefix('=') if rest else next(it, None)
                if value is None or not takes_value and value not in ('true', 'false'):
                    bad_flag(key)
                pairs.append((name, value))
                break
            pairs.append((name, None))
            arg = '-' + rest if rest else ''
    return pairs, words


PULL_REQUEST_AUTHORS = {(flag, 'pull_request_creation_policy=' + value) for flag in ('--field', '--raw-field')
                        for value in ('all', 'collaborators_only')}
RULESET = r'POST rulesets|PUT rulesets/\d+'
STATUS = r'POST statuses/[0-9a-f]{40}'
STATUS_OWNER = 'j3w1'
STATUS_CONTEXT = 'Pod gate'
STATUS_STATES = frozenset(('success', 'failure'))
STATUS_DESCRIPTION_MAX = 140
STATUS_FIELDS = frozenset(('state', 'context', 'description'))
API_ALLOWED = frozenset((
    '--method', '--raw-field', '--field', '--header', '--jq', '--input', '--silent', '--include', '--hostname',
))
REST = {
    r'POST issues|PATCH issues/\d+': 'title body state state_reason labels assignees milestone',
    r'POST pulls|PATCH pulls/\d+': 'title body head base state draft maintainer_can_modify',
    r'POST issues/\d+/comments|PATCH (?:issues|pulls)/comments/\d+': 'body',
    r'POST pulls/\d+/comments': 'body path line side start_line start_side commit_id in_reply_to',
    r'POST pulls/\d+/reviews': 'body event commit_id',
    r'POST releases|PATCH releases/\d+': 'tag_name name body prerelease',
    r'PUT interaction-limits': 'limit expiry',
    r'PUT actions/permissions': 'enabled allowed_actions',
    r'PUT actions/permissions/workflow': 'default_workflow_permissions can_approve_pull_request_reviews',
    r'PUT actions/permissions/fork-pr-contributor-approval': 'approval_policy',
    RULESET: 'name target enforcement bypass_actors conditions rules',
    STATUS: 'state context description',
}


def check_pod_gate_status(repo, pairs):
    """Validate POST repos/j3w1/<name>/statuses/<40 hex> for Pod gate marks."""
    owner, _, name = repo.partition('/')
    if (owner != STATUS_OWNER
            or not re.fullmatch(r'[A-Za-z0-9._-]+', name)
            or name in ('.', '..')):
        raise Refused(OPAQUE)
    if sum(1 for k, _ in pairs if k == '--method') > 1:
        raise Refused(OPAQUE)
    if {k for k, _ in pairs} - API_ALLOWED:
        raise Refused(OPAQUE)
    input_indices = [idx for idx, (k, _) in enumerate(pairs) if k == '--input']
    field_indices = [idx for idx, (k, _) in enumerate(pairs) if k in ('--field', '--raw-field')]
    for k, v in pairs:
        if k == '--header' and not v.lower().startswith('accept:'):
            raise Refused(OPAQUE)
    if len(input_indices) > 1 or (input_indices and field_indices) or not (input_indices or field_indices):
        raise Refused(OPAQUE)
    preread = {}
    if input_indices:
        idx = input_indices[0]
        actual = content(pairs[idx][1])
        preread[idx] = actual
        try:
            payload = json.loads(actual, object_pairs_hook=no_dups)
        except ValueError:
            raise Refused(OPAQUE) from None
        if not isinstance(payload, dict) or payload.keys() - STATUS_FIELDS:
            raise Refused(OPAQUE)
        if not all(isinstance(v, str) for v in payload.values()):
            raise Refused(OPAQUE)
        values = payload
    else:
        values = {}
        for idx in field_indices:
            k, v = pairs[idx]
            field, sep, rhs = v.partition('=')
            if not sep or field not in STATUS_FIELDS or field in values:
                raise Refused(OPAQUE)
            if k == '--field' and rhs.startswith('@'):
                actual = content(rhs[1:])
                preread[idx] = actual
                values[field] = actual
            elif k == '--field' and '{' in v:
                raise Refused(OPAQUE)
            else:
                values[field] = rhs
    if (values.get('context') != STATUS_CONTEXT
            or values.get('state') not in STATUS_STATES
            or len(values.get('description', '')) > STATUS_DESCRIPTION_MAX):
        raise Refused(OPAQUE)
    return preread


def no_dups(items):
    if len(items) != len(seen := dict(items)):
        raise Refused(OPAQUE)
    return seen


def scan_json(scan, payload):
    stack = [payload]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, value in item.items():
                scan.text('json', key)
                stack.append(value)
        elif isinstance(item, list):
            stack.extend(item)
        else:
            scan.text('json', str(item))


def normalize(target, suffix='/?'):
    match = re.fullmatch(r'(?:(?:https://)?github\.com/)?(' + SLUG + ')' + suffix, target, re.I)
    if not match:
        raise Refused(UNKNOWN)
    return match[1]


def all_private(gh, pairs, words, repo=None):
    targets = {normalize(v) for k, v in pairs if k == '--repo'}
    targets.update(normalize(t) for t in (repo, os.environ.get('GH_REPO')) if t)
    # An operand resembling a URL can only add a target, never displace the checkout.
    remotes = subprocess.run(['/usr/bin/git', 'remote', '-v'], capture_output=True, text=True)
    targets.update(remote(line.split()[1]) for line in remotes.stdout.splitlines())
    if not targets:
        targets.add(None)
    targets.update(normalize(w, r'(?:/.*)?') for w in words if '://' in w or w.lower().startswith('github.com/'))
    return all([private(gh, target) for target in targets])


def classification(command):
    key = '' if any('.' in w for w in command) else '.'.join(command)
    return 'read' if key in READS else 'text' if key in TEXT else 'private'


def gh_args(gh, args, exec_env=None):
    exec_env = {} if exec_env is None else exec_env
    if not args or args[0] in ('--version', 'version', 'help', 'completion'):
        return args
    if args[0] == 'co' and re.search(r'(?m)^co:\s*pr checkout$', read_gh(gh, ['alias', 'list'])):
        return ['pr', 'checkout', *args[1:]]
    api = args[0] == 'api'
    command = args[:1] if api else args[:3] if args[:2] == ['repo', 'deploy-key'] else args[:2]
    if command[-1].startswith('-'):
        bad_flag(command[-1])
    mode = classification(command)
    if mode == 'read' or '.'.join(command) in LOCAL:
        return args
    if not api and (len(command) < 2 or args[0] not in ('repo', 'issue', 'pr', 'release', 'label', 'workflow', 'run', 'cache')):
        raise Refused(OPAQUE)
    pairs, words = options(flag_table(gh, command), args[len(command):])
    flags = dict(pairs)
    if any(word.startswith('-') and word != '-' for word in words):
        raise Refused(OPAQUE)
    if flags.get('--hostname', os.environ.get('GH_HOST', 'github.com')) != 'github.com':
        raise Refused(UNKNOWN)
    nested = False
    preread = {}
    if api:
        if len(words) != 1:
            raise Refused(OPAQUE)
        endpoint = words[0]
        if endpoint == 'graphql':
            query = flags.get('--raw-field', '')
            if len(pairs) == 1 and re.match(r'query=\s*(?:query\s+)?\{', query) and 'mutation' not in query:
                return args
            raise Refused(OPAQUE)
        fields = {'--field', '--raw-field', '--input'} & flags.keys()
        method = flags.get('--method', 'POST' if fields else 'GET')
        if method == 'GET':
            return args
        if method == 'PATCH' and re.fullmatch('/?repos/' + SLUG, endpoint) and '..' not in endpoint:
            # This address also changes visibility, name and security. One setting is allowed, alone, also on a
            # private repository, so it is decided here, before the visibility check below.
            wanted = [pair for pair in pairs if pair[0] not in ('--method', '--jq', '--silent', '--include')]
            if len(wanted) != 1 or wanted[0] not in PULL_REQUEST_AUTHORS:
                raise Refused(OPAQUE)
            return args
        match = re.fullmatch(r'/?repos/(' + SLUG + r'|\{owner\}/\{repo\})/(.+)', endpoint)
        if not match or '..' in endpoint or '%' in endpoint.split('?')[0]:
            raise Refused(OPAQUE)
        route = method + ' ' + match[2]
        permitted = next((set(v.split()) for k, v in REST.items() if re.fullmatch(k, route)), None)
        if not permitted:  # A template source need not be the destination.
            raise Refused(OPAQUE)
        nested = bool(re.fullmatch(RULESET, route))
        if re.fullmatch(STATUS, route):
            preread = check_pod_gate_status(match[1], pairs)
        if all_private(gh, pairs, [], None if match[1] == '{owner}/{repo}' else match[1]):
            if not preread:
                return args
            output = command + words
            for idx, (key, value) in enumerate(pairs):
                if value is None:
                    output.append(key)
                elif idx in preread:
                    prefix = value.partition('=')[0] + '=@' if key == '--field' else ''
                    output.append(key + '=' + prefix + snapshot(preread[idx]))
                else:
                    output.append(key + '=' + value)
            return output
        if nested and ('--input' not in flags or {'--field', '--raw-field'} & flags.keys()):
            raise Refused(OPAQUE)
        allowed = API_ALLOWED
        for key, value in pairs:
            if key == '--header' and not value.lower().startswith('accept:'):
                raise Refused(OPAQUE)
            if key in ('--field', '--raw-field') and value.partition('=')[0] not in permitted:
                raise Refused(OPAQUE)
    elif command == ['repo', 'create']:
        visibility = [(k, v) for k, v in pairs if k in ('--public', '--private', '--internal')]
        if len(words) != 1:
            raise Refused(OPAQUE)
        if '/' in words[0]:
            normalize(words[0])
        if visibility == [('--private', None)]:
            return args
        if visibility != [('--public', None)]:
            raise Refused('Use explicit --private or --public with a named empty repository.')
        allowed = {'--public', '--description', '--homepage', '--source', '--remote', '--disable-wiki', '--disable-issues'}
    else:
        release_files = tuple(command) in RELEASE_FILES
        if ((len(words) > 1 and command != ['issue', 'edit'] and not release_files)
                or (words and command in (['issue', 'create'], ['pr', 'create']))):
            raise Refused(OPAQUE)
        if command == ['issue', 'edit'] and any(not w.lstrip('#').isdigit() and '://' not in w for w in words):
            raise Refused(OPAQUE)
        if any(k == '--visibility' and v != 'private' for k, v in pairs):
            raise Refused('Opening an existing repository to the public is disabled.')
        target = words[0] if words and (command[0] == 'repo' and len(command) == 2 or command == ['label', 'clone']) else None
        if all_private(gh, pairs, words, target):
            return args
        if release_files and len(words) > 1:
            raise Refused(OPAQUE)
        if command == ['repo', 'edit'] and flags.get('--visibility') == 'private' and flags.keys() <= {
                '--visibility', '--accept-visibility-change-consequences'}:
            exec_env['GH_PROMPT_DISABLED'] = '1'
            return args
        if mode != 'text':
            raise Refused(f'gh {" ".join(command)} is not supported on public repositories.')
        if command == ['workflow', 'run']:
            if (len(words) != 1 or '--repo' not in flags
                    or not re.fullmatch(r'[0-9]+|[^\s/.][^/\s]*\.ya?ml', words[0], re.I)):
                raise Refused(OPAQUE)
            allowed = {'--repo', '--ref', '--field', '--raw-field'}
        elif command == ['run', 'rerun']:
            if ('--repo' not in flags or (words and not re.fullmatch(r'[0-9]+', words[0]))
                    or (not words and '--job' not in flags)):
                raise Refused(OPAQUE)
            allowed = {'--repo', '--failed', '--job'}
        elif command == ['pr', 'ready']:
            if words and not re.fullmatch(r'[0-9]+', words[0]):
                raise Refused(OPAQUE)
            allowed = {'--repo', '--undo'}
        elif command == ['release', 'edit'] and '--draft' in flags:
            if ('--draft', 'false') in pairs:
                raise Refused('Publishing a draft release with --draft=false is not supported on public repositories.')
            if len(words) != 1 or '--repo' not in flags:
                raise Refused(OPAQUE)
            allowed = {'--repo', '--draft'}
        else:
            body = {'--notes', '--notes-file'} if command[0] == 'release' else {'--body', '--body-file'}
            if ((command[-1] == 'edit' and not flags.keys() - {'--repo'})
                    or (command[-1] in ('create', 'comment', 'review') and not flags.keys() & body)
                    or (command in (['issue', 'create'], ['pr', 'create']) and '--title' not in flags)):
                raise Refused(OPAQUE)
            allowed = set("""--repo --title --body --notes --body-file --notes-file --comment --base --head --assignee
                --label --reviewer --milestone --match-head-commit --squash --merge --rebase --delete-branch --subject
                --draft --prerelease --latest --target --approve --request-changes --reason --add-label --remove-label
                --add-reviewer --verify-tag --create-if-none --edit-last --description --homepage --add-topic --remove-topic
                --enable-issues --enable-wiki --enable-projects --enable-discussions --default-branch --enable-auto-merge --yes""".split())
    if flags.keys() - allowed:
        raise Refused(OPAQUE)
    scan, output, files = Scan(), command + words, []
    for item in words:
        scan.text('argument', item)
        if (decoded := unquote(item)) != item:
            scan.text('argument', decoded)
    for idx, (key, value) in enumerate(pairs):
        if value is None:
            output.append(key)
            continue
        field, sep, rhs = value.partition('=')
        if key in FILES or (key == '--field' and sep and rhs.startswith('@')):
            prefix, path = '', value
            if key == '--field':
                path = rhs[1:]
                scan.text('field', field)
                prefix = field + '=@'
            actual = preread[idx] if idx in preread else content(path)
            scan.text('input', actual)
            if key == '--input':
                payload = json.loads(actual, object_pairs_hook=no_dups)
                if not isinstance(payload, dict) or payload.keys() - permitted:
                    raise Refused(OPAQUE)
                if not nested and any(isinstance(f, (list, dict)) for v in payload.values()
                                      for f in (v if isinstance(v, list) else [v])):
                    raise Refused(OPAQUE)
                scan_json(scan, payload)
            files.append((len(output), actual))
            value = prefix
        elif key == '--field' and '{' in value:
            raise Refused(OPAQUE)
        elif key not in ('--source', '--remote'):
            scan.text(key, value)
            if key in ('--field', '--raw-field'):
                scan.text('field', field)
                scan.text('field', rhs)
        output.append(key + '=' + value)
    scan.require_clean()
    if command == ['run', 'rerun'] and any(k == '--job' and not re.fullmatch(r'[0-9]+', v or '') for k, v in pairs):
        raise Refused(OPAQUE)
    for index, actual in files:
        output[index] += snapshot(actual)
    exec_env['GH_PROMPT_DISABLED'] = '1'
    return args if command[0] == 'repo' else output


if __name__ == '__main__':
    from om_send_guard import delegate
    try:
        guarded(lambda: push(delegate(Path(__file__), 'gh', os.environ), sys.argv[2], sys.stdin))
    except Refused as error:
        sys.exit(str(error))
