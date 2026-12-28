"""Mocked OM page flow through the existing private UI and owner read socket."""
import support
import asyncio
import contextlib
import gzip
import hashlib
import math
import os
import pathlib
import json
import re
import signal
import subprocess
import sys
import tempfile
import time
import types
import unittest
import uuid
from unittest.mock import AsyncMock, Mock, patch

from om_work import board as om_board
from om_work import status
from om_browser_ctl.facade import UiFacade
import test_browser_ui as ui


DASHBOARD_CHROMIUM_BASE_TIMEOUT = 30
BROWSER_TIMEOUT_LOAD_THRESHOLD = 0.5
BROWSER_TIMEOUT_MAX_SCALE = 3.0
_TREE_ENV_KEY = '_OM_BROWSER_TEST_TREE'
_SUBREAPER_RUNNER = '''\
import ctypes, os, subprocess, sys
try:
    ctypes.CDLL(None).prctl(36, 1, 0, 0, 0)
except OSError:
    pass
proc = subprocess.Popen(sys.argv[1:])
rc = proc.wait()
while True:
    try:
        os.waitpid(-1, 0)
    except ChildProcessError:
        break
sys.exit(rc)
'''


def subreaper_command(cmd) -> list[str]:
    """Run cmd under a child subreaper so detached/reparented descendants stay in its ppid tree."""
    return [sys.executable, '-I', '-c', _SUBREAPER_RUNNER, *cmd]


def available_cpus() -> int | None:
    """Return available logical CPUs (respecting process affinity when present), or None if unavailable."""
    try:
        count = len(os.sched_getaffinity(0))
        if count >= 1:
            return count
    except (AttributeError, OSError):
        pass
    count = os.cpu_count()
    return count if isinstance(count, int) and not isinstance(count, bool) and count >= 1 else None


def scale_browser_timeout(
    base_seconds: float,
    *,
    max_scale: float = BROWSER_TIMEOUT_MAX_SCALE,
    load_reader=None,
    cpu_reader=None,
) -> tuple[float, float | None, int | None]:
    """Scale a browser test deadline with 1-minute load per available CPU, capped at max_scale.

    At or below 50% CPU saturation (load_1m / cpus <= 0.5), returns base_seconds unchanged.
    Above 50%, scales linearly (load_1m / cpus + 0.5) up to max_scale so a real hang still fails.
    Falls back to base_seconds if load or CPU count is unavailable or invalid.
    """
    if isinstance(base_seconds, bool) or not isinstance(base_seconds, (int, float)) or not math.isfinite(base_seconds) or base_seconds <= 0:
        raise ValueError(f'base_seconds must be positive and finite: {base_seconds!r}')
    if isinstance(max_scale, bool) or not isinstance(max_scale, (int, float)) or not math.isfinite(max_scale) or max_scale < 1.0:
        raise ValueError(f'max_scale must be >= 1.0 and finite: {max_scale!r}')
    try:
        raw_load = load_reader() if load_reader is not None else os.getloadavg()
        load_1m = raw_load[0] if isinstance(raw_load, (tuple, list)) and raw_load else raw_load
        cpus = cpu_reader() if cpu_reader is not None else available_cpus()
    except OSError:
        return float(base_seconds), None, None
    if (
        isinstance(load_1m, bool)
        or not isinstance(load_1m, (int, float))
        or not math.isfinite(load_1m)
        or load_1m < 0
        or isinstance(cpus, bool)
        or not isinstance(cpus, int)
        or cpus < 1
    ):
        return float(base_seconds), None, None
    ratio = float(load_1m) / cpus
    scale = 1.0 if ratio <= BROWSER_TIMEOUT_LOAD_THRESHOLD else min(float(max_scale), ratio + BROWSER_TIMEOUT_LOAD_THRESHOLD)
    return round(float(base_seconds) * scale, 1), float(load_1m), cpus


def format_browser_timeout_context(load_1m: float | None, cpus: int | None) -> str:
    if load_1m is None or cpus is None:
        return 'load unavailable'
    return f'load_1m={load_1m:.2f}, cpus={cpus}'


def _proc_stat_entry(pid: int):
    try:
        fields = pathlib.Path('/proc', str(pid), 'stat').read_bytes().rpartition(b') ')[2].split()
        return fields[0], int(fields[1]), int(fields[2]), int(fields[19])
    except (OSError, IndexError, ValueError):
        return None


def _proc_has_token(pid: int, marker: bytes) -> bool:
    try:
        data = pathlib.Path('/proc', str(pid), 'environ').read_bytes()
    except OSError:
        return False
    return marker in data.split(b'\x00')


def _matching_tree_pids(root_pid: int, marker: bytes, known: dict[int, int], *, leader_alive: bool) -> dict[int, tuple[bytes, int]]:
    """Find live processes in root_pid's tree, process group, or carrying the unique tree marker."""
    self_pid = os.getpid()
    children: dict[int, list[int]] = {}
    stats: dict[int, tuple[bytes, int, int, int]] = {}
    seeds: list[int] = [root_pid] if leader_alive else []
    try:
        entries = list(os.scandir('/proc'))
    except OSError:
        return {}
    for entry in entries:
        if not entry.name.isdecimal():
            continue
        pid = int(entry.name)
        if pid == self_pid:
            continue
        stat = _proc_stat_entry(pid)
        if stat is None:
            continue
        state, ppid, pgid, start = stat
        stats[pid] = stat
        children.setdefault(ppid, []).append(pid)
        if (leader_alive and pgid == root_pid) or known.get(pid) == start or _proc_has_token(pid, marker):
            seeds.append(pid)
    seen: set[int] = set()
    while seeds:
        pid = seeds.pop()
        if pid in seen or pid == self_pid:
            continue
        seen.add(pid)
        seeds.extend(children.get(pid, ()))
    return {pid: (stats[pid][0], stats[pid][3]) for pid in seen if pid in stats}


def kill_browser_process_tree(root_pid: int, tree_token: str, fallback_kill=None, *, leader_alive: bool = True) -> None:
    """Freeze and SIGKILL the subprocess group and any detached or reparented descendants."""
    marker = f'{_TREE_ENV_KEY}={tree_token}'.encode('utf-8')
    held: dict[tuple[int, int], int] = {}
    known: dict[int, int] = {}
    try:
        if leader_alive:
            with contextlib.suppress(ProcessLookupError, OSError):
                os.killpg(root_pid, signal.SIGSTOP)
        deadline = time.monotonic() + 0.15
        while True:
            found = _matching_tree_pids(root_pid, marker, known, leader_alive=leader_alive)
            for pid, (state, start) in found.items():
                known[pid] = start
                identity = (pid, start)
                if identity in held or state in (b'Z', b'X'):
                    continue
                try:
                    fd = os.pidfd_open(pid)
                except OSError:
                    continue
                current = _proc_stat_entry(pid)
                if current is not None and current[3] == start:
                    held[identity] = fd
                    with contextlib.suppress(ProcessLookupError, OSError):
                        signal.pidfd_send_signal(fd, signal.SIGSTOP)
                else:
                    os.close(fd)
            running = [pid for pid, (state, _) in found.items() if state not in (b'T', b't', b'Z', b'X')]
            if not running or time.monotonic() >= deadline:
                break
            time.sleep(0.01)
    finally:
        if leader_alive:
            with contextlib.suppress(ProcessLookupError, OSError):
                os.killpg(root_pid, signal.SIGKILL)
        for fd in held.values():
            try:
                with contextlib.suppress(ProcessLookupError, OSError):
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
            finally:
                os.close(fd)
        if leader_alive and fallback_kill is not None:
            with contextlib.suppress(ProcessLookupError, OSError):
                fallback_kill()


def run_dashboard_chromium(case, scenario, *, base_timeout=DASHBOARD_CHROMIUM_BASE_TIMEOUT, command=None):
    from test_browser_ui_layout import chromium_reason
    modules, reason = chromium_reason()
    if modules is None:
        case.skipTest(reason)
    timeout, load_1m, cpus = scale_browser_timeout(base_timeout)
    cmd = ['node', 'tests/ui/dashboard.mjs', scenario] if command is None else list(command)
    tree_token = uuid.uuid4().hex
    started = time.monotonic()
    with subprocess.Popen(
        subreaper_command(cmd), cwd=support.ROOT,
        env=dict(os.environ, MODULES=str(modules), OM_UI_V3_FIXTURE_MODE='test', **{_TREE_ENV_KEY: tree_token}),
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True,
    ) as proc:
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            elapsed = time.monotonic() - started
            kill_browser_process_tree(proc.pid, tree_token, proc.kill, leader_alive=proc.poll() is None)
            try:
                out, err = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                proc.wait()
                out = exc.stdout.decode(errors='replace') if isinstance(exc.stdout, bytes) else (exc.stdout or '')
                err = exc.stderr.decode(errors='replace') if isinstance(exc.stderr, bytes) else (exc.stderr or '')
            detail = (out or '') + (err or '')
            suffix = f'\n{detail}' if detail.strip() else ''
            case.fail(
                f'tests/ui/dashboard.mjs {scenario} timed out after {elapsed:.1f}s '
                f'(deadline {timeout:.1f}s, {format_browser_timeout_context(load_1m, cpus)}){suffix}'
            )
        except BaseException:
            kill_browser_process_tree(proc.pid, tree_token, proc.kill, leader_alive=proc.poll() is None)
            if proc.poll() is None:
                proc.wait()
            raise
    case.assertEqual(proc.returncode, 0, out + err)


class DashboardChromiumTests(unittest.TestCase):
    check = run_dashboard_chromium
    def test_dashboard_keeps_working_for_a_missing_row_link(self):
        self.check('row')

    def test_dashboard_c30_queue_and_holds_on_desk_viewports(self):
        self.check('queue-desk')

    def test_dashboard_c30_queue_and_holds_on_touch_viewports(self):
        self.check('queue-touch')

    def test_dashboard_layout_i8_i11_and_served_face_on_desk_viewports(self):
        self.check('layout-desk')

    def test_dashboard_layout_i8_i11_and_served_face_on_touch_viewports(self):
        self.check('layout-touch')

    def test_dashboard_d40_card_rows_and_show_all(self):
        self.check('card-rows')

    def test_dashboard_waiting_refresh_on_desktop(self):
        self.check('waiting-desk')

    def test_dashboard_waiting_refresh_on_fold_cover(self):
        self.check('waiting-cover')

    def test_dashboard_keeps_private_answers_bound_to_the_current_session(self):
        self.check('lifecycle')

    def test_dashboard_renders_the_board_observation(self):
        self.check('data')

    def test_dashboard_states(self):
        self.check('states')

class BundledAssetsTests(unittest.TestCase):
    def test_dashboard_uses_install_history_and_counts_waits_during_a_partial_work_read(self):
        dashboard = (support.ROOT / 'kit/browser/ui/static/om-dashboard.js').as_uri()
        driver = """
import assert from 'node:assert/strict';
import './tests/ui/page-deployment.mjs';
const { buildDashboardModel } = await import(process.argv[2]);
const now = Date.parse('2026-12-03T16:00:00+08:00');
const board = {
  work: [], agents: [],
  build: [{
    gaps: ['Pod: read incomplete'],
    shipped_14d: [{ date: '2026-12-03', dev: 24, edge: 23 }],
    needs_you: { coverage: 'complete', cards: [
      { kind: 'question', title: 'Review job', opened_at: now / 1000 - 600, expires_at: now / 1000 + 600 },
    ] },
  }],
};
const model = buildDashboardModel({ board }, null, now);
assert.equal(model.kpis.shippedToday.total, 24);
assert.equal(model.kpis.shippedToday.total14, 24);
assert.equal(model.shipped.days.at(-1).dev, 24);
assert.equal(model.kpis.needsYou.total, 1);
assert.equal(model.inbox.cards[0]?.href, '/steps');
assert.equal(model.inbox.emptyUncertain, false);
const empty = { ...board, build: board.build.map(build => ({
  ...build, needs_you: { ...build.needs_you, cards: [] },
})) };
assert.equal(buildDashboardModel({ board: empty }, null, now).inbox.emptyUncertain, true);
const stale = buildDashboardModel({ board, snapshot: 'stale' }, null, now);
assert.equal(stale.inbox.cards.length, 0);
"""
        result = subprocess.run(['node', '--input-type=module', '-', dashboard],
                                cwd=support.ROOT, input=driver, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_phone_device_names_follow_the_document_route(self):
        routes = (support.ROOT / 'kit/browser/ui/static/routes.js').as_uri()
        driver = """
import assert from 'node:assert/strict';
const {phoneDevice} = await import(process.argv[2]);
assert.equal(phoneDevice({pathname: '/phone', hash: ''}), null);
assert.equal(phoneDevice({pathname: '/phone/device', hash: ''}), 'phone');
assert.equal(phoneDevice({pathname: '/', hash: '#phone'}), undefined);
assert.equal(phoneDevice({pathname: '/browser', hash: '#phone'}), undefined);
"""
        result = subprocess.run(['node', '--input-type=module', '-', routes],
                                input=driver, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class EndpointTests(unittest.TestCase):
    def test_agents_pool_routability_uses_current_pod_evidence(self):
        from om_quota_handoff import POD_CONFIG_DEFAULT
        from om_work import projection
        from test_om_board import readings

        now = 1796285880
        config = {
            'path': str(POD_CONFIG_DEFAULT), 'status': 'ok', 'preferred': None, 'pinned': None,
            'enabled': ['codex/gpt-6.2-sol/medium', 'claude/claude-opus-5-5/medium',
                        'antigravity/claude-opus-5-5/medium', 'antigravity/gemini-4-neon/high'],
            'paused_agents': ['claude', 'agy-claude'], 'soft_drained_agents': [],
            'paused_meta': {'agy-claude': {'agent': 'agy-claude', 'owner': None, 'reason': 'private fixture',
                                          'until': om_board._iso(now + 10), 'ttl': 10}},
        }
        source = readings()
        source.pool_config = Mock(return_value=config)
        evidence = status.generate(source, now=now)['board']['pool_routability']
        source.pool_config.assert_called_once_with()
        build = {'snapshot_at': now, 'stale': False}

        def read(at, **flags):
            with patch.object(om_board, '_cached', return_value=({'pool_routability': evidence}, now)):
                admin = types.SimpleNamespace(store=types.SimpleNamespace(root=None))
                return om_board.tab_page(admin, lambda: at, 'agents', **flags).get('pool_routability')

        data = read(now)
        self.assertEqual({pool: row['state'] for pool, row in data['pools'].items()}, {
            'claude-max': 'held', 'codex': 'routable', 'agy-gemini': 'routable', 'agy-claude': 'held',
        })
        self.assertNotIn('private fixture', json.dumps(data))
        self.assertNotIn('agy-claude', read(now + 10)['pools'])
        self.assertIsNone(read(now + status.MAX_AGE))
        self.assertIsNone(read(now, native_halted=True))
        self.assertEqual(status._pool_routability(config, now + 10)['pools']['agy-claude']['state'], 'routable')
        self.assertIsNone(status._pool_routability(dict(config, status='invalid'), now))
        self.assertIsNone(status._pool_routability(dict(config, paused_meta={'agy-claude': {}}), now))
        pinned = status._pool_routability(dict(config, pinned=config['enabled'][0]), now)['pools']
        self.assertNotIn('agy-gemini', pinned)
        drained = status._pool_routability(dict(config, soft_drained_agents=['antigravity']), now)['pools']
        self.assertEqual(drained['agy-gemini']['state'], 'held')
        self.assertEqual(drained['agy-claude']['state'], 'held')

        with tempfile.TemporaryDirectory() as tmp:
            published = pathlib.Path(tmp) / 'om.json'
            published.write_text(json.dumps({
                'schema': projection.SCHEMA, 'generated_at': now,
                'tabs': {'agents': {'build': build, 'pool_routability': data}},
            }))
            fresh = projection.read_published(published, now=now)
            expired = projection.read_published(published, now=now + 10)
            stale = projection.read_published(published, now=now + status.MAX_AGE)
        self.assertEqual(fresh['tabs']['agents']['pool_routability'], data)
        self.assertNotIn('agy-claude', expired['tabs']['agents']['pool_routability']['pools'])
        self.assertNotEqual(fresh['etag'], expired['etag'])
        self.assertNotIn('pool_routability', stale['tabs']['agents'])

    def test_scoped_agents_includes_the_issue_named_by_the_agent_location(self):
        agent = {'node': 'participant', 'where': 'Named follow-up (#88)', 'project': 'fixture'}
        row = {'id': 'fixture#88', 'item': 'Issue title', 'stage': 'backlog', 'url': 'https://github.com/example/fixture/issues/88'}
        build = {'snapshot_at': 1000.1, 'stale': False}
        page = {'agents': [agent], 'work': [row, {'id': 'unrelated'}], 'build': [build]}
        with patch.object(om_board, '_agents_page', return_value=page):
            self.assertEqual(om_board.tab_page(None, lambda: 1000.2, 'agents'),
                             {'agents': [agent], 'work': [{'id': 'fixture#88', 'item': 'Issue title'}],
                              'build': dict(build, complete_tree=True, board_at=1000.1)})


class FacadeTests(unittest.IsolatedAsyncioTestCase):
    async def test_facade_sends_only_fixed_read_request(self):
        from om_owner_requests import SOCKET
        ctl = types.SimpleNamespace(config=types.SimpleNamespace(downloads=pathlib.Path('/unused')), broker=None)
        with patch('om_telegram_relay.exchange', return_value={'ok': True, 'text': 'cached'}) as exchange:
            reply = await UiFacade(ctl).om_status()
        self.assertEqual(reply['text'], 'cached')
        exchange.assert_called_once_with(SOCKET, {'v': 1, 'op': 'work.status'})


class AnswersRouteTests(ui.Harness):
    target = '/api/om?view=answers'
    empty = {'answers': [], 'coverage': 'complete', 'omitted_answers': 0}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.board = {'work': [], 'releases': [], 'agents': [], 'steps': [], 'build': [{'stale': False}]}
        self.tab = {'build': {'stale': False}}
        self.facade.om_board = AsyncMock(return_value=self.board)
        self.facade.om_now = AsyncMock(return_value=self.board)
        self.facade.om_tab = AsyncMock(return_value=self.tab)
        self.facade.om_status = AsyncMock(return_value={'text': 'Workboard fixture'})
        self.facade.om_answers = AsyncMock(return_value=self.empty)
        self.cookie, self.csrf = await self.session()

    def publish(self, *, age=0, **fields):
        from om_work import projection

        projection._atomic_publish(ui.server.OM_PROJECTION_PATH, {
            'schema': projection.SCHEMA, 'generated_at': time.time() - age,
            'board': self.board, 'now': self.board, 'tabs': {'agents': self.tab}, 'text': 'Published fixture', **fields,
        })

    async def read_answers(self, *, headers=()):
        code, headers, body = await self.call('GET', self.target, cookie=self.cookie, csrf=self.csrf, headers=headers)
        self.assertEqual(headers['cache-control'], ['private, no-store'])
        self.assertEqual(headers['content-type'], ['application/json'])
        self.assertEqual(headers['cross-origin-resource-policy'], ['same-origin'])
        self.assertIn('content-security-policy', headers)
        for name in ('etag', 'last-modified', 'content-encoding'):
            self.assertNotIn(name, headers)
        return code, json.loads(body)

    async def test_answers_require_normal_auth_and_an_exact_bodyless_get(self):
        auth = {'cookie': self.cookie, 'csrf': self.csrf}
        for method, options, expected in (
            ('GET', {'login': None}, 403), ('GET', {'cookie': None}, 403), ('GET', {'csrf': 'bad'}, 403),
            ('GET', {'headers': [('Sec-Fetch-Site', 'cross-site')]}, 403),
            ('GET', {'origin': 'https://wrong.test'}, 403), ('GET', {'body': b'ignored'}, 400),
            ('GET', {'headers': [('Transfer-Encoding', 'chunked')], 'body': b'0\r\n\r\n', 'length': False}, 400),
            ('POST', {'origin': ui.ORIGIN}, 405),
        ):
            with self.subTest(method=method, options=options):
                code, _, body = await self.call(method, self.target, **(auth | options))
                self.assertEqual(code, expected)
                self.assertNotIn(b'answers', body)
        for target in (self.target + '&fresh=1', self.target + '&view=answers', '/api/om?view=%61nswers'):
            code, _, body = await self.call('GET', target, **auth)
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body), {'ok': True, 'board': self.board, 'text': 'Workboard fixture'})
        self.facade.om_answers.assert_not_awaited()

    async def test_first_stored_answer_is_live_and_absent_from_ordinary_reads_and_html(self):
        from om_owner_requests import SOCKET
        from test_om_board import OwnerAnswersSocketTests

        records = OwnerAnswersSocketTests()
        records.setUp()
        self.addCleanup(records.doCleanups)
        ctl = types.SimpleNamespace(config=types.SimpleNamespace(downloads=self.downloads), broker=None)
        self.facade.om_answers = UiFacade(ctl).om_answers
        self.publish()
        snapshot_bytes = ui.server.OM_PROJECTION_PATH.read_bytes()
        words = 'First private answer fixture\n  <draft> 看\tsecond line'
        exact_request = {'v': 1, 'op': 'board.read', 'part': 'answers'}

        with patch('om_telegram_relay.exchange', side_effect=lambda _, request: records.call(request)) as exchange:
            self.assertEqual(await self.read_answers(), (200, {
                'ok': True, 'state': 'complete', 'snapshot': 'fresh', 'answers': self.empty,
            }))
            records.record(words)
            expected = records.call(exact_request)['answers']
            self.assertEqual([row['answer'] for row in expected['answers']], [words])
            for validator in ('*', '"answers-fixture"'):
                code, doc = await self.read_answers(headers=[('If-None-Match', validator), ('Accept-Encoding', 'gzip, br')])
                self.assertEqual((code, doc), (200, {
                    'ok': True, 'state': 'complete', 'snapshot': 'fresh', 'answers': expected,
                }))

            for mode in ('published', 'cold'):
                if mode == 'cold':
                    ui.server.OM_PROJECTION_PATH.unlink()
                for target, field in (('/api/om', 'board'), ('/api/om?view=board', 'board'),
                                      ('/api/om?view=now', 'board'), ('/api/om?view=agents', 'tab'),
                                      ('/', None), ('/releases', None), ('/steps', None)):
                    with self.subTest(mode=mode, target=target):
                        code, _, body = await self.call('GET', target, cookie=self.cookie, csrf=self.csrf)
                        self.assertEqual(code, 200)
                        self.assertNotIn(b'First private answer fixture', body)
                        if field:
                            self.assertIn(field, json.loads(body))
                            self.assertNotIn('answers', json.loads(body))
                if mode == 'published':
                    self.assertEqual(ui.server.OM_PROJECTION_PATH.read_bytes(), snapshot_bytes)
            for snapshot in ('unavailable', 'stale'):
                if snapshot == 'stale':
                    self.publish(age=361)
                self.assertEqual(await self.read_answers(), (200, {
                    'ok': True, 'state': 'partial', 'snapshot': snapshot, 'answers': expected,
                }))
            self.assertEqual([call.args for call in exchange.call_args_list], [(SOCKET, exact_request)] * 5)
        self.assertNotIn('First private answer fixture', '\n'.join(self.log.lines))

    async def test_answers_recheck_the_admitted_session_after_facade_read(self):
        from test_om_board import OwnerAnswersSocketTests

        records = OwnerAnswersSocketTests()
        records.setUp()
        self.addCleanup(records.doCleanups)
        words = 'Private words from a revoked request'
        records.record(words)
        ctl = types.SimpleNamespace(config=types.SimpleNamespace(downloads=self.downloads), broker=None)
        read = UiFacade(ctl).om_answers
        other_cookie, other_csrf = await self.session()
        loaded, continue_read = asyncio.Event(), asyncio.Event()
        admitted = None
        api = ui.server.App._om_answers

        async def capture(app, request, writer, settings):
            nonlocal admitted
            admitted = app.sessions, request.ui_session
            return await api(app, request, writer, settings)

        async def pause():
            result = await read()
            if not loaded.is_set():
                self.assertEqual(result['answers'][0]['answer'], words)
                loaded.set()
                await continue_read.wait()
            return result

        self.facade.om_answers = pause
        with patch('om_telegram_relay.exchange', side_effect=lambda _, request: records.call(request)), \
                patch.object(ui.server.App, '_om_answers', capture):
            pending = asyncio.create_task(self.call('GET', self.target, cookie=self.cookie, csrf=self.csrf))
            try:
                await asyncio.wait_for(loaded.wait(), 5)
                sessions, session = admitted
                self.assertIsInstance(sessions, ui.web.Sessions)
                self.assertIsNone(sessions.socket_end_reason(session))
                self.assertTrue(sessions._replace({key: value for key, value in sessions.by_digest.items()
                                                   if value is not session}))
                self.assertEqual(sessions.socket_end_reason(session), 'session revoked')
            finally:
                continue_read.set()
            code, _, body = await pending
            self.assertEqual(code, 403)
            self.assertNotIn(words.encode(), body)
            self.assertNotIn(b'card_proof', body)
            code, _, body = await self.call('GET', self.target, cookie=other_cookie, csrf=other_csrf)
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)['answers']['answers'][0]['answer'], words)
        self.assertNotIn(words, '\n'.join(self.log.lines))

    async def test_stale_or_missing_snapshot_keeps_an_explicit_partial_state(self):
        for snapshot, fields in (('unavailable', None), ('unavailable', {'board': None}),
                                 ('stale', {'age': 361}), ('stale', {'stale': True}), ('fresh', {})):
            with self.subTest(snapshot=snapshot, fields=fields):
                if fields is not None:
                    self.publish(**fields)
                self.assertEqual(await self.read_answers(), (200, {
                    'ok': True, 'state': 'complete' if snapshot == 'fresh' else 'partial',
                    'snapshot': snapshot, 'answers': self.empty,
                }))
        row = {'title': None, 'answer': 'Whole\n  fixture', 'answered_at': 1_795_764_600,
               'state': 'unknown', 'delivery_status': 'unknown', 'overdue': True}
        for coverage, omitted in (('complete', 3), ('partial', 0)):
            answers = {'answers': [row], 'coverage': coverage, 'omitted_answers': omitted}
            self.facade.om_answers.return_value = answers
            self.assertEqual(await self.read_answers(), (200, {
                'ok': True, 'state': 'partial', 'snapshot': 'fresh', 'answers': answers,
            }))

    async def test_answers_have_structured_unavailable_states_and_no_error_text(self):
        ctl = types.SimpleNamespace(config=types.SimpleNamespace(downloads=self.downloads), broker=None)
        self.facade.om_answers = UiFacade(ctl).om_answers
        self.publish(age=361)
        unavailable = {'answers': [], 'coverage': 'unavailable', 'omitted_answers': 0}
        cases = [(OSError('Private fixture in socket error'), 503, 'socket'),
                 ({'ok': True, 'answers': dict(unavailable, reason='busy')}, 200, 'busy')]
        for result, code, reason in cases:
            with self.subTest(reason=reason), patch('om_telegram_relay.exchange', side_effect=[result]):
                self.assertEqual(await self.read_answers(headers=[('If-None-Match', '*')]), (code, {
                    'ok': code == 200, 'state': 'unavailable', 'snapshot': 'stale',
                    'answers': dict(unavailable, reason=reason),
                }))
        self.assertNotIn('Private fixture in socket error', '\n'.join(self.log.lines))


class PageTests(ui.Harness):
    async def test_published_om_never_revalidates_after_exact_expiry(self):
        from om_work import projection

        cookie, csrf = await self.session()
        generated = 1_795_764_600.0
        release = {'version': '5.0.2', 'dev': 'now', 'edge': 'now'}
        release_build = {'stale': False, 'release_rows': [release], 'release_catalog_revision': 'a' * 64}
        usage = {'providers': [{'provider': 'claude', 'used_percent': 42}]}
        board = {'build': [dict(release_build, usage=usage)]}
        projection._atomic_publish(ui.server.OM_PROJECTION_PATH, {
            'schema': projection.SCHEMA, 'generated_at': generated, 'max_age_s': 66.9,
            'text': 'OS status snapshot', 'board': board, 'now': board,
            'tabs': {'usage': {'build': {'stale': False, 'usage': usage}}, 'agents': {'build': {'stale': True}}},
        })

        with patch.object(projection, 'time', types.SimpleNamespace(time=lambda: wall_time)):
            for view in ('board', 'now', 'usage', 'status'):
                target = '/api/om' if view == 'status' else f'/api/om?view={view}'
                for coding in ('identity', 'gzip'):
                    with self.subTest(view=view, coding=coding):
                        encoding = [('Accept-Encoding', coding)]
                        zipped = coding == 'gzip' and view != 'status'

                        def expected(stale):
                            age = {'stale': stale, 'age_s': 66.9}
                            rows = [{'version': release['version'], 'dev': None}] if stale else [release]
                            build = dict(release_build, release_rows=rows, **age)
                            if view == 'usage':
                                return {'ok': True, 'tab': {'build': dict(age, usage=None if stale else usage)}}
                            if not stale:
                                build['usage'] = usage
                            doc = {'ok': True, 'board': {'build': [build]}}
                            if view == 'status':
                                doc['text'] = 'OS status snapshot'
                            return doc

                        async def read(tag=None):
                            headers = encoding + ([('If-None-Match', tag)] if tag is not None else [])
                            return await self.call('GET', target, cookie=cookie, csrf=csrf, headers=headers)

                        wall_time = generated + 66.89
                        code, headers, body = await read()
                        self.assertEqual(code, 200)
                        self.assertEqual(headers.get('content-encoding'), ['gzip'] if zipped else None)
                        self.assertEqual(json.loads(gzip.decompress(body) if zipped else body), expected(False))
                        fresh_tag, = headers['etag']
                        code, headers, body = await read(fresh_tag)
                        self.assertEqual((code, headers['etag'], body), (304, [fresh_tag], b''))
                        self.assertEqual(headers['cache-control'], ['no-store'])
                        self.assertEqual(headers.get('vary'), None if view == 'status' else ['Accept-Encoding'])

                        # Both sides display 66.9 seconds. Only the exact age decides expiry.
                        wall_time = generated + 66.91
                        code, headers, body = await read(fresh_tag)
                        self.assertEqual(code, 200)
                        self.assertEqual(headers.get('content-encoding'), ['gzip'] if zipped else None)
                        self.assertEqual(json.loads(gzip.decompress(body) if zipped else body), expected(True))
                        expired_tag, = headers['etag']
                        self.assertNotEqual(expired_tag, fresh_tag)
                        code, headers, repeated = await read(expired_tag)
                        self.assertEqual((code, headers['etag'], repeated), (200, [expired_tag], body))

    async def test_published_om_gzip_validator_reuses_checks_only_for_fresh_matching_bytes(self):
        from om_work import projection

        cookie, csrf = await self.session()
        generated = 1_795_764_600.0
        board = {'build': [{'stale': True}]}
        projection._atomic_publish(ui.server.OM_PROJECTION_PATH, {
            'schema': projection.SCHEMA, 'generated_at': generated, 'max_age_s': 66.9,
            'board': board, 'now': board,
        })

        async def read(view='board', tag=None):
            headers = [('Accept-Encoding', 'gzip')]
            if tag is not None:
                headers.append(('If-None-Match', tag))
            return await self.call('GET', f'/api/om?view={view}', cookie=cookie, csrf=csrf, headers=headers)

        wall_time = generated + 66.89
        with (patch.object(projection, 'time', types.SimpleNamespace(time=lambda: wall_time)),
              patch.object(ui.server, 'om_display_gzip_safe', wraps=ui.server.om_display_gzip_safe) as scan,
              patch.object(gzip, 'compress', wraps=gzip.compress) as compress):
            code, headers, zipped = await read()
            self.assertEqual(code, 200)
            tag = f'"board-{hashlib.sha256(zipped).hexdigest()[:32]}"'
            self.assertEqual(headers['etag'], [tag])
            self.assertEqual(json.loads(gzip.decompress(zipped)), {
                'ok': True, 'board': {'build': [{'stale': True, 'age_s': 66.9}]},
            })
            for _ in range(2):
                code, headers, body = await read(tag=tag)
                self.assertEqual((code, body), (304, b''))
                self.assertEqual(headers['etag'], [tag])
                self.assertEqual(headers['content-encoding'], ['gzip'])
                self.assertEqual(headers['vary'], ['Accept-Encoding'])
                self.assertEqual(headers['cache-control'], ['no-store'])
                self.assertNotIn('content-length', headers)
            self.assertEqual((scan.call_count, compress.call_count), (1, 1))

            # Matching source bytes still require the correct view and a conditional request.
            code, headers, body = await read(view='now', tag=tag)
            self.assertEqual((code, body), (200, zipped))
            self.assertNotEqual(headers['etag'], [tag])
            code, headers, body = await read()
            self.assertEqual((code, headers['etag'], body), (200, [tag], zipped))
            self.assertEqual((scan.call_count, compress.call_count), (3, 3))

            # The source was already stale, so the expiry bit is the only change.
            wall_time = generated + 66.91
            code, headers, body = await read(tag=tag)
            self.assertEqual((code, headers['etag'], body), (200, [tag], zipped))
            self.assertEqual((scan.call_count, compress.call_count), (4, 4))

    async def test_published_om_validator_follows_view_coding_age_and_usage(self):
        from om_work import projection

        cookie, csrf = await self.session()
        generated = 1_795_764_600.0
        target = '/api/om?view=board'
        usage = {'providers': [{'used_percent': 12, 'fresh_until': projection.iso(generated + 10)}]}
        board = {'work': [], 'build': [{'stale': False, 'usage': usage}]}
        payload = {'schema': projection.SCHEMA, 'generated_at': generated, 'board': board, 'now': board}
        path = ui.server.OM_PROJECTION_PATH
        projection._atomic_publish(path, payload)

        async def read(url=target, *, coding='gzip', tag=None, body=b'', token=csrf):
            headers = [('Accept-Encoding', coding)]
            if tag is not None:
                headers.append(('If-None-Match', tag))
            return await self.call('GET', url, cookie=cookie, csrf=token, headers=headers, body=body)

        wall_time = generated + 9.99
        with patch.object(projection, 'time', types.SimpleNamespace(time=lambda: wall_time)):
            code, headers, zipped = await read()
            self.assertEqual((code, headers['content-encoding']), (200, ['gzip']))
            zipped_tag, = headers['etag']
            code, headers, plain = await read(coding='gzip;q=0', tag=zipped_tag)
            self.assertEqual((code, plain), (200, gzip.decompress(zipped)))
            self.assertNotIn('content-encoding', headers)
            plain_tag, = headers['etag']
            self.assertNotEqual(plain_tag, zipped_tag)
            code, headers, again = await read(tag=plain_tag)
            self.assertEqual((code, headers['etag'], again), (200, [zipped_tag], zipped))
            for url, body in ((target + '&extra=1', b''), (target, b'fixture')):
                code, headers, raw = await read(url, tag=zipped_tag, body=body)
                self.assertEqual((code, headers['etag'], raw), (200, [plain_tag], plain))
                self.assertNotIn('content-encoding', headers)
            code, headers, raw = await read('/api/om?view=now', tag=zipped_tag)
            self.assertEqual((code, gzip.decompress(raw)), (200, plain))
            self.assertNotEqual(headers['etag'], [zipped_tag])
            code, _, _ = await read(tag=zipped_tag, token='wrong')
            self.assertEqual(code, 403)

            # First cross the Usage deadline at the same displayed age, then change only age.
            for delta, age in ((10.01, 10.0), (10.06, 10.1)):
                wall_time = generated + delta
                code, headers, raw = await read(tag=zipped_tag)
                self.assertEqual(code, 200)
                build, = json.loads(gzip.decompress(raw))['board']['build']
                self.assertEqual(build, {'stale': False, 'age_s': age, 'usage': {
                    'providers': [dict(usage['providers'][0], used_percent=None)],
                }})
                self.assertNotEqual(headers['etag'], [zipped_tag])
                zipped_tag, = headers['etag']

            projection._atomic_publish(path, {**payload, 'board': dict(board, work=[{'nonce': 'fixture-private'}])})
            code, headers, _ = await read(tag=zipped_tag)
            self.assertEqual(code, 200)
            self.assertNotIn('content-encoding', headers)
            code, _, raw = await read(tag=headers['etag'][0])
            self.assertEqual((code, raw), (304, b''))

    async def test_agents_tab_reuses_owner_session_and_gzip_boundary(self):
        cookie, csrf = await self.session()
        tab = {'agents': [], 'work': [], 'build': {'stale': False}}
        self.facade.om_tab = AsyncMock(return_value=tab)
        target = '/api/om?view=agents'
        accept = [('Accept-Encoding', 'gzip')]
        status, headers, _ = await self.call('GET', target, cookie=cookie, csrf='wrong', headers=accept)
        self.assertEqual(status, 403)
        self.assertNotIn('content-encoding', headers)
        self.facade.om_tab.assert_not_called()
        status, headers, body = await self.call('GET', target, cookie=cookie, csrf=csrf, headers=accept)
        self.assertEqual(status, 200)
        self.assertEqual(headers['content-encoding'], ['gzip'])
        self.assertEqual(json.loads(gzip.decompress(body))['tab'], tab)
        self.facade.om_tab.assert_awaited_once_with('agents')

    async def test_now_route_reuses_auth_and_compression_boundary(self):
        cookie, csrf = await self.session()
        self.facade.om_now = AsyncMock(return_value={'work': [], 'agents': [], 'steps': [], 'releases': [], 'build': []})
        accept = [('Accept-Encoding', 'gzip')]
        target = '/api/om?view=now'
        status, headers, _ = await self.call('GET', target, cookie=cookie, csrf='bad', headers=accept)
        self.assertEqual(status, 403)
        self.assertNotIn('content-encoding', headers)
        self.facade.om_now.assert_not_called()
        status, headers, body = await self.call('GET', target, cookie=cookie, csrf=csrf, headers=accept)
        self.assertEqual(status, 200)
        self.assertEqual(headers['content-encoding'], ['gzip'])
        self.assertEqual(json.loads(gzip.decompress(body))['board'], self.facade.om_now.return_value)
        self.facade.om_now.assert_awaited_once_with()

    async def test_now_asset_encodings_decode_to_identical_bytes(self):
        assets = ui.server.Assets()
        for file in ('app/om-page-agents.js', 'app/om-dashboard.js', 'app/om-ui.css'):
            with self.subTest(file=file):
                self.assertIn(file, assets.gzipped)
                path = assets.prefix + file
                _, headers, identity = await self.call('GET', path, headers=[('Accept-Encoding', 'gzip;q=0')])
                self.assertNotIn('content-encoding', headers)
                _, headers, zipped = await self.call('GET', path, headers=[('Accept-Encoding', 'gzip')])
                self.assertEqual(headers['content-encoding'], ['gzip'])
                self.assertEqual(headers['vary'], ['Accept-Encoding'])
                self.assertEqual(gzip.decompress(zipped), identity)

    async def test_board_only_gzip_covers_fixed_requests_with_display_metadata(self):
        cookie, csrf = await self.session()
        target = '/api/om?view=board'
        accept = [('Accept-Encoding', 'gzip'), ('X-Test-Input', 'REFLECT-ME')]
        fixture = {'work': [], 'releases': [], 'agents': [], 'steps': [], 'build': [{'needs_you': {
            'cards': [{'kind': 'question', 'title': 'Review the plan', 'work_id': None}],
            'telegram_url': 'https://t.me/CeFixtureBot'}}]}
        self.facade.om_board = AsyncMock(return_value=fixture)
        _, _, plain = await self.call('GET', target, cookie=cookie, csrf=csrf)
        for url in (target, target + '&fresh=1'):
            status, headers, zipped = await self.call('GET', url, cookie=cookie, csrf=csrf, headers=accept)
            self.assertEqual(status, 200)
            self.assertEqual(headers['content-encoding'], ['gzip'])
            self.assertEqual(headers['cache-control'], ['no-store'])
            self.assertEqual(headers['vary'], ['Accept-Encoding'])
            self.assertEqual(gzip.decompress(zipped), plain)
            self.assertNotIn(b'REFLECT-ME', plain)
            self.assertNotIn(csrf.encode(), plain)

        for url, payload in ((target + '&q=REFLECT-ME', b''), (target, b'REFLECT-ME')):
            status, headers, raw = await self.call('GET', url, cookie=cookie, csrf=csrf, headers=accept, body=payload)
            self.assertEqual((status, raw), (200, plain))
            self.assertNotIn('content-encoding', headers)
        denied, headers, _ = await self.call('GET', target, cookie=cookie, csrf='bad', headers=accept)
        self.assertEqual(denied, 403)
        self.assertNotIn('content-encoding', headers)

        assignment = 'PASSWORD = ' + '"Fixture_123!"'
        for field in ({'nonce': 'FIXTURE-CARD-NONCE'}, {'url': 'https://t.me/CeFixtureBot?start=fixture'},
                      {'title': assignment}, {'title': assignment.replace('"', '&quot;')}):
            self.facade.om_board.return_value = {**fixture, 'work': [field]}
            status, headers, _ = await self.call('GET', target, cookie=cookie, csrf=csrf, headers=accept)
            self.assertEqual(status, 200)
            self.assertNotIn('content-encoding', headers)

    async def test_telegram_navigation_without_user_metadata_opens_the_workboard_directly(self):
        navigation = [('Sec-Fetch-Site', 'cross-site'), ('Sec-Fetch-Mode', 'navigate'),
                      ('Sec-Fetch-Dest', 'document')]
        status, headers, body = await self.call('GET', '/agents', headers=navigation)
        self.assertEqual(status, 200)
        self.assertIn(b'data-om-mount="agents-page"', body)
        self.assertNotIn(b'<meta http-equiv="refresh"', body)
        cookie = headers['set-cookie'][0].split(';')[0]
        self.assertIn('SameSite=Lax', headers['set-cookie'][0])
        csrf = re.search(rb'name="om-csrf" content="([^"]+)"', body)[1]
        status, headers, body = await self.call('GET', '/agents', headers=navigation, cookie=cookie)
        self.assertEqual(status, 200)
        self.assertNotIn('set-cookie', headers)
        self.assertIn(csrf, body)
        for mode, dest in (('navigate', 'iframe'), ('no-cors', 'image'), ('cors', 'empty')):
            with self.subTest(mode=mode, dest=dest):
                denied = [('Sec-Fetch-Site', 'cross-site'), ('Sec-Fetch-Mode', mode), ('Sec-Fetch-Dest', dest)]
                status, headers, _ = await self.call('GET', '/agents', headers=denied, cookie=cookie)
                self.assertEqual(status, 403)
                self.assertNotIn('set-cookie', headers)

    async def test_page_api_reuses_login_session_csrf_and_returns_cached_text(self):
        self.facade.om_status = AsyncMock(return_value={'ok': True, 'text': 'generated time\n<script>literal</script>'})
        self.assertEqual((await self.call('GET', '/agents', login='intruder@example.com'))[0], 403)
        code, headers, body = await self.call('GET', '/agents')
        self.assertEqual(code, 200)
        self.assertIn(b'data-om-mount="agents-page"', body)
        self.assertIn(b'om-page-agents.js', body)
        self.assertIn("default-src 'self'", headers['content-security-policy'][0])
        cookie, csrf = await self.session()
        self.assertEqual((await self.api('GET', '/api/om', cookie=cookie, csrf='bad'))[0], 403)
        code, headers, doc = await self.api('GET', '/api/om', cookie=cookie, csrf=csrf)
        self.assertEqual(code, 200)
        self.assertEqual(doc['text'], 'generated time\n<script>literal</script>')
        self.assertEqual(headers['cache-control'], ['no-store'])
        self.facade.om_status.assert_awaited_once()


class TypedPartsUiTests(unittest.TestCase):
    """#784 (D47): Steps page and Needs you cards render instruction, command and prompt parts by kind."""

    def test_steps_and_needs_you_cards_draw_typed_parts_by_kind_in_node(self):
        static = (support.ROOT / 'kit/browser/ui/static').resolve()
        driver = f"""
import assert from 'node:assert/strict';
import {{pathToFileURL}} from 'node:url';
const base = {json.dumps(str(static))};
import {json.dumps((support.ROOT / "tests/ui/page-deployment.mjs").as_uri())};
const {{validateTypedParts, validateOwnerCards}} = await import(pathToFileURL(base + '/om-work-read.js'));
const {{typedWordOf}} = await import(pathToFileURL(base + '/om-work-pages.js'));

const at = '2026-11-19T09:20:00Z';
const nowMs = Date.parse(at);
const nowSec = Math.floor(nowMs / 1000);
const parts = [
    {{kind: 'instruction', text: 'Approve the card on Telegram first.'}},
    {{kind: 'command', where: 'on dev, in your own SSH shell', text: 'sudo systemctl reboot'}},
    {{kind: 'prompt', to: 'Director tab', text: 'Verify dev is back online.'}},
    {{kind: 'instruction', text: 'Then type DRAINED'}},
];

// om-work-read.validateOwnerCards preserves valid typed parts and rejects malformed parts
const rawNeeds = {{
    coverage: 'complete', omitted_cards: 0, telegram_url: 'https://t.me/CeFixtureBot',
    cards: [{{kind: 'question', title: 'Proceed with rollout?', opened_at: nowSec - 60, expires_at: null,
        options: ['Go', 'Wait'], parts}},
        {{kind: 'question', title: 'Unconfirmed rollout card', opened_at: nowSec - 90, expires_at: null,
            not_delivered: true}}],
}};
const sharedCards = validateOwnerCards(rawNeeds, true, nowSec, new Set());
assert.equal(sharedCards.cards.length, 1);
assert.deepEqual(sharedCards.cards[0].parts, parts);
assert.deepEqual(sharedCards.failed.map(card => card.title), ['Unconfirmed rollout card']);

assert.equal(typedWordOf(parts[3]), 'DRAINED');
assert.equal(typedWordOf(parts[0]), '');
assert.equal(validateTypedParts(parts).length, 4);

const badCards = validateOwnerCards({{
    coverage: 'complete', omitted_cards: 0,
    cards: [{{kind: 'question', title: 'Bad part card', opened_at: nowSec - 60, expires_at: null,
        parts: [{{kind: 'command', text: 'missing where'}}]}}],
}}, true, nowSec, new Set());
assert.equal(badCards.complete, false);
assert.equal(badCards.cards.length, 0);

// Validator refuses explicit empty parts and extra part keys
for (const bad of [null, [], [{{kind: 'instruction', text: 'Hi', extra: 'x'}}]]) {{
    assert.equal(validateTypedParts(bad), null);
    const rejected = validateOwnerCards({{
        coverage: 'complete', omitted_cards: 0,
        cards: [{{kind: 'question', title: 'Bad part card', opened_at: nowSec - 60, expires_at: null, parts: bad}}],
    }}, true, nowSec, new Set());
    assert.equal(rejected.complete, false);
    assert.equal(rejected.cards.length, 0);
}}
"""
        result = subprocess.run(['node', '--input-type=module', '-'],
                                input=driver, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a5_2_ui_boundary_validates_exact_full_and_compact_step_shapes_and_rejects_mixed_legacy(self):
        import os
        import om_admin_store as st
        from om_work import board as om_board, parts as step_parts
        from test_om_board import Fixture as BoardFixture

        # Generate real server-emitted full and compact step shapes through om_work.board.
        at_ts = 1_763_544_000.0
        at_iso = om_board._iso(at_ts)
        emitted_parts = [
            {'kind': 'instruction', 'text': '确认 Telegram 卡片。'},
            {'kind': 'command', 'where': '在 dev 上运行', 'text': 'git status --short'},
            {'kind': 'prompt', 'to': 'Director tab', 'text': 'Check status.'},
        ]
        stored_open = {
            'id': 'ok-1', 'title': 'Valid step', 'why': 'Why.', 'parts': emitted_parts,
            'expect': '', 'from': 'Director', 'by': 'Director',
            'created': at_iso, 'status': 'open', 'closed': '', 'note': '',
        }
        stored_done = {
            'id': 'ok-done', 'title': 'Done step', 'why': 'Why.', 'parts': [emitted_parts[0]],
            'expect': '', 'from': 'Director', 'by': 'Director',
            'created': at_iso, 'status': 'done', 'closed': at_iso, 'closed_by': 'j3w1', 'note': 'Verified',
        }
        emitted_full = om_board.page({'steps': [stored_open, stored_done],
                                      'build': [{'records_at': at_iso, 'stale': False}]})
        emitted_now = om_board.now_page(emitted_full, at_ts)
        # Unmarked wire-limit fallback: when now_page exceeds REPLY_BYTES it returns the original full page without now_only
        with patch.object(om_board, 'REPLY_BYTES', 1):
            emitted_fallback = om_board.now_page(emitted_full, at_ts)
        self.assertNotIn('now_only', emitted_fallback['build'][0])
        self.assertEqual(emitted_fallback['steps'], emitted_full['steps'])
        odd_blanks = ['\ufeff', ' \ufeff\t', '\u00a0', '\u1680', '\u2003', '\u202f', '\u205f', '\u3000',
                      '\x85', '\u2028', '\u2029']
        for ws in odd_blanks:
            self.assertTrue(step_parts._is_blank(ws), repr(ws))

        # Real board.read Now & full Page responses with year 0099 and upper-bound offset timestamps
        records = BoardFixture()
        records.setUp()
        self.addCleanup(records.doCleanups)
        records.now = at_ts
        records.refresh()
        edge_steps_stored = [
            dict(stored_open, id='edge-0099', created='0099-01-02T03:04:05Z'),
            dict(stored_open, id='edge-9999-off', created='9999-12-31T23:59:59-08:00'),
        ]
        board_path = records.store.root / 'board.json'
        st.write_atomic(board_path, st.canonical({'schema': om_board.SCHEMA, 'steps': edge_steps_stored}))
        os.chmod(board_path, 0o600)
        edge_full_board = records.call({'op': 'board.read', 'part': 'page'})['board']

        static = (support.ROOT / 'kit/browser/ui/static').resolve()
        payload = json.dumps({
            'at': at_iso,
            'fullSteps': emitted_full['steps'],
            'fallbackBoard': emitted_fallback,
            'edgeFullBoard': edge_full_board,
            'oddBlanks': odd_blanks,
        })
        driver = f"""
import assert from 'node:assert/strict';
import {{pathToFileURL}} from 'node:url';
const base = {json.dumps(str(static))};
import {json.dumps((support.ROOT / "tests/ui/page-deployment.mjs").as_uri())};
const {{validateTypedParts, validateOwnerCards}} = await import(pathToFileURL(base + '/om-work-read.js'));
const {{extractBoardWorkState}} = await import(pathToFileURL(base + '/om-work-pages.js'));
const {{at, fullSteps, fallbackBoard, edgeFullBoard, oddBlanks}} = JSON.parse(process.argv[2]);
const nowMs = Date.parse(at);
const nowSec = Math.floor(nowMs / 1000);
const [fullStep, doneStep] = fullSteps;
const droppedStep = {{...doneStep, id: 'ok-dropped', status: 'dropped'}};

const fullBoard = steps => ({{work: [], releases: [], agents: [], steps, build: [{{id: 'build', at, stale: false}}]}});
const stFull = extractBoardWorkState({{board: fullBoard([fullStep, doneStep, droppedStep])}}, null, nowMs);
assert.equal(stFull.openSteps.length, 1);
assert.equal(stFull.settledSteps.length, 2);

const stFallback = extractBoardWorkState({{board: fallbackBoard}}, null, nowMs);
assert.equal(stFallback.openSteps.length, 1);
assert.equal(stFallback.settledSteps.length, 1);

const stEdge = extractBoardWorkState({{board: edgeFullBoard}}, null, nowMs);
assert.equal(stEdge.openSteps.length, 2);

// Malformed open step rows are dropped by extractBoardWorkState
for (const bad of [
    {{...fullStep, parts: []}},
    {{...fullStep, parts: [{{kind: 'command', where: 'on dev', text: 'ls', extra: 1}}]}},
    {{...fullStep, status: 'paused'}},
    {{...fullStep, id: '../bad'}},
]) {{
    const stBad = extractBoardWorkState({{board: fullBoard([bad])}}, null, nowMs);
    assert.equal(stBad.openSteps.length, 0, 'must reject ' + JSON.stringify(bad));
    assert.equal(stBad.settledSteps.length, 0);
}}

// Duplicate IDs keep only the first verified entry
const stDup = extractBoardWorkState({{board: fullBoard([fullStep, {{...fullStep, title: 'Other'}}])}}, null, nowMs);
assert.equal(stDup.openSteps.length, 1);
assert.equal(stDup.openSteps[0].title, fullStep.title);

// Blankness agreement with Python om_work.parts._is_blank across U+FEFF and representative odd whitespace
for (const ws of oddBlanks) {{
    for (const badPart of [
        {{kind: 'instruction', text: ws}},
        {{kind: 'command', where: ws, text: 'git status --short'}},
        {{kind: 'command', where: 'on dev', text: ws}},
        {{kind: 'prompt', to: ws, text: 'Continue.'}},
        {{kind: 'prompt', to: 'Director tab', text: ws}},
    ]) {{
        assert.equal(validateTypedParts([badPart]), null, 'blank part ' + JSON.stringify(badPart));
        const cards = validateOwnerCards({{
            coverage: 'complete', omitted_cards: 0,
            cards: [{{kind: 'question', title: 'Blank part card', opened_at: nowSec - 60, expires_at: null, parts: [badPart]}}],
        }}, true, nowSec, new Set());
        assert.equal(cards.complete, false);
        assert.equal(cards.cards.length, 0);
    }}
}}
"""
        result = subprocess.run(['node', '--input-type=module', '-', payload],
                                input=driver, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_dashboard_pod_waits_rendering_threshold_safety_and_honesty(self):
        import om_pod_reads as pod_reads
        from om_work import board as om_board, status as om_status
        from test_om_board import Fixture as BoardFixture, readings

        at_ts = 1_795_000_000.0
        at_iso = om_board._iso(at_ts)
        records = BoardFixture()
        records.setUp()
        self.addCleanup(records.doCleanups)
        records.now = at_ts

        def raw_obj(objective, repo='j3w1/os', run='run_1234567890ab'):
            return {
                'objective': objective,
                'repository': repo,
                'worktree': f"/home/j3w1/worktrees/{repo.split('/')[-1]}/{objective}",
                'branch': f'orca/{objective}',
                'run': run,
                'pr': None,
                'target': 'main',
                'opened': '2026-11-14T03:00:00Z',
                'unaccepted': [],
            }

        objs = [
            raw_obj('issue-183'),
            raw_obj('issue-205', run='run_2234567890ab'),
            raw_obj('issue-206', run='run_3234567890ab'),
            raw_obj('issue-207', run='run_4234567890ab'),
            raw_obj('task-386-d1', run='run_5234567890ab'),
        ]
        # 1. Valid omitted waits -> real board.read page
        omitted_rows = pod_reads.objectives(0, json.dumps({'schema': pod_reads.SCHEMA, 'objectives': objs}).encode())
        om_status.refresh(records.admin, now=at_ts, read=readings(pod=omitted_rows))
        omitted_board = records.call({'op': 'board.read', 'part': 'page'})['board']

        # 2. Present exact five types + boundary ages (1800s NOT stale, 1801s STALE, future NOT stale) + raw HTML + U+E000
        present_waits = [
            {'objective': 'issue-183', 'type': 'release', 'value': '5.0.234', 'at': int(at_ts) - 1801},
            {'objective': 'issue-205', 'type': 'owner', 'value': '<img/src=x>', 'at': int(at_ts) - 1800},
            {'objective': 'issue-206', 'type': 'designer', 'value': 'v\ue000r1', 'at': int(at_ts) - 3660},
            {'objective': 'issue-207', 'type': 'issue', 'value': 'j3w1/pod#419', 'at': int(at_ts) - 120},
            {'objective': 'task-386-d1', 'type': 'parked', 'value': 'card&"1\'', 'at': int(at_ts) + 15},
        ]
        present_rows = pod_reads.objectives(0, json.dumps({
            'schema': pod_reads.SCHEMA, 'objectives': objs, 'waits': present_waits,
        }).encode())
        om_status.refresh(records.admin, now=at_ts, read=readings(pod=present_rows))
        present_board = records.call({'op': 'board.read', 'part': 'page'})['board']

        # Fit the same snapshot through the owner read socket with room for only some waits.
        waits_size = len(json.dumps(present_board['build'][0]['pod_waits']))
        budget = om_board._wire(present_board) - waits_size // 2
        with patch.object(om_board, 'REPLY_BYTES', budget):
            fitted_board = records.call({'op': 'board.read', 'part': 'page'})['board']
        self.assertLessEqual(om_board._wire(fitted_board), budget)
        self.assertIn(om_board.POD_WAITS_OMITTED_GAP, fitted_board['build'][0]['gaps'])

        # 3. Partial Pod snapshot -> Waits unavailable
        partial_rows = pod_reads.objectives(0, json.dumps({
            'schema': pod_reads.SCHEMA,
            'objectives': [objs[0], {'objective': 'broken-log', 'repository': 'j3w1--theme', 'problem': 'log_damaged'}],
            'waits': [present_waits[0]],
        }).encode())
        om_status.refresh(records.admin, now=at_ts, read=readings(pod=partial_rows))
        partial_board = records.call({'op': 'board.read', 'part': 'page'})['board']

        # 4. Duplicate objective ID across two repos -> Waits unavailable
        dup_rows = pod_reads.objectives(0, json.dumps({
            'schema': pod_reads.SCHEMA,
            'objectives': [objs[0], raw_obj('issue-183', repo='j3w1/theme', run='run_999999999999')],
            'waits': [present_waits[0]],
        }).encode())
        om_status.refresh(records.admin, now=at_ts, read=readings(pod=dup_rows))
        dup_board = records.call({'op': 'board.read', 'part': 'page'})['board']

        static = (support.ROOT / 'kit/browser/ui/static').resolve()
        payload = json.dumps({
            'at': at_iso,
            'nowMs': int(at_ts * 1000),
            'omittedBoard': omitted_board,
            'presentBoard': present_board,
            'fittedBoard': fitted_board,
            'partialBoard': partial_board,
            'dupBoard': dup_board,
        })
        driver = f"""
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import {{pathToFileURL}} from 'node:url';

const base = {json.dumps(str(static))};
globalThis.window = globalThis;
globalThis.location = {{ search: '' }};
globalThis.document = {{
  documentElement: {{}},
  querySelector: s => s === 'meta[name="om-deployment"]' ? {{ content: '{{"timeZone":"Asia/Shanghai"}}' }} : null,
  addEventListener() {{}},
  querySelectorAll() {{ return []; }},
}};
vm.runInThisContext(fs.readFileSync(base + '/om-ui.js', 'utf8'));
const {{buildDashboardModel, renderDashboardMarkup, validatePodWaits}} = await import(pathToFileURL(base + '/om-dashboard.js'));
const {{nowMs, omittedBoard, presentBoard, fittedBoard, partialBoard, dupBoard}} = JSON.parse(process.argv[2]);

const countMatches = (html, re) => (html.match(re) || []).length;

// 1. Valid omitted waits -> 0 waits, no unavailable banner, no stale marks, single panel.
const mOmitted = buildDashboardModel({{board: omittedBoard}}, null, nowMs);
assert.equal(mOmitted.podWaits.status, 'ok');
assert.equal(mOmitted.podWaits.items.length, 0);
const htmlOmitted = renderDashboardMarkup(mOmitted);
assert.equal(countMatches(htmlOmitted, /data-pod-waits-panel/g), 1);
assert.ok(htmlOmitted.includes('No current Pod waits.'));
assert.ok(!htmlOmitted.includes('Waits unavailable'));
assert.equal(countMatches(htmlOmitted, /data-wait-stale="1"/g), 0);

// 2. Present exact five types, 30m threshold (1800s not stale, 1801s stale), safe escaped text, PUA U+E000, single panel.
const mPresent = buildDashboardModel({{board: presentBoard}}, null, nowMs);
assert.equal(mPresent.podWaits.status, 'ok');
assert.equal(mPresent.podWaits.items.length, 5);
const byObj = Object.fromEntries(mPresent.podWaits.items.map(item => [item.objective, item]));
assert.equal(byObj['issue-183'].type, 'release');
assert.equal(byObj['issue-183'].value, '5.0.234');
assert.equal(byObj['issue-183'].stale, true);
assert.equal(byObj['issue-205'].type, 'owner');
assert.equal(byObj['issue-205'].value, '<img/src=x>');
assert.equal(byObj['issue-205'].age, '30m');
assert.equal(byObj['issue-205'].stale, false);
assert.equal(byObj['issue-206'].type, 'designer');
assert.equal(byObj['issue-206'].value, 'v\\ue000r1');
assert.equal(byObj['issue-206'].age, '1h 1m');
assert.equal(byObj['issue-206'].stale, true);
assert.equal(byObj['issue-207'].type, 'issue');
assert.equal(byObj['issue-207'].value, 'j3w1/pod#419');
assert.equal(byObj['issue-207'].age, '2m');
assert.equal(byObj['issue-207'].stale, false);
assert.equal(byObj['task-386-d1'].type, 'parked');
assert.equal(byObj['task-386-d1'].value, 'card&"1\\'');
assert.equal(byObj['task-386-d1'].age, '<1m');
assert.equal(byObj['task-386-d1'].stale, false);

const htmlPresent = renderDashboardMarkup(mPresent);
assert.equal(countMatches(htmlPresent, /data-pod-waits-panel/g), 1);
assert.equal(countMatches(htmlPresent, /data-pod-wait-row/g), 5);
assert.equal(countMatches(htmlPresent, /data-wait-stale="1"/g), 2);
assert.ok(htmlPresent.includes('&lt;img/src=x&gt;'));
assert.ok(!htmlPresent.includes('<img/src=x>'));
assert.ok(htmlPresent.includes('card&amp;&quot;1&#39;'));
assert.ok(htmlPresent.includes('v\\ue000r1'));
assert.ok(htmlPresent.includes('j3w1/pod#419'));

// Exact duplicate item in payload renders once (no duplicate rows).
const dupItemBoard = structuredClone(presentBoard);
dupItemBoard.build[0].pod_waits.items.push(structuredClone(dupItemBoard.build[0].pod_waits.items[0]));
const mDedup = buildDashboardModel({{board: dupItemBoard}}, null, nowMs);
assert.equal(mDedup.podWaits.items.length, 5);
assert.equal(countMatches(renderDashboardMarkup(mDedup), /data-pod-wait-row/g), 5);

// 3. Partial, duplicate-repo, stale cached, readFailed, and malformed all show 'Waits unavailable' with zero stale marks.
const staleBoard = structuredClone(presentBoard);
staleBoard.build[0].stale = true;
const badValueBoard = structuredClone(presentBoard);
badValueBoard.build[0].pod_waits.items[0].value = 'has space';
const someOmittedBoard = structuredClone(presentBoard);
someOmittedBoard.build[0].pod_waits.items = [someOmittedBoard.build[0].pod_waits.items[0]];
someOmittedBoard.build[0].pod_waits.omitted = 2;
const allOmittedBoard = structuredClone(presentBoard);
allOmittedBoard.build[0].pod_waits.items = [];
allOmittedBoard.build[0].pod_waits.omitted = 3;
const conflictRepoBoard = structuredClone(presentBoard);
conflictRepoBoard.build[0].pod_waits.items.push({{
  ...conflictRepoBoard.build[0].pod_waits.items[0],
  repository: 'other-repo',
}});
for (const [label, payloadArg, opts] of [
  ['reply-budget', {{board: fittedBoard}}, {{}}],
  ['nonzero-omitted-with-items', {{board: someOmittedBoard}}, {{}}],
  ['nonzero-omitted-without-items', {{board: allOmittedBoard}}, {{}}],
  ['partial', {{board: partialBoard}}, {{}}],
  ['duplicate-objective-id', {{board: dupBoard}}, {{}}],
  ['stale-cached', {{board: staleBoard}}, {{}}],
  ['read-failed', {{board: presentBoard}}, {{readFailed: true}}],
  ['unavailable-board', null, {{}}],
  ['malformed-value', {{board: badValueBoard}}, {{}}],
]) {{
  const m = buildDashboardModel(payloadArg, null, nowMs, opts);
  const html = renderDashboardMarkup(m);
  assert.equal(countMatches(html, /data-pod-waits-panel/g), 1, label);
  assert.equal(countMatches(html, /data-pod-waits-unavailable="1"/g), 1, label);
  assert.ok(html.includes('Waits unavailable'), label);
  assert.ok(!html.includes('No current Pod waits.'), label);
  assert.equal(countMatches(html, /data-pod-wait-row/g), 0, label);
  assert.equal(countMatches(html, /data-wait-stale="1"/g), 0, label);
}}

// One name open in two repositories: both show, each with its own repository (#1304).
const twoRepos = buildDashboardModel({{board: conflictRepoBoard}}, null, nowMs).podWaits;
assert.equal(twoRepos.status, 'ok');
assert.equal(twoRepos.items.length, 6);
const sharedName = conflictRepoBoard.build[0].pod_waits.items[0];
assert.deepEqual(twoRepos.items.filter(item => item.objective === sharedName.objective && item.type === sharedName.type)
  .map(item => item.repository).sort(), [sharedName.repository, 'other-repo'].sort());

// 4. Upstream control-char predicate checks in validatePodWaits (Cc/Cf/Cs rejected, U+E000 accepted).
const baseWait = {{ objective: 'issue-183', repository: 'os', type: 'owner', value: 'ok', at: Math.floor(nowMs / 1000) - 60 }};
assert.equal(validatePodWaits({{ status: 'ok', omitted: 0, items: [{{ ...baseWait, value: 'ok\\ue000' }}] }}, true, nowMs).status, 'ok');
for (const badVal of ['a b', 'a\\tb', 'a\\nb', 'a\\u00a0b', 'a\\u200bb', 'a\\ufeffb', 'a\\x00b', 'a\\x7fb', 'a\\ud800b']) {{
  assert.equal(validatePodWaits({{ status: 'ok', omitted: 0, items: [{{ ...baseWait, value: badVal }}] }}, true, nowMs).status, 'unavailable');
}}

// 5. #891: 'card not delivered' warning renders on owner waits and fails closed when invalid or on non-owner waits.
const warnBoard = structuredClone(presentBoard);
warnBoard.build[0].pod_waits.items.find(item => item.type === 'owner').warning = 'card not delivered';
const mWarn = buildDashboardModel({{ board: warnBoard }}, null, nowMs);
const htmlWarn = renderDashboardMarkup(mWarn);
assert.equal(countMatches(htmlWarn, /data-wait-warning="card not delivered"/g), 1);
assert.ok(htmlWarn.includes('card not delivered'));
assert.equal(validatePodWaits({{ status: 'ok', omitted: 0, items: [{{ ...baseWait, warning: 'unknown warning' }}] }}, true, nowMs).status, 'unavailable');
assert.equal(validatePodWaits({{ status: 'ok', omitted: 0, items: [{{ ...baseWait, warning: '' }}] }}, true, nowMs).status, 'unavailable');
assert.equal(validatePodWaits({{ status: 'ok', omitted: 0, items: [{{ ...baseWait, type: 'release', warning: '' }}] }}, true, nowMs).status, 'unavailable');
assert.equal(validatePodWaits({{ status: 'ok', omitted: 0, items: [{{ ...baseWait, type: 'release', warning: 'card not delivered' }}] }}, true, nowMs).status, 'unavailable');
assert.equal(validatePodWaits({{ status: 'ok', omitted: 0, items: [baseWait, {{ ...baseWait, warning: 'card not delivered' }}] }}, true, nowMs).status, 'unavailable');
"""
        result = subprocess.run(['node', '--input-type=module', '-', payload],
                                input=driver, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_dashboard_owner_wait_unverified_answer_flag_and_state_distinction(self):
        import om_owner_requests as owner_requests
        import om_pod_reads as pod_reads
        from om_work import status as om_status
        from test_om_board import Fixture as BoardFixture, readings

        at_ts = 1_795_000_000.0
        records = BoardFixture()
        records.setUp()
        self.addCleanup(records.doCleanups)
        records.now = at_ts
        requests = owner_requests.Requests(records.admin.store, clock=lambda: at_ts)

        def make_card(ref, message_id):
            row = requests.create(
                thread={'project': 'os', 'task': 'owner-card-flag-892', 'route': 'standalone',
                        'host': 'local', 'terminal': 'term_1', 'incarnation': 'inc_1'},
                source={'kind': 'orca', 'answer_run': 'run_1234567890ab'},
                reference=ref, question='Proceed?', options=['Yes', 'No'], epoch=1,
            )
            requests.claim_card(row['id'])
            return requests.bind_card(row['id'], nonce=row['card']['nonce'], message_id=message_id, owner=501)

        phantom = make_card('ui-phantom-892', 301)
        phantom = requests.update(
            phantom['id'],
            lambda r: r.update(state='answered', answer='Yes', answer_source=None, answered_at=at_ts - 120),
        )
        verified = make_card('ui-verified-892', 302)
        verified = requests.answer(
            nonce=verified['card']['nonce'], message_id=302, owner=501, chat=501,
            source={'kind': 'telegram', 'update_id': 402, 'message_id': 302, 'date': int(at_ts - 60)}, option=0,
        )
        opened = make_card('ui-open-892', 303)
        missing_id = 'oq-' + 'd' * 24

        def raw_obj(objective, run):
            return {
                'objective': objective,
                'repository': 'j3w1/os',
                'worktree': f'/home/j3w1/worktrees/os/{objective}',
                'branch': f'orca/{objective}',
                'run': run,
                'pr': None,
                'target': 'main',
                'opened': '2026-11-14T03:00:00Z',
                'unaccepted': [],
            }

        objs = [
            raw_obj('issue-892-unverified', 'run_111111111111'),
            raw_obj('issue-892-verified', 'run_222222222222'),
            raw_obj('issue-892-open', 'run_333333333333'),
            raw_obj('issue-892-unavailable', 'run_444444444444'),
        ]
        waits = [
            {'objective': 'issue-892-unverified', 'type': 'owner', 'value': phantom['id'], 'at': int(at_ts) - 400},
            {'objective': 'issue-892-verified', 'type': 'owner', 'value': verified['id'], 'at': int(at_ts) - 300},
            {'objective': 'issue-892-open', 'type': 'owner', 'value': opened['id'], 'at': int(at_ts) - 200},
            {'objective': 'issue-892-unavailable', 'type': 'owner', 'value': missing_id, 'at': int(at_ts) - 100},
        ]
        pod_rows = pod_reads.objectives(0, json.dumps({
            'schema': pod_reads.SCHEMA, 'objectives': objs, 'waits': waits,
        }).encode())
        om_status.refresh(records.admin, now=at_ts, read=readings(pod=pod_rows))
        board_doc = records.call({'op': 'board.read', 'part': 'page'})['board']

        static = (support.ROOT / 'kit/browser/ui/static').resolve()
        payload = json.dumps({'nowMs': int(at_ts * 1000), 'boardDoc': board_doc})
        driver = f"""
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import {{pathToFileURL}} from 'node:url';

const base = {json.dumps(str(static))};
globalThis.window = globalThis;
globalThis.location = {{ search: '' }};
globalThis.document = {{
  documentElement: {{}},
  querySelector: s => s === 'meta[name="om-deployment"]' ? {{ content: '{{"timeZone":"Asia/Shanghai"}}' }} : null,
  addEventListener() {{}},
  querySelectorAll() {{ return []; }},
}};
vm.runInThisContext(fs.readFileSync(base + '/om-ui.js', 'utf8'));
const {{buildDashboardModel, renderDashboardMarkup, validatePodWaits}} = await import(pathToFileURL(base + '/om-dashboard.js'));
const {{nowMs, boardDoc}} = JSON.parse(process.argv[2]);

const countMatches = (html, re) => (html.match(re) || []).length;
const model = buildDashboardModel({{board: boardDoc}}, null, nowMs);
assert.equal(model.podWaits.status, 'ok');
const byObj = Object.fromEntries(model.podWaits.items.map(item => [item.objective, item]));
assert.equal(byObj['issue-892-unverified'].ownerAnswer, 'unverified');
assert.equal(byObj['issue-892-verified'].ownerAnswer, 'verified');
assert.equal(byObj['issue-892-open'].ownerAnswer, 'open');
assert.equal(byObj['issue-892-unavailable'].ownerAnswer, 'unavailable');

const html = renderDashboardMarkup(model);
assert.equal(countMatches(html, /answer not verified/g), 1);
assert.equal(countMatches(html, /data-wait-answer-unverified="1"/g), 1);
assert.equal(countMatches(html, /data-wait-owner-answer="unverified"/g), 1);
assert.equal(countMatches(html, /data-wait-owner-answer="verified"/g), 1);
assert.equal(countMatches(html, /data-wait-owner-answer="open"/g), 1);
assert.equal(countMatches(html, /data-wait-owner-answer="unavailable"/g), 1);

// Malformed or conflicting owner_answer fails closed to unavailable.
const badStatus = structuredClone(boardDoc);
badStatus.build[0].pod_waits.items[0].owner_answer = 'invalid';
assert.equal(validatePodWaits(badStatus.build[0].pod_waits, true, nowMs).status, 'unavailable');

const badType = structuredClone(boardDoc);
badType.build[0].pod_waits.items[0].type = 'release';
assert.equal(validatePodWaits(badType.build[0].pod_waits, true, nowMs).status, 'unavailable');

const conflictDup = structuredClone(boardDoc);
conflictDup.build[0].pod_waits.items.push({{
  ...conflictDup.build[0].pod_waits.items[0],
  owner_answer: 'verified',
}});
assert.equal(validatePodWaits(conflictDup.build[0].pod_waits, true, nowMs).status, 'unavailable');
"""
        result = subprocess.run(['node', '--input-type=module', '-', payload],
                                input=driver, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class BrowserTimeoutScalingTests(unittest.TestCase):
    def test_scale_browser_timeout_keeps_base_under_light_load_and_caps_under_heavy_load(self):
        self.assertEqual(scale_browser_timeout(30, load_reader=lambda: (0.0, 0.0, 0.0), cpu_reader=lambda: 24), (30.0, 0.0, 24))
        self.assertEqual(scale_browser_timeout(30, load_reader=lambda: (12.0, 10.0, 8.0), cpu_reader=lambda: 24), (30.0, 12.0, 24))
        self.assertEqual(scale_browser_timeout(30, load_reader=lambda: (24.0, 20.0, 18.0), cpu_reader=lambda: 24), (45.0, 24.0, 24))
        self.assertEqual(scale_browser_timeout(30, load_reader=lambda: (36.0, 30.0, 24.0), cpu_reader=lambda: 24), (60.0, 36.0, 24))
        self.assertEqual(scale_browser_timeout(30, load_reader=lambda: (120.0, 90.0, 60.0), cpu_reader=lambda: 24), (90.0, 120.0, 24))
        self.assertEqual(scale_browser_timeout(240, load_reader=lambda: (36.0, 30.0, 24.0), cpu_reader=lambda: 24), (480.0, 36.0, 24))
        self.assertEqual(scale_browser_timeout(240, load_reader=lambda: (120.0, 90.0, 60.0), cpu_reader=lambda: 24), (720.0, 120.0, 24))

    def test_scale_browser_timeout_falls_back_to_base_when_load_or_cpus_unavailable(self):
        def boom():
            raise OSError('no loadavg')

        self.assertEqual(scale_browser_timeout(30, load_reader=boom, cpu_reader=lambda: 24), (30.0, None, None))
        self.assertEqual(scale_browser_timeout(30, load_reader=lambda: (float('nan'), 0.0, 0.0), cpu_reader=lambda: 24), (30.0, None, None))
        self.assertEqual(scale_browser_timeout(30, load_reader=lambda: (-1.0, 0.0, 0.0), cpu_reader=lambda: 24), (30.0, None, None))
        self.assertEqual(scale_browser_timeout(30, load_reader=lambda: (24.0, 0.0, 0.0), cpu_reader=lambda: 0), (30.0, None, None))
        with (patch.object(os, 'sched_getaffinity', side_effect=OSError('unavailable')),
              patch.object(os, 'cpu_count', return_value=None)):
            self.assertIsNone(available_cpus())
            self.assertEqual(scale_browser_timeout(30, load_reader=lambda: (24.0, 20.0, 18.0)), (30.0, None, None))
        self.assertEqual(format_browser_timeout_context(None, None), 'load unavailable')
        self.assertEqual(format_browser_timeout_context(36.0, 24), 'load_1m=36.00, cpus=24')

    def test_run_dashboard_chromium_reports_elapsed_time_and_kills_detached_descendant(self):
        with tempfile.TemporaryDirectory() as directory:
            pid_file = pathlib.Path(directory) / 'detached.pid'
            # Leader spawns a detached child with an empty environment (simulating Chromium overwriting
            # /proc/PID/environ) and exits immediately, leaving the child reparented to the subreaper.
            launcher = (
                'import pathlib, subprocess, sys\n'
                'child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], '
                'start_new_session=True, env={})\n'
                f'pathlib.Path({str(pid_file)!r}).write_text(str(child.pid), encoding="utf-8")\n'
            )
            with (patch('test_browser_ui_layout.chromium_reason', return_value=(pathlib.Path('/unused'), None)),
                  patch.object(sys.modules[__name__], 'scale_browser_timeout', return_value=(1.5, 36.0, 24))):
                with self.assertRaises(AssertionError) as ctx:
                    run_dashboard_chromium(
                        self, 'hang-fixture',
                        base_timeout=1.5,
                        command=[sys.executable, '-c', launcher],
                    )
            child_pid = int(pid_file.read_text(encoding='utf-8').strip())
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                stat = _proc_stat_entry(child_pid)
                if stat is None or stat[0] in (b'Z', b'X'):
                    break
                time.sleep(0.02)
            stat = _proc_stat_entry(child_pid)
            self.assertTrue(stat is None or stat[0] in (b'Z', b'X'), f'detached descendant {child_pid} survived timeout')
        message = str(ctx.exception)
        self.assertIn('tests/ui/dashboard.mjs hang-fixture timed out after ', message)
        self.assertRegex(message, r'timed out after \d+\.\ds \(deadline 1\.5s, load_1m=36\.00, cpus=24\)')


if __name__ == '__main__':
    unittest.main()
