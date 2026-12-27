"""GitHub, through the owner's existing login (family G).

Every step runs inside a om-govx unit as a dynamic uid, with the owner's GitHub login delivered as
the credential `github-native` (read by the credential service from gh's hosts.yml at effect time).
Every step first proves it acts as the owner (GET /user), then performs fixed REST routes and
reads back the native effect. Typed issue and PR writes refuse workflow metadata before sending any
request. The repository label deletion row takes exact names and requires a verified archive.

What CE creates (issues, pull requests, comments) ends with the operation's marker
`<!-- om-op:OP -->`. Before creating, a step looks for an item that already carries its marker and
returns that instead, so a retried operation never opens a duplicate; reconcile finds the same
marker. A marked item whose content is not what was planned is refused, never adopted.
"""
from __future__ import annotations

import hashlib
import re
import time
from urllib.parse import quote, urlencode

from om_admin_capabilities import BRANCH, SHA
from om_admin_exec import StepError, _expect, gh, identity

READ_ROUTES = {
    'repo': '/repos/{repo}',
    'issue': '/repos/{repo}/issues/{number}',
    'pull': '/repos/{repo}/pulls/{number}',
    'comments': '/repos/{repo}/issues/{number}/comments?per_page=100&page={page}',
    'reviews': '/repos/{repo}/pulls/{number}/reviews?per_page=100&page={page}',
    'review_comments': '/repos/{repo}/pulls/{number}/comments?per_page=100&page={page}',
    'file': '/repos/{repo}/contents/{path}?ref={ref}',
    'checks': '/repos/{repo}/commits/{ref}/check-runs?per_page=100',
    'runs': '/repos/{repo}/actions/runs?per_page=30',
    'run_jobs': '/repos/{repo}/actions/runs/{run_id}/jobs?per_page=100',
}
#: The one object github.attribution reads, by kind: who GitHub says wrote it.
ATTRIBUTION_ROUTES = {
    'issue': '/repos/{repo}/issues/{number}',
    'pull': '/repos/{repo}/pulls/{number}',
    'issue_comment': '/repos/{repo}/issues/comments/{id}',
    'review': '/repos/{repo}/pulls/{number}/reviews/{id}',
    'review_comment': '/repos/{repo}/pulls/comments/{id}',
}
#: The only base the G family opens pull requests against (github.pr.create), and so merges into.
MERGE_BASE = 'main'
#: Metadata fields that typed GitHub commands refuse in inputs and payloads.
METADATA_FIELDS = frozenset({'labels', 'assignee', 'assignees', 'milestone', 'projects', 'type'})
#: What each write may send, exactly.
SENDS = {
    'issue.create': ('title', 'body'),
    'issue.edit': ('title', 'body', 'state'),
    'pr.create': ('title', 'head', 'base', 'body', 'draft'),
    'pr.merge': ('sha', 'merge_method'),
    'rerun': (),
}
MARKER = re.compile(r'<!--\s*om-op:')
PAGE = 100
CHECK_PAGES = 3
#: Mergeability and a new run attempt are computed by GitHub after the request; read again this often.
POLLS = 3
PAUSE = 2.0
#: Clock disagreement tolerated between this machine and GitHub before a time comparison decides.
SKEW_S = 300
MERGEABLE_STATES = ('clean', 'has_hooks')
#: mergeable_state -> (refusal, reason) for a pull request GitHub would not merge cleanly.
UNMERGEABLE = {
    'dirty': ('conflicts', 'it has merge conflicts'),
    'behind': ('behind', 'its head is behind the base and the base requires it to be up to date'),
    'blocked': ('blocked', 'branch protection blocks it (reviews or required checks)'),
    'draft': ('draft', 'it is a draft'),
    'unstable': ('checks_failing', 'a commit status is not passing'),
    'unknown': ('mergeability_unknown', 'GitHub has not computed its mergeability yet; ask again shortly'),
}
CHECKS_PASSED = ('success', 'neutral', 'skipped')
RUN_FAILED = ('failure', 'cancelled', 'timed_out', 'startup_failure')


# ---------- routes, answers and payloads ----------

def _route(template, args) -> str:
    """A fixed template filled with quoted values; nothing a caller sends becomes a route."""
    return template.format(**{k: quote(str(v), safe='/') for k, v in args.items()})


def _check(status, value, ok=(200,), named=None):
    """GitHub's answer, or a refusal named for the status when the step knows what it means."""
    if status in ok:
        return value
    if named and status in named:
        code, text = named[status]
        message = value.get('message') if isinstance(value, dict) else None
        raise StepError(code, text + ' (HTTP ' + str(status) + (': ' + str(message)[:160] if message else '') + ').')
    _expect(status, value, ok)


def _get(token, path, open_, *, named=None, kind=dict):
    status, _, value = gh(token, 'GET', path, open_=open_)
    _check(status, value, named=named)
    if not isinstance(value, kind):
        raise StepError('github', 'GitHub answered with an unexpected shape.')
    return value


def _no_metadata(keys):
    meta = METADATA_FIELDS & set(keys)
    if meta:
        raise StepError('metadata_field', 'Typed GitHub commands never set metadata (' + ', '.join(sorted(meta))
                        + '). Use gh through owner.exec for workflow labels '
                        '(docs/run/MAINTAIN.md#priority-queue). Nothing was sent.')


def _payload(data, write) -> dict:
    """The exact body a write sends, limited to its declared keys."""
    _no_metadata(data)
    extra = set(data) - set(SENDS[write])
    if extra:
        raise StepError('payload', 'Refusing to send ' + ', '.join(sorted(extra)) + '.')
    return dict(data)


def _inputs(step, allowed) -> dict:
    """The validated inputs, checked again inside the unit before any request."""
    args = step.get('args')
    if not isinstance(args, dict):
        raise StepError('inputs', 'The step carries no inputs.')
    _no_metadata(args)
    extra = set(args) - set(allowed)
    if extra:
        raise StepError('unknown_key', 'Unknown input: ' + ', '.join(sorted(extra)) + '.')
    return args


def _wait():
    if PAUSE:
        time.sleep(PAUSE)


# ---------- the operation marker ----------

def marker(op) -> str:
    return '<!-- om-op:' + op + ' -->'


def _marked(body, op) -> str:
    """The body as published: the planned text, then this operation's marker. Text that already
    holds a marker is refused, so no item can claim another operation."""
    if MARKER.search(body):
        raise StepError('marker_in_body', 'The text already holds an OS operation marker; OS adds its own. Nothing was sent.')
    return body.rstrip() + '\n\n' + marker(op)


def _carries(item, op) -> bool:
    body = item.get('body') if isinstance(item, dict) else None
    return isinstance(body, str) and body.rstrip().endswith(marker(op))


def _norm(value):
    return value.replace('\r\n', '\n').strip() if isinstance(value, str) else value


def _field(item, key):
    if key in ('head', 'base'):
        return (item.get(key) or {}).get('ref')
    return item.get(key)


def _matches(item, want) -> bool:
    return all(_norm(_field(item, k)) == _norm(v) for k, v in want.items())


def _marked_items(items, op, login, *, issues_only=False) -> list:
    """Items this operation created: the owner's, ending with its marker; the first created first."""
    hits = [i for i in items if isinstance(i, dict) and (i.get('user') or {}).get('login') == login
            and _carries(i, op) and not (issues_only and 'pull_request' in i)]
    return sorted(hits, key=lambda i: str(i.get('created_at') or ''))


def _adopt(hits, want):
    """A retried create returns what the first attempt made, but only when it is what was planned."""
    if not _matches(hits[0], want):
        raise StepError('marker_conflict', 'An item carrying this operation\'s marker differs from the planned one; '
                                           'nothing was created or changed.')
    return hits[0]


def _owner_issues(token, repo, login, open_) -> list:
    """The owner's newest issues in a repository (pull requests included, as GitHub lists them)."""
    query = urlencode({'state': 'all', 'creator': login, 'sort': 'created', 'direction': 'desc', 'per_page': PAGE})
    return _get(token, _route('/repos/{repo}/issues', {'repo': repo}) + '?' + query, open_, kind=list)


def _pulls_from(token, repo, head, open_) -> list:
    query = urlencode({'state': 'all', 'head': repo.split('/', 1)[0] + ':' + head, 'per_page': PAGE})
    return _get(token, _route('/repos/{repo}/pulls', {'repo': repo}) + '?' + query, open_, kind=list)


# ---------- read and comment (M1) ----------

def github_identity(step, token, *, open_=None):
    who = identity(token, step['owner'], open_=open_)
    return {'verdict': 'acting as ' + who['login'], 'native': who, 'data': who}


def github_main(step, token, *, open_=None):
    args = _inputs(step, {'repo'})
    who = identity(token, step['owner'], open_=open_)
    ref = _get(token, _route('/repos/{repo}/git/ref/heads/main', args), open_)
    obj = ref.get('object') or {}
    if ref.get('ref') != 'refs/heads/main' or obj.get('type') != 'commit' or not SHA.fullmatch(str(obj.get('sha', ''))):
        raise StepError('github', 'GitHub did not prove the exact main commit.')
    data = {'repo': args['repo'], 'ref': ref['ref'], 'sha': obj['sha']}
    return {'verdict': 'read current main of ' + args['repo'], 'native': {'login': who['login'], **data}, 'data': data}


def content_digest(item) -> str:
    """What an instruction says, as CE hashes it: the title and body of an issue or pull request, the
    body of a comment or review. An edit changes it; a comment or label added elsewhere does not."""
    body = item.get('body') if isinstance(item.get('body'), str) else ''
    title = item.get('title') if isinstance(item.get('title'), str) else None
    return hashlib.sha256(((title + '\n\n') if title is not None else '').encode() + body.encode()).hexdigest()


def attribution_of(item, owner_id, owner) -> dict:
    """Who GitHub says wrote one object, as CE computes it: the numeric account id decides, never a
    name in the text. A body carrying a CE operation marker is a receipt CE posted, not an instruction.
    An issue or pull request is cited by its number; a comment or review by its id."""
    user = item.get('user') or {}
    body = item.get('body') if isinstance(item.get('body'), str) else ''
    return {'id': item.get('id'), 'number': item.get('number'), 'author_login': user.get('login'),
            'author_id': user.get('id'), 'author_type': user.get('type'),
            'owner': type(owner_id) is int and user.get('id') == owner_id and user.get('login') == owner,
            'receipt': bool(MARKER.search(body)),
            'updated_at': item.get('updated_at') or item.get('submitted_at') or item.get('created_at'),
            # When the instruction was written, for the age of a source: an issue or pull request's updated_at
            # moves with any comment or label (CE's receipts too), so its creation time counts; a comment's or
            # review's own edit time is its own.
            'written_at': (item.get('created_at') if 'title' in item else
                           item.get('updated_at') or item.get('submitted_at') or item.get('created_at')),
            'content_sha256': content_digest(item)}


def github_read(step, token, *, open_=None):
    args = dict(step['args'])
    args.setdefault('page', 1)              # comments, reviews and review comments come 100 to a page
    who = identity(token, step['owner'], open_=open_)
    status, _, value = gh(token, 'GET', _route(READ_ROUTES[args['kind']], args), open_=open_)
    _expect(status, value)
    items = value if isinstance(value, list) else [value] if args['kind'] in ('issue', 'pull') else []
    attribution = [attribution_of(i, step.get('owner_id'), step['owner']) for i in items if isinstance(i, dict)]
    return {'verdict': 'read ' + args['kind'] + ' of ' + args['repo'],
            'native': {'login': who['login'], 'attribution': attribution}, 'data': value}


def github_attribution(step, token, *, open_=None):
    """Admission's source check: the one object, re-read now, and whether the owner wrote it."""
    args = step['args']
    if type(step.get('owner_id')) is not int:
        raise StepError('owner_unbound', 'The policy binds no owner GitHub id; the owner runs host admin setup.')
    needs = {'issue': {'number'}, 'pull': {'number'}, 'issue_comment': {'id'}, 'review_comment': {'id'},
             'review': {'id', 'number'}}[args['object']]
    if not needs <= set(args):
        raise StepError('inputs', 'A ' + args['object'] + ' is cited by its ' + ' and '.join(sorted(needs)) + '.')
    identity(token, step['owner'], open_=open_)
    status, _, value = gh(token, 'GET', _route(ATTRIBUTION_ROUTES[args['object']], args), open_=open_)
    _expect(status, value)
    native = attribution_of(value, step['owner_id'], step['owner'])
    if args.get('body_editors'):
        native.update(body_editors=body_editors(step, token, value, open_=open_), editors_complete=True,
                      body_sha256=hashlib.sha256((value.get('body') or '').encode()).hexdigest())
    if args.get('scope_source'):
        match = re.fullmatch(r'https://api.github.com/repos/' + re.escape(args['repo'])
                             + r'/issues/([1-9][0-9]*)', str(value.get('issue_url')))
        if not match:
            raise StepError('source_unavailable', 'GitHub could not bind the amendment to its issue.')
        native.update(issue_number=int(match[1]), body_sha256=hashlib.sha256((value.get('body') or '').encode()).hexdigest())
    cited = args.get('id') if args['object'] not in ('issue', 'pull') else '#' + str(args['number'])
    return {'verdict': args['object'] + ' ' + str(cited) + ' by ' + str(native['author_login'])
                       + (' (the owner)' if native['owner'] else ''), 'native': native, 'data': native}


def body_editors(step, token, issue, *, open_=None):
    """Complete bounded GraphQL edit history; absent actors and hidden edits grant nothing.

    GitHub GraphQL UserContentEdit: editor(login, User.databaseId), editedAt,
    deletedAt; connection pageInfo and totalCount prove complete pagination.
    """
    node_id = issue.get('node_id')
    if not isinstance(node_id, str):
        raise StepError('source_unavailable', 'GitHub supplied no issue node id.')
    query = ('query($id:ID!,$after:String){node(id:$id){... on Issue{body '
             'userContentEdits(first:100,after:$after){totalCount pageInfo{hasNextPage endCursor} '
             'nodes{editedAt deletedAt editor{login ... on User{databaseId}}}}}}}')
    rows, after, total = [], None, None
    for _ in range(10):
        status, _, reply = gh(token, 'POST', '/graphql', {'query': query, 'variables': {'id': node_id, 'after': after}}, open_=open_)
        _expect(status, reply)
        try:
            if reply.get('errors'):
                raise ValueError('errors')
            node = reply['data']['node']
            if node['body'] != issue.get('body'):
                raise ValueError('body changed')
            edits = node['userContentEdits']
            if type(edits['totalCount']) is not int or not isinstance(edits['nodes'], list):
                raise ValueError('incomplete')
            if total is not None and total != edits['totalCount']:
                raise ValueError('history changed')
            total = edits['totalCount']
            for item in edits['nodes']:
                editor = item.get('editor') or {}
                stamp = item['editedAt']
                from om_decisions import instant
                instant(stamp)
                rows.append({'login': editor.get('login'), 'id': editor.get('databaseId'), 'edited_at': stamp,
                             'owner': item.get('deletedAt') is None and editor.get('login') == step['owner']
                             and type(editor.get('databaseId')) is int and editor['databaseId'] == step['owner_id']})
            page = edits['pageInfo']
            if page['hasNextPage'] is False:
                if len(rows) != total:
                    raise ValueError('incomplete')
                return rows
            cursor = page['endCursor']
            if page['hasNextPage'] is not True or not isinstance(cursor, str) or not cursor or cursor == after:
                raise ValueError('cursor')
            after = cursor
        except (KeyError, TypeError, ValueError):
            raise StepError('source_unavailable', 'GitHub could not prove the complete issue body edit history.') from None
    raise StepError('source_unavailable', 'Issue body edit history exceeds the bounded observation.')


def guard_write(token, repo, open_, fields, *, metadata=None, push=None, directory=None):
    """The executor has no access to host settings except its booked credentials."""
    import os
    from om_privacy import Scan, Refused, guarded

    if metadata is None:
        metadata = _get(token, '/repos/' + repo, open_)
    visibility = metadata.get('visibility')
    if visibility == 'private':
        return
    if visibility != 'public':
        raise StepError('privacy', 'Unknown repository visibility. Nothing sent.')

    def check():
        scan = Scan(directory or os.environ['CREDENTIALS_DIRECTORY'])
        for name, value in fields.items():
            if isinstance(value, str):
                scan.text(name, value)
        if push:
            push(scan)
        scan.require_clean()
    try:
        guarded(check)
    except Refused as error:
        raise StepError('privacy', str(error)) from None


def github_issue_comment(step, token, *, open_=None):
    args = step['args']
    identity(token, step['owner'], open_=open_)
    body = args['body'].rstrip() + '\n\n' + marker(step['op'])
    guard_write(token, args['repo'], open_, {'body': body})
    status, _, value = gh(token, 'POST', _route('/repos/{repo}/issues/{number}/comments', args), {'body': body}, open_=open_)
    _expect(status, value, ok=(201,))
    native = {'comment_id': value.get('id'), 'html_url': value.get('html_url'), 'marker': marker(step['op'])}
    return {'verdict': 'commented on ' + args['repo'] + '#' + str(args['number']), 'native': native,
            'data': {'id': value.get('id'), 'html_url': value.get('html_url')}}


# ---------- issues ----------

def github_issue_create(step, token, *, open_=None):
    """POST /repos/{repo}/issues with title and the marked body, nothing else. A retry finds the
    issue its first attempt opened among the owner's newest issues and returns it."""
    args = _inputs(step, ('repo', 'title', 'body'))
    want = {'title': args['title'], 'body': _marked(args['body'], step['op'])}
    who = identity(token, step['owner'], open_=open_)
    hits = _marked_items(_owner_issues(token, args['repo'], who['login'], open_), step['op'], who['login'], issues_only=True)
    if hits:
        issue = _adopt(hits, want)
    else:
        guard_write(token, args['repo'], open_, want)
        status, _, issue = gh(token, 'POST', _route('/repos/{repo}/issues', args), _payload(want, 'issue.create'), open_=open_)
        _check(status, issue, ok=(201,), named={410: ('issues_disabled', 'Issues are disabled in ' + args['repo'])})
        if not isinstance(issue, dict) or type(issue.get('number')) is not int:
            raise StepError('readback', 'GitHub accepted the issue but returned no number; reconcile finds it by its marker.')
    native = {'number': issue['number'], 'html_url': issue.get('html_url'), 'marker': marker(step['op']),
              'created': not hits, 'login': who['login']}
    return {'verdict': ('opened ' if not hits else 'already opened by this operation: ') + args['repo'] + '#'
            + str(issue['number']), 'native': native, 'data': {'number': issue['number'], 'html_url': issue.get('html_url')}}


def _edit_want(args, op) -> dict:
    want = {k: args[k] for k in ('title', 'state') if k in args}
    if 'body' in args:
        want['body'] = _marked(args['body'], op)
    return want


def github_issue_edit(step, token, *, open_=None):
    """PATCH /repos/{repo}/issues/{number} with only the fields that differ (compare before write).
    A new body ends with this operation's marker. Pull requests are not edited through this row."""
    args = _inputs(step, ('repo', 'number', 'title', 'body', 'state'))
    want = _edit_want(args, step['op'])
    if not want:
        raise StepError('inputs', 'Nothing to edit: name a title, a body or a state.')
    who = identity(token, step['owner'], open_=open_)
    path = _route('/repos/{repo}/issues/{number}', args)
    issue = _get(token, path, open_, named={404: ('not_found', 'No issue ' + str(args['number']) + ' in ' + args['repo']),
                                             410: ('not_found', 'Issue ' + str(args['number']) + ' was deleted')})
    if 'pull_request' in issue:
        raise StepError('not_an_issue', args['repo'] + '#' + str(args['number']) + ' is a pull request; this row edits issues.')
    changes = {k: v for k, v in want.items() if _norm(issue.get(k)) != _norm(v)}
    if changes:
        guard_write(token, args['repo'], open_, changes)
        status, _, issue = gh(token, 'PATCH', path, _payload(changes, 'issue.edit'), open_=open_)
        _check(status, issue, named={404: ('not_found', 'No issue ' + str(args['number']) + ' in ' + args['repo'])})
        if not isinstance(issue, dict):
            raise StepError('github', 'GitHub answered with an unexpected shape.')
        lost = [k for k in want if _norm(issue.get(k)) != _norm(want[k])]
        if lost:
            raise StepError('readback', 'GitHub did not keep the new ' + ', '.join(lost) + '.')
    native = {'number': issue.get('number'), 'updated_at': issue.get('updated_at'), 'changed': sorted(changes),
              'title': issue.get('title'), 'state': issue.get('state'), 'login': who['login'],
              'body_sha256': hashlib.sha256((issue.get('body') or '').encode()).hexdigest()}
    return {'verdict': ('edited ' + ', '.join(sorted(changes)) + ' of ' if changes else 'already as asked: ') + args['repo']
            + '#' + str(args['number']), 'native': native,
            'data': {k: native[k] for k in ('number', 'updated_at', 'title', 'state', 'changed')}}


# ---------- pull requests ----------

def github_pr_create(step, token, *, open_=None):
    """POST /repos/{repo}/pulls from a hermes/, orca/ or agent/ branch that already exists on GitHub
    into the repository's default branch, with the marked body. One open pull request per head."""
    args = _inputs(step, ('repo', 'head', 'base', 'title', 'body', 'draft'))
    if not BRANCH.fullmatch(str(args.get('head'))):
        raise StepError('head', 'OS opens pull requests only from hermes/, orca/ and agent/ branches.')
    want = {'title': args['title'], 'body': _marked(args['body'], step['op']), 'head': args['head'], 'base': args['base']}
    who = identity(token, step['owner'], open_=open_)
    metadata = _get(token, _route('/repos/{repo}', args), open_)
    default = metadata.get('default_branch')
    if default != args['base']:
        raise StepError('base_not_default', 'The base must be ' + args['repo'] + '\'s default branch (' + str(default)[:80] + ').')
    missing = ('head_missing', 'The branch ' + args['head'] + ' is not on GitHub; push it first (git.push)')
    ref = _get(token, _route('/repos/{repo}/git/ref/heads/{head}', args), open_, named={404: missing})
    pushed = (ref.get('object') or {}).get('sha')
    if ref.get('ref') != 'refs/heads/' + args['head'] or not SHA.fullmatch(str(pushed)):
        raise StepError(*missing)
    pulls = _pulls_from(token, args['repo'], args['head'], open_)
    hits = _marked_items(pulls, step['op'], who['login'])
    if hits:
        pr = _adopt(hits, want)
    else:
        other = [p for p in pulls if isinstance(p, dict) and p.get('state') == 'open']
        if other:
            raise StepError('pr_exists', 'Pull request #' + str(other[0].get('number')) + ' is already open from '
                            + args['head'] + '; OS does not open a second one.')
        payload = dict(want, **({'draft': args['draft']} if 'draft' in args else {}))
        guard_write(token, args['repo'], open_, payload, metadata=metadata)
        status, _, pr = gh(token, 'POST', _route('/repos/{repo}/pulls', args), _payload(payload, 'pr.create'), open_=open_)
        _check(status, pr, ok=(201,))
        if not isinstance(pr, dict) or type(pr.get('number')) is not int:
            raise StepError('readback', 'GitHub accepted the pull request but returned no number; reconcile finds it by its marker.')
    head = pr.get('head') or {}
    native = {'number': pr['number'], 'html_url': pr.get('html_url'), 'head_ref': head.get('ref'), 'head_sha': head.get('sha'),
              'base_ref': (pr.get('base') or {}).get('ref'), 'draft': pr.get('draft'), 'pushed_sha': pushed,
              'marker': marker(step['op']), 'created': not hits, 'login': who['login']}
    return {'verdict': ('opened ' if not hits else 'already opened by this operation: ') + args['repo'] + '#'
            + str(pr['number']) + ' from ' + args['head'], 'native': native,
            'data': {k: native[k] for k in ('number', 'html_url', 'head_sha', 'base_ref', 'draft')}}


def plan_pr_merge(args, ctx) -> dict:
    """What a merge binds besides its inputs: the exact head and the base. Deterministic and offline: the
    args carry expected_head_sha, and the base is main, the only base this family opens pull requests
    against; the executor refuses a pull request whose head or base differs."""
    facts = {'head_sha': args['expected_head_sha'], 'base': MERGE_BASE,
             'override_failed_checks': bool(args.get('override_failed_checks'))}
    return facts


def _eligible(pr, args, facts):
    """Refuse, by name, a pull request GitHub should not be asked to merge at the planned head."""
    where = args['repo'] + '#' + str(args['number'])
    head, base = pr.get('head') or {}, pr.get('base') or {}
    if pr.get('state') != 'open':
        raise StepError('closed', where + ' is closed; nothing was merged.')
    if pr.get('draft'):
        raise StepError('draft', where + ' is a draft; nothing was merged.')
    if head.get('sha') != args['expected_head_sha']:
        raise StepError('head_moved', where + ' has moved past the planned head ' + args['expected_head_sha'][:12]
                        + '; nothing was merged. Ask again for the new head.')
    if base.get('ref') != facts['base'] or (base.get('repo') or {}).get('full_name') != args['repo']:
        raise StepError('base_mismatch', where + ' does not merge into ' + facts['base'] + ' of ' + args['repo'] + '.')
    if (head.get('repo') or {}).get('full_name') != args['repo']:
        raise StepError('fork_head', where + ' comes from another repository; OS merges only the repository\'s own branches.')


def _names(items) -> str:
    return ', '.join(str(x)[:60] for x in items[:3]) + (' and ' + str(len(items) - 3) + ' more' if len(items) > 3 else '')


def _checks(token, repo, sha, open_):
    """Require hosted checks on the planned head."""
    runs, total = [], None
    for page in range(1, CHECK_PAGES + 1):
        value = _get(token, _route('/repos/{repo}/commits/{sha}/check-runs', {'repo': repo, 'sha': sha}) + '?'
                     + urlencode({'per_page': PAGE, 'page': page}), open_)
        total = value.get('total_count')
        runs += [r for r in value.get('check_runs') or [] if isinstance(r, dict)]
        if type(total) is not int or len(runs) >= total or not value.get('check_runs'):
            break
    if type(total) is not int or len(runs) < total:
        raise StepError('checks_unreadable', 'The checks of ' + sha[:12] + ' could not all be read; nothing was merged.')
    status = _get(token, _route('/repos/{repo}/commits/{sha}/status', {'repo': repo, 'sha': sha}), open_)
    if type(status.get('total_count')) is not int:
        raise StepError('checks_unreadable', 'The commit statuses of ' + sha[:12] + ' could not be read; nothing was merged.')
    pending = [r.get('name') for r in runs if r.get('status') != 'completed']
    failing = [r.get('name') for r in runs if r.get('status') == 'completed' and r.get('conclusion') not in CHECKS_PASSED]
    if status.get('total_count'):
        if status.get('state') == 'pending':
            pending.append('commit status')
        elif status.get('state') != 'success':
            failing.append('commit status')
    # Running checks refuse first: the owner's override covers checks that failed, never ones still running.
    if pending:
        raise StepError('checks_pending', 'Checks are still running on ' + sha[:12] + ': ' + _names(pending)
                        + ('; already failed: ' + _names(failing) if failing else '') + '; nothing was merged.')
    if failing:
        raise StepError('checks_failing', 'Checks did not pass on ' + sha[:12] + ': ' + _names(failing) + '; nothing was merged.')
    if not runs and not status.get('total_count'):
        raise StepError('no_checks', 'No check has run on ' + sha[:12] + '; OS merges only a head its checks have passed.')
    return len(runs) + (status.get('total_count') or 0)


def _merged(pr, args, *, merged_now, confirmed=True, who=None):
    native = {'merged': True, 'merge_commit_sha': pr.get('merge_commit_sha'), 'head_sha': (pr.get('head') or {}).get('sha'),
              'method': args['method'], 'merged_now': merged_now, 'confirmed': confirmed,
              'merged_by': (pr.get('merged_by') or {}).get('login'), 'login': (who or {}).get('login')}
    verdict = ('merged ' if merged_now else 'already merged: ') + args['repo'] + '#' + str(args['number']) + ' at ' \
        + str(native['merge_commit_sha'])[:12] + ('' if confirmed else ' (GitHub\'s merge answer; the pull request '
                                                                      'did not read back merged yet)')
    return {'verdict': verdict, 'native': native,
            'data': {k: native[k] for k in ('merged', 'merge_commit_sha', 'head_sha', 'method', 'confirmed')}}


def github_pr_merge(step, token, *, open_=None):
    """PUT /repos/{repo}/pulls/{number}/merge with sha=expected_head_sha, after the pull request is
    shown open, not a draft, at the planned head and base, its checks passed and GitHub calling it
    mergeable. Exactly one PUT: a head that moves meanwhile is GitHub's 409, reported and never retried."""
    args = _inputs(step, ('repo', 'number', 'expected_head_sha', 'method', 'override_failed_checks', 'consequence'))
    facts = step.get('facts') or {}
    if facts.get('head_sha') != args['expected_head_sha'] or facts.get('base') != MERGE_BASE:
        raise StepError('plan_facts', 'The plan does not bind this head and base; nothing was merged.')
    who = identity(token, step['owner'], open_=open_)
    path = _route('/repos/{repo}/pulls/{number}', args)
    missing = {404: ('not_found', 'No pull request ' + str(args['number']) + ' in ' + args['repo'])}
    pr = _get(token, path, open_, named=missing)
    if pr.get('merged') is True:
        if (pr.get('head') or {}).get('sha') == args['expected_head_sha'] and SHA.fullmatch(str(pr.get('merge_commit_sha'))):
            return _merged(pr, args, merged_now=False, who=who)
        raise StepError('merged_elsewhere', 'The pull request was merged at another head; OS merged nothing.')
    _eligible(pr, args, facts)
    try:
        checks = _checks(token, args['repo'], args['expected_head_sha'], open_)
    except StepError as e:
        # The owner explicitly asked to merge past failed checks; CE told them the consequence first.
        if e.code != 'checks_failing' or not facts.get('override_failed_checks'):
            raise
        checks = 'failing checks overridden by the owner'
    for _ in range(POLLS):
        if pr.get('mergeable') is not None and pr.get('mergeable_state') != 'unknown':
            break
        _wait()
        pr = _get(token, path, open_, named=missing)
        _eligible(pr, args, facts)
    state = pr.get('mergeable_state')
    if pr.get('mergeable') is False and state not in UNMERGEABLE:
        state = 'dirty'
    if pr.get('mergeable') is None:
        state = 'unknown'
    # 'unstable' is GitHub's word for failing checks that do not block the merge: what the override is for.
    if state not in MERGEABLE_STATES and not (state == 'unstable' and facts.get('override_failed_checks')):
        code, why = UNMERGEABLE.get(state, ('not_mergeable', 'GitHub calls it ' + str(state)[:40]))
        raise StepError(code, args['repo'] + '#' + str(args['number']) + ' is not eligible: ' + why + '; nothing was merged.')
    status, _, answer = gh(token, 'PUT', path + '/merge',
                           _payload({'sha': args['expected_head_sha'], 'merge_method': args['method']}, 'pr.merge'), open_=open_)
    _check(status, answer, named={
        405: ('not_mergeable', 'GitHub refused the merge'),
        409: ('head_moved', 'The head moved after it was planned, so GitHub refused the merge; OS does not retry it'),
        422: ('merge_refused', 'GitHub refused the merge request')})
    if not isinstance(answer, dict) or answer.get('merged') is not True or not SHA.fullmatch(str(answer.get('sha'))):
        raise StepError('merge_refused', 'GitHub did not say the pull request was merged.')
    for i in range(POLLS):
        pr = _get(token, path, open_, named=missing)
        if pr.get('merged') is True and pr.get('merge_commit_sha') == answer['sha']:
            out = _merged(pr, args, merged_now=True, who=who)
            break
        if i < POLLS - 1:
            _wait()
    else:
        out = _merged(dict(pr, merge_commit_sha=answer['sha']), args, merged_now=True, confirmed=False, who=who)
    out['native']['checks'] = checks
    return out


# ---------- repository label deletion ----------

LABEL_DELETE = 'github.labels.delete'
LABEL_FIELDS = ('name', 'color', 'description', 'id', 'default')


def _label_args(step):
    import om_admin_capabilities as caps
    try:
        return caps.get(LABEL_DELETE).validate(_inputs(step, ('repo', 'names', 'reason')))
    except caps.Invalid as error:
        raise StepError(error.code, str(error)) from None


def _label_pages(token, path, open_):
    for page in range(1, 1001):
        status, headers, rows = gh(token, 'GET', path + urlencode({'per_page': PAGE, 'page': page}), open_=open_)
        _check(status, rows)
        if not isinstance(rows, list) or len(rows) > PAGE:
            raise StepError('github', 'GitHub did not return a complete page.')
        yield from rows
        link = next((value for key, value in headers.items() if key.lower() == 'link'), '')
        if len(rows) < PAGE and 'rel="next"' not in link:
            return
    raise StepError('github', 'GitHub pagination did not finish.')


def _label_row(row):
    if (not isinstance(row, dict) or not all(field in row for field in LABEL_FIELDS)
            or not isinstance(row['name'], str) or not row['name'] or type(row['id']) is not int
            or not isinstance(row['color'], str) or type(row['default']) is not bool
            or row['description'] is not None and not isinstance(row['description'], str)):
        raise StepError('github', 'GitHub returned an incomplete label row.')
    return {field: row[field] for field in LABEL_FIELDS}


def _label_catalog(token, args, open_):
    path = _route('/repos/{repo}/labels?', args)
    catalog = {}
    ids = set()
    for item in _label_pages(token, path, open_):
        row = _label_row(item)
        if row['name'] in catalog or row['id'] in ids:
            raise StepError('label_drift', 'GitHub repeated a label while listing the repository.')
        catalog[row['name']] = row
        ids.add(row['id'])
    return catalog


def _affected_items(token, args, matched, open_):
    if not matched:
        return []
    path = _route('/repos/{repo}/issues?state=all&sort=created&direction=asc&', args)
    items = []
    seen = set()
    for item in _label_pages(token, path, open_):
        if (not isinstance(item, dict) or type(item.get('number')) is not int or item['number'] in seen
                or item.get('state') not in ('open', 'closed') or not isinstance(item.get('html_url'), str)
                or not isinstance(item.get('title'), str)
                or not isinstance(item.get('labels'), list)
                or any(not isinstance(row, dict) or not isinstance(row.get('name'), str) for row in item['labels'])):
            raise StepError('github', 'GitHub returned an incomplete or repeated issue or pull request.')
        seen.add(item['number'])
        names = sorted(matched.intersection(row['name'] for row in item['labels']))
        if names:
            items.append({'kind': 'pull' if 'pull_request' in item else 'issue', 'number': item['number'],
                          'url': item['html_url'], 'title': item['title'], 'state': item['state'], 'names': names})
    return items


def github_labels_snapshot(step, token, *, open_=None):
    from om_admin_store import digest

    args = _label_args(step)
    identity(token, step['owner'], open_=open_)
    catalog = _label_catalog(token, args, open_)
    items = _affected_items(token, args, set(args['names']) & catalog.keys(), open_)
    if _label_catalog(token, args, open_) != catalog:
        raise StepError('label_drift', 'Repository labels changed during the archive scan.')
    snapshot = {'op': step['op'], **args, 'labels': catalog, 'affected': items}
    return {'verdict': 'read the label archive baseline', 'data': {'snapshot': snapshot, 'sha256': digest(snapshot)}}


def _publish_label_archive(repo, op_id, snapshot):
    """Publish a private archive without following owner-controlled symlinks or replacing prior data."""
    import os
    import secrets
    import stat
    import subprocess
    from contextlib import ExitStack

    import om_core as c
    from om_admin_store import canonical

    data = canonical(snapshot)
    uid, gid = c.uidgid()
    filename = 'github-labels-' + op_id + '.json'
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    with ExitStack() as cleanup:
        def directory(path, parent=None):
            fd = os.open(path, dir_flags, dir_fd=parent)
            cleanup.callback(os.close, fd)
            if os.fstat(fd).st_uid != uid:
                raise OSError('Archive directory has the wrong owner.')
            return fd

        def ensure_dir(parent, name):
            try:
                return directory(name, parent)
            except FileNotFoundError:
                pass
            # Create as the owner. Root never takes ownership of a path the owner could have swapped.
            result = subprocess.run(['/usr/bin/mkdir', '-m', '0700', '--', name],
                                    cwd='/proc/self/fd/' + str(parent), pass_fds=(parent,), user=uid, group=gid,
                                    extra_groups=(), env={}, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if result.returncode:
                raise OSError('The archive directory could not be created.')
            fd = directory(name, parent)
            os.fsync(fd)
            os.fsync(parent)
            return fd

        owner_home = directory(c.HOME)
        archive = ensure_dir(owner_home, 'archive')
        folder = ensure_dir(archive, repo.split('/', 1)[1])
        temporary = '.' + filename + '.' + secrets.token_hex(6)
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=folder)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
                stream.flush()
                os.fchown(stream.fileno(), uid, gid)
                os.fsync(stream.fileno())
            os.link(temporary, filename, src_dir_fd=folder, dst_dir_fd=folder, follow_symlinks=False)
        finally:
            os.unlink(temporary, dir_fd=folder)
        os.fsync(folder)
        fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077 or info.st_nlink != 1
                    or stream.read(len(data) + 1) != data):
                raise OSError('The published label archive could not be read back.')
        # Confirm the open directory is still the named directory before releasing the proof.
        current = directory(repo.split('/', 1)[1], directory('archive', owner_home))
        if not os.path.samestat(os.fstat(current), os.fstat(folder)):
            raise OSError('The archive path changed.')
    return '~/archive/' + repo.split('/', 1)[1] + '/' + filename


def launch_labels_delete(admin, op, cap):
    """Use a read-only GitHub step, publish its archive, then book the governed write step."""
    from om_admin import CONTROL_REFUSAL_CODES, Refusal
    from om_admin_store import ControlStateError, StoreError, digest
    from om_owner_requests import Refused

    ident, args = op['id'], op['args']
    probe = admin.launch_step(op, cap, kind='label_snapshot')
    current = admin.store.read(ident)
    if current['state'] not in ('running', 'cancel-requested'):
        return probe
    try:
        admin.effect_binding(current, cap)
        data = (probe.get('result') or {}).get('data') or {}
        snapshot = data.get('snapshot')
        if ((probe.get('result') or {}).get('ok') is not True or not isinstance(snapshot, dict)
                or data.get('sha256') != digest(snapshot)
                or any(snapshot.get(key) != value for key, value in {'op': ident, **args}.items())):
            raise StepError('label_snapshot', 'The label snapshot was incomplete or changed.')
        try:
            archive = _publish_label_archive(args['repo'], ident, snapshot)
        except OSError as error:
            message = 'The label archive could not be published and verified.'
            if error.errno is not None:
                message += ' Filesystem errno ' + str(error.errno) + '.'
            raise StepError('label_archive', message) from None
        catalog = snapshot['labels']
        retained = {name: row for name, row in catalog.items() if name not in args['names']}
        proof = {'path': archive, 'before': digest(catalog), 'retained': digest(retained),
                 'sha256': data['sha256']}

        def record(row):
            admin.effect_binding(row, cap, locked=True)
            row['label_archive'] = proof

        current = admin.store.update(ident, record)
        return admin.launch_step(current, cap)
    except (StepError, OSError, Refusal, Refused, StoreError) as error:
        if isinstance(error, ControlStateError) or isinstance(error, Refusal) and error.code in CONTROL_REFUSAL_CODES:
            raise
        # Never settle a booked write from here. Its dispatch/readback owns the outcome.
        def stop(row):
            if (row['state'] in ('running', 'cancel-requested')
                    and [step.get('kind') for step in row['steps']] == ['label_snapshot']):
                import om_admin_store as st
                cancelled = row['state'] == 'cancel-requested'
                msg = (str(error) if isinstance(error, StepError) else
                       'Label deletion stopped before DELETE. The launch check failed.')
                row.update(state='safely-stopped' if cancelled else 'failed', verdict=msg)
                if not cancelled:
                    code = (error.code if isinstance(error, (StepError, Refusal)) and getattr(error, 'code', None)
                            else 'label_delete_stopped')
                    fail_msg = (str(error).strip()[:600]
                                if isinstance(error, (StepError, Refusal, Refused)) and str(error).strip()
                                else msg)
                    st.record_failure(row, code, fail_msg, verdict=msg)

        current = admin.store.update(ident, stop)
        try:
            admin.start_waiting()
        except Exception:
            pass                      # each waiting operation records its own failure
        return {'op': admin.view(current), 'run': 'stopped'}


def github_labels_delete(step, token, *, open_=None):
    from om_admin_store import digest

    args = _label_args(step)
    proof = step.get('label_archive')
    if not isinstance(proof, dict) or set(proof) != {'path', 'before', 'retained', 'sha256'}:
        raise StepError('archive_required', 'A published and verified label archive is required.')
    who = identity(token, step['owner'], open_=open_)
    before = _label_catalog(token, args, open_)
    if digest(before) != proof['before']:
        raise StepError('label_drift', 'Repository labels changed after the archive was saved.')
    removed = []
    prefix = _route('/repos/{repo}/labels/', args)
    for name in args['names']:
        if name not in before:
            continue
        path = prefix + quote(name, safe='')
        current = _label_row(_get(token, path, open_))
        if current != before[name]:
            raise StepError('label_drift', 'The exact label changed before DELETE.')
        status, _, answer = gh(token, 'DELETE', path, open_=open_)
        _check(status, answer, ok=(204,))
        removed.append(name)
    after = _label_catalog(token, args, open_)
    if digest(after) != proof['retained'] or after.keys() & set(args['names']):
        raise StepError('label_readback', 'GitHub did not confirm removal with the retained labels unchanged.')
    native = {'login': who['login'], 'repo': args['repo'], 'archive': proof['path'],
              'archive_sha256': proof['sha256'], 'removed': removed, 'remaining': 0, 'retained': len(after)}
    return {'verdict': 'GitHub confirmed ' + str(len(removed)) + ' exact labels removed with retained rows unchanged.',
            'native': native, 'data': native}


def _read_labels_delete(op, args, token, open_, login):
    from om_admin_store import digest

    proof = op.get('label_archive')
    if not proof:
        return None
    after = _label_catalog(token, args, open_)
    if digest(after) == proof['retained'] and not (after.keys() & set(args['names'])):
        return 'succeeded'
    return None


# ---------- Actions ----------

def github_actions_rerun_failed(step, token, *, open_=None):
    """POST /repos/{repo}/actions/runs/{run_id}/rerun-failed-jobs for a completed run that failed;
    the readback is the run's new attempt number."""
    args = _inputs(step, ('repo', 'run_id'))
    who = identity(token, step['owner'], open_=open_)
    path = _route('/repos/{repo}/actions/runs/{run_id}', args)
    missing = {404: ('not_found', 'No Actions run ' + str(args['run_id']) + ' in ' + args['repo'])}
    run = _get(token, path, open_, named=missing)
    if run.get('id') != args['run_id'] or (run.get('repository') or {}).get('full_name') != args['repo']:
        raise StepError('not_found', 'GitHub answered with another run; nothing was re-run.')
    if run.get('status') != 'completed':
        raise StepError('run_not_completed', 'Run ' + str(args['run_id']) + ' is ' + str(run.get('status'))[:40]
                        + '; only a finished run\'s failed jobs are re-run.')
    if run.get('conclusion') not in RUN_FAILED:
        raise StepError('nothing_failed', 'Run ' + str(args['run_id']) + ' concluded ' + str(run.get('conclusion'))[:40]
                        + '; there are no failed jobs to re-run.')
    before = run.get('run_attempt')
    if type(before) is not int:
        raise StepError('github', 'GitHub did not say which attempt the run is on.')
    status, _, value = gh(token, 'POST', path + '/rerun-failed-jobs', _payload({}, 'rerun'), open_=open_)
    _check(status, value, ok=(201,), named={403: ('rerun_refused', 'GitHub refused to re-run it')})
    confirmed = False
    for i in range(POLLS):
        run = _get(token, path, open_, named=missing)
        if type(run.get('run_attempt')) is int and run['run_attempt'] > before:
            confirmed = True
            break
        if i < POLLS - 1:
            _wait()
    native = {'run_id': args['run_id'], 'previous_attempt': before, 'run_attempt': run.get('run_attempt'),
              'status': run.get('status'), 'html_url': run.get('html_url'), 'confirmed': confirmed, 'login': who['login']}
    verdict = 're-ran the failed jobs of run ' + str(args['run_id']) + (' (attempt ' + str(run.get('run_attempt')) + ')'
                                                                        if confirmed else ' (GitHub accepted it; the new '
                                                                        'attempt did not read back yet)')
    return {'verdict': verdict, 'native': native,
            'data': {k: native[k] for k in ('run_id', 'run_attempt', 'previous_attempt', 'status', 'confirmed')}}


# ---------- native readback for reconcile ----------

def _when(value):
    import datetime as dt
    try:
        t = dt.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    return t if t.tzinfo else None


def _skew():
    import datetime as dt
    return dt.timedelta(seconds=SKEW_S)


def _by_marker(items, op, login, want, complete, **kw):
    """'succeeded' when the operation's own item exists as planned, 'failed' when the listing
    covers the operation's whole lifetime and holds none, else None."""
    hits = _marked_items(items, op, login, **kw)
    if hits:
        return 'succeeded' if any(_matches(h, want) for h in hits) else None
    return 'failed' if complete else None


def _read_comment(op, a, token, open_, login):
    since = _when(op.get('created_at'))
    if since is None:
        return None
    query = urlencode({'since': (since - _skew()).strftime('%Y-%m-%dT%H:%M:%SZ'), 'per_page': PAGE})
    items = _get(token, _route('/repos/{repo}/issues/{number}/comments', a) + '?' + query, open_, kind=list)
    return _by_marker(items, op['id'], login, {'body': a['body'].rstrip() + '\n\n' + marker(op['id'])}, len(items) < PAGE)


def _read_issue_create(op, a, token, open_, login):
    since = _when(op.get('created_at'))
    if since is None:
        return None
    items = _owner_issues(token, a['repo'], login, open_)
    oldest = _when(items[-1].get('created_at')) if items and isinstance(items[-1], dict) else None
    complete = len(items) < PAGE or (oldest is not None and oldest < since - _skew())
    want = {'title': a['title'], 'body': _marked(a['body'], op['id'])}
    return _by_marker(items, op['id'], login, want, complete, issues_only=True)


def _read_issue_edit(op, a, token, open_, login):
    since = _when(op.get('created_at'))
    if since is None:
        return None
    want = _edit_want(a, op['id'])
    issue = _get(token, _route('/repos/{repo}/issues/{number}', a), open_)
    if want and _matches(issue, want):
        return 'succeeded'
    updated = _when(issue.get('updated_at'))
    return 'failed' if updated is not None and updated < since - _skew() else None


def _read_pr_create(op, a, token, open_, login):
    pulls = _pulls_from(token, a['repo'], a['head'], open_)
    want = {'title': a['title'], 'body': _marked(a['body'], op['id']), 'head': a['head'], 'base': a['base']}
    return _by_marker(pulls, op['id'], login, want, len(pulls) < PAGE)


def _read_pr_merge(op, a, token, open_, login):
    pr = _get(token, _route('/repos/{repo}/pulls/{number}', a), open_)
    if pr.get('merged') is True:
        # Merges are final: merged at the planned head is this operation's effect, any other head is not.
        return 'succeeded' if (pr.get('head') or {}).get('sha') == a['expected_head_sha'] else 'failed'
    return 'failed' if pr.get('state') in ('open', 'closed') else None


def _read_rerun(op, a, token, open_, login):
    steps = op.get('steps') or []
    start = (_when(steps[-1].get('started_at')) if steps and isinstance(steps[-1], dict) else None) or _when(op.get('created_at'))
    if start is None:
        return None
    run = _get(token, _route('/repos/{repo}/actions/runs/{run_id}', a), open_)
    began = _when(run.get('run_started_at'))
    if began is None:
        return None
    if began >= start and type(run.get('run_attempt')) is int and run['run_attempt'] > 1 \
            and (run.get('triggering_actor') or {}).get('login') == login:
        return 'succeeded'
    return 'failed' if began < start - _skew() else None


def _readback(read):
    """A READBACK entry. Root reconcile calls it as function(op), without network or credential
    (om-gov-reconcile.service is PrivateNetwork=yes), and then it answers None: still unknown, never
    a guess. Given the owner's token inside a om-govx unit, it proves the owner first and reads
    native state; any error or unexpected answer is None too."""
    def readback(op, *, token=None, open_=None):
        if token is None:
            return None
        try:
            import om_core
            who = identity(token, op.get('owner') or om_core.OWNER, open_=open_)
            return read(op, op['args'], token, open_, who['login'])
        except (StepError, KeyError, TypeError, ValueError, AttributeError, IndexError):
            return None
    readback.__doc__ = read.__doc__ or readback.__doc__
    return readback


def _label_delete_readback(op, *, token=None, open_=None):
    if op.get('steps') and all(step.get('kind') in ('label_snapshot', 'readback') for step in op['steps']):
        return 'failed'                 # no write step was ever booked
    return _readback(_read_labels_delete)(op, token=token, open_=open_)


STEPS = {
    'github.identity': (github_identity, 'github-native'),
    'github.main': (github_main, 'github-native'),
    'github.read': (github_read, 'github-native'),
    'github.attribution': (github_attribution, 'github-native'),
    'github.issue.comment': (github_issue_comment, 'github-native'),
    'github.issue.create': (github_issue_create, 'github-native'),
    'github.issue.edit': (github_issue_edit, 'github-native'),
    'github.pr.create': (github_pr_create, 'github-native'),
    'github.pr.merge': (github_pr_merge, 'github-native'),
    LABEL_DELETE: (github_labels_delete, 'github-native'),
    LABEL_DELETE + ':label_snapshot': (github_labels_snapshot, 'github-native'),
    'github.actions.rerun_failed': (github_actions_rerun_failed, 'github-native'),
}
PLANNERS = {'github.pr.merge': plan_pr_merge}
NETWORK = {}
LAUNCH = {LABEL_DELETE: launch_labels_delete}
READBACK = {
    'github.issue.comment': _readback(_read_comment),
    'github.issue.create': _readback(_read_issue_create),
    'github.issue.edit': _readback(_read_issue_edit),
    'github.pr.create': _readback(_read_pr_create),
    'github.pr.merge': _readback(_read_pr_merge),
    LABEL_DELETE: _label_delete_readback,
    'github.actions.rerun_failed': _readback(_read_rerun),
}
