"""Family G, GitHub through the owner's existing login, mocked: every write proves the owner first,
sends only the fields its row names and never a CE Meta field, ends what it creates with the
operation marker, returns its own earlier attempt instead of a duplicate, refuses an ineligible merge
by name before the PUT (failed checks only when the owner overrode them with a stated consequence),
says who GitHub attributes an object to by the numeric account id, and reconcile reads native state
without guessing. GitHub is a fake opener: no network, no real credential."""
import hashlib
import json
import os
import pathlib
import tempfile
import unittest
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from unittest.mock import Mock, patch

import support  # noqa: F401
import om_admin as adm
import om_admin_capabilities as caps
import om_admin_credential as cred
import om_admin_exec as ex
import om_admin_fam_github as fam
import om_admin_families as families
import om_core as c
from celive import requires_live
from om_admin_store import digest
from test_admin import AdminCase, FAMILY_OWNER as OWNER, FakeResponse, WRONG_LOGIN, ready


OP = 'op-0123456789ab'
FAKE_GH = 'gho_' + 'T' * 36
API = 'https://api.github.com'
REPO = f'{c.GITHUB_USER}/os'
R = '/repos/' + REPO
LOOKALIKE = c.GITHUB_USER[:-1] + ('l' if c.GITHUB_USER[-1].casefold() != 'l' else '1')
FORK_REPO = 'mallory/os' if c.GITHUB_USER.casefold() != 'mallory' else 'another/os'
FOREIGN_REPO = 'someone/else' if c.GITHUB_USER.casefold() != 'someone' else 'another/else'
HEAD, MERGED, PUSHED = 'b' * 40, 'c' * 40, 'd' * 40
ROWS = ('github.issue.create', 'github.issue.edit', 'github.pr.create', 'github.pr.merge', 'github.actions.rerun_failed')
CTX = {'repos': {REPO, f'{c.GITHUB_USER}/example.com', f'{c.GITHUB_USER}/pod'}, 'projects': {'os', 'example.com', 'pod'}}
ISSUES = R + f'/issues?state=all&creator={c.GITHUB_USER}&sort=created&direction=desc&per_page=100'
PULLS_FROM = R + f'/pulls?state=all&head={c.GITHUB_USER}%3Ahermes%2Fx&per_page=100'
CHECKS = R + '/commits/' + HEAD + '/check-runs?per_page=100&page=1'
STATUS = R + '/commits/' + HEAD + '/status'
PULL, RUN = R + '/pulls/1', R + '/actions/runs/5'
OWNER_ID = OWNER['github_id']
CONSEQUENCE = 'The flaky e2e check failed on this head; merging anyway as the owner asked.'


def positive(cap_id):
    return dict(caps.get(cap_id).positive[0])


def marked(text, op=OP):
    return text + '\n\n<!-- om-op:' + op + ' -->'


def an_issue(number=63, title='Test', body=None, login=c.GITHUB_USER, created='2026-10-03T12:05:00Z', **extra):
    item = {'number': number, 'title': title, 'body': marked('Body.') if body is None else body, 'state': 'open',
            'user': {'login': login}, 'created_at': created, 'updated_at': created,
            'html_url': 'https://github.com/' + REPO + '/issues/' + str(number)}
    item.update(extra)
    return item


def a_pull(number=1, sha=HEAD, head='hermes/x', base='main', head_repo=REPO, state='open', merged=False,
           mergeable=True, mergeable_state='clean', title='t', body='b', login=c.GITHUB_USER, **extra):
    item = {'number': number, 'state': state, 'draft': False, 'merged': merged, 'mergeable': mergeable,
            'mergeable_state': mergeable_state, 'title': title, 'body': body, 'user': {'login': login},
            'created_at': '2026-10-03T12:05:00Z', 'html_url': 'https://github.com/' + REPO + '/pull/' + str(number),
            'head': {'ref': head, 'sha': sha, 'repo': {'full_name': head_repo} if head_repo else None},
            'base': {'ref': base, 'repo': {'full_name': REPO}},
            'merge_commit_sha': MERGED if merged else 'e' * 40, 'merged_by': {'login': c.GITHUB_USER} if merged else None}
    item.update(extra)
    return item


def a_run(attempt=1, status='completed', conclusion='failure', started='2026-10-03T11:00:00Z', actor=c.GITHUB_USER, repo=REPO):
    return {'id': 5, 'run_attempt': attempt, 'status': status, 'conclusion': conclusion, 'run_started_at': started,
            'triggering_actor': {'login': actor}, 'repository': {'full_name': repo},
            'html_url': 'https://github.com/' + repo + '/actions/runs/5'}


def passing_checks(*runs):
    runs = runs or ({'name': 'tests', 'status': 'completed', 'conclusion': 'success'},)
    return {'total_count': len(runs), 'check_runs': list(runs)}


NO_STATUS = {'state': 'pending', 'total_count': 0, 'statuses': []}


class GitHub:
    """api.github.com as the executor sees it. An answer is (status, body[, headers]), an exception
    to raise, or a list of those served in turn (the last one repeats). An unrouted request fails."""

    def __init__(self, routes=None, login=c.GITHUB_USER):
        self.routes = {('GET', '/user'): (200, {'login': login}, {'X-OAuth-Scopes': 'repo, workflow'})}
        self.routes[('GET', R)] = (200, {'visibility': 'private'})
        self.routes.update(routes or {})
        self.seen = []

    def __call__(self, req, timeout=None):
        assert req.full_url.startswith(API + '/'), req.full_url
        method, path = req.get_method(), req.full_url[len(API):]
        self.seen.append({'method': method, 'path': path, 'body': json.loads(req.data) if req.data else None,
                          'auth': req.get_header('Authorization')})
        if (method, path) not in self.routes:
            raise AssertionError('unrouted request: ' + method + ' ' + path)
        answer = self.routes[(method, path)]
        if isinstance(answer, list):
            answer = answer.pop(0) if len(answer) > 1 else answer[0]
        if isinstance(answer, Exception):
            raise answer
        status, body, *headers = answer
        return FakeResponse(status, body, headers[0] if headers else {})

    def calls(self, method=None):
        return [(s['method'], s['path']) for s in self.seen if method in (None, s['method'])]

    def writes(self):
        return [s for s in self.seen if s['method'] != 'GET']


def http_error(status, message):
    import io
    return HTTPError(API + '/x', status, message, {}, io.BytesIO(json.dumps({'message': message}).encode()))


def world(cap_id, over=None):
    """GitHub answering each row's positive case as a success."""
    routes = {
        'github.issue.create': {('GET', ISSUES): (200, []), ('POST', R + '/issues'): (201, an_issue())},
        'github.issue.edit': {('GET', R + '/issues/62'): (200, an_issue(62, state='closed')),
                              ('PATCH', R + '/issues/62'): (200, an_issue(62, state='open'))},
        'github.pr.create': {('GET', R): (200, {'default_branch': 'main', 'visibility': 'private'}),
                             ('GET', R + '/git/ref/heads/hermes/x'): (200, {'ref': 'refs/heads/hermes/x',
                                                                            'object': {'sha': PUSHED, 'type': 'commit'}}),
                             ('GET', PULLS_FROM): (200, []),
                             ('POST', R + '/pulls'): (201, a_pull(9, sha=PUSHED, body=marked('b')))},
        'github.pr.merge': {('GET', PULL): [(200, a_pull()), (200, a_pull(merged=True, state='closed'))],
                            ('GET', CHECKS): (200, passing_checks()), ('GET', STATUS): (200, NO_STATUS),
                            ('PUT', PULL + '/merge'): (200, {'sha': MERGED, 'merged': True, 'message': 'merged'})},
        'github.actions.rerun_failed': {('GET', RUN): [(200, a_run()), (200, a_run(2, 'queued', None))],
                                        ('POST', RUN + '/rerun-failed-jobs'): (201, None)},
    }[cap_id]
    routes.update(over or {})
    return routes


def run(cap_id, args, github, facts='plan', op=OP, owner_id=OWNER_ID):
    if facts == 'plan':
        facts = fam.plan_pr_merge(args, CTX) if cap_id == 'github.pr.merge' else None
    step = {'op': op, 'n': 1, 'capability': cap_id, 'args': args, 'facts': facts, 'plan_digest': 'sha256:x', 'owner': c.GITHUB_USER,
            'owner_id': owner_id}
    return ex.run_step(step, lambda name: FAKE_GH.encode(), github)


class RepositoryLabelDeletionTests(unittest.TestCase):
    catalog_route = R + '/labels?per_page=100&page=1'
    items_route = R + '/issues?state=all&sort=created&direction=asc&per_page=100&page=1'
    name = 'area:legacy/a b%'
    label_route = R + '/labels/area%3Alegacy%2Fa%20b%25'
    token = FAKE_GH.encode()

    def setUp(self):
        self.target = self.label(self.name, 1)
        self.keep = self.label('bug', 2, default=True)
        self.neighbor = self.label(self.name.upper(), 3)
        self.args = {'repo': REPO, 'names': [self.name, 'absent'], 'reason': '#991'}
        self.step = {'op': OP, 'args': self.args, 'owner': c.GITHUB_USER}
        self.retained = {row['name']: row for row in (self.keep, self.neighbor)}
        self.before = {self.name: self.target, **self.retained}
        self.proof = {'path': '~/archive/os/github-labels-' + OP + '.json',
                      'sha256': 'sha256:archive', 'before': digest(self.before), 'retained': digest(self.retained)}

    @staticmethod
    def label(name, ident, default=False):
        return {'name': name, 'id': ident, 'color': 'aaaaaa', 'description': None, 'default': default}

    def test_snapshot_paginates_labels_and_issues_and_archives_exact_assignments(self):
        issue = an_issue(1, labels=[self.target], state='closed')
        pull = an_issue(2, labels=[self.target, self.keep], pull_request={})
        github = GitHub({
            ('GET', self.catalog_route): (200, [self.target], {'Link': '<ignored>; rel="next"'}),
            ('GET', self.catalog_route[:-1] + '2'): (200, [self.keep, self.neighbor]),
            ('GET', self.items_route): (200, [issue], {'link': '<ignored>; rel="next"'}),
            ('GET', self.items_route[:-1] + '2'): (200, [pull, an_issue(3, labels=[self.neighbor])]),
        })
        data = fam.github_labels_snapshot(self.step, self.token, open_=github)['data']
        snapshot = data['snapshot']
        self.assertEqual(data['sha256'], digest(snapshot))
        self.assertEqual(snapshot['labels'], self.before)
        self.assertEqual([(row['kind'], row['number'], row['state'], row['names']) for row in snapshot['affected']],
                         [('issue', 1, 'closed', [self.name]), ('pull', 2, 'open', [self.name])])
        self.assertEqual(github.writes(), [])

    def test_deletes_one_exact_encoded_name_and_reads_back_retained_rows(self):
        github = GitHub({
            ('GET', self.catalog_route): [(200, list(self.before.values())), (200, list(self.retained.values()))],
            ('GET', self.label_route): (200, self.target),
            ('DELETE', self.label_route): (204, None),
        })
        out = fam.github_labels_delete(dict(self.step, label_archive=self.proof), self.token, open_=github)
        self.assertEqual(out['data']['removed'], [self.name])
        self.assertEqual(out['data']['remaining'], 0)
        self.assertEqual(out['data']['retained'], 2)
        self.assertEqual(github.calls()[-3:],
                         [('GET', self.label_route), ('DELETE', self.label_route), ('GET', self.catalog_route)])
        self.assertEqual(families.readback(fam.LABEL_DELETE)(
            dict(self.step, label_archive=self.proof), token=self.token, open_=github), 'succeeded')

    def test_protected_names_refuse_in_planner_and_executor(self):
        for name in ('ready', 'READY', 'on-hold:owner', 'priority:future', 'ReLeAsE:future'):
            with self.subTest(name=name):
                args = dict(self.args, names=[self.name, name])
                github = GitHub()
                with self.assertRaisesRegex(caps.Invalid, 'protected'):
                    caps.get(fam.LABEL_DELETE).validate(args)
                with self.assertRaisesRegex(ex.StepError, 'protected'):
                    fam.github_labels_delete(dict(self.step, args=args), self.token, open_=github)
                self.assertEqual(github.calls(), [])

    def test_wait_and_on_hold_prefix_labels_are_protected_from_delete(self):
        for name in ('wait:date', 'wait:upstream', 'wait:event', 'Wait:Custom', 'on-hold:other'):
            with self.subTest(repo=REPO, name=name):
                args = dict(self.args, repo=REPO, names=[self.name, name])
                github = GitHub()
                with self.assertRaisesRegex(caps.Invalid, 'protected'):
                    caps.get(fam.LABEL_DELETE).validate(args)
                with self.assertRaisesRegex(ex.StepError, 'protected'):
                    fam.github_labels_delete(dict(self.step, args=args), self.token, open_=github)
                self.assertEqual(github.calls(), [])
        for name in ('wait:event', 'on-hold:release'):
            with self.subTest(repo=f'{c.GITHUB_USER}/pod', name=name):
                args = dict(self.args, repo=f'{c.GITHUB_USER}/pod', names=[self.name, name])
                caps.get(fam.LABEL_DELETE).validate(args)

    def test_missing_archive_and_replaced_or_case_changed_label_refuse_before_delete(self):
        with self.assertRaisesRegex(ex.StepError, 'archive is required'):
            fam.github_labels_delete(self.step, self.token, open_=GitHub())
        for changed in (dict(self.target, id=4), self.neighbor):
            with self.subTest(changed=changed):
                github = GitHub({('GET', self.catalog_route): (200, list(self.before.values())),
                                     ('GET', self.label_route): (200, changed)})
                with self.assertRaisesRegex(ex.StepError, 'changed before DELETE'):
                    fam.github_labels_delete(dict(self.step, label_archive=self.proof), self.token, open_=github)
                self.assertEqual(github.writes(), [])

    def test_failed_write_or_retained_drift_has_no_success_readback(self):
        for answer, observed, message in (
                ((204, None), [self.keep], 'retained labels unchanged'),
                ((403, None), list(self.before.values()), '403')):
            with self.subTest(answer=answer):
                github = GitHub({
                    ('GET', self.catalog_route): [(200, list(self.before.values())), (200, observed)],
                    ('GET', self.label_route): (200, self.target),
                    ('DELETE', self.label_route): answer,
                })
                step = dict(self.step, label_archive=self.proof)
                with self.assertRaisesRegex(ex.StepError, message):
                    fam.github_labels_delete(step, self.token, open_=github)
                self.assertIsNone(families.readback(fam.LABEL_DELETE)(step, token=self.token, open_=github))
                self.assertEqual(github.calls('DELETE'), [('DELETE', self.label_route)])

    def test_archive_is_private_exclusive_and_rejects_symlinks(self):
        import om_core as c
        with tempfile.TemporaryDirectory() as temp:
            home = pathlib.Path(temp)
            folder = home / 'archive' / REPO.split('/')[1]
            folder.mkdir(parents=True)
            with patch.object(c, 'HOME', home), patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())):
                path = fam._publish_label_archive(REPO, OP, {'labels': self.before})
                archive = home / path.removeprefix('~/')
                self.assertEqual(json.loads(archive.read_bytes()), {'labels': self.before})
                self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
                with self.assertRaises(FileExistsError):
                    fam._publish_label_archive(REPO, OP, {'labels': {}})
                self.assertEqual(json.loads(archive.read_bytes()), {'labels': self.before})
                repo = f'{c.GITHUB_USER}/replacement'
                (home / 'archive' / 'replacement').symlink_to(folder)
                with self.assertRaises(OSError):
                    fam._publish_label_archive(repo, OP, {'labels': {}})

    def test_archive_failure_never_books_write(self):
        op = {'id': OP, 'args': self.args, 'state': 'running', 'steps': [{'kind': 'label_snapshot'}]}
        cap = caps.get(fam.LABEL_DELETE)
        admin = Mock()
        snapshot = {'op': OP, **self.args, 'labels': self.before, 'affected': []}
        admin.launch_step.return_value = {'result': {'ok': True, 'data': {'snapshot': snapshot, 'sha256': digest(snapshot)}}}
        admin.store.read.return_value = op

        def update(ident, change):
            self.assertEqual(ident, OP)
            change(op)
            return op

        admin.store.update.side_effect = update
        with patch.object(fam, '_publish_label_archive', side_effect=OSError('archive readback failed')):
            fam.launch_labels_delete(admin, op, cap)
        admin.launch_step.assert_called_once_with(op, cap, kind='label_snapshot')
        self.assertEqual(op['state'], 'failed')
        self.assertNotIn('label_archive', op)

    def test_launcher_reads_saved_archive_before_booking_delete(self):
        import om_core as c

        cap = caps.get(fam.LABEL_DELETE)
        op = {'id': OP, 'args': self.args, 'state': 'running', 'steps': [{'kind': 'label_snapshot'}]}
        snapshot = {'op': OP, **self.args, 'labels': self.before, 'affected': []}
        admin = Mock()
        admin.store.read.return_value = op
        with tempfile.TemporaryDirectory() as temp:
            home = pathlib.Path(temp)
            (home / 'archive' / REPO.split('/')[1]).mkdir(parents=True)

            def launch(row, actual_cap, kind=None):
                self.assertIs(actual_cap, cap)
                if kind == 'label_snapshot':
                    self.assertNotIn('label_archive', row)
                    return {'result': {'ok': True, 'data': {'snapshot': snapshot, 'sha256': digest(snapshot)}}}
                proof = row['label_archive']
                self.assertEqual(proof['before'], digest(self.before))
                self.assertEqual(proof['retained'], digest(self.retained))
                archive = home / proof['path'].removeprefix('~/')
                self.assertEqual(digest(json.loads(archive.read_bytes())), proof['sha256'])
                return {'run': 'detached'}

            def update(ident, change):
                self.assertEqual(ident, OP)
                change(op)
                return op

            admin.launch_step.side_effect = launch
            admin.store.update.side_effect = update
            with patch.object(c, 'HOME', home), patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())):
                self.assertEqual(fam.launch_labels_delete(admin, op, cap), {'run': 'detached'})
            self.assertEqual(admin.launch_step.call_count, 2)


@requires_live
class LabelArchiveSandboxTests(unittest.TestCase):
    def test_admission_home_is_read_only_and_family_launcher_can_publish(self):
        import configparser
        import subprocess
        import sys
        import om_core as c

        # A fixture in the real /home mount, outside either unit's private /tmp.
        scratch = c.HOME / '.cache/om/tasks/os' / support.ROOT.name
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as temp:
            home = pathlib.Path(temp)
            folder = home / 'archive' / REPO.split('/')[1]
            folder.mkdir(parents=True)
            ident = 'op-' + os.urandom(6).hex()
            archive = folder / ('github-labels-' + ident + '.json')
            snapshot = {'labels': {}, 'affected': [], 'op': ident}
            probe = """
import errno
import json
import pathlib
import subprocess
import sys
sys.path.insert(0, sys.argv[1])
import om_core as c
from om_admin_fam_github import _publish_label_archive
c.HOME = pathlib.Path(sys.argv[2])
owner = c.HOME.stat()
c.uidgid = lambda: (owner.st_uid, owner.st_gid)
repo, ident, raw, mode, *launch = sys.argv[3:]
try:
    _publish_label_archive(repo, ident, json.loads(raw))
except OSError as error:
    if mode != 'admission' or error.errno != errno.EROFS:
        raise
else:
    if mode == 'admission':
        raise AssertionError('admission unexpectedly had write access to home')
if launch:
    subprocess.run(json.loads(launch[0]), check=True, timeout=20)
"""
            command = [sys.executable, '-IB', '-c', probe, str(support.ROOT / 'kit/lib'),
                       temp, REPO, ident, json.dumps(snapshot)]

            def run(argv):
                result = subprocess.run(['sudo', '-n', *argv], capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            # Keep all sandbox properties from the typed request service. Only
            # its socket wiring and installed executable are fixture-specific.
            import om_settings
            settings = configparser.ConfigParser(interpolation=None)
            settings.optionxform = str
            settings.read_string(om_settings.render_unit_template(
                (support.ROOT / 'kit/templates/om-owner-requests@.service').read_text()
            ))
            wiring = {'Type', 'ExecStart', 'StandardInput', 'StandardOutput', 'StandardError'}
            properties = [f'--property={key}={value}' for key, value in settings['Service'].items()
                          if key not in wiring]
            front = adm.front_argv(ident, caps.get(fam.LABEL_DELETE), mode='--launch')
            options = [arg for arg in front[:front.index('--')]
                       if arg != '--no-block' and not arg.startswith('--property=ExecStopPost=')]
            # Start the fixture launcher from inside the protected admission
            # unit. Use fixture data and omit the live settlement callback.
            launch = [*options, '--wait', '--pipe', '--', *command, 'launcher']
            run(['systemd-run', '--quiet', '--collect', '--wait', '--pipe', '--expand-environment=no',
                 *properties, '--', *command, 'admission', json.dumps(launch)])
            self.assertEqual(json.loads(archive.read_bytes()), snapshot)
            self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
            self.assertEqual(archive.stat().st_uid, home.stat().st_uid)


class Case(unittest.TestCase):
    def setUp(self):
        p = patch.object(fam, 'PAUSE', 0)
        p.start()
        self.addCleanup(p.stop)

    def refused(self, code, cap_id, args, github, **kw):
        with self.assertRaises(ex.StepError) as e:
            run(cap_id, args, github, **kw)
        self.assertEqual(e.exception.code, code, str(e.exception))
        self.assertNotIn(FAKE_GH, str(e.exception))
        return e.exception

    def assertClean(self, out, github):
        """The token went only into the Authorization header; no result carries it; every write sent
        only the fields its row names and never a CE Meta field."""
        self.assertNotIn(FAKE_GH, json.dumps(out))
        self.assertTrue(github.seen and all(s['auth'] == 'Bearer ' + FAKE_GH for s in github.seen))
        self.assertEqual(github.seen[0]['path'], '/user')
        for w in github.writes():
            self.assertFalse(fam.METADATA_FIELDS & set(w['body'] or {}), w)


# ---------- the rows ----------

class RowTests(Case):
    def test_each_row_is_registered_once_with_its_rows_credential(self):
        steps = families.steps()
        for cap_id in ROWS + ('github.issue.comment',):
            with self.subTest(cap_id):
                function, cred = steps[cap_id]
                self.assertEqual((cred,), caps.get(cap_id).audience)
                self.assertIsNotNone(families.readback(cap_id))
        for cap_id in ('github.identity', 'github.read', 'github.attribution'):
            self.assertEqual(steps[cap_id][1], 'github-native')
            self.assertEqual(caps.get(cap_id).cls, 'O')
        self.assertNotIn('github.release.create', steps)        # removed in 4.0.0: owner.exec runs gh release
        self.assertNotIn('github.release.create', caps.BY_ID)
        self.assertEqual(set(fam.PLANNERS), {'github.pr.merge'})
        self.assertEqual(families.network_allow('github.pr.merge'), ())   # public GitHub; nothing local opened

    def test_each_rows_positive_cases_validate_and_its_negative_cases_are_refused_for_their_reason(self):
        for cap_id in ROWS:
            cap = caps.get(cap_id)
            for args in cap.positive:
                with self.subTest(cap_id, args=args):
                    cap.validate(args, CTX)
            for args, code in cap.negative:
                with self.subTest(cap_id, args=args):
                    with self.assertRaises(caps.Invalid) as e:
                        cap.validate(args, CTX)
                    self.assertEqual(e.exception.code, code)

    def test_each_rows_positive_case_runs_against_github_and_reads_back_its_native_effect(self):
        expect = {'github.issue.create': ('number', 63), 'github.issue.edit': ('state', 'open'),
                  'github.pr.create': ('head_sha', PUSHED), 'github.pr.merge': ('merge_commit_sha', MERGED),
                  'github.actions.rerun_failed': ('run_attempt', 2)}
        for cap_id in ROWS:
            with self.subTest(cap_id):
                github = GitHub(world(cap_id))
                out = run(cap_id, positive(cap_id), github)
                key, value = expect[cap_id]
                self.assertEqual(out['native'][key], value)
                self.assertEqual(out['native']['login'], c.GITHUB_USER)
                self.assertClean(out, github)

    def test_the_executor_refuses_the_negative_shapes_again_before_any_request(self):
        cases = (('github.issue.create', dict(positive('github.issue.create'), assignees=[c.GITHUB_USER]), 'metadata_field'),
                 ('github.pr.create', dict(positive('github.pr.create'), head='main'), 'head'),
                 ('github.pr.create', dict(positive('github.pr.create'), head='feature/x'), 'head'),
                 ('github.pr.merge', dict(positive('github.pr.merge'), force=True), 'unknown_key'))
        for cap_id, args, code in cases:
            with self.subTest(cap_id, code=code):
                github = GitHub(world(cap_id))
                self.refused(code, cap_id, args, github)
                self.assertEqual(github.seen, [])


class IdentityTests(Case):
    def test_every_write_proves_it_acts_as_the_owner_before_any_other_request(self):
        for cap_id in ROWS:
            for login, status in ((WRONG_LOGIN, 200), (c.GITHUB_USER, 401)):
                with self.subTest(cap_id, login=login, status=status):
                    github = GitHub(world(cap_id), login=login)
                    github.routes[('GET', '/user')] = (status, {'login': login})
                    self.refused('identity', cap_id, positive(cap_id), github)
                    self.assertEqual(github.calls(), [('GET', '/user')])


class MetadataTests(Case):
    def test_a_metadata_field_stops_every_write_before_any_request(self):
        for cap_id in ROWS:
            for name in ('labels', 'assignees', 'assignee', 'milestone', 'projects', 'type'):
                with self.subTest(cap_id, field=name):
                    github = GitHub(world(cap_id))
                    e = self.refused('metadata_field', cap_id, dict(positive(cap_id), **{name: ['x']}), github)
                    self.assertIn(f'Typed GitHub commands never set metadata ({name})', str(e))
                    self.assertIn('Use gh through owner.exec for workflow labels '
                                  '(docs/run/MAINTAIN.md#priority-queue)', str(e))
                    self.assertEqual(github.seen, [])

    def test_no_payload_carries_a_metadata_field_or_a_field_its_write_does_not_name(self):
        with self.assertRaises(ex.StepError) as e:
            fam._payload({'title': 't', 'body': 'b', 'labels': ['area:x']}, 'issue.create')
        self.assertEqual(e.exception.code, 'metadata_field')
        with self.assertRaises(ex.StepError) as e:
            fam._payload({'state': 'closed', 'state_reason': 'not_planned'}, 'issue.edit')
        self.assertEqual(e.exception.code, 'payload')
        with self.assertRaises(ex.StepError) as e:
            fam._payload({'sha': HEAD, 'merge_method': 'merge', 'commit_message': 'x'}, 'pr.merge')
        self.assertEqual(e.exception.code, 'payload')
        for write, keys in fam.SENDS.items():
            self.assertFalse(fam.METADATA_FIELDS & set(keys), write)


# ---------- issues ----------

class IssueTests(Case):
    def test_review_state_only_patch_requires_visibility(self):
        api = GitHub(world('github.issue.edit', {('GET', R): (200, {})}))
        self.refused('privacy', 'github.issue.edit', dict(repo=REPO, number=62, state='open'), api)
        self.assertEqual(api.writes(), [])

    def test_public_text_checks_final_payload_before_write(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, CREDENTIALS_DIRECTORY=folder):
            words = pathlib.Path(folder) / 'private-words'
            words.write_text('literal:MauveMoon')
            for cap, args in (
                ('github.issue.create', {'title': 'MauveMoon', 'body': 'ok'}),
                ('github.issue.edit', {'number': 62, 'body': 'MauveMoon'}),
                ('github.issue.comment', {'number': 62, 'body': 'MauveMoon'}),
                ('github.pr.create', {'head': 'hermes/x', 'base': 'main', 'body': 'MauveMoon', 'title': 't'}),
            ):
                with self.subTest(cap):
                    api = GitHub({} if cap.endswith('comment') else world(cap))
                    api.routes['GET', R] = (200, {'visibility': 'public', 'default_branch': 'main'})
                    error = self.refused('privacy', cap, dict(args, repo=REPO), api)
                    self.assertIn('rule 1', str(error))
                    self.assertNotIn('MauveMoon', str(error))
                    self.assertEqual(api.writes(), [])
            api = GitHub(world('github.issue.create', {('GET', R): (200, {})}))
            self.refused('privacy', 'github.issue.create', positive('github.issue.create'), api)
            self.assertEqual(api.writes(), [])

    def test_an_issue_is_opened_with_only_its_title_and_the_marked_body(self):
        github = GitHub(world('github.issue.create'))
        out = run('github.issue.create', positive('github.issue.create'), github)
        self.assertEqual(github.calls(), [('GET', '/user'), ('GET', ISSUES), ('GET', R), ('POST', R + '/issues')])
        self.assertEqual(github.writes()[0]['body'], {'title': 'Test', 'body': 'Body.\n\n<!-- om-op:' + OP + ' -->'})
        self.assertEqual((out['native']['created'], out['data']['number']), (True, 63))
        self.assertClean(out, github)

    def test_a_retry_returns_the_issue_its_first_attempt_opened_and_opens_none(self):
        github = GitHub(world('github.issue.create', {('GET', ISSUES): (200, [an_issue(64, body='x'), an_issue(63)])}))
        out = run('github.issue.create', positive('github.issue.create'), github)
        self.assertEqual(github.writes(), [])
        self.assertEqual((out['native']['created'], out['native']['number']), (False, 63))
        self.assertIn('already opened by this operation', out['verdict'])

    def test_a_marked_issue_with_other_content_is_refused_never_adopted(self):
        github = GitHub(world('github.issue.create', {('GET', ISSUES): (200, [an_issue(63, title='Something else')])}))
        self.refused('marker_conflict', 'github.issue.create', positive('github.issue.create'), github)
        self.assertEqual(github.writes(), [])

    def test_marked_pull_requests_and_items_of_other_accounts_are_not_this_operations_issue(self):
        planted = [an_issue(70, pull_request={'url': 'x'}), an_issue(71, login=WRONG_LOGIN)]
        github = GitHub(world('github.issue.create', {('GET', ISSUES): (200, planted)}))
        out = run('github.issue.create', positive('github.issue.create'), github)
        self.assertEqual(len(github.writes()), 1)
        self.assertTrue(out['native']['created'])

    def test_text_that_already_holds_a_marker_is_refused_before_any_request(self):
        args = dict(positive('github.issue.create'), body='Copied.\n<!-- om-op:op-aaaaaaaaaaaa -->')
        github = GitHub(world('github.issue.create'))
        self.refused('marker_in_body', 'github.issue.create', args, github)
        self.assertEqual(github.seen, [])

    def test_an_edit_sends_only_what_differs_and_reads_it_back(self):
        args = {'repo': REPO, 'number': 62, 'title': 'New', 'body': 'B', 'state': 'open'}
        after = an_issue(62, title='New', body=marked('B'), updated_at='2026-10-03T12:10:00Z')
        github = GitHub({('GET', R + '/issues/62'): (200, an_issue(62, title='Old', body='A')),
                         ('PATCH', R + '/issues/62'): (200, after)})
        out = run('github.issue.edit', args, github)
        self.assertEqual(github.writes()[0]['body'], {'title': 'New', 'body': marked('B')})
        self.assertEqual(out['native']['changed'], ['body', 'title'])
        self.assertEqual(out['native']['updated_at'], '2026-10-03T12:10:00Z')
        self.assertClean(out, github)

    def test_an_issue_already_as_asked_is_not_written(self):
        github = GitHub({('GET', R + '/issues/62'): (200, an_issue(62, state='closed'))})
        out = run('github.issue.edit', {'repo': REPO, 'number': 62, 'state': 'closed'}, github)
        self.assertEqual(github.writes(), [])
        self.assertEqual(out['native']['changed'], [])
        self.assertIn('already as asked', out['verdict'])

    def test_an_edit_refuses_pull_requests_missing_issues_and_changes_github_did_not_keep(self):
        args = {'repo': REPO, 'number': 62, 'state': 'closed'}
        github = GitHub({('GET', R + '/issues/62'): (200, an_issue(62, pull_request={'url': 'x'}))})
        self.refused('not_an_issue', 'github.issue.edit', args, github)
        self.assertEqual(github.writes(), [])
        self.refused('not_found', 'github.issue.edit', args, GitHub({('GET', R + '/issues/62'): (404, {'message': 'Not Found'})}))
        github = GitHub({('GET', R + '/issues/62'): (200, an_issue(62)), ('PATCH', R + '/issues/62'): (200, an_issue(62))})
        self.refused('readback', 'github.issue.edit', args, github)


# ---------- pull requests ----------

class PullRequestTests(Case):
    def test_protected_create_accepts_an_om_head(self):
        head = 'om/x'
        args = caps.get('github.pr.create').validate(dict(positive('github.pr.create'), head=head), CTX)
        github = GitHub(world('github.pr.create', {
            ('GET', R + '/git/ref/heads/' + head): (200, {'ref': 'refs/heads/' + head,
                                                        'object': {'sha': PUSHED, 'type': 'commit'}}),
            ('GET', PULLS_FROM.replace('hermes', 'om')): (200, []),
            ('POST', R + '/pulls'): (201, a_pull(9, sha=PUSHED, head=head, body=marked('b'))),
        }))
        out = run('github.pr.create', args, github)
        self.assertEqual(github.writes()[0]['body']['head'], head)
        self.assertEqual(out['native']['head_ref'], head)

    def test_protected_create_refuses_standing_heads(self):
        cap = caps.get('github.pr.create')
        for head in ('main', 'os/task', 'os/director', 'os/demo-lead', 'orca/ce-lead',
                     'orca/ce-director', 'other/task'):
            with self.subTest(head=head):
                args = dict(positive('github.pr.create'), head=head)
                with self.assertRaises(caps.Invalid):
                    cap.validate(args, CTX)
                github = GitHub()
                self.refused('head', 'github.pr.create', args, github)
                self.assertEqual(github.seen, [])

    def test_a_pull_request_opens_from_a_pushed_task_branch_into_the_default_branch_with_the_marker(self):
        args = dict(positive('github.pr.create'), draft=True)
        github = GitHub(world('github.pr.create'))
        out = run('github.pr.create', args, github)
        self.assertEqual(github.calls()[:4], [('GET', '/user'), ('GET', R), ('GET', R + '/git/ref/heads/hermes/x'),
                                              ('GET', PULLS_FROM)])
        self.assertEqual(github.writes()[0]['body'], {'title': 't', 'head': 'hermes/x', 'base': 'main',
                                                      'body': marked('b'), 'draft': True})
        self.assertEqual((out['native']['number'], out['native']['head_sha'], out['native']['pushed_sha']), (9, PUSHED, PUSHED))
        self.assertClean(out, github)

    def test_the_head_must_already_be_on_github_and_the_base_must_be_the_default_branch(self):
        github = GitHub(world('github.pr.create', {('GET', R + '/git/ref/heads/hermes/x'): (404, {'message': 'Not Found'})}))
        self.refused('head_missing', 'github.pr.create', positive('github.pr.create'), github)
        self.assertEqual(github.writes(), [])
        github = GitHub(world('github.pr.create', {('GET', R): (200, {'default_branch': 'trunk'})}))
        self.refused('base_not_default', 'github.pr.create', positive('github.pr.create'), github)
        self.assertEqual(github.writes(), [])

    def test_a_retry_returns_its_own_pull_request_and_another_open_one_is_not_duplicated(self):
        mine = a_pull(9, sha=PUSHED, body=marked('b'))
        github = GitHub(world('github.pr.create', {('GET', PULLS_FROM): (200, [mine])}))
        out = run('github.pr.create', positive('github.pr.create'), github)
        self.assertEqual((github.writes(), out['native']['created'], out['native']['number']), ([], False, 9))
        github = GitHub(world('github.pr.create', {('GET', PULLS_FROM): (200, [a_pull(8, body='by hand')])}))
        e = self.refused('pr_exists', 'github.pr.create', positive('github.pr.create'), github)
        self.assertIn('#8', str(e))
        self.assertEqual(github.writes(), [])


class MergeTests(Case):
    def args(self, **kw):
        return dict(positive('github.pr.merge'), **kw)

    def test_an_eligible_pull_request_is_merged_once_at_the_planned_head_and_read_back(self):
        github = GitHub(world('github.pr.merge'))
        out = run('github.pr.merge', self.args(method='squash'), github)
        self.assertEqual(github.calls('PUT'), [('PUT', PULL + '/merge')])
        self.assertEqual(github.writes()[0]['body'], {'sha': HEAD, 'merge_method': 'squash'})
        self.assertEqual(github.calls()[-1], ('GET', PULL))             # read back after the PUT
        self.assertEqual((out['native']['merged'], out['native']['merge_commit_sha'], out['native']['confirmed']),
                         (True, MERGED, True))
        self.assertClean(out, github)

    def test_ineligible_pull_requests_are_refused_by_name_before_the_put(self):
        cases = (('closed', a_pull(state='closed')), ('draft', a_pull(draft=True)),
                 ('head_moved', a_pull(sha='f' * 40)), ('base_mismatch', a_pull(base='develop')),
                 ('fork_head', a_pull(head_repo=FORK_REPO)), ('fork_head', a_pull(head_repo=None)),
                 ('conflicts', a_pull(mergeable=False, mergeable_state='dirty')),
                 ('conflicts', a_pull(mergeable=False, mergeable_state='clean')),
                 ('behind', a_pull(mergeable_state='behind')), ('blocked', a_pull(mergeable_state='blocked')),
                 ('checks_failing', a_pull(mergeable_state='unstable')),
                 ('mergeability_unknown', a_pull(mergeable=None, mergeable_state='unknown')),
                 ('merged_elsewhere', a_pull(merged=True, state='closed', sha='f' * 40)))
        for code, pr in cases:
            with self.subTest(code, pr=pr['mergeable_state']):
                github = GitHub(world('github.pr.merge', {('GET', PULL): (200, pr)}))
                self.refused(code, 'github.pr.merge', self.args(), github)
                self.assertEqual(github.calls('PUT'), [])

    def test_every_check_must_have_finished_and_passed(self):
        run_ = lambda status, conclusion: {'name': 'c-' + str(conclusion), 'status': status, 'conclusion': conclusion}
        cases = (('checks_pending', passing_checks(run_('in_progress', None)), NO_STATUS),
                 ('checks_failing', passing_checks(run_('completed', 'failure')), NO_STATUS),
                 ('checks_failing', passing_checks(run_('completed', 'cancelled')), NO_STATUS),
                 ('checks_failing', passing_checks(), {'state': 'failure', 'total_count': 1}),
                 ('checks_pending', passing_checks(), {'state': 'pending', 'total_count': 2}),
                 ('no_checks', {'total_count': 0, 'check_runs': []}, NO_STATUS),
                 ('checks_unreadable', {'total_count': 400, 'check_runs': [run_('completed', 'success')] * 100}, NO_STATUS))
        for code, checks, status in cases:
            with self.subTest(code, checks=checks['total_count']):
                routes = world('github.pr.merge', {('GET', STATUS): (200, status)})
                routes[('GET', CHECKS)] = (200, checks)
                for page in (2, 3):
                    routes[('GET', CHECKS[:-1] + str(page))] = (200, checks)
                github = GitHub(routes)
                self.refused(code, 'github.pr.merge', self.args(), github)
                self.assertEqual(github.calls('PUT'), [])
        github = GitHub(world('github.pr.merge', {('GET', CHECKS): (200, passing_checks(
            run_('completed', 'success'), run_('completed', 'neutral'), run_('completed', 'skipped')))}))
        self.assertTrue(run('github.pr.merge', self.args(), github)['native']['merged'])

    def test_mergeability_is_read_again_while_github_computes_it(self):
        unknown = a_pull(mergeable=None, mergeable_state='unknown')
        github = GitHub(world('github.pr.merge', {('GET', PULL): [(200, unknown), (200, unknown), (200, a_pull()),
                                                                     (200, a_pull(merged=True, state='closed'))]}))
        with patch.object(fam, 'PAUSE', 2.0), patch.object(fam.time, 'sleep') as sleep:
            out = run('github.pr.merge', self.args(), github)
        self.assertTrue(out['native']['merged'])
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(github.calls('GET').count(('GET', PULL)), 4)

    def test_an_already_merged_pull_request_at_the_planned_head_succeeds_without_a_put(self):
        github = GitHub(world('github.pr.merge', {('GET', PULL): (200, a_pull(merged=True, state='closed'))}))
        out = run('github.pr.merge', self.args(), github)
        self.assertEqual(github.writes(), [])
        self.assertEqual((out['native']['merged_now'], out['native']['merge_commit_sha']), (False, MERGED))

    def test_without_the_plans_bound_head_and_base_nothing_is_asked_of_github(self):
        for facts in (None, {}, {'head_sha': 'f' * 40, 'base': 'main'}, {'head_sha': HEAD, 'base': 'develop'}):
            with self.subTest(facts=facts):
                github = GitHub(world('github.pr.merge'))
                self.refused('plan_facts', 'github.pr.merge', self.args(), github, facts=facts)
                self.assertEqual(github.seen, [])

    def test_githubs_refusals_of_the_put_are_named_and_never_retried(self):
        for status, code in ((405, 'not_mergeable'), (409, 'head_moved'), (422, 'merge_refused'), (403, 'github')):
            with self.subTest(status):
                github = GitHub(world('github.pr.merge', {('PUT', PULL + '/merge'): (status, {'message': 'no'})}))
                e = self.refused(code, 'github.pr.merge', self.args(), github)
                self.assertIn('HTTP ' + str(status), str(e))
                self.assertEqual(len(github.calls('PUT')), 1)

    def test_a_head_that_moves_at_the_put_is_reported_failed_by_the_executor_and_not_retried(self):
        args, moved = self.args(), http_error(409, 'Head branch was modified.')
        self.addCleanup(moved.close)
        github = GitHub(world('github.pr.merge', {('PUT', PULL + '/merge'): moved}))
        with tempfile.TemporaryDirectory() as creds, tempfile.TemporaryDirectory() as state:
            pathlib.Path(creds, 'step').write_text(json.dumps({'op': OP, 'n': 1, 'capability': 'github.pr.merge', 'args': args,
                                                               'facts': fam.plan_pr_merge(args, CTX), 'plan_digest': 'sha256:x',
                                                               'owner': c.GITHUB_USER}))
            pathlib.Path(creds, 'github-native').write_text(FAKE_GH)
            with patch.dict(os.environ, {'CREDENTIALS_DIRECTORY': creds, 'STATE_DIRECTORY': state}), \
                    patch.object(ex, 'trusted_path'), patch.object(ex, 'opener', return_value=SimpleNamespace(open=github)), \
                    patch('builtins.print'):
                self.assertEqual(ex.main([OP, '1']), 1)
            result = json.loads(pathlib.Path(state, 'result.json').read_text())
        self.assertEqual((result['ok'], result['code']), (False, 'head_moved'))
        self.assertIn('does not retry', result['verdict'])
        self.assertEqual(len(github.calls('PUT')), 1)
        self.assertNotIn(FAKE_GH, json.dumps(result))

    def test_the_planner_binds_the_head_the_base_and_the_override_offline(self):
        with patch.object(ex, 'gh', side_effect=AssertionError('network')), patch.object(fam, 'gh', side_effect=AssertionError('network')):
            ce = fam.plan_pr_merge(self.args(), CTX)
            self.assertEqual(ce, fam.plan_pr_merge(self.args(), CTX))
            other = fam.plan_pr_merge(self.args(repo=f'{c.GITHUB_USER}/example.com'), CTX)
            overridden = fam.plan_pr_merge(self.args(override_failed_checks=True, consequence=CONSEQUENCE), CTX)
        self.assertEqual(ce, {'head_sha': HEAD, 'base': 'main', 'override_failed_checks': False})
        self.assertEqual(other, ce, 'every repository merges the same way: no class from the repository')
        self.assertEqual(overridden, dict(ce, override_failed_checks=True))

    def checks_world(self, *runs, status=NO_STATUS):
        routes = world('github.pr.merge', {('GET', STATUS): (200, status)})
        routes[('GET', CHECKS)] = (200, passing_checks(*runs))
        return GitHub(routes)

    def test_failed_checks_are_merged_past_only_when_the_owner_overrode_them_with_a_consequence(self):
        failing = {'name': 'e2e', 'status': 'completed', 'conclusion': 'failure'}
        e = self.refused('checks_failing', 'github.pr.merge', self.args(), self.checks_world(failing))
        self.assertIn('e2e', str(e))
        override = self.args(override_failed_checks=True, consequence=CONSEQUENCE)
        github = self.checks_world(failing)
        out = run('github.pr.merge', override, github)
        self.assertEqual((out['native']['merged'], out['native']['checks']), (True, 'failing checks overridden by the owner'))
        self.assertEqual(github.writes()[0]['body'], {'sha': HEAD, 'merge_method': 'merge'}, 'no override field reaches GitHub')
        github = self.checks_world(status={'state': 'failure', 'total_count': 1})
        self.assertTrue(run('github.pr.merge', override, github)['native']['merged'], 'a failing commit status too')
        # The plan, not the step's inputs, carries the override: inputs alone change nothing.
        self.refused('checks_failing', 'github.pr.merge', override, self.checks_world(failing), facts=fam.plan_pr_merge(self.args(), CTX))
        with self.assertRaises(caps.Invalid) as e:
            caps.get('github.pr.merge').validate(self.args(override_failed_checks=True), CTX)
        self.assertEqual(e.exception.code, 'consequence')

    def test_an_override_merges_what_github_calls_unstable_and_nothing_else(self):
        # 'unstable' is GitHub's word for non-blocking failed checks: exactly what the override is for.
        failing = {'name': 'e2e', 'status': 'completed', 'conclusion': 'failure'}
        override = self.args(override_failed_checks=True, consequence=CONSEQUENCE)
        github = self.checks_world(failing)
        github.routes[('GET', PULL)] = (200, a_pull(mergeable_state='unstable'))
        self.assertTrue(run('github.pr.merge', override, github)['native']['merged'])
        for state, code in (('unstable', 'checks_failing'), ('blocked', 'blocked'), ('dirty', 'conflicts')):
            with self.subTest(state):
                github = self.checks_world()
                github.routes[('GET', PULL)] = (200, a_pull(mergeable_state=state))
                self.refused(code, 'github.pr.merge', self.args() if state == 'unstable' else override, github)
                self.assertEqual(github.calls('PUT'), [])

    def test_an_override_never_merges_pending_checks_or_a_head_no_check_ran_on(self):
        override = self.args(override_failed_checks=True, consequence=CONSEQUENCE)
        pending = {'name': 'e2e', 'status': 'in_progress', 'conclusion': None}
        failed = {'name': 'lint', 'status': 'completed', 'conclusion': 'failure'}
        for code, github in (('checks_pending', self.checks_world(pending)),
                             ('checks_pending', self.checks_world(failed, pending)),    # one failed, one still running
                             ('checks_pending', self.checks_world(status={'state': 'pending', 'total_count': 1})),
                             ('no_checks', GitHub(world('github.pr.merge', {('GET', CHECKS): (200, {'total_count': 0,
                                                                                                     'check_runs': []})})))):
            with self.subTest(code):
                self.refused(code, 'github.pr.merge', override, github)
                self.assertEqual(github.calls('PUT'), [])


    def test_missing_failing_pending_and_unreadable_hosted_checks_never_merge(self):
        none = {('GET', CHECKS): (200, {'total_count': 0, 'check_runs': []})}
        facts = fam.plan_pr_merge(self.args(), CTX)
        self.assertNotIn('local_gate', facts)
        self.assertNotIn('local_gate', fam.plan_pr_merge(self.args(repo=f'{c.GITHUB_USER}/pod'), CTX))
        for code, runs, status in (('checks_failing', ({'name': 'x', 'status': 'completed', 'conclusion': 'failure'},), NO_STATUS),
                                   ('checks_pending', ({'name': 'x', 'status': 'in_progress', 'conclusion': None},), NO_STATUS)):
            with self.subTest(code):
                github = self.checks_world(*runs, status=status)
                self.refused(code, 'github.pr.merge', self.args(), github, facts=facts)
                self.assertEqual(github.calls('PUT'), [])
        for status in ({}, {'state': 'failure'}, {'state': 'failure', 'total_count': None}, {'total_count': '1'}):
            with self.subTest(status=status):
                github = GitHub(world('github.pr.merge', {**none, ('GET', STATUS): (200, status)}))
                self.refused('checks_unreadable', 'github.pr.merge', self.args(), github, facts=facts)
                self.assertEqual(github.calls('PUT'), [])
        github = GitHub(world('github.pr.merge', none))
        self.refused('no_checks', 'github.pr.merge', self.args(), github, facts=facts)
        self.assertEqual(github.calls('PUT'), [])


class MergeAdmissionTests(AdminCase):
    """Installed-root planner fixture: verified merges start at once; overrides notify the owner first."""

    def setUp(self):
        super().setUp()
        ready(self)

    def merge(self, **extra):
        out = self.admin.request(support.named({'v': 3, 'capability': 'github.pr.merge', 'source': {'kind': 'telegram'},
                                                'args': dict({'repo': REPO, 'number': 1, 'expected_head_sha': HEAD,
                                                              'method': 'merge'}, **extra)}), self.integration())
        return self.store.read(out['op']['id'])

    def launches(self):
        return [a for a in self.runner.argvs if a[0] == 'systemd-run']

    def test_a_merge_starts_at_once_bound_to_its_head_with_no_card_and_no_notice(self):
        op = self.merge()
        self.assertEqual((op['class'], op['state']), ('M', 'running'))
        self.assertEqual(op['plan']['facts'], {'head_sha': HEAD, 'base': 'main', 'override_failed_checks': False})
        self.assertEqual(op['plan']['locks'], ['repo:' + REPO])
        (launch,) = self.launches()
        self.assertIn('--unit=om-govx-' + op['id'][3:] + '-1', launch)
        self.assertIn('--no-block', launch)
        self.assertEqual([c['op'] for c in self.relay.calls if c['op'] != 'ingress.get'], [], 'nothing to tell the owner')
        payload = json.loads(cred.deliver('om-govx-' + op['id'][3:] + '-1.service', 'step', self.store))
        self.assertEqual((payload['facts'], payload['owner'], payload['owner_id']),
                         (op['plan']['facts'], c.GITHUB_USER, OWNER_ID))
        self.admin.effect_binding(op, caps.get('github.pr.merge'), replan=True)

    def test_merging_past_failed_checks_needs_a_consequence_the_owner_is_told_before_it_starts(self):
        with self.assertRaises(adm.Refusal) as e:
            self.merge(override_failed_checks=True)
        self.assertEqual(e.exception.code, 'consequence')
        self.assertEqual((self.store.list(), self.launches()), ([], []))
        op = self.merge(override_failed_checks=True, consequence=CONSEQUENCE)
        self.assertEqual((op['state'], op['plan']['facts']['override_failed_checks']), ('running', True))
        notice = [c for c in self.relay.calls if c['op'] == 'notice.send']
        self.assertEqual(len(notice), 1)
        self.assertIn('flaky e2e check', notice[0]['text_html'])
        self.assertEqual(notice[0]['dedupe_key'], 'op:' + op['id'])
        self.assertEqual(op['notice'], {'text': CONSEQUENCE, 'sent': True})
        self.assertEqual(len(self.launches()), 1)

    def test_a_merge_github_refused_settles_failed_and_starts_nothing_again(self):
        op = self.store.create({'capability': 'github.pr.merge', 'class': 'M', 'args': {}, 'state': 'requested',
                                'steps': [{'n': 1, 'unit': 'u', 'credentials': [], 'state': 'starting'}]})
        for state in ('planned', 'starting', 'running'):
            self.store.update(op['id'], lambda o, s=state: o.update(state=s))
        folder = self.tmp / 'private' / (op['id'][3:] + '-1')
        folder.mkdir(parents=True)
        (folder / 'result.json').write_text(json.dumps({'ok': False, 'outcome': 'not-dispatched', 'code': 'head_moved', 'verdict': 'The head moved'}))
        out = self.admin.settle(op['id'], 1, service_result='exit-code', state_root=self.tmp / 'private')
        self.assertEqual(out['state'], 'failed')
        self.assertEqual(self.runner.argvs, [])


# ---------- who wrote it: github.attribution and github.read ----------

def a_comment(ident=5, login=c.GITHUB_USER, user_id=OWNER_ID, body='Please merge #1.', updated='2026-10-05T08:00:00Z'):
    return {'id': ident, 'user': {'login': login, 'id': user_id, 'type': 'User'}, 'body': body,
            'created_at': '2026-10-05T07:59:00Z', 'updated_at': updated,
            'html_url': 'https://github.com/' + REPO + '/issues/62#issuecomment-' + str(ident)}


class AttributionTests(Case):
    def attribution(self, item, obj='issue_comment', route=None, **cite):
        """github.attribution of one object, cited the way its kind is: an issue or pull request by its
        number, a comment by its id, a review by its id and its pull request's number."""
        cite = cite or {'id': 5}
        github = GitHub({('GET', route or R + '/issues/comments/' + str(cite.get('id'))): (200, item)})
        out = run('github.attribution', dict({'repo': REPO, 'object': obj}, **cite), github)
        self.assertEqual(github.calls()[0], ('GET', '/user'))
        self.assertEqual(github.writes(), [])
        return out['native']

    def test_the_owner_is_known_by_numeric_id_and_login_and_reported_with_the_content_digest(self):
        native = self.attribution(a_comment())
        self.assertEqual({k: native[k] for k in ('author_login', 'author_id', 'owner', 'receipt', 'updated_at')},
                         {'author_login': c.GITHUB_USER, 'author_id': OWNER_ID, 'owner': True, 'receipt': False,
                          'updated_at': '2026-10-05T08:00:00Z'})
        self.assertEqual(native['content_sha256'], hashlib.sha256(b'Please merge #1.').hexdigest())
        self.assertNotIn('body_sha256', native)

    def test_the_content_digest_is_what_the_instruction_says_title_and_body_of_an_issue_body_of_a_comment(self):
        issue = an_issue(62, title='Ship 4.0', body='Merge #1 once green.')
        self.assertEqual(fam.content_digest(issue), hashlib.sha256(b'Ship 4.0\n\nMerge #1 once green.').hexdigest())
        self.assertEqual(fam.content_digest(a_pull(title='t', body='b')), hashlib.sha256(b't\n\nb').hexdigest())
        self.assertEqual(fam.content_digest(a_comment(body='Please merge #1.')),
                         hashlib.sha256(b'Please merge #1.').hexdigest())
        self.assertEqual(fam.content_digest({'title': 'Only a title', 'body': None}),
                         hashlib.sha256(b'Only a title\n\n').hexdigest(), 'an empty body is the empty text')

    def test_a_comment_on_an_issue_moves_its_updated_at_but_never_its_content_digest_and_an_edit_does(self):
        # Regression: a comment (or a label) added to the owner's issue moves the issue's updated_at; the
        # instruction it carries is unchanged and stays valid. Editing its body or title changes it.
        read = an_issue(62, title='Ship 4.0', body='Merge #1.', user={'login': c.GITHUB_USER, 'id': OWNER_ID},
                        updated_at='2026-10-05T09:00:00Z')
        commented = dict(read, updated_at='2026-10-05T09:45:00Z', comments=3)
        cite = dict(obj='issue', route=R + '/issues/62', number=62)
        before, after = self.attribution(read, **cite), self.attribution(commented, **cite)
        self.assertNotEqual(before['updated_at'], after['updated_at'])
        self.assertEqual(before['content_sha256'], after['content_sha256'])
        for edit in (dict(read, body='Merge #2.'), dict(read, title='Ship 4.1')):
            with self.subTest(edit=edit['title'] + '/' + edit['body']):
                self.assertNotEqual(self.attribution(edit, **cite)['content_sha256'], before['content_sha256'])

    def test_a_body_with_a_om_operation_marker_is_a_receipt(self):
        native = self.attribution(a_comment(body=marked('Merged #1 at cccccccc.')))
        self.assertEqual((native['owner'], native['receipt']), (True, True), 'CE posts as the owner: a receipt, not an order')
        self.assertFalse(self.attribution(a_comment(body='Mention om-op without the marker'))['receipt'])

    def test_a_lookalike_login_or_another_account_is_not_the_owner(self):
        variant = c.GITHUB_USER.swapcase()
        if variant == c.GITHUB_USER:  # A numeric login has no case variant.
            variant = WRONG_LOGIN
        for login, user_id in ((c.GITHUB_USER, 4242), (LOOKALIKE, 4242), (variant, OWNER_ID),
                               (WRONG_LOGIN, 777), (LOOKALIKE, OWNER_ID)):
            with self.subTest(login=login, user_id=user_id):
                native = self.attribution(a_comment(login=login, user_id=user_id))
                self.assertFalse(native['owner'])
                self.assertEqual((native['author_login'], native['author_id']), (login, user_id))
        self.assertFalse(self.attribution(a_comment(user_id=str(OWNER_ID)))['owner'], 'an id is a number, never text')
        self.assertFalse(self.attribution({'id': 5, 'user': None, 'body': 'x'})['owner'], 'a deleted account')
        bound_elsewhere = run('github.attribution', {'repo': REPO, 'object': 'issue_comment', 'id': 5},
                              GitHub({('GET', R + '/issues/comments/5'): (200, a_comment())}), owner_id=OWNER_ID + 1)
        self.assertFalse(bound_elsewhere['native']['owner'], 'the policy binds another id')

    def test_each_object_kind_reads_its_own_route(self):
        self.assertEqual(fam.ATTRIBUTION_ROUTES, {
            'issue': '/repos/{repo}/issues/{number}', 'pull': '/repos/{repo}/pulls/{number}',
            'issue_comment': '/repos/{repo}/issues/comments/{id}', 'review': '/repos/{repo}/pulls/{number}/reviews/{id}',
            'review_comment': '/repos/{repo}/pulls/comments/{id}'})
        issue = an_issue(62, user={'login': c.GITHUB_USER, 'id': OWNER_ID}, updated_at='2026-10-05T09:00:00Z')
        native = self.attribution(issue, obj='issue', route=R + '/issues/62', number=62)
        self.assertEqual((native['owner'], native['number']), (True, 62))
        pull = a_pull(user={'login': c.GITHUB_USER, 'id': OWNER_ID})
        self.assertTrue(self.attribution(pull, obj='pull', route=PULL, number=1)['owner'])
        review = {'id': 9, 'user': {'login': c.GITHUB_USER, 'id': OWNER_ID}, 'body': 'LGTM, merge it.',
                  'submitted_at': '2026-10-05T09:30:00Z'}
        native = self.attribution(review, obj='review', route=PULL + '/reviews/9', id=9, number=1)
        self.assertEqual((native['owner'], native['updated_at']), (True, '2026-10-05T09:30:00Z'))
        self.assertTrue(self.attribution(a_comment(9), obj='review_comment', route=R + '/pulls/comments/9', id=9)['owner'])

    def test_an_object_cited_without_its_own_identifier_and_an_unbound_owner_read_nothing(self):
        github = GitHub()
        for args in ({'repo': REPO, 'object': 'review', 'id': 9}, {'repo': REPO, 'object': 'review', 'number': 1},
                     {'repo': REPO, 'object': 'issue', 'id': 62}, {'repo': REPO, 'object': 'pull', 'id': 1},
                     {'repo': REPO, 'object': 'issue_comment', 'number': 62},
                     {'repo': REPO, 'object': 'review_comment', 'number': 1}):
            with self.subTest(args=args):
                self.refused('inputs', 'github.attribution', args, github)
        self.refused('owner_unbound', 'github.attribution', {'repo': REPO, 'object': 'issue_comment', 'id': 5}, github,
                     owner_id=None)
        self.assertEqual(github.seen, [])
        github = GitHub({('GET', R + '/issues/comments/5'): (200, a_comment())}, login=WRONG_LOGIN)
        self.refused('identity', 'github.attribution', {'repo': REPO, 'object': 'issue_comment', 'id': 5}, github)
        self.assertEqual(github.calls(), [('GET', '/user')])
        self.refused('github', 'github.attribution', {'repo': REPO, 'object': 'issue_comment', 'id': 5},
                     GitHub({('GET', R + '/issues/comments/5'): (404, {'message': 'Not Found'})}))

    def test_the_row_validates_its_object_kinds_and_how_each_is_cited(self):
        cap = caps.get('github.attribution')
        for args in cap.positive + ({'repo': REPO, 'object': 'pull', 'number': 1},
                                    {'repo': REPO, 'object': 'review_comment', 'id': 9}):
            with self.subTest(args=args):
                cap.validate(args, CTX)
        shapes = (({'repo': REPO, 'object': 'issue', 'id': 62}, 'shape'),            # an issue by id
                  ({'repo': REPO, 'object': 'issue', 'id': 5, 'number': 62}, 'shape'),
                  ({'repo': REPO, 'object': 'pull', 'id': 1}, 'shape'),
                  ({'repo': REPO, 'object': 'review', 'id': 9}, 'shape'),            # a review without its number
                  ({'repo': REPO, 'object': 'review', 'number': 1}, 'shape'),
                  ({'repo': REPO, 'object': 'issue_comment', 'number': 62}, 'shape'),
                  ({'repo': REPO, 'object': 'issue_comment', 'id': 5, 'number': 62}, 'shape'),
                  ({'repo': FOREIGN_REPO, 'object': 'issue', 'number': 1}, 'repo'),
                  ({'repo': REPO, 'object': 'issue', 'number': 0}, 'range'))
        for args, code in cap.negative + shapes:
            with self.subTest(args=args), self.assertRaises(caps.Invalid) as e:
                cap.validate(args, CTX)
            self.assertEqual(e.exception.code, code)


class ReviewReadTests(Case):
    def test_reviews_and_review_comments_are_read_page_by_page_with_who_wrote_them(self):
        reviews = [dict(a_comment(11), state='APPROVED'), dict(a_comment(12, login=WRONG_LOGIN, user_id=777), state='COMMENTED')]
        github = GitHub({('GET', R + '/pulls/3/reviews?per_page=100&page=2'): (200, reviews)})
        out = run('github.read', {'repo': REPO, 'kind': 'reviews', 'number': 3, 'page': 2}, github)
        self.assertEqual([(a['id'], a['owner']) for a in out['native']['attribution']], [(11, True), (12, False)])
        github = GitHub({('GET', R + '/pulls/3/comments?per_page=100&page=1'): (200, [a_comment(13)])})
        out = run('github.read', {'repo': REPO, 'kind': 'review_comments', 'number': 3}, github)
        self.assertEqual(out['native']['attribution'][0]['content_sha256'], fam.content_digest(a_comment(13)))
        cap = caps.get('github.read')
        for bad in ({'repo': REPO, 'kind': 'reviews'}, {'repo': REPO, 'kind': 'issue', 'number': 3, 'page': 2},
                    {'repo': REPO, 'kind': 'comments', 'number': 3, 'page': 101}):
            with self.subTest(bad), self.assertRaises(caps.Invalid):
                cap.validate(bad, CTX)


class ReadTests(Case):
    def test_current_main_is_a_fixed_read_and_proves_the_commit_type_and_ref(self):
        route = R + '/git/ref/heads/main'
        ref = {'ref': 'refs/heads/main', 'object': {'type': 'commit', 'sha': HEAD}}
        github = GitHub({('GET', route): (200, ref)})
        out = run('github.main', {'repo': REPO}, github)
        self.assertEqual(out['data'], {'repo': REPO, 'ref': 'refs/heads/main', 'sha': HEAD})
        self.assertEqual(github.writes(), [])
        self.assertClean(out, github)
        for bad in (dict(ref, ref='refs/heads/other'), dict(ref, object={'type': 'tag', 'sha': HEAD}),
                    dict(ref, object={'type': 'commit', 'sha': 'unknown'})):
            with self.subTest(bad=bad):
                self.refused('github', 'github.main', {'repo': REPO}, GitHub({('GET', route): (200, bad)}))

    def test_a_read_says_who_wrote_each_issue_pull_request_or_comment(self):
        comments = [a_comment(5), a_comment(6, login=WRONG_LOGIN, user_id=777), a_comment(7, body=marked('Done.'))]
        github = GitHub({('GET', R + '/issues/62/comments?per_page=100&page=1'): (200, comments)})
        out = run('github.read', {'repo': REPO, 'kind': 'comments', 'number': 62}, github)
        self.assertEqual([(a['id'], a['owner'], a['receipt']) for a in out['native']['attribution']],
                         [(5, True, False), (6, False, False), (7, True, True)])
        # What Hermes copies into a GitHub source: the digest of what it read, as admission recomputes it.
        self.assertEqual([a['content_sha256'] for a in out['native']['attribution']],
                         [fam.content_digest(c) for c in comments])
        self.assertFalse(any('body_sha256' in a for a in out['native']['attribution']))
        self.assertEqual(out['data'], comments)
        self.assertEqual(out['native']['login'], c.GITHUB_USER)
        issue = an_issue(62, user={'login': LOOKALIKE, 'id': 4242})
        out = run('github.read', {'repo': REPO, 'kind': 'issue', 'number': 62}, GitHub({('GET', R + '/issues/62'): (200, issue)}))
        (only,) = out['native']['attribution']
        self.assertEqual((only['number'], only['author_login'], only['owner']), (62, LOOKALIKE, False))
        self.assertEqual(only['content_sha256'], fam.content_digest(issue), 'an issue: its title and body')
        out = run('github.read', {'repo': REPO, 'kind': 'repo'}, GitHub({('GET', R): (200, {'default_branch': 'main'})}))
        self.assertEqual(out['native']['attribution'], [], 'a repository has no author')


class SourceTests(AdminCase):
    """A GitHub source through admission: github.attribution runs as an observation, GitHub's numeric
    account id decides, and a receipt or an instruction whose text changed since it was read is refused
    before anything is planned. A change elsewhere on the object (a comment, a label) is not an edit."""

    def setUp(self):
        super().setUp()
        ready(self)
        self.github = GitHub()
        self.admin.runner = self.units

    def units(self, argv, timeout=60, stdin=b''):
        """systemd-run as the core uses it: an observation runs to its result in process, a change detaches."""
        self.runner.argvs.append(argv)
        if argv[:2] == ['systemctl', 'show']:
            return 0, b'0123456789abcdef0123456789abcdef\n', b''
        if '--wait' not in argv:
            return 0, b'', b''
        unit = next(a.split('=', 1)[1] for a in argv if a.startswith('--unit='))
        op_id, n = 'op-' + unit.split('-')[2], int(unit.split('-')[3])
        step = json.loads(cred.deliver(unit + '.service', 'step', self.store))
        try:
            result = {'ok': True, **ex.run_step(step, lambda name: FAKE_GH.encode(), self.github)}
        except ex.StepError as e:
            result = {'ok': False, 'outcome': 'not-dispatched', 'code': e.code, 'verdict': str(e)}
        folder = self.tmp / 'private' / (op_id[3:] + '-' + str(n))
        folder.mkdir(parents=True)
        (folder / 'result.json').write_text(json.dumps(result))
        self.admin.settle(op_id, n, service_result='success', state_root=self.tmp / 'private')
        return 0, b'', b''

    def comment_says(self, item, ident=5):
        self.github.routes[('GET', R + '/issues/comments/' + str(ident))] = (200, item)

    def merge(self, ident=5, pr=1, read=None, **source):
        """A merge citing the owner's comment `ident`, with the digest of what Hermes read (by default the
        comment as GitHub serves it now; `read` is the text Hermes saw, when that was earlier)."""
        served = self.github.routes.get(('GET', R + '/issues/comments/' + str(ident)))
        seen = read if read is not None else (served[1] if served and isinstance(served[1], dict) else {})
        cited = {'object': 'issue_comment', 'id': ident} if 'object' not in source else {}
        source = dict({'kind': 'github', 'repo': REPO, **cited, 'content_sha256': fam.content_digest(seen)}, **source)
        return self.admin.request(support.named({'v': 3, 'capability': 'github.pr.merge', 'source': source,
                                                 'args': {'repo': REPO, 'number': pr, 'expected_head_sha': HEAD,
                                                          'method': 'merge'}}), self.integration())

    def merges(self):
        return [o for o in self.store.list() if o['capability'] == 'github.pr.merge']

    def test_the_owners_comment_is_verified_by_github_and_the_merge_starts(self):
        self.comment_says(a_comment())
        reply = self.merge(updated_at='2026-10-05T08:00:00Z')
        op = self.store.read(reply['op']['id'])
        self.assertEqual(op['state'], 'running')
        self.assertEqual(op['source'], {'kind': 'github', 'repo': REPO, 'object': 'issue_comment', 'id': 5, 'number': None,
                                        'account_id': OWNER_ID, 'updated_at': '2026-10-05T08:00:00Z',
                                        'content_sha256': hashlib.sha256(b'Please merge #1.').hexdigest()})
        (check,) = [o for o in self.store.list() if o['capability'] == 'github.attribution']
        self.assertEqual((check['state'], check['class'], check['initiator']['kind']), ('succeeded', 'O', 'admission'))
        self.assertEqual(check['args'], {'repo': REPO, 'object': 'issue_comment', 'id': 5})
        self.assertEqual(self.github.calls(), [('GET', '/user'), ('GET', R + '/issues/comments/5')])

    def test_a_source_needs_the_digest_of_what_was_read(self):
        self.comment_says(a_comment())
        for source in ({'kind': 'github', 'repo': REPO, 'object': 'issue_comment', 'id': 5},
                       {'kind': 'github', 'repo': REPO, 'object': 'issue_comment', 'id': 5, 'body_sha256': 'b' * 64}):
            req = {'v': 3, 'capability': 'github.pr.merge', 'source': source,
                   'args': {'repo': REPO, 'number': 1, 'expected_head_sha': HEAD, 'method': 'merge'}}
            with self.subTest(source=source), self.assertRaises((adm.Refusal, ValueError)):
                self.admin.request(support.named(req), self.integration())
        with self.assertRaises(adm.Refusal) as e:
            self.merge(content_sha256='0' * 64)               # not what github.read reported
        self.assertEqual(e.exception.code, 'source_changed')
        self.assertEqual(self.merges(), [])

    def test_the_owners_issue_survives_a_comment_on_it_and_an_edit_of_it_starts_nothing(self):
        # Regression: a comment on the owner's issue moves its updated_at; the instruction is the same
        # text, so it still admits (updated_at is accepted, never compared). An edit of its body or title
        # is a different instruction: read it again.
        read = an_issue(62, title='Ship 4.0', body='Merge #1 once green.', user={'login': c.GITHUB_USER, 'id': OWNER_ID},
                        updated_at='2026-10-05T09:00:00Z')
        source = {'kind': 'github', 'repo': REPO, 'object': 'issue', 'number': 62,
                  'content_sha256': fam.content_digest(read), 'updated_at': read['updated_at']}
        route = ('GET', R + '/issues/62')
        self.github.routes[route] = (200, dict(read, updated_at='2026-10-05T10:15:00Z', comments=4))
        reply = self.merge(**source)
        op = self.store.read(reply['op']['id'])
        self.assertEqual(op['state'], 'running')
        self.assertEqual((op['source']['object'], op['source']['number'], op['source']['id'], op['source']['updated_at']),
                         ('issue', 62, None, '2026-10-05T10:15:00Z'))
        checks = [o for o in self.store.list() if o['capability'] == 'github.attribution']
        self.assertEqual(checks[-1]['args'], {'repo': REPO, 'object': 'issue', 'number': 62})
        for edited in (dict(read, body='Merge #2 once green.', updated_at='2026-10-05T10:30:00Z'),
                       dict(read, title='Ship 4.1', updated_at='2026-10-05T10:31:00Z')):
            self.github.routes[route] = (200, edited)
            with self.subTest(edited=edited['title']), self.assertRaises(adm.Refusal) as e:
                self.merge(pr=2, **source)
            self.assertEqual(e.exception.code, 'source_changed')
        self.assertEqual(len(self.merges()), 1)

    def test_an_issue_or_a_review_cited_the_wrong_way_is_refused_before_github_is_asked(self):
        for source in ({'object': 'issue', 'id': 62}, {'object': 'review', 'id': 9}, {'object': 'pull', 'id': 1}):
            with self.subTest(source=source), self.assertRaises(adm.Refusal) as e:
                self.merge(read={}, **source)
            self.assertEqual(e.exception.code, 'shape')
        self.assertEqual((self.github.seen, self.merges()), ([], []))

    def test_a_comment_by_anyone_else_is_evidence_and_starts_nothing(self):
        for ident, (login, user_id) in enumerate(((c.GITHUB_USER, 4242), (WRONG_LOGIN, 777)), start=11):
            self.comment_says(a_comment(ident, login=login, user_id=user_id), ident)
            with self.subTest(login=login, user_id=user_id), self.assertRaises(adm.Refusal) as e:
                self.merge(ident)
            self.assertEqual(e.exception.code, 'source_not_owner')
            self.assertIn('id ' + str(user_id), str(e.exception))
        self.assertEqual(self.merges(), [])

    def test_a_om_receipt_or_an_instruction_edited_since_it_was_read_starts_nothing(self):
        self.comment_says(a_comment(21, body=marked('Merged #1.')), 21)
        with self.assertRaises(adm.Refusal) as e:
            self.merge(21)
        self.assertEqual(e.exception.code, 'source_receipt')
        self.comment_says(a_comment(22, body='Please merge #2.', updated='2026-10-05T08:30:00Z'), 22)
        with self.assertRaises(adm.Refusal) as e:
            self.merge(22, read=a_comment(22, body='Please merge #1.'), updated_at='2026-10-05T08:00:00Z')
        self.assertEqual(e.exception.code, 'source_changed')
        self.assertEqual(self.merges(), [])

    def test_github_that_cannot_say_who_wrote_it_runs_nothing(self):
        self.github.routes[('GET', R + '/issues/comments/31')] = (500, {'message': 'Server Error'})
        with self.assertRaises(adm.Refusal) as e:
            self.merge(31, read=a_comment(31))
        self.assertEqual(e.exception.code, 'source_unavailable')
        self.assertEqual(self.merges(), [])


# ---------- Actions ----------

class RerunTests(Case):
    def test_the_failed_jobs_of_a_finished_run_are_re_run_and_the_new_attempt_read_back(self):
        github = GitHub(world('github.actions.rerun_failed'))
        out = run('github.actions.rerun_failed', positive('github.actions.rerun_failed'), github)
        self.assertEqual(github.calls(), [('GET', '/user'), ('GET', RUN), ('POST', RUN + '/rerun-failed-jobs'), ('GET', RUN)])
        self.assertEqual(github.writes()[0]['body'], {})
        self.assertEqual((out['native']['previous_attempt'], out['native']['run_attempt'], out['native']['confirmed']),
                         (1, 2, True))
        self.assertClean(out, github)

    def test_a_run_that_is_running_succeeded_or_belongs_elsewhere_is_not_re_run(self):
        for code, answer in (('run_not_completed', a_run(status='in_progress', conclusion=None)),
                             ('nothing_failed', a_run(conclusion='success')), ('nothing_failed', a_run(conclusion='skipped')),
                             ('not_found', a_run(repo=f'{c.GITHUB_USER}/pod'))):
            with self.subTest(code, answer=answer['conclusion']):
                github = GitHub(world('github.actions.rerun_failed', {('GET', RUN): (200, answer)}))
                self.refused(code, 'github.actions.rerun_failed', positive('github.actions.rerun_failed'), github)
                self.assertEqual(github.writes(), [])

    def test_githubs_refusal_is_named_and_an_attempt_that_does_not_read_back_is_reported_unconfirmed(self):
        github = GitHub(world('github.actions.rerun_failed', {('POST', RUN + '/rerun-failed-jobs'): (403, {'message': 'too old'})}))
        e = self.refused('rerun_refused', 'github.actions.rerun_failed', positive('github.actions.rerun_failed'), github)
        self.assertIn('too old', str(e))
        github = GitHub(world('github.actions.rerun_failed', {('GET', RUN): (200, a_run())}))
        out = run('github.actions.rerun_failed', positive('github.actions.rerun_failed'), github)
        self.assertFalse(out['native']['confirmed'])
        self.assertIn('did not read back', out['verdict'])
        self.assertEqual(len(github.calls('POST')), 1)


# ---------- answers that are not a success ----------

class AnswerTests(Case):
    def test_unnamed_statuses_and_unreachable_github_are_refusals_that_name_the_status_and_hold_no_token(self):
        cases = ((500, {'message': 'Server Error'}, 'github', 'HTTP 500'), (422, {'message': 'Validation Failed'}, 'github', 'HTTP 422'),
                 (410, {'message': 'Issues are disabled'}, 'issues_disabled', 'HTTP 410'))
        for status, body, code, text in cases:
            with self.subTest(status):
                route = ('GET', ISSUES) if status == 500 else ('POST', R + '/issues')
                github = GitHub(world('github.issue.create', {route: (status, body)}))
                e = self.refused(code, 'github.issue.create', positive('github.issue.create'), github)
                self.assertIn(text, str(e))
        github = GitHub(world('github.pr.merge', {('GET', PULL): URLError('down')}))
        self.refused('network', 'github.pr.merge', positive('github.pr.merge'), github)
        github = GitHub(world('github.pr.merge', {('GET', PULL): (404, {'message': 'Not Found'})}))
        self.refused('not_found', 'github.pr.merge', positive('github.pr.merge'), github)
        github = GitHub(world('github.issue.create', {('GET', ISSUES): (200, {'not': 'a list'})}))
        self.refused('github', 'github.issue.create', positive('github.issue.create'), github)


# ---------- reconcile ----------

def op_record(cap_id, args, created='2026-10-03T12:00:00+00:00', started='2026-10-03T12:01:00+00:00'):
    return {'id': OP, 'capability': cap_id, 'args': args, 'created_at': created,
            'steps': [{'n': 1, 'started_at': started}]}


class ReadbackTests(Case):
    def read(self, cap_id, args, routes, **kw):
        github = GitHub(routes)
        state = fam.READBACK[cap_id](op_record(cap_id, args, **kw), token=FAKE_GH.encode(), open_=github)
        self.assertEqual(github.calls()[:1], [('GET', '/user')])
        self.assertEqual(github.writes(), [])
        return state

    def test_root_reconcile_without_network_or_credential_answers_still_unknown(self):
        for cap_id, read in fam.READBACK.items():
            with self.subTest(cap_id):
                self.assertIsNone(read(op_record(cap_id, positive(cap_id))))
                self.assertIsNone(families.readback(cap_id)(op_record(cap_id, positive(cap_id))))

    def test_another_login_or_any_github_error_is_unknown_never_a_guess(self):
        args = positive('github.pr.merge')
        github = GitHub({('GET', PULL): (200, a_pull(merged=True))}, login=WRONG_LOGIN)
        self.assertIsNone(fam.READBACK['github.pr.merge'](op_record('github.pr.merge', args), token=b'x', open_=github))
        self.assertEqual(github.calls(), [('GET', '/user')])
        for answer in ((500, {}), (404, {'message': 'Not Found'}), URLError('down'), (200, ['not', 'a', 'pull'])):
            with self.subTest(answer=str(answer)[:30]):
                self.assertIsNone(self.read('github.pr.merge', args, {('GET', PULL): answer}))

    def test_a_created_issue_is_found_by_its_marker_and_absence_decides_only_over_a_complete_listing(self):
        args = positive('github.issue.create')
        old = an_issue(1, body='x', created='2026-09-01T00:00:00Z')
        newer = [an_issue(100 + i, body='x', created='2026-10-03T12:30:00Z') for i in range(100)]
        cases = (('succeeded', [an_issue()]), (None, [an_issue(title='Edited since')]),
                 ('failed', []), ('failed', [an_issue(64, body='x'), old]), (None, newer), ('failed', newer[:99] + [old]))
        for want, listing in cases:
            with self.subTest(want=want, n=len(listing)):
                self.assertEqual(self.read('github.issue.create', args, {('GET', ISSUES): (200, listing)}), want)

    def test_a_comment_is_found_by_its_marker_since_the_operation_began(self):
        args = {'repo': REPO, 'number': 62, 'body': 'Status: done.'}
        route = ('GET', R + '/issues/62/comments?since=2026-10-03T11%3A55%3A00Z&per_page=100')
        comment = {'id': 7, 'user': {'login': c.GITHUB_USER}, 'body': marked('Status: done.'), 'created_at': '2026-10-03T12:02:00Z'}
        self.assertEqual(self.read('github.issue.comment', args, {route: (200, [comment])}), 'succeeded')
        self.assertEqual(self.read('github.issue.comment', args, {route: (200, [dict(comment, body='other')])}), 'failed')
        self.assertIsNone(self.read('github.issue.comment', args, {route: (200, [dict(comment, body='x')] * 100)}))
        self.assertIsNone(fam.READBACK['github.issue.comment'](dict(op_record('github.issue.comment', args), created_at=None),
                                                               token=b'x', open_=GitHub()))

    def test_an_edit_is_settled_by_the_fields_or_by_an_issue_untouched_since_before_the_operation(self):
        args = {'repo': REPO, 'number': 62, 'state': 'closed', 'body': 'B'}
        route = ('GET', R + '/issues/62')
        self.assertEqual(self.read('github.issue.edit', args, {route: (200, an_issue(62, state='closed', body=marked('B')))}),
                         'succeeded')
        self.assertEqual(self.read('github.issue.edit', args, {route: (200, an_issue(62, created='2026-10-01T00:00:00Z'))}),
                         'failed')
        self.assertIsNone(self.read('github.issue.edit', args, {route: (200, an_issue(62, created='2026-10-03T12:20:00Z'))}))

    def test_a_pull_request_is_found_by_its_marker(self):
        args = positive('github.pr.create')
        route = ('GET', PULLS_FROM)
        self.assertEqual(self.read('github.pr.create', args, {route: (200, [a_pull(9, body=marked('b'))])}), 'succeeded')
        self.assertEqual(self.read('github.pr.create', args, {route: (200, [a_pull(8, body='by hand')])}), 'failed')

    def test_a_merge_is_settled_by_the_pull_requests_merge_state(self):
        args = positive('github.pr.merge')
        for want, pr in (('succeeded', a_pull(merged=True, state='closed')), ('failed', a_pull(merged=True, sha='f' * 40)),
                         ('failed', a_pull()), ('failed', a_pull(state='closed')), (None, {'merged': False})):
            with self.subTest(want=want):
                self.assertEqual(self.read('github.pr.merge', args, {('GET', PULL): (200, pr)}), want)

    def test_a_re_run_is_settled_by_the_attempt_that_began_after_its_step(self):
        args = positive('github.actions.rerun_failed')
        other_actor = 'someone-else' if c.GITHUB_USER.casefold() != 'someone-else' else 'someone'
        for want, answer in (('succeeded', a_run(2, 'queued', None, started='2026-10-03T12:01:05Z')),
                             ('failed', a_run(1, started='2026-10-03T11:00:00Z')),
                             (None, a_run(2, started='2026-10-03T12:00:00Z')),        # inside the clock tolerance
                             (None, a_run(2, started='2026-10-03T12:01:05Z', actor=other_actor))):
            with self.subTest(want=want, started=answer['run_started_at']):
                self.assertEqual(self.read('github.actions.rerun_failed', args, {('GET', RUN): (200, answer)}), want)



class WrittenAtTests(unittest.TestCase):
    def test_an_issue_is_as_old_as_its_creation_and_a_comment_as_its_last_edit(self):
        import om_admin_fam_github as gh
        issue = {'number': 4, 'title': 't', 'body': 'b', 'user': {'login': c.GITHUB_USER, 'id': 1},
                 'created_at': '2026-01-01T00:00:00Z', 'updated_at': '2026-10-06T00:00:00Z'}
        comment = {'id': 9, 'body': 'b', 'user': {'login': c.GITHUB_USER, 'id': 1},
                   'created_at': '2026-01-01T00:00:00Z', 'updated_at': '2026-10-05T00:00:00Z'}
        self.assertEqual(gh.attribution_of(issue, 1, c.GITHUB_USER)['written_at'], '2026-01-01T00:00:00Z')
        self.assertEqual(gh.attribution_of(comment, 1, c.GITHUB_USER)['written_at'], '2026-10-05T00:00:00Z')


class AdminCredentialAndReadbackGithubUserTests(unittest.TestCase):
    def _hosts(self, user, extra_users=()):
        lines = ['github.com:', f'    oauth_token: {FAKE_GH}', f'    user: {user}', '    git_protocol: https']
        if extra_users:
            lines.append('    users:')
            for u in extra_users:
                lines.append(f'        {u}:')
                lines.append(f'            oauth_token: {FAKE_GH}')
        return ('\n'.join(lines) + '\n').encode()

    def test_gh_token_requires_exact_github_user_not_linux_owner(self):
        import om_core as c

        with patch.object(c, 'OWNER', 'alex'), patch.object(c, 'GITHUB_USER', 'alex-dev'):
            self.assertEqual(cred.gh_token(self._hosts('alex-dev', ('alex-dev',))), FAKE_GH.encode())
            for bad_bytes in (
                self._hosts('alex'),
                self._hosts('Alex-Dev'),
                self._hosts('other-dev'),
                self._hosts('alex-dev', ('alex-dev', 'alex')),
            ):
                with self.subTest(bad_bytes=bad_bytes), self.assertRaises(cred.Refused):
                    cred.gh_token(bad_bytes)

        with patch.object(c, 'OWNER', 'j3w1'), patch.object(c, 'GITHUB_USER', 'j3w1'):
            self.assertEqual(cred.gh_token(self._hosts('j3w1', ('j3w1',))), FAKE_GH.encode())

    def test_deliver_step_and_readback_emit_github_user_and_owner_id(self):
        import om_admin_store as st
        import om_core as c

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor/instance')
            store.init()
            store.update_state(lambda s: s.update(setup={'release': '0.6.634'}, mode='normal'))
            op = store.create({
                'capability': 'github.pr.merge', 'class': 'R',
                'args': {'repo': 'alex-dev/os', 'number': 1, 'sha': HEAD, 'method': 'squash'},
                'plan': {'facts': {}}, 'plan_digest': '0' * 64,
                'state': 'requested', 'epoch': store.state()['epoch'], 'initiator': {'kind': 'hermes'},
                'steps': [],
            })
            op_id = op['id']
            unit1 = adm.GOVX + op_id[3:] + '-1.service'
            unit2 = adm.GOVX + op_id[3:] + '-2.service'
            store.update(op_id, lambda o: o.update(state='planned'))
            store.update(op_id, lambda o: (
                o['steps'].append({'n': 1, 'unit': unit1, 'state': 'starting', 'credentials': ['github-native'],
                                   'delivered': []}),
                o.update(state='starting'),
            ))
            with patch.object(c, 'OWNER', 'alex'), patch.object(c, 'GITHUB_USER', 'alex-dev'), \
                    patch.object(c, 'config', return_value={'repos': ['os']}), \
                    patch.object(cred, 'owner_github_id', return_value=9001), \
                    patch.object(adm.Admin, 'effect_binding', return_value=None):
                step1 = json.loads(cred.deliver(unit1, 'step', store))
            self.assertEqual(step1['owner'], 'alex-dev')
            self.assertEqual(step1['owner_id'], 9001)

            store.update(op_id, lambda o: (
                o.__setitem__('state', 'unknown'),
                o['steps'].append({'n': 2, 'unit': unit2, 'kind': 'readback', 'state': 'starting',
                                   'credentials': ['github-native'], 'delivered': []}),
            ))
            with patch.object(c, 'OWNER', 'alex'), patch.object(c, 'GITHUB_USER', 'alex-dev'), \
                    patch.object(cred, 'owner_github_id', return_value=9001):
                step2 = json.loads(cred.deliver(unit2, 'step', store))
            self.assertEqual(step2['owner'], 'alex-dev')
            self.assertEqual(step2['op_view']['owner'], 'alex-dev')
            self.assertEqual(step2['owner_id'], 9001)

    def test_readback_fallback_owner_uses_github_user_not_linux_owner(self):
        import om_core as c

        repo = 'alex-dev/os'
        pull_route = ('GET', f'/repos/{repo}/pulls/1')
        merged_pr = a_pull(merged=True, state='closed', head_repo=repo, login='alex-dev',
                           base={'ref': 'main', 'repo': {'full_name': repo}},
                           merged_by={'login': 'alex-dev'})
        op = {
            'id': OP, 'capability': 'github.pr.merge', 'created_at': '2026-10-03T12:00:00Z',
            'args': {'repo': repo, 'number': 1, 'expected_head_sha': HEAD, 'method': 'squash'},
            'steps': [],
        }
        with patch.object(c, 'OWNER', 'alex'), patch.object(c, 'GITHUB_USER', 'alex-dev'):
            ok_gh = GitHub({pull_route: (200, merged_pr)}, login='alex-dev')
            self.assertEqual(fam.READBACK['github.pr.merge'](op, token=FAKE_GH.encode(), open_=ok_gh), 'succeeded')
            for bad_login in ('alex', 'Alex-Dev', 'other-dev'):
                with self.subTest(login=bad_login):
                    bad_gh = GitHub({pull_route: (200, merged_pr)}, login=bad_login)
                    self.assertIsNone(fam.READBACK['github.pr.merge'](op, token=FAKE_GH.encode(), open_=bad_gh))


if __name__ == '__main__':
    unittest.main()
