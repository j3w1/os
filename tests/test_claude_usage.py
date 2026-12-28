"""Mocked: Claude quota, and Workboard token accounting from recorded usage fields.

No test reads a real credential, opens a network connection, starts a unit or calls a provider.
"""
import datetime
import io
from itertools import count
import json
import os
import pathlib
import sqlite3
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from contextlib import contextmanager
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

import support  # noqa: F401
from test_pod_reads import pod_config  # Pod 0.22 `pod config --json`
import om_claude_usage as usage
from decimal import Decimal
from om_work import agy_token_usage, token_prices, token_usage

PLACEHOLDER = 'fixture-placeholder-not-a-token'
NOW = time.time()


class Case(unittest.TestCase):
    """NOW is each test's own clock (#392). Taken once at import it aged with every module a combined run ran
    first, and past FRESH (600 s) a reading built from it was stale to code that reads the real clock."""

    def run(self, result=None):
        global NOW
        NOW = time.time()
        return super().run(result)


def iso(at):
    return datetime.datetime.fromtimestamp(at, datetime.timezone.utc).isoformat()


def body(**windows):
    value = {'five_hour': {'utilization': 20.0, 'resets_at': iso(NOW + 3600)},
             'seven_day': {'utilization': 40, 'resets_at': iso(NOW + 86400)},
             'seven_day_opus': {'utilization': 30.0, 'resets_at': iso(NOW + 86400)},
             'seven_day_sonnet': None, 'extra_usage': {'is_enabled': False}}
    value.update(windows)
    return json.dumps(value).encode()


class Response:
    def __init__(self, data, status=200):
        self.status, self.data = status, data

    def read(self, limit):
        return self.data[:limit]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(code):
    def fail(request):
        raise HTTPError(usage.ENDPOINT, code, 'fixture', {}, io.BytesIO(b'fixture body'))
    return fail


class OwnerReaderTests(Case):
    """The owner side: credential in memory only, one projected line, every failure coded."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = pathlib.Path(temp.name)
        self.addCleanup(patch.stopall)
        patch('om_browser_agents.CLAUDE_HOME', self.home).start()
        self.credential(expires=(NOW + 3600) * 1000)

    def credential(self, *, expires, mode=0o600, text=None):
        path = self.home / '.credentials.json'
        path.write_text(text or json.dumps({'claudeAiOauth': {'accessToken': PLACEHOLDER, 'expiresAt': expires}}))
        path.chmod(mode)

    def run_owner(self, opener):
        lines = []
        usage.owner_main(opener=opener, clock=lambda: NOW, out=lines.append)
        self.assertEqual(len(lines), 1)
        self.assertNotIn(PLACEHOLDER, lines[0])
        return json.loads(lines[0])

    def test_success_sends_bearer_and_beta_and_prints_only_projected_windows(self):
        seen = []
        reading = self.run_owner(lambda request: seen.append(request) or Response(body()))
        self.assertEqual(seen[0].full_url, 'https://api.anthropic.com/api/oauth/usage')
        self.assertEqual(seen[0].get_header('Authorization'), 'Bearer ' + PLACEHOLDER)
        self.assertEqual(seen[0].get_header('Anthropic-beta'), 'oauth-2025-04-20')
        self.assertEqual((reading['state'], reading['code'], reading['received_at']), ('observed', None, NOW))
        self.assertEqual(set(reading['windows']), {'five_hour', 'seven_day', 'seven_day_opus'})   # null: not applicable
        self.assertEqual(reading['windows']['seven_day']['used_percentage'], 40.0)

    def test_failure_table_never_reads_as_exhaustion(self):
        cases = {
            '401': (http_error(401), 'auth', 'rejected'), '403': (http_error(403), 'auth', 'rejected'),
            '429': (http_error(429), 'unknown', 'rate_limited'), '500': (http_error(500), 'unknown', 'transport'),
            'timeout': (Mock(side_effect=TimeoutError()), 'unknown', 'timeout'),
            'url timeout': (Mock(side_effect=URLError(TimeoutError())), 'unknown', 'timeout'),
            'refused': (Mock(side_effect=URLError(ConnectionRefusedError())), 'unknown', 'transport'),
            'oversize': (lambda r: Response(b' ' * (usage.LIMIT + 1)), 'unknown', 'oversize'),
            'non-JSON': (lambda r: Response(b'<html>'), 'unknown', 'malformed'),
            'duplicate keys': (lambda r: Response(b'{"five_hour": null, "five_hour": null}'), 'unknown', 'malformed'),
            'invalid model window': (lambda r: Response(body(seven_day_opus={'utilization': 'high', 'resets_at': None})),
                                     'unknown', 'malformed'),
            'naive reset': (lambda r: Response(body(five_hour={'utilization': 1, 'resets_at': '2030-01-01T00:00:00'})),
                            'unknown', 'malformed'),
            'over 100': (lambda r: Response(body(seven_day={'utilization': 101, 'resets_at': iso(NOW + 9)})),
                         'unknown', 'malformed'),
            'unexpected': (Mock(side_effect=RuntimeError('Bearer ' + PLACEHOLDER)), 'unknown', 'transport'),
        }
        for name, (opener, state, code) in cases.items():
            with self.subTest(name):
                reading = self.run_owner(opener)
                self.assertEqual((reading['state'], reading['code'], reading['windows']), (state, code, {}))

    def test_credential_problems_are_auth_holds_and_make_no_request(self):
        never = Mock(side_effect=AssertionError('no request without a usable credential'))
        cases = {'expired': ({'expires': (NOW - 1) * 1000}, 'credential_expired'),
                 'unsafe mode': ({'expires': (NOW + 3600) * 1000, 'mode': 0o640}, 'credential_unavailable'),
                 'no token': ({'expires': 0, 'text': '{"claudeAiOauth": {}}'}, 'credential_unavailable'),
                 'not JSON': ({'expires': 0, 'text': 'fixture'}, 'credential_unavailable')}
        for name, (kwargs, code) in cases.items():
            with self.subTest(name):
                self.credential(**kwargs)
                self.assertEqual((self.run_owner(never)['state'], self.run_owner(never)['code']), ('auth', code))
        self.credential(expires=(NOW + 3600) * 1000)
        with patch('os.getuid', return_value=os.getuid() + 1):
            self.assertEqual(self.run_owner(never)['code'], 'credential_unavailable')     # another owner's file
        target = self.home / 'elsewhere.json'
        (self.home / '.credentials.json').rename(target)
        self.assertEqual(self.run_owner(never)['code'], 'credential_unavailable')     # missing
        (self.home / '.credentials.json').symlink_to(target)
        self.assertEqual(self.run_owner(never)['code'], 'credential_unavailable')     # symlink, never followed
        never.assert_not_called()

    def test_transport_verifies_tls_bounds_time_and_never_follows_a_redirect(self):
        import ssl
        request = object()
        with patch('urllib.request.build_opener') as build:
            usage._open(request)
        redirect, https = build.call_args.args
        self.assertIsNone(redirect().redirect_request(None, None, 302, 'Found', {}, 'https://elsewhere.invalid/'))
        self.assertEqual((https._context.verify_mode, https._context.check_hostname), (ssl.CERT_REQUIRED, True))
        build.return_value.open.assert_called_once_with(request, timeout=10)

    def test_output_scan_trip_prints_a_coded_failure_instead(self):
        with patch('om_redact.credential_literals', return_value=['an API token']):
            reading = self.run_owner(lambda request: Response(body()))
        self.assertEqual((reading['state'], reading['code'], reading['windows']), ('unknown', 'malformed', {}))


class RootReaderTests(Case):
    """The root side trusts the unit's line only after strict validation."""

    def setUp(self):
        self.enterContext(patch.object(usage.time, 'time', return_value=NOW))

    def line(self, **change):
        value = usage._reading('observed', None, NOW, {'five_hour': {'used_percentage': 20.0, 'resets_at': NOW + 99},
                                                        'seven_day': {'used_percentage': 40.0, 'resets_at': NOW + 999}})
        value.update(change)
        return (json.dumps(value) + '\n').encode()

    def test_read_runs_the_fixed_owner_command_and_validates(self):
        runner = Mock(return_value=(0, self.line(), b''))
        reading = usage.read(runner=runner)
        argv, timeout = runner.call_args.args
        self.assertEqual(argv[:3], ['/usr/bin/python3', '-I', '-c'])
        self.assertIn('om_claude_usage.owner_main()', argv[3])
        self.assertEqual((reading['state'], timeout), ('observed', 20.0))
        self.assertEqual(reading['windows']['seven_day']['used_percentage'], 40.0)

    def test_unit_and_validation_failures_are_coded(self):
        past = {'five_hour': {'used_percentage': 1.0, 'resets_at': NOW - 9}, 'seven_day': {'used_percentage': 1.0,
                                                                                           'resets_at': NOW + 9}}
        cases = {'rc': ((1, self.line(), b''), 'unit_failed'), 'two lines': ((0, self.line() * 2, b''), 'unit_failed'),
                 'extra key': ((0, self.line(extra=1), b''), 'malformed'),
                 'unknown window': ((0, self.line(windows={'seven_day_x': {'used_percentage': 1.0,
                                                                            'resets_at': NOW + 9}}), b''), 'malformed'),
                 'past reset': ((0, self.line(windows=past), b''), 'contradictory'),
                 'duplicate keys': ((0, b'{"state": 1, "state": 2}\n', b''), 'malformed'),
                 'invented code': ((0, self.line(state='auth', code='other', received_at=None, windows={}), b''),
                                   'malformed')}
        for name, (reply, code) in cases.items():
            with self.subTest(name):
                self.assertEqual(usage.read(runner=Mock(return_value=reply))['code'], code)
        self.assertEqual(usage.read(runner=Mock(side_effect=subprocess.TimeoutExpired('u', 20)))['code'], 'timeout')
        self.assertEqual(usage.read(runner=Mock(side_effect=OSError()))['code'], 'unit_failed')
        auth = usage.read(runner=Mock(return_value=(0, self.line(state='auth', code='rejected', received_at=None,
                                                                 windows={}), b'')))
        self.assertEqual((auth['state'], auth['code']), ('auth', 'rejected'))


def reading(**used):
    windows = {name: {'used_percentage': value, 'resets_at': NOW + 999} for name, value in
               dict({'five_hour': 10.0, 'seven_day': 20.0, 'seven_day_opus': 30.0}, **used).items() if value is not None}
    return usage._reading('observed', None, NOW - 5, windows)


OPUS = {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'xhigh'}


class VerdictTableTests(Case):
    def test_verdict_carries_the_earliest_applicable_reset_or_receipt_deadline(self):
        for name in ('five_hour', 'seven_day', 'seven_day_opus', 'seven_day_sonnet', None):
            for used in (10.0, 99.5):
                sample = reading(five_hour=used, seven_day_sonnet=99.5)
                if name:
                    sample['windows'][name]['resets_at'] = NOW + 1
                with self.subTest(window=name, used=used):
                    facts = usage.verdict(sample, OPUS, now=NOW)
                    self.assertEqual(facts.get('valid_until'), NOW + 1 if name in (
                        'five_hour', 'seven_day', 'seven_day_opus') else sample['received_at'] + 600)
        for sample in (usage._reading('auth', 'rejected'), usage._reading('observed', None, NOW, {}),
                       reading() | {'received_at': NOW - 601}):
            facts = usage.verdict(sample, OPUS, now=NOW)
            self.assertIn('valid_until', facts)
            self.assertIsNone(facts['valid_until'])

    def test_route_enabled_requires_the_exact_supported_enabled_pod_triple(self):
        routes = pod_config(OPUS)
        self.assertTrue(usage.route_enabled(OPUS, routes))
        for changed in (dict(OPUS, agent='codex'), dict(OPUS, model='another-model'), dict(OPUS, effort='high')):
            with self.subTest(route=changed):
                self.assertFalse(usage.route_enabled(OPUS, pod_config(changed)))
        absent, invalid = (json.loads((pathlib.Path(__file__).resolve().parent / 'fixtures/pod-022'
                                       / ('config-' + name + '.json')).read_bytes()) for name in ('absent', 'invalid'))
        for malformed in (None, {}, absent, invalid, dict(invalid, enabled=routes['enabled']),
                          dict(routes, enabled={}), dict(routes, enabled=[None, {}]),
                          dict(routes, preferred='codex/gpt-6.1-sol/xhigh')):
            self.assertFalse(usage.route_enabled(OPUS, malformed))
        for target in (None, {}, dict(OPUS, model=None)):
            self.assertFalse(usage.route_enabled(target, routes))

    def test_applicable_resets_are_checked_again_when_the_verdict_is_used(self):
        # Appendix C: valid at receipt, expired at dispatch, for exhaustion AND recovery.
        for name in ('five_hour', 'seven_day', 'seven_day_opus'):
            for used in (10.0, 99.5):
                value = reading(**{name: used})
                value['windows'][name]['resets_at'] = NOW + 1
                with self.subTest(window=name, used=used), patch('om_roles_thin.time.time', return_value=NOW):
                    received = usage.validate((json.dumps(value) + '\n').encode())
                    self.assertEqual(received['state'], 'observed')
                    for at in (NOW + 1, NOW + 2):
                        result = usage.verdict(received, OPUS, now=at)
                        self.assertEqual((result['state'], result['code']), ('unknown', 'window_expired'))
        value = reading(seven_day_sonnet=100.0)
        value['windows']['seven_day_sonnet']['resets_at'] = NOW - 1
        self.assertEqual(usage.verdict(value, OPUS, now=NOW)['state'], 'healthy')

    def test_invalid_applicable_window_values_never_prove_exhaustion_or_recovery(self):
        for field, values in (('resets_at', (None, True, 'later', float('nan'), float('inf'))),
                              ('used_percentage', (None, True, 'full', -1, 101, float('nan')))):
            for value in values:
                with self.subTest(field=field, value=value):
                    sample = reading(five_hour=99.5)
                    sample['windows']['five_hour'][field] = value
                    self.assertEqual(usage.verdict(sample, OPUS, now=NOW)['state'], 'unknown')

    def test_threshold_freshness_and_applicability_table(self):
        rows = [('healthy', reading(), NOW, 'healthy', None),
                ('exactly 1 percent remaining', reading(seven_day=99.0), NOW, 'healthy', None),
                ('0 percent', reading(five_hour=100.0), NOW, 'exhausted', None),
                ('1.5 percent', reading(seven_day_opus=98.5), NOW, 'healthy', None),
                ('model window exhausted', reading(seven_day_opus=100.0), NOW, 'exhausted', None),
                ('other model window', reading(seven_day_sonnet=100.0), NOW, 'healthy', None),
                ('stale 601 s', reading(), NOW + 596, 'unknown', 'stale'),
                ('future received_at', reading(), NOW - 10, 'unknown', 'future_reading'),
                ('missing five_hour', reading(five_hour=None), NOW, 'healthy', None),
                ('no applicable window', usage._reading('observed', None, NOW, {}), NOW, 'unknown', 'window_missing'),
                ('auth', usage._reading('auth', 'rejected'), NOW, 'unknown', 'auth'),
                ('rate limited', usage._reading('unknown', 'rate_limited'), NOW, 'unknown', 'rate_limited')]
        for name, value, now, state, code in rows:
            with self.subTest(name):
                facts = usage.verdict(value, OPUS, now=now)
                self.assertEqual((facts['state'], facts['code'], facts['simulated']), (state, code, False))
        self.assertEqual(usage.verdict(reading(seven_day_opus=None), OPUS, now=NOW)['applicable'],
                         ['five_hour', 'seven_day'])    # null model window: not applicable
        self.assertEqual(usage.verdict(reading(), dict(OPUS, agent='codex'), now=NOW)['code'], 'route_unknown')
        self.assertEqual(usage.observation(reading(five_hour=100.0))['state'], 'window_exhausted')


def _pb_varint(value):
    out = bytearray()
    while True:
        chunk = value & 0x7F
        value >>= 7
        if value:
            out.append(chunk | 0x80)
        else:
            out.append(chunk)
            return bytes(out)


def _pb_uint(field_num, value):
    return _pb_varint((field_num << 3) | 0) + _pb_varint(value)


def _pb_bytes(field_num, payload):
    if isinstance(payload, str):
        payload = payload.encode('utf-8')
    return _pb_varint((field_num << 3) | 2) + _pb_varint(len(payload)) + payload


def _pb_timestamp(at):
    secs = int(at)
    nanos = int(round((at - secs) * 1_000_000_000))
    if nanos >= 1_000_000_000:
        secs += 1
        nanos -= 1_000_000_000
    return _pb_uint(1, secs) + (_pb_uint(2, nanos) if nanos else b'')


def _agy_traj_blob(workspace_path, at):
    uri = f'file://{workspace_path}'
    f1 = _pb_bytes(1, uri) + _pb_bytes(2, uri)
    return _pb_bytes(1, f1) + _pb_bytes(2, _pb_timestamp(at)) + _pb_bytes(7, uri)


def _agy_step_metadata(*, at, model_enum, fresh, output, cache_read=0, response_id=None,
                       provider_enum=24, thinking=None, visible=None, meta_model_enum=None):
    parts = []
    if model_enum is not None:
        parts.append(_pb_uint(1, model_enum))
    if fresh:
        parts.append(_pb_uint(2, fresh))
    if output:
        parts.append(_pb_uint(3, output))
    if cache_read:
        parts.append(_pb_uint(5, cache_read))
    if provider_enum is not None:
        parts.append(_pb_uint(6, provider_enum))
    if response_id is not None:
        parts.append(_pb_bytes(7, response_id))
    if thinking is not None:
        parts.append(_pb_uint(9, thinking))
    if visible is not None:
        parts.append(_pb_uint(10, visible))
    meta = b''
    if at is not None:
        meta = _pb_bytes(1, _pb_timestamp(at - 1)) + _pb_bytes(8, _pb_timestamp(at))
    meta += _pb_bytes(9, b''.join(parts))
    enum_top = model_enum if meta_model_enum is None else meta_model_enum
    if enum_top is not None:
        meta += _pb_uint(11, enum_top)
    if response_id is not None:
        meta += _pb_bytes(35, response_id)
    return meta


class WorkboardTokenTests(Case):
    def setUp(self):
        # Keep transcript totals and byte/entry limits independent of test-runner speed.
        clock = SimpleNamespace(time=token_usage.time.time, monotonic=lambda: 0.0)
        self.enterContext(patch.object(token_usage, 'time', clock))
        self.enterContext(patch.object(agy_token_usage, 'time', clock))
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = pathlib.Path(temporary.name)
        self.at = datetime.datetime.now(token_usage.CHINA)
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.claude = self.home / '.local/state/claude/projects/fixture'
        self.claude.mkdir(parents=True)
        codex = self.home / '.config/orca/codex-runtime-home/home/sessions'
        self.codex = codex / self.at.strftime('%Y/%m/%d')
        self.codex.mkdir(parents=True)
        self.agy = self.home / '.gemini/antigravity-cli/conversations'
        self.agy.mkdir(parents=True)

    def agy_db(self, index=1):
        return self.agy / f'00000000-0000-0000-0000-{index:012x}.db'

    def write_agy_db(self, path, workspace, steps, *, wal=False):
        con = sqlite3.connect(path)
        try:
            if wal:
                con.execute('PRAGMA journal_mode=WAL')
                con.execute('PRAGMA wal_autocheckpoint=0')
            con.executescript('''
                CREATE TABLE IF NOT EXISTS steps (idx INTEGER PRIMARY KEY, step_type INTEGER NOT NULL DEFAULT 0,
                    status INTEGER NOT NULL DEFAULT 3, metadata BLOB);
                CREATE TABLE IF NOT EXISTS trajectory_metadata_blob (id TEXT PRIMARY KEY DEFAULT "main", data BLOB);
                CREATE TABLE IF NOT EXISTS executor_metadata (idx INTEGER PRIMARY KEY, data BLOB);
            ''')
            if workspace is not None:
                con.execute(
                    'INSERT OR REPLACE INTO trajectory_metadata_blob VALUES (?, ?)',
                    ('main', _agy_traj_blob(workspace, self.at.timestamp())),
                )
            for row in steps:
                if len(row) == 4:
                    idx, step_type, status, metadata = row
                else:
                    idx, status, metadata = row
                    step_type = 15
                con.execute('INSERT OR REPLACE INTO steps VALUES (?, ?, ?, ?)', (idx, step_type, status, metadata))
            con.commit()
        finally:
            if not wal:
                con.close()
        return con if wal else None

    def gather(self, **options):
        return token_usage.collect(self.db, home=self.home, owner=os.getuid(), now=options.pop('now', NOW + 1),
                                   registered=('alpha', 'beta', 'idle'), **options)

    def test_seat_project_and_unattributed_rows_partition_every_provider(self):
        director = str(self.home / 'worktrees/os/director')
        roles = [
            {'role': 'director', 'worktree': director, 'terminal': 'term_director', 'run': 'run_director'},
        ]
        locations = {
            1: self.home / 'worktrees/alpha/scout',
            2: self.home / '.local/share/ce-dev-analysts/sample-plan',
            3: self.home / 'worktrees/beta/sample',
            4: self.home / 'worktrees/beta/lead',
            5: self.home / 'dev/alpha',
            6: self.home / 'unknown',
        }
        for index, cwd in locations.items():
            self.write(self.transcript(index), [dict(self.claude_row(f'seat-{index}'), cwd=str(cwd))])
        thread, rollout = self.rollout(7)
        self.write(rollout, [
            self.codex_row('session_meta', id=thread, cwd=str(locations[3])),
            self.codex_row('token_usage_record', thread_id=thread, response_id='resp-seat',
                           model='gpt-6.2-sol', usage={'input_tokens': 100, 'output_tokens': 20, 'total_tokens': 120}),
        ])
        self.write_agy_db(self.agy_db(), str(locations[2]), [
            (0, 3, _agy_step_metadata(at=self.at.timestamp(), model_enum=1533, fresh=1000, output=100,
                                      thinking=60, visible=40, response_id='resp-seat-agy')),
        ])

        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        conn.executescript("""
            CREATE TABLE runs (id, coordinator_handle, coordinator_pane_key, legacy, home_database);
            CREATE TABLE dispatch_contexts (id, run_id, creator_dispatch_id, creator_handle, creator_pane_key,
                assignee_handle, assignee_pane_key, process_incarnation);
            CREATE TABLE worker_terminal_resources (origin_dispatch_id, owner_dispatch_id, terminal_handle, pane_key,
                process_incarnation, resume_session);
            INSERT INTO runs VALUES ('run_director', 'term_director', 'tab:d', 0, 'this_database');
            INSERT INTO dispatch_contexts VALUES ('dispatch', 'run_director', NULL, 'term_director',
                'tab:d', 'term_worker', 'tab:w', 'process');
        """)
        for agent, session in [('claude', self.transcript(1).stem), ('codex', thread),
                               ('antigravity', self.agy_db().stem)]:
            conn.execute('INSERT INTO worker_terminal_resources VALUES (?, ?, ?, ?, ?, ?)',
                         ('dispatch', 'dispatch', 'term_worker', 'tab:w', 'process',
                          json.dumps({'agent': agent, 'providerSession': {'id': session}})))

        def rows():
            usage, _ = self.gather(roles=roles, orchestration=conn)
            buckets = {row.get('name') or row.get('project') or row['kind']: row
                       for row in usage['by_project']}
            for provider in usage['api_value']['providers']:
                self.assertEqual(sum(row[provider['provider'] + '_tokens'] or 0 for row in buckets.values()),
                                 provider['tokens'])
            self.assertAlmostEqual(sum(row['usd'] or 0 for row in buckets.values()),
                                   usage['api_value']['total_usd'])
            return buckets

        initial = rows()
        self.assertEqual(set(initial), {'analysts', 'director', 'leads', 'beta', 'alpha', 'unattributed'})
        self.assertEqual(initial['director']['kind'], 'seat')
        self.assertEqual((initial['director']['claude_tokens'], initial['director']['codex_tokens'],
                          initial['director']['agy_tokens']), (660, 120, 1100))
        self.assertEqual(initial['analysts']['claude_tokens'], 660)
        self.assertEqual(initial['unattributed']['claude_tokens'], 660)
        # Old cache cursors have counters but no session key or outside-project folder.
        self.db.execute("UPDATE files SET cursor = json_remove(cursor, '$.session', '$.cwd')")
        self.assertEqual(rows(), initial)
        for table, field in (
            ('worker_terminal_resources', 'origin_dispatch_id'),
            ('worker_terminal_resources', 'owner_dispatch_id'),
            ('worker_terminal_resources', 'terminal_handle'),
            ('worker_terminal_resources', 'pane_key'),
            ('worker_terminal_resources', 'process_incarnation'),
            ('worker_terminal_resources', 'resume_session'),
            ('dispatch_contexts', 'run_id'),
            ('dispatch_contexts', 'creator_handle'),
            ('dispatch_contexts', 'creator_pane_key'),
            ('dispatch_contexts', 'assignee_handle'),
            ('dispatch_contexts', 'assignee_pane_key'),
            ('dispatch_contexts', 'process_incarnation'),
            ('runs', 'coordinator_handle'),
            ('runs', 'coordinator_pane_key'),
        ):
            for bad in (None, 'mismatch'):
                with self.subTest(table=table, field=field, bad=bad):
                    conn.execute('SAVEPOINT broken')
                    try:
                        conn.execute(f'UPDATE {table} SET {field} = ?', (bad,))
                        fallback = rows()
                        self.assertNotIn('director', fallback)
                        self.assertEqual(fallback['alpha']['claude_tokens'], 1320)
                        self.assertEqual(fallback['beta']['codex_tokens'], 120)
                        self.assertEqual(fallback['analysts']['agy_tokens'], 1100)
                    finally:
                        conn.execute('ROLLBACK TO broken')
                        conn.execute('RELEASE broken')
        for field in ('run', 'terminal'):
            with self.subTest(registry_field=field):
                saved = roles[0].pop(field)
                try:
                    self.assertNotIn('director', rows())
                finally:
                    roles[0][field] = saved

    def test_zero_token_unattributed_row_is_absent(self):
        self.write(self.transcript(), [dict(self.claude_row('project'),
                                           cwd=str(self.home / 'dev/alpha'))])
        no_counts = self.claude_row('outside')
        no_counts['cwd'] = str(self.home / 'unknown')
        no_counts['message']['usage'] = {'input_tokens': 0, 'output_tokens': 0}
        self.write(self.transcript(2), [no_counts])
        output, _ = self.gather()
        self.assertEqual([row.get('kind') for row in output['by_project']], [None])

    def transcript(self, index=1):
        return self.claude / f'00000000-0000-0000-0000-{index:012x}.jsonl'

    def rollout(self, index):
        thread = f'00000000-0000-0000-0000-{index:012x}'
        return thread, self.codex / f'rollout-{self.at:%Y-%m-%dT%H-%M-%S}-{thread}.jsonl'

    def codex_row(self, kind, **payload):
        return {'type': kind, 'timestamp': self.at.isoformat(), 'payload': payload}

    def claude_row(self, key, *, model='claude-sonnet-5-5', output=200, at=None):
        return {
            'type': 'assistant', 'timestamp': (at or self.at).isoformat(),
            'cwd': str(self.home / 'worktrees/alpha/task'),
            'message': {'id': key, 'model': model, 'usage': {
                'input_tokens': 100, 'output_tokens': output, 'cache_read_input_tokens': 300,
                'cache_creation_input_tokens': 60,
                'cache_creation': {'ephemeral_5m_input_tokens': 20, 'ephemeral_1h_input_tokens': 40},
            }},
        }

    def write(self, path, rows, *, mode='w'):
        with path.open(mode) as stream:
            return sum(stream.write(json.dumps(row) + '\n') for row in rows)

    def test_recorded_cache_categories_duplicate_events_and_unpriced_models(self):
        expired = self.at - datetime.timedelta(days=7)
        self.write(self.transcript(), [
            self.claude_row('expired', at=expired), self.claude_row('one', output=100),
            self.claude_row('one'), self.claude_row('unpriced', model='claude-unpriced'),
        ])
        _, rollout = self.rollout(1)
        last = {'input_tokens': 100, 'output_tokens': 20, 'cached_input_tokens': 60,
                'cache_write_input_tokens': 10, 'reasoning_output_tokens': 5, 'total_tokens': 120}
        twice = {key: n * 2 for key, n in last.items()}

        def event(kind, payload):
            return {'type': kind, 'timestamp': self.at.isoformat(), 'payload': payload}

        def count(total):
            return event('event_msg', {'type': 'token_count', 'info': {
                'total_token_usage': total, 'last_token_usage': last,
            }})

        self.write(rollout, [event('session_meta', {'cwd': str(self.home / 'dev/beta')}),
                             event('turn_context', {'model': 'gpt-6.2-sol'}),
                             count(last), count(last), count(twice)])
        result, _ = self.gather()
        api = result['api_value']
        claude, codex, agy = api['providers']
        self.assertEqual((claude['tokens'], codex['tokens'], agy['tokens']), (1320, 240, None))
        self.assertEqual((claude['usd'], codex['usd'], agy['usd'], api['total_usd']), (.00244, .000582, None, .003022))
        self.assertFalse(agy['partial'])
        self.assertEqual(claude['unpriced'], [{'model': 'claude-unpriced', 'tokens': 660}])
        self.assertEqual(api['left_out_tokens'], 660)
        self.assertEqual(result['by_project'], [
            {'project': 'alpha', 'claude_tokens': 1320, 'codex_tokens': 0, 'agy_tokens': None, 'usd': .00244,
             'claude_share_percent': 100, 'codex_share_percent': 0, 'agy_share_percent': None},
            {'project': 'beta', 'claude_tokens': 0, 'codex_tokens': 240, 'agy_tokens': None, 'usd': .000582,
             'claude_share_percent': 0, 'codex_share_percent': 100, 'agy_share_percent': None},
        ])
        self.assertEqual(result['top_worktrees'], [{'worktree': 'alpha/task', 'usd': .00244}])
        self.assertEqual(result['idle_projects'], ['idle'])

    def test_large_set_reads_only_appended_bytes_and_refuses_links(self):
        total = sum(self.write(self.transcript(session), [
            self.claude_row(f'msg-{session}-{index}') for index in range(64)
        ]) for session in range(1, 65))
        foreign = self.home / 'outside.jsonl'
        self.write(foreign, [self.claude_row('foreign')])
        self.transcript(65).symlink_to(foreign)
        os.link(foreign, self.transcript(66))
        result, initial_bytes = self.gather()
        self.assertEqual(initial_bytes, total)
        self.assertEqual(result['api_value']['providers'][0]['tokens'], 64 * 64 * 660)
        self.assertIsNone(result['api_value']['providers'][1]['tokens'])
        self.assertEqual(self.gather()[1], 0)
        appended = self.write(self.transcript(), [self.claude_row('appended')], mode='a')
        result, appended_bytes = self.gather()
        self.assertEqual(appended_bytes, appended)
        self.assertEqual(result['api_value']['providers'][0]['tokens'], (64 * 64 + 1) * 660)

    def test_empty_and_bounded_partial_are_separate_from_zero(self):
        empty, read = self.gather()
        self.assertEqual(read, 0)
        self.assertEqual(empty['by_project'], [])
        self.assertIsNone(empty['api_value']['total_usd'])
        self.assertFalse(empty['api_value']['partial'])
        self.write(self.transcript(), [self.claude_row('too-large-for-budget')])
        open_log = token_usage._open_log
        source_offsets = []

        @contextmanager
        def track_reads(*args):
            with open_log(*args) as (stream, info):
                self.assertIsInstance(stream, io.FileIO)
                yield stream, info
                source_offsets.append(stream.tell())

        with patch.object(token_usage, '_open_log', track_reads):
            partial, read = self.gather(budget=64)
        self.assertEqual(source_offsets, [read])
        self.assertLessEqual(read, 64)
        self.assertTrue(partial['api_value']['partial'])
        self.assertIsNone(partial['api_value']['providers'][0]['tokens'])

    def test_elapsed_reader_deadline_reports_partial(self):
        self.write(self.transcript(), [self.claude_row('past-deadline')])
        with patch.object(token_usage.time, 'monotonic', side_effect=count()):
            result, read = self.gather()
        self.assertEqual(read, 0)
        self.assertTrue(result['api_value']['partial'])
        self.assertIsNone(result['api_value']['providers'][0]['tokens'])

    def test_discovery_pages_progress_even_when_the_entry_cap_is_reached(self):
        for index in range(1, 5):
            self.write(self.transcript(index), [self.claude_row(f'page-{index}')])
        with patch.object(token_usage, 'MAX_ENTRIES', 2):
            first, first_bytes = self.gather()
            second, second_bytes = self.gather()
        self.assertGreater(first_bytes, 0)
        self.assertGreater(second_bytes, 0)
        self.assertEqual(first['api_value']['providers'][0]['tokens'], 1320)
        self.assertEqual(second['api_value']['providers'][0]['tokens'], 2640)

    def test_streaming_snapshots_across_china_midnight_are_consistent_after_restart(self):
        midnight = self.at.replace(hour=0, minute=0, second=0, microsecond=0)
        self.write(self.transcript(), [
            self.claude_row('streamed', at=midnight - datetime.timedelta(milliseconds=1), output=100),
            self.claude_row('streamed', at=midnight + datetime.timedelta(milliseconds=1)),
        ])
        first, _ = self.gather(now=midnight.timestamp())
        self.assertEqual(first['api_value']['providers'][0]['tokens'], 560)
        next_scan, read = self.gather(now=midnight.timestamp() + 1)
        self.assertGreater(read, 0)
        self.assertEqual(next_scan['api_value']['providers'][0]['tokens'], 660)
        later = (midnight + datetime.timedelta(days=6, seconds=1)).timestamp()
        warm, read = self.gather(now=later)
        self.assertEqual(read, 0)
        cold = sqlite3.connect(':memory:')
        self.addCleanup(cold.close)
        clean, _ = token_usage.collect(cold, home=self.home, owner=os.getuid(), now=later,
                                       registered=('alpha', 'beta', 'idle'))
        # The 7-day projection matches a cold restart identically, including the 7-day daily window.
        self.assertEqual({k: v for k, v in warm.items() if k != 'daily'},
                         {k: v for k, v in clean.items() if k != 'daily'})
        self.assertEqual(warm['daily'][-7:], clean['daily'][-7:])
        # Warm cache retains aged history for D-1 as 0 (not ghost 560); cold cache marks unobserved history unavailable.
        self.assertEqual(warm['daily'][6]['providers']['claude']['tokens'], 0)
        self.assertFalse(warm['daily'][6]['providers']['claude']['partial'])
        self.assertIsNone(clean['daily'][6]['providers']['claude']['tokens'])
        self.assertTrue(clean['daily'][6]['providers']['claude']['partial'])
        self.assertEqual(warm['api_value']['providers'][0]['tokens'], 660)

    def test_codex_rebuild_clock_skew_does_not_discard_indexed_counters(self):
        thread, rollout = self.rollout(1)
        usage = {'input_tokens': 100, 'output_tokens': 20, 'total_tokens': 120}
        self.write(rollout, [
            self.codex_row('session_meta', id=thread, cwd=str(self.home / 'dev/alpha')),
            self.codex_row('turn_context', model='gpt-6.2-sol'),
            self.codex_row('event_msg', type='token_count', info={
                'total_token_usage': usage, 'last_token_usage': usage,
            }),
            self.codex_row('token_usage_record', thread_id=thread, response_id='resp_new',
                           model='gpt-6.2-sol', usage=usage),
        ])
        reported_at = self.at.timestamp()

        delayed, initial = self.gather(now=reported_at - 180)
        self.assertGreater(initial, 0)
        self.assertIsNone(delayed['api_value']['providers'][1]['tokens'])

        ahead, read_ahead = self.gather(now=reported_at + 8 * 86400, budget=0)
        self.assertEqual(read_ahead, 0)
        self.assertIsNone(ahead['api_value']['providers'][1]['tokens'])

        current, reread = self.gather(now=reported_at + 1, budget=0)
        self.assertEqual(reread, 0)
        self.assertEqual(current['api_value']['providers'][1]['tokens'], 240)

    def test_codex_retention_ages_old_counters_without_using_up_the_event_cap(self):
        thread, rollout = self.rollout(1)
        usage = {'input_tokens': 100, 'output_tokens': 20, 'total_tokens': 120}
        old = self.codex_row('token_usage_record', thread_id=thread, response_id='resp_old',
                             model='gpt-6.2-sol', usage=usage)
        old['timestamp'] = (self.at - datetime.timedelta(days=9)).isoformat()
        self.write(rollout, [
            self.codex_row('session_meta', id=thread, cwd=str(self.home / 'dev/alpha')),
            old,
            self.codex_row('token_usage_record', thread_id=thread, response_id='resp_new',
                           model='gpt-6.2-sol', usage=usage),
        ])
        with patch.object(token_usage, 'MAX_EVENTS', 1):
            current, _ = self.gather()
        self.assertEqual(current['api_value']['providers'][1]['tokens'], 120)
        self.assertFalse(current['api_value']['providers'][1]['partial'])

    def test_codex_fork_history_and_context_markers_count_new_calls_once(self):
        parent_id, parent = self.rollout(1)
        child_id, child = self.rollout(2)
        legacy_id, legacy = self.rollout(3)
        last = {'input_tokens': 100, 'output_tokens': 20, 'cached_input_tokens': 60, 'total_tokens': 120}
        baseline = {'input_tokens': 0, 'output_tokens': 0, 'total_tokens': 200_000}

        def count(total, recent=last):
            return self.codex_row('event_msg', type='token_count', info={
                'total_token_usage': total, 'last_token_usage': recent,
            })

        def session(thread, **fork):
            return self.codex_row('session_meta', id=thread, cwd=str(self.home / 'dev/alpha'), **fork)

        def response(thread, key):
            return self.codex_row('token_usage_record', thread_id=thread, response_id=key,
                                  model='gpt-6.2-sol', usage=last)

        context = self.codex_row('turn_context', model='gpt-6.2-sol')
        inherited = [context, response(parent_id, 'resp_parent'), count(last)]
        self.write(parent, [session(parent_id), *inherited])
        self.write(child, [session(child_id, forked_from_id=parent_id), *inherited,
                           self.codex_row('event_msg', type='thread_settings_applied', thread_id=child_id),
                           response(child_id, 'resp_child'), count({key: n * 2 for key, n in last.items()})])
        self.write(legacy, [session(legacy_id, forked_from_id=parent_id), context, count(last),
                            self.codex_row('event_msg', type='thread_settings_applied', thread_id=legacy_id),
                            count(baseline, baseline), count(dict(last, total_tokens=200_120))])
        result, _ = self.gather()
        codex = result['api_value']['providers'][1]
        self.assertEqual(codex['tokens'], 360)
        self.assertEqual(codex['usd'], .000858)
        self.assertFalse(codex['partial'])

    def test_1288_new_and_retired_model_prices(self):
        counts = (1_000_000, 1_000_000, 1_000_000, 0, 0)
        for provider, model, usd in (
            ('claude', 'claude-opus-5-6', '24.20'), ('claude', 'claude-opus-5-5', '24.20'),
            ('claude', 'claude-sonnet-5-6', '12.10'), ('claude', 'claude-sonnet-5-5', '12.10'),
            ('agy', 'gemini-helium', '9.075'), ('agy', 'gemini-4-hydrogen', '9.075'),
        ):
            with self.subTest(provider=provider, model=model):
                self.assertEqual(token_prices.estimate_nano_usd(provider, model, counts),
                                 int(Decimal(usd) * 1_000_000_000))
        for model in ('gpt-6.1-terra', 'gpt-6-luna'):
            self.assertIsNotNone(token_prices.estimate_nano_usd('codex', model, (1000, 1000, 1000, 0, 0)))
        self.assertGreater(token_prices.AS_OF, '2026-12-12', 'a new pin re-prices usage recorded before the new rates')

    def test_gpt63_astra_prices_short_and_long_context_and_keeps_historical_62(self):
        short_counts = (50_000, 10_000, 200_000, 20_000, 2_000)  # 272,000 prompt tokens (at threshold)
        long_counts = (50_001, 10_000, 200_000, 20_000, 2_000)   # 272,001 prompt tokens (above threshold)
        # Short: 50k*$8 + 10k*$40 + 200k*$0.40 + 20k*$10 + 2k*$20 = $1.12
        expected_short = 1_120_000_000
        # Long: 50,001*$16 + 10k*$60 + 200k*$0.80 + 20k*$20 + 2k*$40 = $2.040016
        expected_long = 2_040_016_000
        for model in ('gpt-6.3-astra', 'gpt-6.2-astra'):
            with self.subTest(model=model):
                self.assertEqual(token_prices.estimate_nano_usd('codex', model, short_counts), expected_short)
                self.assertEqual(token_prices.estimate_nano_usd('codex', model, long_counts), expected_long)

        thread, rollout = self.rollout(9)
        self.write(rollout, [
            self.codex_row('session_meta', id=thread, cwd=str(self.home / 'worktrees/alpha/astra-63')),
            # Short 6.3 (272,000 input): 52k*$8 + 10k*$40 + 200k*$0.40 + 20k*$10 = $1.096
            self.codex_row('token_usage_record', thread_id=thread, response_id='resp-63-short',
                           model='gpt-6.3-astra', usage={
                               'input_tokens': 272_000, 'output_tokens': 10_000,
                               'cached_input_tokens': 200_000, 'cache_write_input_tokens': 20_000,
                               'total_tokens': 282_000,
                           }),
            # Long 6.3 (272,001 input): 52,001*$16 + 10k*$60 + 200k*$0.80 + 20k*$20 = $1.992016
            self.codex_row('token_usage_record', thread_id=thread, response_id='resp-63-long',
                           model='gpt-6.3-astra', usage={
                               'input_tokens': 272_001, 'output_tokens': 10_000,
                               'cached_input_tokens': 200_000, 'cache_write_input_tokens': 20_000,
                               'total_tokens': 282_001,
                           }),
            # Historical 6.2 (100,000 input): 50k*$8 + 5k*$40 + 50k*$0.40 = $0.62
            self.codex_row('token_usage_record', thread_id=thread, response_id='resp-62-hist',
                           model='gpt-6.2-astra', usage={
                               'input_tokens': 100_000, 'output_tokens': 5_000,
                               'cached_input_tokens': 50_000, 'total_tokens': 105_000,
                           }),
        ])
        result, _ = self.gather()
        self.assertEqual(result['prices_as_of'], token_prices.AS_OF)
        codex = result['api_value']['providers'][1]
        self.assertEqual(codex['tokens'], 669_001)
        self.assertEqual(codex['unpriced'], [])
        self.assertEqual(result['api_value']['left_out_tokens'], 0)
        self.assertAlmostEqual(codex['usd'], 3.708016, places=9)
        self.assertAlmostEqual(result['api_value']['total_usd'], 3.708016, places=9)

    def test_agy_measured_prices_claude_routing_unknown_models_and_dedup(self):
        ts = self.at.timestamp()
        expired_ts = (self.at - datetime.timedelta(days=8)).timestamp()
        # DB 1 (worktrees/alpha/agy-task): Neon + Hydrogen + expired + duplicate response ID
        self.write_agy_db(self.agy_db(1), str(self.home / 'worktrees/alpha/agy-task'), [
            (0, 3, _agy_step_metadata(at=expired_ts, model_enum=1532, fresh=5000, output=500,
                                      thinking=400, visible=100, response_id='resp-expired')),
            # Neon: 100k in ($0.30) + 20k out incl thinking ($0.30) + 200k cache read ($0.03) = $0.63
            (1, 3, _agy_step_metadata(at=ts, model_enum=1533, fresh=100_000, output=20_000,
                                      cache_read=200_000, thinking=15_000, visible=5_000, response_id='_resp-neon-1')),
            # Duplicate response ID must not double-count
            (2, 3, _agy_step_metadata(at=ts, model_enum=1533, fresh=100_000, output=20_000,
                                      cache_read=200_000, thinking=15_000, visible=5_000, response_id='_resp-neon-1')),
            # Hydrogen: 100k in ($0.15) + 20k out ($0.15) + 200k cache read ($0.015) = $0.315
            (3, 3, _agy_step_metadata(at=ts, model_enum=1525, fresh=100_000, output=20_000,
                                      cache_read=200_000, thinking=10_000, visible=10_000, response_id='-resp-hydro-1')),
        ])
        # DB 2 (dev/beta): agy-routed Claude Opus 5.5 + Sonnet 5.5 + unknown enum 9999
        self.write_agy_db(self.agy_db(2), str(self.home / 'dev/beta'), [
            # Opus 5.5: 50k in ($0.20) + 10k out ($0.20) + 100k cache read ($0.02) = $0.42
            (0, 3, _agy_step_metadata(at=ts, model_enum=1402, fresh=50_000, output=10_000,
                                      cache_read=100_000, provider_enum=26, visible=10_000, response_id='resp-opus-1')),
            # Sonnet 5.5: 50k in ($0.10) + 10k out ($0.10) + 100k cache read ($0.01) = $0.21
            (1, 3, _agy_step_metadata(at=ts, model_enum=1405, fresh=50_000, output=10_000,
                                      cache_read=100_000, provider_enum=26, visible=10_000, response_id='resp-sonnet-1')),
            # Unknown enum 9999: counted (30k tokens), unpriced
            (2, 3, _agy_step_metadata(at=ts, model_enum=9999, fresh=20_000, output=5_000,
                                      cache_read=5_000, thinking=3_000, visible=2_000, response_id='resp-unk-1')),
        ])

        connect_calls = []
        real_connect = agy_token_usage.sqlite3.connect

        def spy_connect(target, *args, **kwargs):
            connect_calls.append((target, kwargs.get('uri')))
            return real_connect(target, *args, **kwargs)

        with patch.object(agy_token_usage.sqlite3, 'connect', side_effect=spy_connect):
            result, bytes_read = self.gather()

        self.assertGreater(bytes_read, 0)
        self.assertEqual(len(connect_calls), 2)
        for target, uri_flag in connect_calls:
            self.assertTrue(uri_flag)
            self.assertIn('mode=ro&immutable=1', target)
        self.assertEqual(result['prices_as_of'], token_prices.AS_OF)

        claude, codex, agy = result['api_value']['providers']
        # Agy-routed Opus/Sonnet 5.5 must NOT be counted in native Claude.
        self.assertIsNone(claude['tokens'])
        self.assertIsNone(codex['tokens'])
        # Total agy tokens: alpha 640_000 + beta (160_000 + 160_000 + 30_000) = 990_000
        self.assertEqual(agy['tokens'], 990_000)
        # Total agy USD: 0.63 + 0.315 + 0.42 + 0.21 = 1.575
        self.assertAlmostEqual(agy['usd'], 1.575, places=9)
        self.assertAlmostEqual(result['api_value']['total_usd'], 1.575, places=9)
        self.assertTrue(agy['cache_write_unsplit'])
        self.assertFalse(agy['partial'])
        self.assertEqual(agy['unpriced'], [{'model': 'agy-model-9999', 'tokens': 30_000}])
        self.assertEqual(result['api_value']['left_out_tokens'], 30_000)
        self.assertEqual(result['by_project'], [
            {'project': 'alpha', 'usd': .945, 'claude_tokens': None, 'codex_tokens': None, 'agy_tokens': 640_000,
             'claude_share_percent': None, 'codex_share_percent': None, 'agy_share_percent': 65},
            {'project': 'beta', 'usd': .63, 'claude_tokens': None, 'codex_tokens': None, 'agy_tokens': 350_000,
             'claude_share_percent': None, 'codex_share_percent': None, 'agy_share_percent': 35},
        ])
        self.assertEqual(result['top_worktrees'], [{'worktree': 'alpha/agy-task', 'usd': .945}])
        self.assertEqual(result['idle_projects'], ['idle'])

        # Second read with unchanged DBs reads 0 bytes and does not reopen SQLite.
        connect_calls.clear()
        with patch.object(agy_token_usage.sqlite3, 'connect', side_effect=spy_connect):
            repeat, repeat_bytes = self.gather()
        self.assertEqual(repeat_bytes, 0)
        self.assertEqual(connect_calls, [])
        self.assertEqual(repeat, result)

    def test_agy_gemini_only_omits_claude_cache_write_flag_and_rejects_bad_counters(self):
        ts = self.at.timestamp()
        self.write_agy_db(self.agy_db(1), str(self.home / 'dev/alpha'), [
            (0, 3, _agy_step_metadata(at=ts, model_enum=1532, fresh=10_000, output=1_000,
                                      thinking=800, visible=200, response_id='resp-good')),
            # Corrupted output split (f3 != f9 + f10): must be rejected and mark partial.
            (1, 3, _agy_step_metadata(at=ts, model_enum=1532, fresh=10_000, output=9_999,
                                      thinking=800, visible=200, response_id='resp-bad')),
        ])
        result, _ = self.gather()
        agy = result['api_value']['providers'][2]
        self.assertEqual(agy['tokens'], 11_000)
        self.assertAlmostEqual(agy['usd'], .045, places=9)
        self.assertNotIn('cache_write_unsplit', agy)
        self.assertTrue(agy['partial'])

    def test_agy_incremental_append_budget_resumption_and_links_refused(self):
        ts = self.at.timestamp()
        db_path = self.agy_db(1)
        self.write_agy_db(db_path, str(self.home / 'dev/alpha'), [
            (idx, 3, _agy_step_metadata(at=ts, model_enum=1532, fresh=1_000, output=100,
                                        thinking=60, visible=40, response_id=f'resp-step-{idx}'))
            for idx in range(6)
        ])
        # Symlink and hardlink must be refused (mark partial, never counted).
        foreign = self.home / 'foreign.db'
        self.write_agy_db(foreign, str(self.home / 'dev/beta'), [
            (0, 3, _agy_step_metadata(at=ts, model_enum=1532, fresh=99_000, output=1_000,
                                      thinking=600, visible=400, response_id='resp-foreign')),
        ])
        self.agy_db(2).symlink_to(foreign)
        os.link(foreign, self.agy_db(3))

        # Tight budget partially reads DB 1 across multiple scans and makes steady progress.
        first, b1 = self.gather(budget=260)
        self.assertGreater(b1, 0)
        self.assertTrue(first['api_value']['providers'][2]['partial'])
        t1 = first['api_value']['providers'][2]['tokens'] or 0
        self.assertLess(t1, 6 * 1_100)

        # Remove links so final scan can reach non-partial completion.
        self.agy_db(2).unlink()
        self.agy_db(3).unlink()
        for _ in range(10):
            res, _ = self.gather(budget=260)
            if not res['api_value']['providers'][2]['partial']:
                break
        self.assertFalse(res['api_value']['providers'][2]['partial'])
        self.assertEqual(res['api_value']['providers'][2]['tokens'], 6 * 1_100)
        self.assertEqual(self.gather()[1], 0)

        # Append a new step and verify only the appended step is read.
        con = sqlite3.connect(db_path)
        try:
            con.execute(
                'INSERT INTO steps VALUES (?, 15, 3, ?)',
                (6, _agy_step_metadata(at=ts, model_enum=1532, fresh=1_000, output=100,
                                       thinking=60, visible=40, response_id='resp-step-6')),
            )
            con.commit()
        finally:
            con.close()
        appended, b_append = self.gather()
        self.assertGreater(b_append, 0)
        self.assertLess(b_append, 300)
        self.assertEqual(appended['api_value']['providers'][2]['tokens'], 7 * 1_100)
        self.assertFalse(appended['api_value']['providers'][2]['partial'])

    def test_agy_active_wal_lag_checkpoint_recovery_and_race_resilience(self):
        ts = self.at.timestamp()
        db_path = self.agy_db(1)
        writer = self.write_agy_db(db_path, str(self.home / 'dev/alpha'), [
            (0, 3, _agy_step_metadata(at=ts, model_enum=1532, fresh=1_000, output=100,
                                      thinking=60, visible=40, response_id='resp-wal-0')),
            # Running step (status=2, no f9 yet) that will complete later.
            (1, 2, _pb_bytes(1, _pb_timestamp(ts))),
        ], wal=True)
        self.addCleanup(writer.close)
        # Checkpoint step 0 into main .db, then write step 1 completion into -wal only.
        writer.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        writer.execute(
            'UPDATE steps SET status = 3, metadata = ? WHERE idx = 1',
            (_agy_step_metadata(at=ts, model_enum=1532, fresh=2_000, output=200,
                                thinking=120, visible=80, response_id='resp-wal-1'),),
        )
        writer.commit()
        self.assertTrue((self.agy / (db_path.name + '-wal')).stat().st_size > 0)

        # Scan 1 sees checkpointed step 0 and marks agy partial due to active -wal.
        lagged, b1 = self.gather()
        self.assertGreater(b1, 0)
        self.assertEqual(lagged['api_value']['providers'][2]['tokens'], 1_100)
        self.assertTrue(lagged['api_value']['providers'][2]['partial'])

        # Scan 2 while main .db is unchanged reads 0 bytes and stays partial.
        still_lagged, b2 = self.gather()
        self.assertEqual(b2, 0)
        self.assertEqual(still_lagged['api_value']['providers'][2]['tokens'], 1_100)
        self.assertTrue(still_lagged['api_value']['providers'][2]['partial'])

        # Checkpoint & close writer so -wal clears; simulate a transient DatabaseError first.
        writer.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        writer.close()

        with patch.object(agy_token_usage.sqlite3, 'connect', side_effect=sqlite3.DatabaseError('checkpoint race')):
            raced, _ = self.gather()
        self.assertEqual(raced['api_value']['providers'][2]['tokens'], 1_100)
        self.assertTrue(raced['api_value']['providers'][2]['partial'])

        # Next scan recovers cleanly, picks up step 1, and clears partial.
        recovered, b3 = self.gather()
        self.assertGreater(b3, 0)
        self.assertEqual(recovered['api_value']['providers'][2]['tokens'], 3_300)
        self.assertFalse(recovered['api_value']['providers'][2]['partial'])

    def test_agy_pending_rows_skipped_until_finalized_without_provisional_counts(self):
        ts = self.at.timestamp()
        db_path = self.agy_db(1)
        writer = self.write_agy_db(db_path, str(self.home / 'dev/alpha'), [
            (0, 3, _agy_step_metadata(at=ts, model_enum=1532, fresh=1_000, output=100,
                                      thinking=60, visible=40, response_id='resp-done-0')),
            # Pending status=2 with nonzero provisional counters must NOT be counted before finalization.
            (1, 2, _agy_step_metadata(at=ts, model_enum=1532, fresh=5_000, output=500,
                                      thinking=300, visible=200, response_id='resp-prov-1')),
            # Pending status=2 with nonzero provisional counters and no response_id yet.
            (2, 2, _agy_step_metadata(at=ts, model_enum=1532, fresh=4_000, output=400,
                                      thinking=240, visible=160, response_id=None)),
            # Pending status=2 without usage yet.
            (3, 2, _pb_bytes(1, _pb_timestamp(ts))),
            # Never-completed status=2 step must not stall later rows or repeat scans.
            (4, 2, _pb_bytes(1, _pb_timestamp(ts))),
            # Completed step AFTER pending rows.
            (5, 3, _agy_step_metadata(at=ts, model_enum=1532, fresh=2_000, output=200,
                                      thinking=120, visible=80, response_id='resp-done-5')),
        ], wal=True)
        self.addCleanup(writer.close)
        writer.execute('PRAGMA wal_checkpoint(TRUNCATE)')

        # Finalize pending steps 1, 2, 3 in -wal only (with final counts lower than provisional) and append step 6.
        writer.execute(
            'UPDATE steps SET status = 3, metadata = ? WHERE idx = 1',
            (_agy_step_metadata(at=ts, model_enum=1532, fresh=3_000, output=300,
                                thinking=180, visible=120, response_id='resp-prov-1'),),
        )
        writer.execute(
            'UPDATE steps SET status = 3, metadata = ? WHERE idx = 2',
            (_agy_step_metadata(at=ts, model_enum=1532, fresh=2_000, output=200,
                                thinking=120, visible=80, response_id='resp-final-2'),),
        )
        writer.execute(
            'UPDATE steps SET status = 3, metadata = ? WHERE idx = 3',
            (_agy_step_metadata(at=ts, model_enum=1532, fresh=1_000, output=100,
                                thinking=60, visible=40, response_id='resp-final-3'),),
        )
        writer.execute(
            'INSERT INTO steps VALUES (6, 15, 3, ?)',
            (_agy_step_metadata(at=ts, model_enum=1532, fresh=500, output=50,
                                thinking=30, visible=20, response_id='resp-done-6'),),
        )
        writer.commit()

        # Scan 1 sees only checkpointed finalized steps 0 (1,100) and 5 (2,200); zero provisional counts or prices.
        first, b1 = self.gather()
        self.assertGreater(b1, 0)
        agy1 = first['api_value']['providers'][2]
        self.assertEqual(agy1['tokens'], 3_300)
        self.assertAlmostEqual(agy1['usd'], .0135, places=9)
        self.assertTrue(agy1['partial'])
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM events WHERE provider = 'agy'").fetchone()[0],
            2,
        )

        # Checkpoint & close so finalized steps become visible in the stable main DB snapshot.
        writer.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        writer.close()

        second, b2 = self.gather()
        self.assertGreater(b2, 0)
        # Finalized totals: 0 (1,100) + 1 (3,300) + 2 (2,200) + 3 (1,100) + 5 (2,200) + 6 (550) = 10,450.
        agy2 = second['api_value']['providers'][2]
        self.assertEqual(agy2['tokens'], 10_450)
        self.assertAlmostEqual(agy2['usd'], .04275, places=9)
        self.assertFalse(agy2['partial'])
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM events WHERE provider = 'agy'").fetchone()[0],
            6,
        )

        # Unchanged DB with never-completed idx=4 reads 0 bytes on repeat scan.
        repeat, b3 = self.gather()
        self.assertEqual(b3, 0)
        self.assertEqual(repeat['api_value']['providers'][2]['tokens'], 10_450)

        # Separate clean DB with a never-completed status=2 step completes cleanly and reads 0 bytes on repeat.
        clean_path = self.agy_db(2)
        self.write_agy_db(clean_path, str(self.home / 'dev/beta'), [
            (0, 2, _pb_bytes(1, _pb_timestamp(ts))),
            (1, 3, _agy_step_metadata(at=ts, model_enum=1532, fresh=1_000, output=100,
                                      thinking=60, visible=40, response_id='resp-clean-1')),
        ])
        clean_res, _ = self.gather()
        self.assertEqual(clean_res['api_value']['providers'][2]['tokens'], 10_450 + 1_100)
        self.assertFalse(clean_res['api_value']['providers'][2]['partial'])
        self.assertEqual(self.gather()[1], 0)

    def test_agy_pending_past_64_cap_and_finalized_compaction_statuses(self):
        ts = self.at.timestamp()
        db_path = self.agy_db(1)
        non_final = (0, 1, 2, 4, 8)
        steps = []
        for idx in range(70):
            st = non_final[idx % len(non_final)]
            # Include nonzero provisional counters on some pending rows to prove none are counted early.
            meta = (
                _agy_step_metadata(at=ts, model_enum=1532, fresh=9_000, output=900,
                                   thinking=500, visible=400, response_id=f'resp-pending-{idx}')
                if idx % 7 == 0 else _pb_bytes(1, _pb_timestamp(ts))
            )
            steps.append((idx, st, meta))
        # Finalized rows past index 64: status=3 (done) and status=5 (compacted finalized history).
        steps.append((70, 3, _agy_step_metadata(at=ts, model_enum=1532, fresh=1_000, output=100,
                                                thinking=60, visible=40, response_id='resp-done-70')))
        steps.append((71, 5, _agy_step_metadata(at=ts, model_enum=1532, fresh=2_000, output=200,
                                                thinking=120, visible=80, response_id='resp-compact-71')))
        writer = self.write_agy_db(db_path, str(self.home / 'dev/alpha'), steps, wal=True)
        self.addCleanup(writer.close)
        writer.execute('PRAGMA wal_checkpoint(TRUNCATE)')

        # Scan 1: only finalized rows 70 (1,100) and 71 (2,200) counted; none of 0..69 recorded.
        first, b1 = self.gather()
        self.assertGreater(b1, 0)
        agy1 = first['api_value']['providers'][2]
        self.assertEqual(agy1['tokens'], 3_300)
        self.assertAlmostEqual(agy1['usd'], .0135, places=9)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM events WHERE provider = 'agy'").fetchone()[0],
            2,
        )

        # Unchanged repeat scan reads 0 bytes and does not reopen SQLite.
        with patch.object(agy_token_usage.sqlite3, 'connect', side_effect=AssertionError('should not reopen')):
            unchanged, b_same = self.gather()
        self.assertEqual(b_same, 0)
        self.assertEqual(unchanged, first)

        # Finalize pending rows past the old 64-entry cap across all confirmed final statuses (3, 5, 6, 7).
        for idx, status, fresh, out, rid in (
            (66, 3, 1_000, 100, 'resp-final-66'),
            (67, 6, 1_000, 100, 'resp-cancel-67'),
            (68, 5, 2_000, 200, 'resp-compact-68'),
            (69, 7, 1_000, 100, 'resp-err-69'),
        ):
            writer.execute(
                'UPDATE steps SET status = ?, metadata = ? WHERE idx = ?',
                (status, _agy_step_metadata(at=ts, model_enum=1532, fresh=fresh, output=out,
                                            thinking=out // 2, visible=out - out // 2, response_id=rid), idx),
            )
        writer.commit()
        writer.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        writer.close()

        # Scan 2 picks up all 4 newly finalized rows past 64 with no loss and no duplicates.
        second, b2 = self.gather()
        self.assertGreater(b2, 0)
        agy2 = second['api_value']['providers'][2]
        # 70 (1,100) + 71 (2,200) + 66 (1,100) + 67 (1,100) + 68 (2,200) + 69 (1,100) = 8,800
        self.assertEqual(agy2['tokens'], 8_800)
        self.assertAlmostEqual(agy2['usd'], .036, places=9)
        self.assertFalse(agy2['partial'])
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM events WHERE provider = 'agy'").fetchone()[0],
            6,
        )

        # Repeated unchanged scan reads 0 bytes and does not reopen SQLite.
        with patch.object(agy_token_usage.sqlite3, 'connect', side_effect=AssertionError('should not reopen')):
            again, b_again = self.gather()
        self.assertEqual(b_again, 0)
        self.assertEqual(again, second)

    def test_agy_pending_malformed_and_timestampless_skipped_then_counted_on_finalization(self):
        ts = self.at.timestamp()
        db_path = self.agy_db(1)
        writer = self.write_agy_db(db_path, str(self.home / 'dev/alpha'), [
            (0, 3, _agy_step_metadata(at=ts, model_enum=1532, fresh=1_000, output=100,
                                      thinking=60, visible=40, response_id='resp-base-0')),
            # Pending status=2 with malformed protobuf.
            (1, 2, b'\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff'),
            # Pending status=2 with valid usage counters but no timestamp.
            (2, 2, _agy_step_metadata(at=None, model_enum=1532, fresh=5_000, output=500,
                                      thinking=300, visible=200, response_id='resp-pending-nots-2')),
            # Pending status=8 (in-flight streaming) with provisional counters and no timestamp.
            (3, 8, _agy_step_metadata(at=None, model_enum=1532, fresh=4_000, output=400,
                                      thinking=240, visible=160, response_id='resp-pending-nots-3')),
            # Finalized row after pending rows.
            (4, 3, _agy_step_metadata(at=ts, model_enum=1532, fresh=2_000, output=200,
                                      thinking=120, visible=80, response_id='resp-base-4')),
        ], wal=True)
        self.addCleanup(writer.close)
        writer.execute('PRAGMA wal_checkpoint(TRUNCATE)')

        # Scan 1: pending malformed/timestamp-less rows produce no counts/prices and do not stall idx=4.
        first, b1 = self.gather()
        self.assertGreater(b1, 0)
        agy1 = first['api_value']['providers'][2]
        self.assertEqual(agy1['tokens'], 3_300)
        self.assertAlmostEqual(agy1['usd'], .0135, places=9)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM events WHERE provider = 'agy'").fetchone()[0],
            2,
        )

        # Unchanged repeat scan reads 0 bytes.
        with patch.object(agy_token_usage.sqlite3, 'connect', side_effect=AssertionError('should not reopen')):
            self.assertEqual(self.gather()[1], 0)

        # Finalize idx=1, 2, 3 in place with complete valid metadata and response timestamps.
        for idx, fresh, out, rid in (
            (1, 1_000, 100, 'resp-final-1'),
            (2, 2_000, 200, 'resp-final-2'),
            (3, 3_000, 300, 'resp-final-3'),
        ):
            writer.execute(
                'UPDATE steps SET status = 3, metadata = ? WHERE idx = ?',
                (_agy_step_metadata(at=ts, model_enum=1532, fresh=fresh, output=out,
                                    thinking=out // 2, visible=out - out // 2, response_id=rid), idx),
            )
        writer.commit()
        writer.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        writer.close()

        # Scan 2 picks up all 3 finalized rows with no lost counts and no duplicates.
        second, b2 = self.gather()
        self.assertGreater(b2, 0)
        agy2 = second['api_value']['providers'][2]
        # 0 (1,100) + 1 (1,100) + 2 (2,200) + 3 (3,300) + 4 (2,200) = 9,900
        self.assertEqual(agy2['tokens'], 9_900)
        self.assertAlmostEqual(agy2['usd'], .0405, places=9)
        self.assertFalse(agy2['partial'])
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM events WHERE provider = 'agy'").fetchone()[0],
            5,
        )
        with patch.object(agy_token_usage.sqlite3, 'connect', side_effect=AssertionError('should not reopen')):
            again, b_again = self.gather()
        self.assertEqual(b_again, 0)
        self.assertEqual(again, second)

    def test_agy_malformed_and_timestampless_final_rows_repaired_in_place(self):
        ts = self.at.timestamp()
        db_path = self.agy_db(1)
        writer = self.write_agy_db(db_path, str(self.home / 'dev/alpha'), [
            (0, 3, _agy_step_metadata(at=ts, model_enum=1532, fresh=1_000, output=100,
                                      thinking=60, visible=40, response_id='resp-ok-0')),
            # Final status=3 with malformed protobuf.
            (1, 3, b'\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff'),
            # Final status=3 with valid usage counters but no response timestamp.
            (2, 3, _agy_step_metadata(at=None, model_enum=1532, fresh=5_000, output=500,
                                      thinking=300, visible=200, response_id='resp-nots-2')),
            # Final status=3 with inconsistent output counters.
            (3, 3, _agy_step_metadata(at=ts, model_enum=1532, fresh=5_000, output=9_999,
                                      thinking=300, visible=200, response_id='resp-badcnt-3')),
            # Valid final row after broken rows.
            (4, 3, _agy_step_metadata(at=ts, model_enum=1532, fresh=2_000, output=200,
                                      thinking=120, visible=80, response_id='resp-ok-4')),
        ], wal=True)
        self.addCleanup(writer.close)
        writer.execute('PRAGMA wal_checkpoint(TRUNCATE)')

        # Scan 1: broken final rows are skipped without recording counts/prices and mark partial.
        first, b1 = self.gather()
        self.assertGreater(b1, 0)
        agy1 = first['api_value']['providers'][2]
        self.assertEqual(agy1['tokens'], 3_300)
        self.assertAlmostEqual(agy1['usd'], .0135, places=9)
        self.assertTrue(agy1['partial'])
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM events WHERE provider = 'agy'").fetchone()[0],
            2,
        )

        # Repeated unchanged scan reads 0 bytes, does not reopen SQLite, and preserves partial.
        with patch.object(agy_token_usage.sqlite3, 'connect', side_effect=AssertionError('should not reopen')):
            unchanged, b_same = self.gather()
        self.assertEqual(b_same, 0)
        self.assertEqual(unchanged, first)
        self.assertTrue(unchanged['api_value']['providers'][2]['partial'])

        # Repair idx=1, 2, 3 in place with complete valid metadata and response timestamps.
        for idx, fresh, out, rid in (
            (1, 1_000, 100, 'resp-repaired-1'),
            (2, 2_000, 200, 'resp-nots-2'),
            (3, 3_000, 300, 'resp-badcnt-3'),
        ):
            writer.execute(
                'UPDATE steps SET metadata = ? WHERE idx = ?',
                (_agy_step_metadata(at=ts, model_enum=1532, fresh=fresh, output=out,
                                    thinking=out // 2, visible=out - out // 2, response_id=rid), idx),
            )
        writer.commit()
        writer.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        writer.close()

        # Scan 2 picks up all 3 repaired rows, avoids duplicating 0 and 4, and clears partial.
        repaired, b2 = self.gather()
        self.assertGreater(b2, 0)
        agy2 = repaired['api_value']['providers'][2]
        self.assertEqual(agy2['tokens'], 9_900)
        self.assertAlmostEqual(agy2['usd'], .0405, places=9)
        self.assertFalse(agy2['partial'])
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM events WHERE provider = 'agy'").fetchone()[0],
            5,
        )

        # Unchanged repeat scan after repair reads 0 bytes and stays non-partial.
        with patch.object(agy_token_usage.sqlite3, 'connect', side_effect=AssertionError('should not reopen')):
            again, b_again = self.gather()
        self.assertEqual(b_again, 0)
        self.assertEqual(again, repaired)

        # Subsequent append only reads the newly appended row because base_idx advanced cleanly.
        con = sqlite3.connect(db_path)
        try:
            con.execute(
                'INSERT INTO steps VALUES (5, 15, 3, ?)',
                (_agy_step_metadata(at=ts, model_enum=1532, fresh=1_000, output=100,
                                    thinking=60, visible=40, response_id='resp-append-5'),),
            )
            con.commit()
        finally:
            con.close()
        appended, b_append = self.gather()
        self.assertGreater(b_append, 0)
        self.assertLess(b_append, 300)
        self.assertEqual(appended['api_value']['providers'][2]['tokens'], 11_000)
        self.assertFalse(appended['api_value']['providers'][2]['partial'])

    def test_agy_unresolved_workspace_retries_and_reattributes_atomically_preserving_other(self):
        ts = self.at.timestamp()
        db1 = self.agy_db(1)
        # DB 1 starts with trajectory/executor blobs that exist but contain NO usable file:// URI.
        writer = self.write_agy_db(db1, None, [
            (0, 3, _agy_step_metadata(at=ts, model_enum=1532, fresh=1_000, output=100,
                                      thinking=60, visible=40, response_id='resp-ws-0')),
        ], wal=True)
        self.addCleanup(writer.close)
        writer.execute('INSERT INTO trajectory_metadata_blob VALUES (?, ?)', ('main', _pb_bytes(2, _pb_timestamp(ts))))
        writer.execute('INSERT INTO executor_metadata VALUES (?, ?)', (0, _pb_bytes(1, b'no-uri-yet')))
        writer.commit()
        writer.execute('PRAGMA wal_checkpoint(TRUNCATE)')

        # Write real workspace URI and step 1 into -wal only.
        writer.execute(
            'INSERT OR REPLACE INTO trajectory_metadata_blob VALUES (?, ?)',
            ('main', _agy_traj_blob(str(self.home / 'worktrees/alpha/agy-wt'), ts)),
        )
        writer.execute(
            'INSERT INTO steps VALUES (1, 15, 3, ?)',
            (_agy_step_metadata(at=ts, model_enum=1532, fresh=2_000, output=200,
                                thinking=120, visible=80, response_id='resp-ws-1'),),
        )
        writer.commit()

        # Scan 1 during WAL sees no URI yet, attributes step 0 provisionally to 'other', does NOT cache 'other'.
        first, _ = self.gather()
        self.assertEqual(first['by_project'], [{
            'kind': 'unattributed', 'usd': .0045,
            'claude_tokens': None, 'codex_tokens': None, 'agy_tokens': 1_100,
            'claude_share_percent': None, 'codex_share_percent': None, 'agy_share_percent': 100,
        }])
        self.assertTrue(first['api_value']['providers'][2]['partial'])

        # Checkpoint & close writer so URI is now in main .db.
        writer.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        writer.close()

        # Simulate mid-read fstat race: reattribution + step 1 must roll back atomically together.
        real_fstat = agy_token_usage.os.fstat
        fstat_calls = [0]

        def racing_fstat(fd):
            res = real_fstat(fd)
            fstat_calls[0] += 1
            if fstat_calls[0] == 2:
                return os.stat_result((
                    res.st_mode, res.st_ino, res.st_dev, res.st_nlink, res.st_uid, res.st_gid,
                    res.st_size + 4096, res.st_atime, res.st_mtime + 1, res.st_ctime,
                ))
            return res

        with patch.object(agy_token_usage.os, 'fstat', side_effect=racing_fstat):
            raced, _ = self.gather()
        self.assertEqual(raced['by_project'][0]['kind'], 'unattributed')
        self.assertEqual(raced['by_project'][0]['agy_tokens'], 1_100)
        self.assertTrue(raced['api_value']['providers'][2]['partial'])

        # Clean Scan 2 resolves workspace and atomically reattributes step 0 + records step 1 under alpha/agy-wt.
        resolved, _ = self.gather()
        self.assertFalse(resolved['api_value']['providers'][2]['partial'])
        self.assertEqual(resolved['by_project'], [{
            'project': 'alpha', 'usd': .0135,
            'claude_tokens': None, 'codex_tokens': None, 'agy_tokens': 3_300,
            'claude_share_percent': None, 'codex_share_percent': None, 'agy_share_percent': 100,
        }])
        self.assertEqual(resolved['top_worktrees'], [{'worktree': 'alpha/agy-wt', 'usd': .0135}])

        # DB 2 has a genuine outside-home file:// URI -> validly attributed to 'other' and cached.
        db2 = self.agy_db(2)
        self.write_agy_db(db2, '/tmp/genuine-outside-project', [
            (0, 3, _agy_step_metadata(at=ts, model_enum=1532, fresh=1_000, output=100,
                                      thinking=60, visible=40, response_id='resp-other-0')),
        ])
        with_other, _ = self.gather()
        self.assertFalse(with_other['api_value']['providers'][2]['partial'])
        projects = {row.get('project') or row['kind']: row['agy_tokens'] for row in with_other['by_project']}
        self.assertEqual(projects, {'alpha': 3_300, 'unattributed': 1_100})
        # Verify genuine 'other' was cached in cursor so subsequent appends do not re-read workspace metadata.
        cursor_row = self.db.execute(
            "SELECT cursor FROM files WHERE id LIKE 'agy:%' ORDER BY size",
        ).fetchall()
        places = [json.loads(r[0]).get('place') for r in cursor_row]
        self.assertIn(['other', ''], places)
        self.assertIn(['alpha', 'alpha/agy-wt'], places)

    def test_agy_bounded_gated_reads_never_fetch_unbudgeted_blobs(self):
        ts = self.at.timestamp()
        db_path = self.agy_db(1)
        # Pad workspace blob (~40 KiB) and 8 step blobs (~50 KiB each) with unknown protobuf field 99.
        big_traj = _agy_traj_blob(str(self.home / 'dev/alpha'), ts) + _pb_bytes(99, b'w' * 40_000)
        steps = [
            (idx, 3, _agy_step_metadata(at=ts, model_enum=1532, fresh=1_000, output=100,
                                        thinking=60, visible=40, response_id=f'resp-big-{idx}')
             + _pb_bytes(99, b'm' * 50_000))
            for idx in range(8)
        ]
        con = sqlite3.connect(db_path)
        try:
            con.executescript('''
                CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER NOT NULL DEFAULT 0,
                    status INTEGER NOT NULL DEFAULT 3, metadata BLOB);
                CREATE TABLE trajectory_metadata_blob (id TEXT PRIMARY KEY DEFAULT "main", data BLOB);
                CREATE TABLE executor_metadata (idx INTEGER PRIMARY KEY, data BLOB);
            ''')
            con.execute('INSERT INTO trajectory_metadata_blob VALUES (?, ?)', ('main', big_traj))
            for idx, status, meta in steps:
                con.execute('INSERT INTO steps VALUES (?, 15, ?, ?)', (idx, status, meta))
            con.commit()
        finally:
            con.close()

        sql_log = []
        real_connect = agy_token_usage.sqlite3.connect

        def tracing_connect(target, *args, **kwargs):
            self.assertTrue(kwargs.get('uri'))
            self.assertIn('mode=ro&immutable=1', target)
            conn = real_connect(target, *args, **kwargs)
            conn.set_trace_callback(sql_log.append)
            return conn

        # 1. Budget smaller than workspace blob (10 KiB < 40 KiB): must NEVER fetch workspace or step blobs.
        with patch.object(agy_token_usage.sqlite3, 'connect', side_effect=tracing_connect):
            tiny, b_tiny = self.gather(budget=10_000)
        self.assertLessEqual(b_tiny, 10_000)
        self.assertTrue(tiny['api_value']['providers'][2]['partial'])
        self.assertIsNone(tiny['api_value']['providers'][2]['tokens'])
        self.assertEqual([s for s in sql_log if 'SELECT data FROM' in s or 'SELECT metadata FROM' in s], [])

        # 2. Practical budget (120 KiB): fits workspace (40 KiB) + 1 step (50 KiB), NOT all 8 (~400 KiB).
        sql_log.clear()
        with patch.object(agy_token_usage.sqlite3, 'connect', side_effect=tracing_connect):
            first, b1 = self.gather(budget=120_000)
        self.assertLessEqual(b1, 120_000)
        self.assertTrue(first['api_value']['providers'][2]['partial'])
        self.assertEqual(first['api_value']['providers'][2]['tokens'], 1_100)
        ws_fetches = [s for s in sql_log if 'SELECT data FROM' in s]
        step_fetches = [s for s in sql_log if 'SELECT metadata FROM' in s]
        self.assertEqual(len(ws_fetches), 1)
        self.assertEqual(len(step_fetches), 1)

        # 3. Subsequent scans with 120 KiB budget fetch at most 2 steps each and complete deterministically.
        for _ in range(8):
            sql_log.clear()
            with patch.object(agy_token_usage.sqlite3, 'connect', side_effect=tracing_connect):
                res, b = self.gather(budget=120_000)
            self.assertLessEqual(b, 120_000)
            self.assertLessEqual(len([s for s in sql_log if 'SELECT metadata FROM' in s]), 2)
            if not res['api_value']['providers'][2]['partial']:
                break
        self.assertFalse(res['api_value']['providers'][2]['partial'])
        self.assertEqual(res['api_value']['providers'][2]['tokens'], 8 * 1_100)
        self.assertEqual(self.gather()[1], 0)

    def test_agy_prior_cache_compatibility_rebuilds_cleanly(self):
        ts = self.at.timestamp()
        # Simulate a pre-#845 cache DB pinned at 2026-12-05.
        self.db.executescript('''
            CREATE TABLE files (id TEXT PRIMARY KEY, inode TEXT, stamp INTEGER,
                size INTEGER, offset INTEGER, cursor TEXT, mtime REAL);
            CREATE TABLE events (provider TEXT, event TEXT, file TEXT, at REAL,
                project TEXT, worktree TEXT, model TEXT, tokens INTEGER, nano_usd INTEGER,
                PRIMARY KEY (provider, event));
            CREATE INDEX events_file ON events(file);
            CREATE TABLE price_pin (as_of TEXT PRIMARY KEY);
            CREATE TABLE discovery (provider TEXT PRIMARY KEY, position INTEGER);
            INSERT INTO price_pin VALUES ('2026-12-05');
            INSERT INTO events VALUES ('claude', 'stale', 'f', 0, 'alpha', '', 'claude-sonnet-5-5', 999, 999);
        ''')
        self.write(self.transcript(), [self.claude_row('fresh-claude')])
        self.write_agy_db(self.agy_db(1), str(self.home / 'dev/alpha'), [
            (0, 3, _agy_step_metadata(at=ts, model_enum=1532, fresh=1_000, output=100,
                                      thinking=60, visible=40, response_id='resp-compat')),
        ])
        result, _ = self.gather()
        self.assertEqual(result['prices_as_of'], token_prices.AS_OF)
        claude, codex, agy = result['api_value']['providers']
        self.assertEqual((claude['tokens'], codex['tokens'], agy['tokens']), (660, None, 1_100))
        self.assertFalse(result['api_value']['partial'])

    @staticmethod
    def _bump_snapshot(path, before):
        after = path.stat()
        if (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns):
            os.utime(path, ns=(after.st_atime_ns, after.st_mtime_ns + 1_000_000))

    def test_agy_incomplete_finished_reply_repaired_in_place_and_non_token_steps_settled(self):
        ts = self.at.timestamp()
        ts_only = _pb_bytes(1, _pb_timestamp(ts - 1)) + _pb_bytes(8, _pb_timestamp(ts))

        # Exact a7.1 reproduction: status=3 reply (step_type=15) with timestamp only, then repaired at same idx.
        db1 = self.agy_db(1)
        self.write_agy_db(db1, str(self.home / 'dev/alpha'), [
            (0, 15, 3, ts_only),
        ])
        first, b1 = self.gather(budget=4096)
        self.assertGreater(b1, 0)
        self.assertIsNone(first['api_value']['providers'][2]['tokens'])
        self.assertTrue(first['api_value']['providers'][2]['partial'])
        self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE provider = 'agy'").fetchone()[0], 0)

        # Unchanged repeat read does not reopen SQLite and stays partial with no provisional counts.
        with patch.object(agy_token_usage.sqlite3, 'connect', side_effect=AssertionError('should not reopen')):
            same, b_same = self.gather(budget=4096)
        self.assertEqual(b_same, 0)
        self.assertEqual(same, first)

        # Repair idx=0 in place to valid 1,100 tokens.
        before = db1.stat()
        con = sqlite3.connect(db1)
        try:
            con.execute(
                'UPDATE steps SET metadata = ? WHERE idx = 0',
                (_agy_step_metadata(at=ts, model_enum=1532, fresh=1_000, output=100,
                                    thinking=60, visible=40, response_id='resp-repaired-a71'),),
            )
            con.commit()
        finally:
            con.close()
        self._bump_snapshot(db1, before)

        repaired, b2 = self.gather(budget=4096)
        self.assertGreater(b2, 0)
        agy2 = repaired['api_value']['providers'][2]
        self.assertEqual(agy2['tokens'], 1_100)
        self.assertAlmostEqual(agy2['usd'], .0045, places=9)
        self.assertFalse(agy2['partial'])
        self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE provider = 'agy'").fetchone()[0], 1)

        # Repeated read does not duplicate and reads 0 bytes.
        with patch.object(agy_token_usage.sqlite3, 'connect', side_effect=AssertionError('should not reopen')):
            repeat, b_rep = self.gather(budget=4096)
        self.assertEqual(b_rep, 0)
        self.assertEqual(repeat, repaired)
        self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE provider = 'agy'").fetchone()[0], 1)

        # Empty usage submessage (f9 with zero counts) and unknown step_type=0 without f9 stay unsettled until
        # repaired, whereas observed non-token steps (14, 17, 101, 132) settle cleanly without partial.
        db2 = self.agy_db(2)
        empty_f9 = ts_only + _pb_bytes(9, _pb_uint(1, 1532))
        self.write_agy_db(db2, str(self.home / 'dev/beta'), [
            (0, 14, 3, ts_only),
            (1, 17, 3, ts_only),
            (2, 101, 3, ts_only),
            (3, 132, 3, ts_only),
            (4, 23, 3, empty_f9),
            (5, 0, 3, ts_only),
        ])
        incomplete, _ = self.gather(budget=8192)
        self.assertEqual(incomplete['api_value']['providers'][2]['tokens'], 1_100)
        self.assertTrue(incomplete['api_value']['providers'][2]['partial'])

        before = db2.stat()
        con = sqlite3.connect(db2)
        try:
            con.execute(
                'UPDATE steps SET metadata = ? WHERE idx = 4',
                (_agy_step_metadata(at=ts, model_enum=1532, fresh=2_000, output=200,
                                    thinking=120, visible=80, response_id='resp-compact-a71'),),
            )
            con.execute(
                'UPDATE steps SET metadata = ? WHERE idx = 5',
                (_agy_step_metadata(at=ts, model_enum=1532, fresh=1_000, output=100,
                                    thinking=60, visible=40, response_id='resp-default-a71'),),
            )
            con.commit()
        finally:
            con.close()
        self._bump_snapshot(db2, before)

        fixed, _ = self.gather(budget=8192)
        self.assertEqual(fixed['api_value']['providers'][2]['tokens'], 4_400)
        self.assertFalse(fixed['api_value']['providers'][2]['partial'])
        self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE provider = 'agy'").fetchone()[0], 3)

        # Appending after settled non-token + reply steps reads only the appended step (base_idx advanced cleanly).
        before = db2.stat()
        con = sqlite3.connect(db2)
        try:
            con.execute(
                'INSERT INTO steps VALUES (6, 15, 3, ?)',
                (_agy_step_metadata(at=ts, model_enum=1532, fresh=1_000, output=100,
                                    thinking=60, visible=40, response_id='resp-append-a71'),),
            )
            con.commit()
        finally:
            con.close()
        self._bump_snapshot(db2, before)

        appended, b_append = self.gather(budget=8192)
        self.assertGreater(b_append, 0)
        self.assertLess(b_append, 300)
        self.assertEqual(appended['api_value']['providers'][2]['tokens'], 5_500)
        self.assertFalse(appended['api_value']['providers'][2]['partial'])

    def test_agy_budget_limited_sweep_resumes_across_rewrites_and_rechecks_earlier_rows(self):
        ts = self.at.timestamp()
        db_path = self.agy_db(1)
        # Exact a7.2 reproduction: 20 non-final rows (0..19) followed by one finalized row (20), budget 600.
        steps = [(idx, 15, 2, _pb_bytes(1, _pb_timestamp(ts + idx * 0.001))) for idx in range(20)]
        steps.append((20, 15, 3, _agy_step_metadata(at=ts, model_enum=1532, fresh=1_000, output=100,
                                                    thinking=60, visible=40, response_id='resp-tail-20')))
        self.write_agy_db(db_path, str(self.home / 'dev/alpha'), steps)

        def rewrite_row(idx, status, metadata):
            before = db_path.stat()
            con = sqlite3.connect(db_path)
            try:
                con.execute('UPDATE steps SET status = ?, metadata = ? WHERE idx = ?', (status, metadata, idx))
                con.commit()
            finally:
                con.close()
            self._bump_snapshot(db_path, before)

        # Scan 1 (budget=600): stops inside rows 0..19 before reaching idx=20.
        s1, b1 = self.gather(budget=600)
        self.assertGreater(b1, 0)
        self.assertLessEqual(b1, 600)
        self.assertIsNone(s1['api_value']['providers'][2]['tokens'])
        self.assertTrue(s1['api_value']['providers'][2]['partial'])

        # Rewrite idx=0 between scans: unfinished sweep must resume from saved next_idx and reach idx=20.
        seen_tail = False
        for step in range(1, 5):
            rewrite_row(0, 2, _pb_bytes(1, _pb_timestamp(ts + step)))
            res, b = self.gather(budget=600)
            self.assertLessEqual(b, 600)
            tokens = res['api_value']['providers'][2]['tokens']
            if tokens == 1_100:
                seen_tail = True
            self.assertIn(tokens, (None, 1_100))
        self.assertTrue(seen_tail)
        self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE provider = 'agy'").fetchone()[0], 1)

        # Finalize idx=0 to 2,200 tokens while continuing to rewrite idx=1 between scans:
        # idx=0 must be picked up after the forward sweep wraps, without losing or duplicating idx=20.
        rewrite_row(0, 3, _agy_step_metadata(at=ts, model_enum=1532, fresh=2_000, output=200,
                                             thinking=120, visible=80, response_id='resp-head-0'))
        seen_both = False
        for step in range(1, 8):
            res, b = self.gather(budget=600)
            self.assertLessEqual(b, 600)
            tokens = res['api_value']['providers'][2]['tokens']
            self.assertIn(tokens, (1_100, 3_300))
            if tokens == 3_300:
                seen_both = True
                break
            rewrite_row(1, 2, _pb_bytes(1, _pb_timestamp(ts + 10 + step)))
        self.assertTrue(seen_both)
        self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE provider = 'agy'").fetchone()[0], 2)

        # Snapshot changes mid-sweep, then stops changing: saved rescan must still revisit idx=1 once EOF is reached.
        # Finish the current sweep, then trigger an unfinished sweep stopped at idx=10, finalize idx=1 once,
        # advance partway forward under a smaller budget (persisting rescan=True on the new snapshot), and
        # confirm subsequent scans on the unchanged DB still wrap back to pick up idx=1.
        for _ in range(10):
            settled, _ = self.gather(budget=600)
            if not settled['api_value']['providers'][2]['partial']:
                break
        self.assertFalse(settled['api_value']['providers'][2]['partial'])

        rewrite_row(1, 2, _pb_bytes(1, _pb_timestamp(ts + 50)))
        self.gather(budget=300)
        cur = json.loads(self.db.execute("SELECT cursor FROM files WHERE id LIKE 'agy:%'").fetchone()[0])
        self.assertEqual((cur['base_idx'], cur['done'], cur['rescan']), (1, False, False))
        self.assertGreater(cur['next_idx'], cur['base_idx'])

        rewrite_row(1, 3, _agy_step_metadata(at=ts, model_enum=1532, fresh=1_000, output=100,
                                             thinking=60, visible=40, response_id='resp-head-1'))
        mid, b_mid = self.gather(budget=200)
        self.assertLessEqual(b_mid, 200)
        self.assertEqual(mid['api_value']['providers'][2]['tokens'], 3_300)
        cur = json.loads(self.db.execute("SELECT cursor FROM files WHERE id LIKE 'agy:%'").fetchone()[0])
        self.assertEqual((cur['base_idx'], cur['done'], cur['rescan']), (1, False, True))

        final = None
        for _ in range(10):
            final, b = self.gather(budget=600)
            self.assertLessEqual(b, 600)
            if not final['api_value']['providers'][2]['partial']:
                break
        self.assertIsNotNone(final)
        self.assertFalse(final['api_value']['providers'][2]['partial'])
        self.assertEqual(final['api_value']['providers'][2]['tokens'], 4_400)
        self.assertAlmostEqual(final['api_value']['providers'][2]['usd'], .018, places=9)
        self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE provider = 'agy'").fetchone()[0], 3)
        cur = json.loads(self.db.execute("SELECT cursor FROM files WHERE id LIKE 'agy:%'").fetchone()[0])
        self.assertEqual((cur['base_idx'], cur['done'], cur['rescan']), (2, True, False))

        # Final unchanged read costs 0 bytes and does not reopen SQLite or duplicate totals.
        with patch.object(agy_token_usage.sqlite3, 'connect', side_effect=AssertionError('should not reopen')):
            again, b_again = self.gather(budget=600)
        self.assertEqual(b_again, 0)
        self.assertEqual(again, final)

    def test_daily_14_days_aging_7d_floor_cache_hit_per_model_and_absent_providers(self):
        # Fix China midday so all day offsets fall cleanly on distinct China calendar dates.
        midday = self.at.replace(hour=12, minute=0, second=0, microsecond=0)
        now_ts = midday.timestamp() + 10
        day_10_ago = midday - datetime.timedelta(days=10)
        day_4_ago = midday - datetime.timedelta(days=4)
        day_2_ago = midday - datetime.timedelta(days=2)

        def c_row(key, *, at, model='claude-sonnet-5-5', fresh=100, output=200, cache_read=300, cache_write=60,
                  cwd=None):
            return {
                'type': 'assistant', 'timestamp': at.isoformat(),
                'cwd': str(cwd or (self.home / 'worktrees/alpha/task-daily')),
                'message': {'id': key, 'model': model, 'usage': {
                    'input_tokens': fresh, 'output_tokens': output,
                    'cache_read_input_tokens': cache_read, 'cache_creation_input_tokens': cache_write,
                    'cache_creation': {'ephemeral_5m_input_tokens': cache_write, 'ephemeral_1h_input_tokens': 0},
                }},
            }

        # An old transcript whose mtime is 10 days ago must NOT be discovered/read (7-day floor preserved).
        old_file = self.transcript(99)
        self.write(old_file, [c_row('old-file-day10', at=day_10_ago)])
        os.utime(old_file, (day_10_ago.timestamp(), day_10_ago.timestamp()))

        self.write(self.transcript(), [
            # Older than the 7-day floor inside an active log: skipped during scan, never indexed.
            c_row('too-old-cold', at=day_10_ago, fresh=999, output=999, cache_read=0, cache_write=0),
            # Day -4: inside the 7-day scan now; will age into days 8..14 after +6 days.
            c_row('day4', at=day_4_ago, fresh=100, output=50, cache_read=400, cache_write=0),
            # Unpriced-only day 2 days ago: tokens > 0, usd must stay None (never 0.0).
            c_row('day2-unpriced', at=day_2_ago, model='claude-unpriced', fresh=200, output=100,
                  cache_read=200, cache_write=100),
            # Today: Sonnet 5.5 + Opus 5.5.
            c_row('today-sonnet', at=midday, model='claude-sonnet-5-5', fresh=100, output=200,
                  cache_read=300, cache_write=60),
            c_row('today-opus', at=midday, model='claude-opus-5-5', fresh=50, output=100,
                  cache_read=150, cache_write=0),
        ])

        # Codex today: one priced response + one unattributed delta on the same model (gpt-6.2-sol).
        thread, rollout = self.rollout(1)
        u1 = {'input_tokens': 100, 'output_tokens': 20, 'cached_input_tokens': 60,
              'cache_write_input_tokens': 10, 'total_tokens': 120}
        u2_total = {'input_tokens': 250, 'output_tokens': 50, 'cached_input_tokens': 160,
                    'cache_write_input_tokens': 20, 'total_tokens': 300}
        # Delta from u1 -> u2_total is input=150 (fresh=40, cache_read=100, cache_write=10), output=30 != last(u1).
        self.write(rollout, [
            {'type': 'session_meta', 'timestamp': midday.isoformat(),
             'payload': {'id': thread, 'cwd': str(self.home / 'dev/beta')}},
            {'type': 'turn_context', 'timestamp': midday.isoformat(), 'payload': {'model': 'gpt-6.2-sol'}},
            {'type': 'event_msg', 'timestamp': midday.isoformat(),
             'payload': {'type': 'token_count', 'info': {'total_token_usage': u1, 'last_token_usage': u1}}},
            {'type': 'event_msg', 'timestamp': midday.isoformat(),
             'payload': {'type': 'token_count', 'info': {'total_token_usage': u2_total, 'last_token_usage': u1}}},
        ])

        result, _ = self.gather(now=now_ts)
        # Verify old_file (mtime 10 days ago) was never indexed in files.
        old_fid = 'claude:' + token_usage.hashlib.sha256(os.fsencode(old_file)).hexdigest()
        self.assertIsNone(self.db.execute('SELECT 1 FROM files WHERE id = ?', (old_fid,)).fetchone())

        daily = result['daily']
        self.assertEqual(len(daily), 14)
        self.assertEqual(daily[0]['date'], (midday - datetime.timedelta(days=13)).date().isoformat())
        self.assertEqual(daily[-1]['date'], midday.date().isoformat())
        # Cold scan: days -13..-7 have no retained history yet -> honestly unavailable/partial;
        # days -6..-1 are complete; today is partial.
        self.assertTrue(all(row['partial'] for row in daily[:7]))
        self.assertTrue(all(not row['partial'] for row in daily[7:-1]))
        self.assertTrue(daily[-1]['partial'])

        by_date = {row['date']: row['providers'] for row in daily}
        # Day -10 was outside the 7-day floor on cold scan -> unavailable (None, partial=True), never scanned.
        d10 = by_date[day_10_ago.date().isoformat()]['claude']
        self.assertIsNone(d10['tokens'])
        self.assertIsNone(d10['usd'])
        self.assertTrue(d10['partial'])
        # Day -4: inside 7-day scan (cache hit = 400 / 500 = 0.8).
        d4 = by_date[day_4_ago.date().isoformat()]['claude']
        self.assertEqual((d4['tokens'], d4['fresh_tokens'], d4['output_tokens'],
                          d4['cache_read_tokens'], d4['cache_write_tokens'], d4['input_tokens']),
                         (550, 100, 50, 400, 0, 500))
        self.assertAlmostEqual(d4['cache_hit_ratio'], 0.8, places=6)
        self.assertIsNotNone(d4['usd'])
        self.assertFalse(d4['partial'])
        # Quiet day for measured provider Claude reports 0 tokens, $0.0, cache_hit_ratio None.
        d5 = by_date[(midday - datetime.timedelta(days=5)).date().isoformat()]['claude']
        self.assertEqual((d5['tokens'], d5['usd'], d5['cache_hit_ratio']), (0, 0.0, None))
        # Unpriced-only day reports tokens > 0, usd None (never 0.0), and accurate cache hit (200 / 500 = 0.4).
        d2 = by_date[day_2_ago.date().isoformat()]['claude']
        self.assertEqual(d2['tokens'], 600)
        self.assertIsNone(d2['usd'])
        self.assertAlmostEqual(d2['cache_hit_ratio'], 0.4, places=6)
        # Today Claude: fresh=150, output=300, cache_read=450, cache_write=60 -> all_input=660.
        dtoday_cl = by_date[midday.date().isoformat()]['claude']
        self.assertEqual((dtoday_cl['tokens'], dtoday_cl['input_tokens'], dtoday_cl['cache_read_tokens'],
                          dtoday_cl['cache_write_tokens']), (960, 660, 450, 60))
        self.assertAlmostEqual(dtoday_cl['cache_hit_ratio'], round(450 / 660, 6), places=6)
        # Today Codex: input=250 (fresh=70, cache_read=160, cache_write=20), output=50 -> hit = 160 / 250 = 0.64.
        dtoday_cx = by_date[midday.date().isoformat()]['codex']
        self.assertEqual((dtoday_cx['tokens'], dtoday_cx['input_tokens'], dtoday_cx['cache_read_tokens'],
                          dtoday_cx['cache_write_tokens']), (300, 250, 160, 20))
        self.assertAlmostEqual(dtoday_cx['cache_hit_ratio'], 0.64, places=6)

        # Absent provider (agy): not measured -> None across all 14 days and weekly summary, never 0.
        for row in daily:
            ag_day = row['providers']['agy']
            for key in ('tokens', 'usd', 'fresh_tokens', 'output_tokens',
                        'cache_read_tokens', 'cache_write_tokens', 'input_tokens', 'cache_hit_ratio'):
                self.assertIsNone(ag_day[key])
            self.assertFalse(ag_day['partial'])

        claude, codex, agy = result['api_value']['providers']
        # 7-day weekly Claude: day4 (550) + day2-unpriced (600) + today-sonnet (660) + today-opus (300) = 2110.
        self.assertEqual(claude['tokens'], 2110)
        self.assertEqual(
            [(m['model'], m['tokens'], m['priced'], m['usd'] is not None) for m in claude['models']],
            [
                ('claude-sonnet-5-5', 1210, True, True),
                ('claude-opus-5-5', 300, True, True),
                ('claude-unpriced', 600, False, False),
            ],
        )
        self.assertEqual(claude['models'][2]['unpriced_tokens'], 600)
        self.assertEqual(claude['cache']['input_tokens'], 1660)
        self.assertAlmostEqual(claude['cache']['cache_hit_ratio'], round(1050 / 1660, 6), places=6)

        # Codex single model with both priced (120) and unattributed (180) tokens flags attribution_missing.
        self.assertEqual(len(codex['models']), 1)
        cx_m = codex['models'][0]
        self.assertEqual((cx_m['model'], cx_m['tokens'], cx_m['priced'], cx_m['unpriced_tokens']),
                         ('gpt-6.2-sol', 300, False, 180))
        self.assertTrue(cx_m['attribution_missing'])
        self.assertIsNotNone(cx_m['usd'])
        self.assertEqual(codex['cache']['cache_hit_ratio'], 0.64)

        # Absent provider agy: empty models, None cache, None 15m output.
        self.assertEqual(agy['models'], [])
        self.assertIsNone(agy['output_tokens_15m'])
        self.assertTrue(all(v is None for v in agy['cache'].values()))

        # Advance 6 days: day_4_ago is now 10 days old -> pruned from active events (never blocks MAX_EVENTS),
        # yet retained in bounded daily_history and visible in the 14-day daily chart while excluded from 7d totals.
        future_midday = midday + datetime.timedelta(days=6)
        future_now = future_midday.timestamp() + 10
        self.write(self.transcript(), [c_row('future-day', at=future_midday, fresh=50, output=50,
                                             cache_read=0, cache_write=0)], mode='a')
        os.utime(self.transcript(), (future_now, future_now))
        aged, _ = self.gather(now=future_now)
        # Active events table only holds 7-day events (day_4_ago and day_2_ago aged out of events).
        self.assertIsNone(self.db.execute("SELECT 1 FROM events WHERE event = 'message:day4'").fetchone())
        aged_by_date = {row['date']: row for row in aged['daily']}
        aged_d4 = aged_by_date[day_4_ago.date().isoformat()]['providers']['claude']
        self.assertEqual((aged_d4['tokens'], aged_d4['fresh_tokens'], aged_d4['output_tokens'],
                          aged_d4['cache_read_tokens']), (550, 100, 50, 400))
        self.assertAlmostEqual(aged_d4['cache_hit_ratio'], 0.8, places=6)
        self.assertFalse(aged_d4['partial'])
        self.assertFalse(aged_by_date[day_4_ago.date().isoformat()]['partial'])
        # Day -7 before Scan 1 was never covered -> still honestly unavailable.
        unseen_key = (midday - datetime.timedelta(days=7)).date().isoformat()
        self.assertIsNone(aged_by_date[unseen_key]['providers']['claude']['tokens'])
        self.assertTrue(aged_by_date[unseen_key]['providers']['claude']['partial'])
        self.assertTrue(aged_by_date[unseen_key]['partial'])
        # 7-day Claude totals only include midday (960) + future_midday (100) = 1060.
        self.assertEqual(aged['api_value']['providers'][0]['tokens'], 1060)

        # History rows never consume MAX_EVENTS active capacity: even with MAX_EVENTS=1 on a fresh 7-day window
        # (only the 1 current event in events while daily_history holds many aged days), the current event records cleanly.
        self.db.execute("DELETE FROM events WHERE provider = 'codex'")
        much_later = future_midday + datetime.timedelta(days=7)
        much_later_now = much_later.timestamp() + 10
        self.write(self.transcript(), [c_row('cap-one', at=much_later, fresh=10, output=10,
                                             cache_read=0, cache_write=0)], mode='a')
        os.utime(self.transcript(), (much_later_now, much_later_now))
        with patch.object(token_usage, 'MAX_EVENTS', 1):
            capped, _ = self.gather(now=much_later_now)
        self.assertEqual(capped['api_value']['providers'][0]['tokens'], 20)
        self.assertFalse(capped['api_value']['providers'][0]['partial'])
        # Bounded retained state: daily_history never exceeds _MAX_HISTORY_ROWS.
        hist_count = self.db.execute('SELECT count(*) FROM daily_history').fetchone()[0]
        self.assertGreater(hist_count, 0)
        self.assertLessEqual(hist_count, token_usage._MAX_HISTORY_ROWS)
        # future_midday aged out without another scan after midnight -> retained with partial=True.
        capped_by_date = {row['date']: row['providers']['claude'] for row in capped['daily']}
        self.assertEqual(capped_by_date[future_midday.date().isoformat()]['tokens'], 100)
        self.assertTrue(capped_by_date[future_midday.date().isoformat()]['partial'])

    def test_output_tokens_15m_rate_window_and_absent_vs_quiet_provider(self):
        now_dt = self.at
        now_ts = now_dt.timestamp()
        # Claude: 250 output tokens 5m ago (in 15m) + 400 output tokens 20m ago (outside 15m).
        self.write(self.transcript(), [
            self.claude_row('recent-cl', output=250, at=now_dt - datetime.timedelta(minutes=5)),
            self.claude_row('older-cl', output=400, at=now_dt - datetime.timedelta(minutes=20)),
        ])
        # Codex: measured 2 hours ago, quiet in the last 15 minutes.
        thread, rollout = self.rollout(1)
        u = {'input_tokens': 100, 'output_tokens': 80, 'total_tokens': 180}
        two_h = (now_dt - datetime.timedelta(hours=2)).isoformat()
        self.write(rollout, [
            {'type': 'session_meta', 'timestamp': two_h, 'payload': {'id': thread, 'cwd': str(self.home / 'dev/alpha')}},
            {'type': 'token_usage_record', 'timestamp': two_h,
             'payload': {'thread_id': thread, 'response_id': 'resp_2h', 'model': 'gpt-6.2-sol', 'usage': u}},
        ])
        # Agy: completely absent.

        res, _ = self.gather(now=now_ts)
        claude, codex, agy = res['api_value']['providers']
        self.assertEqual(claude['output_tokens_15m'], 250)
        self.assertEqual(codex['output_tokens_15m'], 0)
        self.assertIsNone(agy['output_tokens_15m'])

        # Advancing now by 16 minutes with budget=0 drops Claude's 15m rate to 0 with zero re-reads.
        later, read_bytes = self.gather(now=now_ts + 16 * 60, budget=0)
        self.assertEqual(read_bytes, 0)
        self.assertEqual(later['api_value']['providers'][0]['output_tokens_15m'], 0)
        self.assertEqual(later['api_value']['providers'][1]['output_tokens_15m'], 0)
        self.assertIsNone(later['api_value']['providers'][2]['output_tokens_15m'])

    def test_top_ten_worktrees_cap_registry_mapping_task_count_and_median_usd(self):
        # Create 12 priced task worktrees with strictly increasing output tokens, 1 unpriced-only task worktree,
        # and 1 canonical checkout (dev/alpha) which must not count as a task worktree.
        rows = []
        for idx in range(1, 13):
            row = self.claude_row(f'wt-{idx}', output=idx * 1000)
            row['cwd'] = str(self.home / f'worktrees/alpha/task-{idx:02d}')
            rows.append(row)
        unpriced_wt = self.claude_row('wt-unpriced', model='claude-unpriced', output=500)
        unpriced_wt['cwd'] = str(self.home / 'worktrees/alpha/task-unpriced')
        rows.append(unpriced_wt)
        canonical = self.claude_row('canonical', output=5000)
        canonical['cwd'] = str(self.home / 'dev/alpha')
        rows.append(canonical)
        self.write(self.transcript(), rows)

        registry = {
            'alpha/task-12': {'issue': 865, 'title': 'Usage keeps daily and per-task counts'},
            str(self.home / 'worktrees/alpha/task-11'): {'issue': 855, 'title': '  Task page   split  '},
            'alpha/task-10': {'issue': True, 'title': 'bad\x00control'},  # Rejected by strict validation.
        }
        res, _ = self.gather(worktrees=registry)
        top = res['top_worktrees']
        # Capped at 10 (not 4, not 12), ordered highest USD first.
        self.assertEqual(len(top), 10)
        self.assertEqual([item['worktree'] for item in top], [f'alpha/task-{idx:02d}' for idx in range(12, 2, -1)])
        self.assertEqual(top[0]['issue'], 865)
        self.assertEqual(top[0]['title'], 'Usage keeps daily and per-task counts')
        self.assertEqual(top[1]['issue'], 855)
        self.assertEqual(top[1]['title'], 'Task page split')
        self.assertNotIn('issue', top[2])
        self.assertNotIn('title', top[2])
        self.assertNotIn('issue', top[3])
        self.assertNotIn('title', top[3])

        # Week's task count covers all 13 task worktrees (12 priced + 1 unpriced, excluding dev/alpha).
        summary = res['worktree_summary']
        self.assertEqual(summary['task_count'], 13)
        self.assertEqual(summary['priced_task_count'], 12)
        self.assertFalse(summary['partial'])
        # Each task-i has input=100 ($0.0002) + cache_read=300 ($0.00003) + 5m=20 ($0.00005) + 1h=40 ($0.00016)
        # = $0.00044 base + output=i*1000 ($0.01*i). Median of 12 values is average of task-06 and task-07 = 0.06544.
        self.assertAlmostEqual(summary['median_usd'], 0.06544, places=9)

        # Odd count median check (adding a 13th priced task makes task-07 the exact middle).
        extra = self.claude_row('wt-13', output=13_000)
        extra['cwd'] = str(self.home / 'worktrees/alpha/task-13')
        self.write(self.transcript(), [extra], mode='a')
        res_odd, _ = self.gather(worktrees=registry)
        self.assertEqual(len(res_odd['top_worktrees']), 10)
        self.assertEqual(res_odd['worktree_summary']['priced_task_count'], 13)
        self.assertAlmostEqual(res_odd['worktree_summary']['median_usd'], 0.07044, places=9)

    def test_task_usage_estimate_keeps_window_and_unmatched_or_ambiguous_cost(self):
        base = self.at - datetime.timedelta(hours=2)

        def at(minutes):
            return base + datetime.timedelta(minutes=minutes)

        data = [self.claude_row(f'task-{minute}', at=at(minute), output=100)
                for minute in (0, 10, 30, 40, 50)]
        for row in data:
            row['cwd'] = str(self.home / 'worktrees/alpha/exact')
        self.write(self.transcript(), data)
        result, _ = self.gather(worktrees={'alpha/exact': {
            'issue': 3, 'task_id': 'alpha#3', 'task_opened_at': at(5).isoformat(),
            'assignments': [
                {'assignment': 'a1', 'role': 'implement', 'active': False,
                 'dispatched_at': at(6).isoformat(), 'accepted_at': at(35).isoformat()},
                {'assignment': 'a2', 'role': 'review', 'active': False,
                 'dispatched_at': at(25).isoformat(), 'accepted_at': at(45).isoformat()},
            ],
        }})
        worktree, = result['by_worktree']
        cost = worktree['task_cost']
        self.assertEqual((worktree['tokens'], cost['tokens']), (2800, 2240))
        self.assertEqual(cost['work_id'], 'alpha#3')
        self.assertEqual(cost['window_start'], support.configured_time(at(5)).iso)
        self.assertEqual({k: v['tokens'] for k, v in cost['attribution'].items()},
                         dict(build=560, ambiguous=560, review=560, unmatched=560))
        self.assertEqual(cost['rounds'][0]['tokens'], 560)
        self.assertTrue(cost['rounds'][0]['partial'])

        missing, _ = self.gather(worktrees={'alpha/exact': {
            'issue': 3, 'task_id': 'alpha#3', 'task_opened_at': at(5).isoformat(),
        }})
        partial_split = missing['by_worktree'][0]['task_cost']
        self.assertEqual(partial_split['tokens'], 2240)
        self.assertIsNone(partial_split['attribution'])
        self.assertIsNone(partial_split['rounds'])

    def test_per_worktree_models_and_pod_review_rounds_exact_intervals_and_overlaps(self):
        base = self.at - datetime.timedelta(hours=2)
        now_ts = self.at.timestamp()

        def c_wt(key, wt, minutes, *, model='claude-sonnet-5-5', output=200):
            row = self.claude_row(key, model=model, output=output, at=base + datetime.timedelta(minutes=minutes))
            row['cwd'] = str(self.home / f'worktrees/alpha/{wt}')
            return row

        self.write(self.transcript(), [
            # Worktree with 2 settled Pod review rounds + outside implement/fix/post-review wrap-up:
            c_wt('r1-impl', 'with-rounds', 10, model='claude-opus-5-5', output=200),   # 660 tok (implement)
            c_wt('r1-rev', 'with-rounds', 25, model='claude-sonnet-5-5', output=100),  # 560 tok (review 1)
            c_wt('r2-fix', 'with-rounds', 45, model='claude-opus-5-5', output=300),    # 760 tok (implement fix)
            c_wt('post-wrap', 'with-rounds', 80, model='claude-sonnet-5-5', output=50),# 510 tok (post-review)
            # Parallel overlapping reviews in one provable round (no intervening implement):
            c_wt('par-1', 'parallel-rev', 21, output=100),  # 560 tok (a2 only)
            c_wt('par-2', 'parallel-rev', 28, output=200),  # 660 tok (a2 & a3 overlap -> counted once!)
            c_wt('par-3', 'parallel-rev', 38, output=150),  # 610 tok (a3 only)
            # Overlapping review + implement (ambiguous overlap, definitely attributable tail):
            c_wt('ov-impl', 'overlap-impl', 10, output=100),  # 560 tok (implement only)
            c_wt('ov-ambig', 'overlap-impl', 25, output=200), # 660 tok (implement + review overlap -> ambiguous)
            c_wt('ov-rev', 'overlap-impl', 35, output=150),   # 610 tok (review only -> retained!)
            # Two overlapping reviews WITH an intervening implement (distinct rounds; overlap stays ambiguous):
            c_wt('sep-r1', 'intervening-impl', 15, output=100),    # 560 tok (a1 only)
            c_wt('sep-amb1', 'intervening-impl', 22, output=50),   # 510 tok (a1 + implement)
            c_wt('sep-r1b', 'intervening-impl', 27, output=80),    # 540 tok (a1 only)
            c_wt('sep-amb2', 'intervening-impl', 35, output=90),   # 550 tok (a1 + a3 overlap -> ambiguous)
            c_wt('sep-r2', 'intervening-impl', 50, output=120),    # 580 tok (a3 only)
            # Active review overlapping settled review (grouped active round):
            c_wt('act-1', 'active-round', 15, output=100),  # 560 tok (outside before [20..])
            c_wt('act-2', 'active-round', 22, output=150),  # 610 tok (a1)
            c_wt('act-3', 'active-round', 30, output=200),  # 660 tok (a1 + active a2 -> counted once!)
            c_wt('act-4', 'active-round', 55, output=250),  # 710 tok (active a2)
            # Worktrees without valid Pod review rounds:
            c_wt('nr-1', 'no-rounds', 20, output=100),
            c_wt('io-1', 'impl-only', 20, output=100),
            c_wt('bad-1', 'bad-rounds', 20, output=100),
        ])
        # Also add an agy-routed Claude call on 'with-rounds' during Round 2 [50..65] to verify provider separation.
        self.write_agy_db(self.agy_db(1), str(self.home / 'worktrees/alpha/with-rounds'), [
            (0, 3, _agy_step_metadata(at=(base + datetime.timedelta(minutes=55)).timestamp(),
                                      model_enum=1405, fresh=1_000, output=100, cache_read=200,
                                      provider_enum=26, visible=100, response_id='resp-r2-agy')),
        ])

        ts = lambda mins: (base + datetime.timedelta(minutes=mins)).isoformat()
        worktrees = {
            'alpha/with-rounds': {
                'issue': 865, 'title': 'Usage counts',
                'assignments': [
                    {'assignment': 'a1', 'role': 'implement', 'dispatched_at': ts(0), 'accepted_at': ts(20), 'active': False},
                    {'assignment': 'a2', 'role': 'review', 'dispatched_at': ts(20), 'accepted_at': ts(30), 'active': False},
                    {'assignment': 'a3', 'role': 'implement', 'dispatched_at': ts(35), 'accepted_at': ts(50), 'active': False},
                    {'assignment': 'a4', 'role': 'review', 'dispatched_at': ts(50), 'accepted_at': ts(65), 'active': False},
                ],
            },
            'alpha/parallel-rev': {
                'assignments': [
                    {'assignment': 'a1', 'role': 'implement', 'dispatched_at': ts(0), 'accepted_at': ts(20), 'active': False},
                    {'assignment': 'a2', 'role': 'review', 'dispatched_at': ts(20), 'accepted_at': ts(35), 'active': False},
                    {'assignment': 'a3', 'role': 'review', 'dispatched_at': ts(22), 'accepted_at': ts(40), 'active': False},
                ],
            },
            'alpha/overlap-impl': {
                'assignments': [
                    {'assignment': 'a1', 'role': 'implement', 'dispatched_at': ts(0), 'accepted_at': ts(30), 'active': False},
                    {'assignment': 'a2', 'role': 'review', 'dispatched_at': ts(20), 'accepted_at': ts(40), 'active': False},
                ],
            },
            'alpha/intervening-impl': {
                'assignments': [
                    {'assignment': 'a1', 'role': 'review', 'dispatched_at': ts(10), 'accepted_at': ts(45), 'active': False},
                    {'assignment': 'a2', 'role': 'implement', 'dispatched_at': ts(20), 'accepted_at': ts(25), 'active': False},
                    {'assignment': 'a3', 'role': 'review', 'dispatched_at': ts(30), 'accepted_at': ts(55), 'active': False},
                ],
            },
            'alpha/active-round': {
                'assignments': [
                    {'assignment': 'a1', 'role': 'review', 'dispatched_at': ts(20), 'accepted_at': ts(35), 'active': False},
                    {'assignment': 'a2', 'role': 'review', 'dispatched_at': ts(25), 'accepted_at': None, 'active': True},
                ],
            },
            'alpha/impl-only': {
                'assignments': [
                    {'assignment': 'a1', 'role': 'implement', 'dispatched_at': ts(5), 'accepted_at': ts(25), 'active': False},
                ],
            },
            'alpha/bad-rounds': {
                # Missing dispatched_at on a review assignment must fail closed to per-model only.
                'assignments': [
                    {'assignment': 'a1', 'role': 'review', 'dispatched_at': None, 'accepted_at': ts(40), 'active': False},
                ],
            },
        }
        res, _ = self.gather(now=now_ts, worktrees=worktrees)
        by_wt = {row['worktree']: row for row in res['by_worktree']}

        wr = by_wt['alpha/with-rounds']
        self.assertEqual((wr['issue'], wr['title']), (865, 'Usage counts'))
        # Native Claude and agy-routed Claude Sonnet 5.5 stay distinct via 'provider'.
        self.assertEqual({(m['provider'], m['model']) for m in wr['models']},
                         {('claude', 'claude-opus-5-5'), ('claude', 'claude-sonnet-5-5'), ('agy', 'claude-sonnet-5-5')})
        # Worktree total retains ALL activity (implement + reviews + post-review wrap-up).
        self.assertEqual(wr['tokens'], 660 + 560 + 760 + 510 + 1300)
        # Only exact dispatch-to-accept review intervals appear in rounds (no fake post_review round).
        rounds = wr['rounds']
        self.assertEqual(len(rounds), 2)
        self.assertEqual([(r['round'], r['assignment'], r['assignments'], r['active']) for r in rounds],
                         [(1, 'a2', ['a2'], False), (2, 'a4', ['a4'], False)])
        self.assertTrue(all('post_review' not in r for r in rounds))
        self.assertEqual(rounds[0]['tokens'], 560)
        self.assertEqual(rounds[1]['tokens'], 1300)

        # Parallel overlapping reviews with no intervening implement group into one real round with zero double-count.
        pr = by_wt['alpha/parallel-rev']
        self.assertEqual(len(pr['rounds']), 1)
        self.assertIsNone(pr['rounds'][0]['assignment'])
        self.assertEqual(pr['rounds'][0]['assignments'], ['a2', 'a3'])
        self.assertEqual(pr['rounds'][0]['tokens'], 560 + 660 + 610)
        self.assertNotIn('partial', pr['rounds'][0])

        # Overlapping implement + review retains definitely attributable review tokens and flags ambiguous overlap.
        ov = by_wt['alpha/overlap-impl']
        self.assertEqual(ov['tokens'], 560 + 660 + 610)
        self.assertEqual(len(ov['rounds']), 1)
        self.assertEqual(ov['rounds'][0]['tokens'], 610)
        self.assertEqual(ov['rounds'][0]['ambiguous_tokens'], 660)
        self.assertTrue(ov['rounds'][0]['partial'])

        # Intervening implement prevents merging reviews; definitely attributable tokens kept, overlaps not guessed.
        sep = by_wt['alpha/intervening-impl']
        self.assertEqual(len(sep['rounds']), 2)
        self.assertEqual(sep['rounds'][0]['assignments'], ['a1'])
        self.assertEqual(sep['rounds'][0]['tokens'], 560 + 540)
        self.assertEqual(sep['rounds'][0]['ambiguous_tokens'], 510 + 550)
        self.assertTrue(sep['rounds'][0]['partial'])
        self.assertEqual(sep['rounds'][1]['assignments'], ['a3'])
        self.assertEqual(sep['rounds'][1]['tokens'], 580)
        self.assertEqual(sep['rounds'][1]['ambiguous_tokens'], 550)
        self.assertTrue(sep['rounds'][1]['partial'])

        # Active overlapping review groups into one active round without double-counting or absorbing earlier work.
        ar = by_wt['alpha/active-round']
        self.assertEqual(len(ar['rounds']), 1)
        self.assertTrue(ar['rounds'][0]['active'])
        self.assertIsNone(ar['rounds'][0]['review_ended_at'])
        self.assertEqual(ar['rounds'][0]['assignments'], ['a1', 'a2'])
        self.assertEqual(ar['rounds'][0]['tokens'], 610 + 660 + 710)

        # Missing, implement-only, and invalid Pod boundaries all fail closed to per-model only.
        for slug in ('alpha/no-rounds', 'alpha/impl-only', 'alpha/bad-rounds'):
            entry = by_wt[slug]
            self.assertIsNone(entry['rounds'])
            self.assertEqual(len(entry['models']), 1)

    def test_standing_seats_excluded_from_tasks_synthetic_titles_rejected_and_no_32_cap(self):
        rows = []
        # 40 normal task worktrees (> old silent 32-task cap): all 40 must appear in by_worktree.
        for idx in range(1, 41):
            row = self.claude_row(f't-{idx}', output=100 + idx)
            row['cwd'] = str(self.home / f'worktrees/alpha/task-{idx:02d}')
            rows.append(row)
        # Normal task whose slug starts with 'lead-' must NOT be misclassified as a standing lead seat.
        lead_fix = self.claude_row('t-lead-fix', output=500)
        lead_fix['cwd'] = str(self.home / 'worktrees/alpha/lead-fix')
        rows.append(lead_fix)
        # Standing Director, standing Lead, and a positively identified custom standing seat:
        # excluded from task metrics, retained in provider and project usage.
        for key, path, out in (
            ('st-dir', 'worktrees/os/director', 2000),
            ('st-lead', 'worktrees/alpha/lead', 1500),
            ('st-custom', 'worktrees/alpha/custom-desk', 1000),
        ):
            row = self.claude_row(key, output=out)
            row['cwd'] = str(self.home / path)
            rows.append(row)
        self.write(self.transcript(), rows)

        worktrees = {
            'alpha/custom-desk': {'standing': True},
            'alpha/task-40': {'issue': 865, 'title': 'issue-865'},
            'alpha/task-39': {'issue': 866, 'title': 'Issue #866'},
            'alpha/task-38': {'issue': 867, 'title': 'Verified issue title'},
        }
        res, _ = self.gather(worktrees=worktrees)
        # All 41 task worktrees (40 numbered + lead-fix) appear in by_worktree; standing seats are excluded.
        by_wt = {row['worktree']: row for row in res['by_worktree']}
        self.assertEqual(len(res['by_worktree']), 41)
        self.assertEqual(len(res['top_worktrees']), 10)
        self.assertEqual(res['worktree_summary']['task_count'], 41)
        self.assertEqual(res['worktree_summary']['priced_task_count'], 41)
        self.assertIn('alpha/lead-fix', by_wt)
        for excluded in ('os/director', 'alpha/lead', 'alpha/custom-desk'):
            self.assertNotIn(excluded, by_wt)
            self.assertNotIn(excluded, {row['worktree'] for row in res['top_worktrees']})

        # The Director's usage stays in the provider total and appears in its seat row.
        by_place = {row.get('name') or row['project']: row for row in res['by_project']}
        self.assertIn('director', by_place)
        self.assertEqual(by_place['director']['claude_tokens'], 2460)
        expected_total = sum(460 + 100 + i for i in range(1, 41)) + (460 + 500) + (460 + 2000) + (460 + 1500) + (460 + 1000)
        self.assertEqual(res['api_value']['providers'][0]['tokens'], expected_total)

        # Synthetic issue-N / Issue #N fallback titles are omitted while the known issue number survives.
        self.assertEqual(by_wt['alpha/task-40']['issue'], 865)
        self.assertNotIn('title', by_wt['alpha/task-40'])
        self.assertEqual(by_wt['alpha/task-39']['issue'], 866)
        self.assertNotIn('title', by_wt['alpha/task-39'])
        self.assertEqual((by_wt['alpha/task-38']['issue'], by_wt['alpha/task-38']['title']),
                         (867, 'Verified issue title'))

    def test_cache_in_place_migration_from_v1_preserves_totals_cursors_discovery_and_flags_missing_splits(self):
        # Simulate a 5.0.229 v0 cache DB (9-column events, user_version=0) with the SAME price_pin AS_OF,
        # an already-indexed files row at EOF, and a mid-page discovery cursor.
        path = self.transcript(1)
        size = self.write(path, [self.claude_row('v1-migrated', output=200)])
        info = path.stat()
        file_id = 'claude:' + token_usage.hashlib.sha256(os.fsencode(path)).hexdigest()
        self.db.executescript('''
            CREATE TABLE files (id TEXT PRIMARY KEY, inode TEXT, stamp INTEGER,
                size INTEGER, offset INTEGER, cursor TEXT, mtime REAL);
            CREATE TABLE events (provider TEXT, event TEXT, file TEXT, at REAL,
                project TEXT, worktree TEXT, model TEXT, tokens INTEGER, nano_usd INTEGER,
                PRIMARY KEY (provider, event));
            CREATE INDEX events_file ON events(file);
            CREATE TABLE price_pin (as_of TEXT PRIMARY KEY);
            CREATE TABLE discovery (provider TEXT PRIMARY KEY, position INTEGER);
        ''')
        self.db.execute('INSERT INTO price_pin VALUES (?)', (token_prices.AS_OF,))
        self.db.execute(
            'INSERT INTO files VALUES (?, ?, ?, ?, ?, ?, ?)',
            (file_id, f'{info.st_dev}:{info.st_ino}', info.st_mtime_ns, size, size, '{}', info.st_mtime),
        )
        self.db.execute(
            'INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
            ('claude', 'message:v1-migrated', file_id, self.at.timestamp(), 'alpha', 'alpha/task',
             'claude-sonnet-5-5', 660, 2_440_000),
        )
        self.db.commit()

        # In-place migration reads 0 bytes (no backfill rescan) and preserves totals while marking splits unavailable.
        migrated, read_bytes = self.gather()
        self.assertEqual(self.db.execute('PRAGMA user_version').fetchone()[0], token_usage.CACHE_SCHEMA_VERSION)
        self.assertEqual(read_bytes, 0)
        self.assertFalse(migrated['api_value']['partial'])
        claude = migrated['api_value']['providers'][0]
        self.assertEqual((claude['tokens'], claude['usd'], claude['partial']), (660, 0.00244, False))
        self.assertIsNone(claude['output_tokens_15m'])
        self.assertTrue(claude['cache']['partial'])
        for key in ('fresh_tokens', 'output_tokens', 'cache_read_tokens',
                    'cache_write_tokens', 'input_tokens', 'cache_hit_ratio'):
            self.assertIsNone(claude['cache'][key])
        today_cl = migrated['daily'][-1]['providers']['claude']
        self.assertEqual((today_cl['tokens'], today_cl['usd'], today_cl['partial']), (660, 0.00244, True))
        self.assertIsNone(today_cl['cache_hit_ratio'])

        # Appending one new event reads only the appended bytes; cache becomes partial (real new split + partial=True).
        appended = self.write(path, [self.claude_row('v2-new', output=200,
                                                     at=self.at + datetime.timedelta(minutes=20))], mode='a')
        mixed, app_bytes = self.gather(now=(self.at + datetime.timedelta(minutes=21)).timestamp())
        self.assertEqual(app_bytes, appended)
        cl_mixed = mixed['api_value']['providers'][0]
        self.assertEqual(cl_mixed['tokens'], 1320)
        self.assertTrue(cl_mixed['cache']['partial'])
        self.assertEqual(cl_mixed['cache']['cache_read_tokens'], 300)
        self.assertAlmostEqual(cl_mixed['cache']['cache_hit_ratio'], round(300 / 460, 6), places=6)
        # Legacy event is now >15m old while v2-new is inside 15m -> exact 15m output available!
        self.assertEqual(cl_mixed['output_tokens_15m'], 200)

        # Verify discovery cursor is preserved across in-place migration (resumes from saved page, never resets).
        disc_db = sqlite3.connect(':memory:')
        self.addCleanup(disc_db.close)
        for idx in range(2, 6):
            self.write(self.transcript(idx), [self.claude_row(f'disc-{idx}')])
        disc_db.executescript('''
            CREATE TABLE files (id TEXT PRIMARY KEY, inode TEXT, stamp INTEGER,
                size INTEGER, offset INTEGER, cursor TEXT, mtime REAL);
            CREATE TABLE events (provider TEXT, event TEXT, file TEXT, at REAL,
                project TEXT, worktree TEXT, model TEXT, tokens INTEGER, nano_usd INTEGER,
                PRIMARY KEY (provider, event));
            CREATE TABLE price_pin (as_of TEXT PRIMARY KEY);
            CREATE TABLE discovery (provider TEXT PRIMARY KEY, position INTEGER);
        ''')
        disc_db.execute('INSERT INTO price_pin VALUES (?)', (token_prices.AS_OF,))
        disc_db.execute("INSERT INTO discovery VALUES ('claude', 2)")
        disc_db.commit()
        with patch.object(token_usage, 'MAX_ENTRIES', 2):
            token_usage.collect(disc_db, home=self.home, owner=os.getuid(), now=NOW + 1, registered=('alpha',))
        # Resumed from position 2 -> advanced to position 4 (not 2!).
        self.assertEqual(disc_db.execute("SELECT position FROM discovery WHERE provider = 'claude'").fetchone()[0], 4)

        # Partial read on a fresh cache propagates partial=True everywhere without faking zeros.
        fresh_db = sqlite3.connect(':memory:')
        self.addCleanup(fresh_db.close)
        partial, _ = token_usage.collect(
            fresh_db, home=self.home, owner=os.getuid(), now=NOW + 1,
            registered=('alpha',), budget=64,
        )
        self.assertTrue(partial['api_value']['partial'])
        self.assertTrue(partial['worktree_summary']['partial'])
        self.assertIsNone(partial['worktree_summary']['task_count'])
        self.assertIsNone(partial['worktree_summary']['median_usd'])
        self.assertTrue(partial['api_value']['providers'][0]['partial'])
        self.assertIsNone(partial['api_value']['providers'][0]['output_tokens_15m'])
        self.assertTrue(all(day['providers']['claude']['partial'] for day in partial['daily']))
        self.assertTrue(all(day['providers']['claude']['tokens'] is None for day in partial['daily']))

    def test_late_finalized_agy_event_advances_complete_day_without_double_counting_and_survives_pruning(self):
        midday = self.at.replace(hour=12, minute=0, second=0, microsecond=0)
        day0_now = midday.timestamp() + 10
        target_day = midday - datetime.timedelta(days=6)
        target_key = target_day.date().isoformat()
        target_ts = target_day.timestamp()
        day1_now = day0_now + 86400
        day2_now = day0_now + 2 * 86400
        db_path = self.agy_db(1)

        # Day 0: step 0 finalized on day -6 (inside 7-day window), step 1 still pending (status=2).
        # Because day -6 is before today and scan completes cleanly, daily_history marks it complete (partial=False).
        self.write_agy_db(db_path, str(self.home / 'worktrees/alpha/agy-late'), [
            (0, 3, _agy_step_metadata(at=target_ts, model_enum=1532, fresh=600, output=100,
                                      cache_read=300, response_id='resp-early')),
            (1, 2, None),
        ])
        os.utime(db_path, (day0_now, day0_now))
        with patch.object(token_usage.time, 'time', return_value=day0_now):
            res0, _ = self.gather(now=day0_now)
        d0_agy = {row['date']: row['providers']['agy'] for row in res0['daily']}[target_key]
        self.assertEqual((d0_agy['tokens'], d0_agy['fresh_tokens'], d0_agy['output_tokens'],
                          d0_agy['cache_read_tokens'], d0_agy['partial']), (1000, 600, 100, 300, False))

        # Day 1: target_day aged into history (< week_floor, == agy_floor); step 1 finalizes late with target_day ts.
        before = db_path.stat()
        self.write_agy_db(db_path, str(self.home / 'worktrees/alpha/agy-late'), [
            (1, 3, _agy_step_metadata(at=target_ts + 7200, model_enum=1532, fresh=300, output=50,
                                      cache_read=150, response_id='resp-late')),
        ])
        self._bump_snapshot(db_path, before)
        os.utime(db_path, (day1_now, day1_now))
        with patch.object(token_usage.time, 'time', return_value=day1_now):
            res1, _ = self.gather(now=day1_now)
            res1_repeat, repeat_bytes = self.gather(now=day1_now + 60)
        self.assertEqual(repeat_bytes, 0)
        for res in (res1, res1_repeat):
            d1_agy = {row['date']: row['providers']['agy'] for row in res['daily']}[target_key]
            self.assertEqual((d1_agy['tokens'], d1_agy['fresh_tokens'], d1_agy['output_tokens'],
                              d1_agy['cache_read_tokens'], d1_agy['partial']), (1500, 900, 150, 450, False))

        # Day 2: agy_floor advances past target_day -> raw events prune, yet updated 1500 count survives in history.
        with patch.object(token_usage.time, 'time', return_value=day2_now):
            res2, _ = self.gather(now=day2_now)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM events WHERE provider = 'agy'").fetchone()[0], 0,
        )
        d2_agy = {row['date']: row['providers']['agy'] for row in res2['daily']}[target_key]
        self.assertEqual((d2_agy['tokens'], d2_agy['fresh_tokens'], d2_agy['output_tokens'],
                          d2_agy['cache_read_tokens'], d2_agy['partial']), (1500, 900, 150, 450, False))

    def test_price_repin_preserves_archived_counts_outside_discovery_window_and_clears_old_estimate(self):
        midday = self.at.replace(hour=12, minute=0, second=0, microsecond=0)
        day0_now = midday.timestamp() + 10
        day_4_ago = midday - datetime.timedelta(days=4)
        day_5_ago = midday - datetime.timedelta(days=5)
        future_midday = midday + datetime.timedelta(days=6)
        future_now = future_midday.timestamp() + 10

        def c_row(key, *, at, fresh=100, output=50, cache_read=400, cache_write=0):
            return {
                'type': 'assistant', 'timestamp': at.isoformat(),
                'cwd': str(self.home / 'worktrees/alpha/repin-task'),
                'message': {'id': key, 'model': 'claude-sonnet-5-5', 'usage': {
                    'input_tokens': fresh, 'output_tokens': output,
                    'cache_read_input_tokens': cache_read, 'cache_creation_input_tokens': cache_write,
                    'cache_creation': {'ephemeral_5m_input_tokens': cache_write, 'ephemeral_1h_input_tokens': 0},
                }},
            }

        # Transcript 1 holds day -4 with mtime at day -4 (inside 7d on Day 0, outside discovery window on Day +6).
        old_path = self.transcript(1)
        self.write(old_path, [c_row('aged-d4', at=day_4_ago, fresh=100, output=50, cache_read=400, cache_write=0)])
        os.utime(old_path, (day_4_ago.timestamp(), day_4_ago.timestamp()))
        # Transcript 2 holds Day 0 and later Day +6 events.
        new_path = self.transcript(2)
        self.write(new_path, [c_row('d0', at=midday, fresh=200, output=100, cache_read=300, cache_write=0)])
        os.utime(new_path, (day0_now, day0_now))

        self.gather(now=day0_now)
        self.write(new_path, [c_row('d6', at=future_midday, fresh=100, output=100, cache_read=0, cache_write=0)],
                   mode='a')
        os.utime(new_path, (future_now, future_now))
        aged, _ = self.gather(now=future_now)
        old_d4 = {row['date']: row['providers']['claude'] for row in aged['daily']}[day_4_ago.date().isoformat()]
        self.assertEqual(old_d4['tokens'], 550)
        self.assertIsNotNone(old_d4['usd'])
        old_d6_usd = {row['date']: row['providers']['claude'] for row in aged['daily']}[future_midday.date().isoformat()]['usd']

        # Re-pin prices to a new AS_OF with doubled Sonnet rates.
        new_claude_rates = dict(token_prices.RATES['claude'])
        new_claude_rates['claude-sonnet-5-5'] = ('4', '20', '.20', '5.00', '8')
        new_rates = dict(token_prices.RATES, claude=new_claude_rates)
        with (patch.object(token_prices, 'AS_OF', '2026-12-07'),
              patch.object(token_prices, 'RATES', new_rates)):
            repinned, _ = self.gather(now=future_now + 60)

        self.assertEqual(repinned['prices_as_of'], '2026-12-07')
        by_date = {row['date']: row['providers']['claude'] for row in repinned['daily']}
        # Archived day -4 (now 10 days old, outside discovery window): token & cache counts preserved, old USD cleared.
        re_d4 = by_date[day_4_ago.date().isoformat()]
        self.assertEqual((re_d4['tokens'], re_d4['fresh_tokens'], re_d4['output_tokens'],
                          re_d4['cache_read_tokens'], re_d4['cache_write_tokens'], re_d4['input_tokens']),
                         (550, 100, 50, 400, 0, 500))
        self.assertAlmostEqual(re_d4['cache_hit_ratio'], 0.8, places=6)
        self.assertIsNone(re_d4['usd'])
        # Quiet archived day outside discovery window stays 0 tokens / $0.0.
        re_d5 = by_date[day_5_ago.date().isoformat()]
        self.assertEqual((re_d5['tokens'], re_d5['usd']), (0, 0.0))
        # In-window day +6 is rescanned and re-priced at the doubled new rates.
        re_d6 = by_date[future_midday.date().isoformat()]
        self.assertEqual(re_d6['tokens'], 200)
        self.assertAlmostEqual(re_d6['usd'], old_d6_usd * 2, places=9)

    def test_price_repin_retains_archived_agy_identities_for_late_finalization_and_handles_old_prices(self):
        midday = self.at.replace(hour=12, minute=0, second=0, microsecond=0)
        d6_now = midday.timestamp() + 10
        target_day = midday - datetime.timedelta(days=6)
        target_key = target_day.date().isoformat()
        target_ts = target_day.timestamp()
        d7_now = d6_now + 86400
        d8_now = d6_now + 2 * 86400
        db1 = self.agy_db(1)
        db2 = self.agy_db(2)

        # D+6: conv 1 has finalized 1000-token event on D; conv 2 has a pending step.
        self.write_agy_db(db1, str(self.home / 'worktrees/alpha/agy-repin-1'), [
            (0, 3, _agy_step_metadata(at=target_ts, model_enum=1532, fresh=600, output=100,
                                      cache_read=300, response_id='resp-d-early')),
        ])
        self.write_agy_db(db2, str(self.home / 'worktrees/alpha/agy-repin-2'), [
            (0, 2, None),
        ])
        os.utime(db1, (d6_now, d6_now))
        os.utime(db2, (d6_now, d6_now))
        with patch.object(token_usage.time, 'time', return_value=d6_now):
            res_d6, _ = self.gather(now=d6_now)
        d6_agy = {row['date']: row['providers']['agy'] for row in res_d6['daily']}[target_key]
        expected_1000_usd = token_prices.estimate_nano_usd('agy', 'gemini-4-neon', (600, 100, 300, 0, 0)) / 1e9
        expected_1500_usd = token_prices.estimate_nano_usd('agy', 'gemini-4-neon', (900, 150, 450, 0, 0)) / 1e9
        self.assertEqual((d6_agy['tokens'], d6_agy['fresh_tokens'], d6_agy['output_tokens'],
                          d6_agy['cache_read_tokens'], d6_agy['cache_write_tokens'], d6_agy['partial']),
                         (1000, 600, 100, 300, 0, False))
        self.assertAlmostEqual(d6_agy['usd'], expected_1000_usd, places=9)

        # Remove conv 1, finalize conv 2 on D for 500 tokens, and advance only token_prices.AS_OF before D+7.
        db1.unlink()
        before2 = db2.stat()
        self.write_agy_db(db2, str(self.home / 'worktrees/alpha/agy-repin-2'), [
            (0, 3, _agy_step_metadata(at=target_ts + 7200, model_enum=1532, fresh=300, output=50,
                                      cache_read=150, response_id='resp-d-late')),
        ])
        self._bump_snapshot(db2, before2)
        os.utime(db2, (d7_now, d7_now))

        with (patch.object(token_prices, 'AS_OF', '2026-12-07'),
              patch.object(token_usage.time, 'time', return_value=d7_now)):
            res_d7, _ = self.gather(now=d7_now)
            res_d7_repeat, repeat_bytes = self.gather(now=d7_now + 60)
        self.assertEqual(repeat_bytes, 0)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM events WHERE provider = 'agy'").fetchone()[0], 2,
        )
        for res in (res_d7, res_d7_repeat):
            self.assertEqual(res['prices_as_of'], '2026-12-07')
            d7_agy = {row['date']: row['providers']['agy'] for row in res['daily']}[target_key]
            self.assertEqual((d7_agy['tokens'], d7_agy['fresh_tokens'], d7_agy['output_tokens'],
                              d7_agy['cache_read_tokens'], d7_agy['cache_write_tokens'], d7_agy['partial']),
                             (1500, 900, 150, 450, 0, False))
            self.assertAlmostEqual(d7_agy['usd'], expected_1500_usd, places=9)

        # D+8: raw agy events prune, yet D stays 1500 with exact cache counts and no double-counting.
        with (patch.object(token_prices, 'AS_OF', '2026-12-07'),
              patch.object(token_usage.time, 'time', return_value=d8_now)):
            res_d8, _ = self.gather(now=d8_now)
            res_d8_repeat, repeat_d8_bytes = self.gather(now=d8_now + 60)
        self.assertEqual(repeat_d8_bytes, 0)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM events WHERE provider = 'agy'").fetchone()[0], 0,
        )
        for res in (res_d8, res_d8_repeat):
            d8_agy = {row['date']: row['providers']['agy'] for row in res['daily']}[target_key]
            self.assertEqual((d8_agy['tokens'], d8_agy['fresh_tokens'], d8_agy['output_tokens'],
                              d8_agy['cache_read_tokens'], d8_agy['cache_write_tokens'], d8_agy['partial']),
                             (1500, 900, 150, 450, 0, False))
            self.assertAlmostEqual(d8_agy['usd'], expected_1500_usd, places=9)

        # A subsequent re-pin after pruning clears stale old-pin USD on archived D while keeping 1500 + cache splits.
        doubled_agy = dict(token_prices.RATES['agy'])
        doubled_agy['gemini-4-neon'] = ('6', '30', '.30', None, None)
        doubled_rates = dict(token_prices.RATES, agy=doubled_agy)
        with (patch.object(token_prices, 'AS_OF', '2026-12-08'),
              patch.object(token_prices, 'RATES', doubled_rates),
              patch.object(token_usage.time, 'time', return_value=d8_now + 120)):
            res_d8_repin, _ = self.gather(now=d8_now + 120)
        d8_repin_agy = {row['date']: row['providers']['agy'] for row in res_d8_repin['daily']}[target_key]
        self.assertEqual((d8_repin_agy['tokens'], d8_repin_agy['fresh_tokens'], d8_repin_agy['output_tokens'],
                          d8_repin_agy['cache_read_tokens'], d8_repin_agy['cache_write_tokens'], d8_repin_agy['partial']),
                         (1500, 900, 150, 450, 0, False))
        self.assertIsNone(d8_repin_agy['usd'])

        # Separate DB: re-pinning with doubled rates BEFORE D+7 re-prices retained historical event honestly
        # (never mixing old-pin USD with new-pin USD or dropping removed conv 1's cost).
        db_b = sqlite3.connect(':memory:')
        self.addCleanup(db_b.close)
        db3 = self.agy_db(3)
        db4 = self.agy_db(4)
        db2.unlink()
        self.write_agy_db(db3, str(self.home / 'worktrees/alpha/agy-repin-3'), [
            (0, 3, _agy_step_metadata(at=target_ts, model_enum=1532, fresh=600, output=100,
                                      cache_read=300, response_id='resp-d-early-b')),
        ])
        self.write_agy_db(db4, str(self.home / 'worktrees/alpha/agy-repin-4'), [
            (0, 2, None),
        ])
        os.utime(db3, (d6_now, d6_now))
        os.utime(db4, (d6_now, d6_now))
        with patch.object(token_usage.time, 'time', return_value=d6_now):
            token_usage.collect(db_b, home=self.home, owner=os.getuid(), now=d6_now, registered=('alpha',))
        db3.unlink()
        before4 = db4.stat()
        self.write_agy_db(db4, str(self.home / 'worktrees/alpha/agy-repin-4'), [
            (0, 3, _agy_step_metadata(at=target_ts + 7200, model_enum=1532, fresh=300, output=50,
                                      cache_read=150, response_id='resp-d-late-b')),
        ])
        self._bump_snapshot(db4, before4)
        os.utime(db4, (d7_now, d7_now))
        with (patch.object(token_prices, 'AS_OF', '2026-12-08'),
              patch.object(token_prices, 'RATES', doubled_rates),
              patch.object(token_usage.time, 'time', return_value=d7_now)):
            res_b, _ = token_usage.collect(db_b, home=self.home, owner=os.getuid(), now=d7_now, registered=('alpha',))
        d7_b = {row['date']: row['providers']['agy'] for row in res_b['daily']}[target_key]
        self.assertEqual(d7_b['tokens'], 1500)
        self.assertAlmostEqual(d7_b['usd'], expected_1500_usd * 2, places=9)

    def test_agy_duplicate_response_id_never_prices_retained_unpriced_row_on_repin(self):
        midday = self.at.replace(hour=12, minute=0, second=0, microsecond=0)
        d6_now = midday.timestamp() + 10
        target_day = midday - datetime.timedelta(days=6)
        target_key = target_day.date().isoformat()
        target_ts = target_day.timestamp()
        d7_now = d6_now + 86400
        d8_now = d6_now + 2 * 86400
        db1 = self.agy_db(1)
        db2 = self.agy_db(2)

        # D+6: conv 1 has finalized 1000-token unpriced unknown enum 9999 event on D; conv 2 has pending steps.
        self.write_agy_db(db1, str(self.home / 'worktrees/alpha/agy-dup-repin-1'), [
            (0, 3, _agy_step_metadata(at=target_ts, model_enum=9999, fresh=600, output=100,
                                      cache_read=300, response_id='resp-dup-repin')),
        ])
        self.write_agy_db(db2, str(self.home / 'worktrees/alpha/agy-dup-repin-2'), [
            (0, 2, None),
            (1, 2, None),
        ])
        os.utime(db1, (d6_now, d6_now))
        os.utime(db2, (d6_now, d6_now))
        with patch.object(token_usage.time, 'time', return_value=d6_now):
            res_d6, _ = self.gather(now=d6_now)
        d6_agy = {row['date']: row['providers']['agy'] for row in res_d6['daily']}[target_key]
        self.assertEqual((d6_agy['tokens'], d6_agy['fresh_tokens'], d6_agy['output_tokens'],
                          d6_agy['cache_read_tokens'], d6_agy['cache_write_tokens'], d6_agy['partial']),
                         (1000, 600, 100, 300, 0, False))
        self.assertIsNone(d6_agy['usd'])

        # Remove conv 1, finalize conv 2 with a priced 400-token Gemini duplicate of the same response ID
        # plus a distinct priced 500-token Gemini event ($0.0016725), and advance AS_OF before D+7.
        db1.unlink()
        before2 = db2.stat()
        self.write_agy_db(db2, str(self.home / 'worktrees/alpha/agy-dup-repin-2'), [
            (0, 3, _agy_step_metadata(at=target_ts + 3600, model_enum=1532, fresh=240, output=40,
                                      cache_read=120, response_id='resp-dup-repin')),
            (1, 3, _agy_step_metadata(at=target_ts + 7200, model_enum=1532, fresh=300, output=50,
                                      cache_read=150, response_id='resp-distinct-repin')),
        ])
        self._bump_snapshot(db2, before2)
        os.utime(db2, (d7_now, d7_now))

        with (patch.object(token_prices, 'AS_OF', '2026-12-07'),
              patch.object(token_usage.time, 'time', return_value=d7_now)):
            res_d7, _ = self.gather(now=d7_now)
            res_d7_repeat, repeat_bytes = self.gather(now=d7_now + 60)
        self.assertEqual(repeat_bytes, 0)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM events WHERE provider = 'agy'").fetchone()[0], 2,
        )
        retained_row = self.db.execute(
            "SELECT model, tokens, nano_usd, fresh_tokens, output_tokens, cache_read_tokens, cache_write_tokens "
            "FROM events WHERE provider = 'agy' AND event = 'response:resp-dup-repin'",
        ).fetchone()
        self.assertEqual(retained_row, ('agy-model-9999', 1000, None, 600, 100, 300, 0))
        distinct_row = self.db.execute(
            "SELECT model, tokens, nano_usd, fresh_tokens, output_tokens, cache_read_tokens, cache_write_tokens "
            "FROM events WHERE provider = 'agy' AND event = 'response:resp-distinct-repin'",
        ).fetchone()
        self.assertEqual(distinct_row, ('gemini-4-neon', 500, 1_672_500, 300, 50, 150, 0))
        for res in (res_d7, res_d7_repeat):
            self.assertEqual(res['prices_as_of'], '2026-12-07')
            d7_agy = {row['date']: row['providers']['agy'] for row in res['daily']}[target_key]
            self.assertEqual((d7_agy['tokens'], d7_agy['fresh_tokens'], d7_agy['output_tokens'],
                              d7_agy['cache_read_tokens'], d7_agy['cache_write_tokens'], d7_agy['partial']),
                             (1500, 900, 150, 450, 0, False))
            self.assertAlmostEqual(d7_agy['usd'], 0.0016725, places=9)

        # D+8: raw agy events prune, yet D retains 1500 tokens at $0.0016725 with only the 500-token event priced.
        with (patch.object(token_prices, 'AS_OF', '2026-12-07'),
              patch.object(token_usage.time, 'time', return_value=d8_now)):
            res_d8, _ = self.gather(now=d8_now)
            res_d8_repeat, repeat_d8_bytes = self.gather(now=d8_now + 60)
        self.assertEqual(repeat_d8_bytes, 0)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM events WHERE provider = 'agy'").fetchone()[0], 0,
        )
        self.assertEqual(
            self.db.execute(
                "SELECT tokens, priced_tokens, nano_usd FROM daily_history WHERE day = ? AND provider = 'agy'",
                (target_key,),
            ).fetchone(),
            (1500, 500, 1_672_500),
        )
        for res in (res_d8, res_d8_repeat):
            d8_agy = {row['date']: row['providers']['agy'] for row in res['daily']}[target_key]
            self.assertEqual((d8_agy['tokens'], d8_agy['fresh_tokens'], d8_agy['output_tokens'],
                              d8_agy['cache_read_tokens'], d8_agy['cache_write_tokens'], d8_agy['partial']),
                             (1500, 900, 150, 450, 0, False))
            self.assertAlmostEqual(d8_agy['usd'], 0.0016725, places=9)

    def test_agy_duplicate_response_id_never_prices_retained_unpriced_row_without_repin(self):
        midday = self.at.replace(hour=12, minute=0, second=0, microsecond=0)
        now_ts = midday.timestamp() + 10
        today_key = midday.date().isoformat()
        ts = midday.timestamp()
        db1 = self.agy_db(1)
        db2 = self.agy_db(2)

        # Retain a 1000-token unpriced unknown enum 9999 row in ordinary current collection.
        self.write_agy_db(db1, str(self.home / 'worktrees/alpha/agy-dup-cur-1'), [
            (0, 3, _agy_step_metadata(at=ts, model_enum=9999, fresh=600, output=100,
                                      cache_read=300, response_id='resp-dup-cur')),
        ])
        os.utime(db1, (now_ts, now_ts))
        with patch.object(token_usage.time, 'time', return_value=now_ts):
            first, _ = self.gather(now=now_ts)
        agy1 = first['api_value']['providers'][2]
        self.assertEqual(agy1['tokens'], 1000)
        self.assertIsNone(agy1['usd'])
        self.assertEqual(agy1['unpriced'], [{'model': 'agy-model-9999', 'tokens': 1000}])

        # Add a priced 400-token Gemini duplicate with the same response ID plus a distinct 500-token Gemini event.
        self.write_agy_db(db2, str(self.home / 'worktrees/alpha/agy-dup-cur-2'), [
            (0, 3, _agy_step_metadata(at=ts + 1, model_enum=1532, fresh=240, output=40,
                                      cache_read=120, response_id='resp-dup-cur')),
            (1, 3, _agy_step_metadata(at=ts + 2, model_enum=1532, fresh=300, output=50,
                                      cache_read=150, response_id='resp-distinct-cur')),
        ])
        os.utime(db2, (now_ts + 5, now_ts + 5))
        with patch.object(token_usage.time, 'time', return_value=now_ts + 5):
            second, _ = self.gather(now=now_ts + 5)
            repeat, repeat_bytes = self.gather(now=now_ts + 10)
        self.assertEqual(repeat_bytes, 0)
        self.assertEqual(repeat, second)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM events WHERE provider = 'agy'").fetchone()[0], 2,
        )
        retained_row = self.db.execute(
            "SELECT model, tokens, nano_usd, fresh_tokens, output_tokens, cache_read_tokens, cache_write_tokens "
            "FROM events WHERE provider = 'agy' AND event = 'response:resp-dup-cur'",
        ).fetchone()
        self.assertEqual(retained_row, ('agy-model-9999', 1000, None, 600, 100, 300, 0))
        distinct_row = self.db.execute(
            "SELECT model, tokens, nano_usd, fresh_tokens, output_tokens, cache_read_tokens, cache_write_tokens "
            "FROM events WHERE provider = 'agy' AND event = 'response:resp-distinct-cur'",
        ).fetchone()
        self.assertEqual(distinct_row, ('gemini-4-neon', 500, 1_672_500, 300, 50, 150, 0))

        agy2 = second['api_value']['providers'][2]
        self.assertEqual(agy2['tokens'], 1500)
        self.assertAlmostEqual(agy2['usd'], 0.0016725, places=9)
        self.assertAlmostEqual(second['api_value']['total_usd'], 0.0016725, places=9)
        self.assertEqual(agy2['unpriced'], [{'model': 'agy-model-9999', 'tokens': 1000}])
        self.assertEqual(second['api_value']['left_out_tokens'], 1000)
        self.assertEqual((agy2['cache']['fresh_tokens'], agy2['cache']['output_tokens'],
                          agy2['cache']['cache_read_tokens'], agy2['cache']['cache_write_tokens']),
                         (900, 150, 450, 0))
        today_agy = {row['date']: row['providers']['agy'] for row in second['daily']}[today_key]
        self.assertEqual((today_agy['tokens'], today_agy['fresh_tokens'], today_agy['output_tokens'],
                          today_agy['cache_read_tokens'], today_agy['cache_write_tokens']),
                         (1500, 900, 150, 450, 0))
        self.assertAlmostEqual(today_agy['usd'], 0.0016725, places=9)

    def test_claude_advisor_message_iterations_counted_without_double_counting(self):
        # Real-shaped Claude JSONL record with message + advisor_message + message iterations.
        # Top-level message.usage sums only the type="message" iterations; advisor_message is separate.
        analyst_cwd = str(self.home / '.local/share/ce-dev-analysts/plan-921')
        t0 = self.at - datetime.timedelta(seconds=30)
        t1 = self.at - datetime.timedelta(seconds=20)
        t2 = self.at - datetime.timedelta(seconds=10)

        def advisor_record(msg_id, *, at, top_output=822):
            return {
                'type': 'assistant',
                'timestamp': at.isoformat(),
                'cwd': analyst_cwd,
                'advisorModel': 'claude-fable-5-2',
                'message': {
                    'id': msg_id,
                    'model': 'claude-opus-5-5',
                    'usage': {
                        'input_tokens': 4,
                        'cache_creation_input_tokens': 2794,
                        'cache_read_input_tokens': 248455,
                        'output_tokens': top_output,
                        'cache_creation': {
                            'ephemeral_1h_input_tokens': 1253,
                            'ephemeral_5m_input_tokens': 0,
                        },
                        'iterations': [
                            {
                                'type': 'message',
                                'input_tokens': 2,
                                'output_tokens': 132,
                                'cache_read_input_tokens': 123601,
                                'cache_creation_input_tokens': 1253,
                                'cache_creation': {
                                    'ephemeral_5m_input_tokens': 0,
                                    'ephemeral_1h_input_tokens': 1253,
                                },
                            },
                            {
                                'type': 'advisor_message',
                                'model': 'claude-fable-5-2',
                                'input_tokens': 122234,
                                'output_tokens': 9819,
                                'cache_read_input_tokens': 0,
                                'cache_creation_input_tokens': 0,
                                'cache_creation': {
                                    'ephemeral_5m_input_tokens': 0,
                                    'ephemeral_1h_input_tokens': 0,
                                },
                            },
                            {
                                'type': 'message',
                                'input_tokens': 2,
                                'output_tokens': top_output - 132,
                                'cache_read_input_tokens': 124854,
                                'cache_creation_input_tokens': 1541,
                                'cache_creation': {
                                    'ephemeral_5m_input_tokens': 1541,
                                    'ephemeral_1h_input_tokens': 0,
                                },
                            },
                        ],
                    },
                },
            }

        # Second message where advisor_message itself carries cache read + 5m/1h cache write fields.
        cached_advisor = {
            'type': 'assistant',
            'timestamp': t2.isoformat(),
            'cwd': analyst_cwd,
            'message': {
                'id': 'msg_advisor_cached',
                'model': 'claude-opus-5-5',
                'usage': {
                    'input_tokens': 10,
                    'output_tokens': 50,
                    'cache_read_input_tokens': 1000,
                    'cache_creation_input_tokens': 0,
                    'iterations': [
                        {
                            'type': 'advisor_message',
                            'model': 'claude-fable-5-2',
                            'input_tokens': 1000,
                            'output_tokens': 200,
                            'cache_read_input_tokens': 5000,
                            'cache_creation_input_tokens': 300,
                            'cache_creation': {
                                'ephemeral_5m_input_tokens': 100,
                                'ephemeral_1h_input_tokens': 200,
                            },
                        },
                    ],
                },
            },
        }

        # Write two streaming snapshots of msg_advisor_real plus cached_advisor; also copy msg_advisor_real into a fork.
        self.write(self.transcript(1), [
            advisor_record('msg_advisor_real', at=t0, top_output=500),
            advisor_record('msg_advisor_real', at=t1, top_output=822),
            cached_advisor,
        ])
        self.write(self.transcript(2), [
            advisor_record('msg_advisor_real', at=t1, top_output=822),
        ])

        result, _ = self.gather()
        claude = result['api_value']['providers'][0]
        self.assertFalse(claude['partial'])

        # Expected Opus tokens/USD (no double-counting of type="message" iterations or streaming/fork duplicates):
        # msg_advisor_real: fresh=4, out=822, read=248455, write_5m=1541, write_1h=1253 -> 252,075 tokens
        #   nano = 4*4000 + 822*20000 + 248455*200 + 1541*5000 + 1253*8000 = 83,876,000 ($0.083876)
        # msg_advisor_cached: fresh=10, out=50, read=1000, write=0 -> 1,060 tokens
        #   nano = 10*4000 + 50*20000 + 1000*200 = 1,240,000 ($0.00124)
        opus_tokens = 252075 + 1060
        opus_usd = (83_876_000 + 1_240_000) / 1_000_000_000

        # Expected Fable advisor tokens/USD (claude-fable-5-2: 8, 40, .20, 10, 16):
        # msg_advisor_real: fresh=122234, out=9819 -> 132,053 tokens
        #   nano = 122234*8000 + 9819*40000 = 1,370,632,000 ($1.370632)
        # msg_advisor_cached: fresh=1000, out=200, read=5000, write_5m=100, write_1h=200 -> 6,500 tokens
        #   nano = 1000*8000 + 200*40000 + 5000*200 + 100*10000 + 200*16000 = 21,200,000 ($0.0212)
        fable_tokens = 132053 + 6500
        fable_usd = (1_370_632_000 + 21_200_000) / 1_000_000_000

        self.assertEqual(claude['tokens'], opus_tokens + fable_tokens)
        self.assertAlmostEqual(claude['usd'], opus_usd + fable_usd, places=9)
        self.assertEqual(
            [(m['model'], m['tokens'], m['priced']) for m in claude['models']],
            [('claude-fable-5-2', fable_tokens, True), ('claude-opus-5-5', opus_tokens, True)],
        )
        self.assertAlmostEqual(claude['models'][0]['usd'], fable_usd, places=9)
        self.assertAlmostEqual(claude['models'][1]['usd'], opus_usd, places=9)
        self.assertEqual(
            (claude['cache']['fresh_tokens'], claude['cache']['output_tokens'],
             claude['cache']['cache_read_tokens'], claude['cache']['cache_write_tokens']),
            (4 + 10 + 122234 + 1000, 822 + 50 + 9819 + 200, 248455 + 1000 + 5000, 2794 + 300),
        )
        self.assertEqual(result['by_project'], [{
            'kind': 'seat', 'name': 'analysts',
            'usd': opus_usd + fable_usd,
            'claude_tokens': opus_tokens + fable_tokens, 'codex_tokens': None, 'agy_tokens': None,
            'claude_share_percent': 100, 'codex_share_percent': None, 'agy_share_percent': None,
        }])

        # Malformed cache_creation inside advisor_message fails closed (marks partial) without corrupting totals.
        bad_advisor = {
            'type': 'assistant',
            'timestamp': self.at.isoformat(),
            'cwd': analyst_cwd,
            'message': {
                'id': 'msg_advisor_bad',
                'model': 'claude-opus-5-5',
                'usage': {
                    'input_tokens': 10,
                    'output_tokens': 10,
                    'iterations': [{
                        'type': 'advisor_message',
                        'model': 'claude-fable-5-2',
                        'input_tokens': 100,
                        'output_tokens': 10,
                        'cache_creation_input_tokens': 50,
                        'cache_creation': {'ephemeral_5m_input_tokens': 30, 'ephemeral_1h_input_tokens': 30},
                    }],
                },
            },
        }
        self.write(self.transcript(3), [bad_advisor])
        after_bad, _ = self.gather()
        self.assertTrue(after_bad['api_value']['providers'][0]['partial'])
        self.assertEqual(after_bad['api_value']['providers'][0]['tokens'], opus_tokens + fable_tokens)

    def test_claude_pre_advisor_cache_replays_boundedly_without_double_counting(self):
        # Simulate a v2 cache populated by the previous release: file at EOF with a session cursor
        # (no 'advisor' marker), same price_pin, and only the top-level message:* event indexed.
        analyst_cwd = str(self.home / '.local/share/ce-dev-analysts/plan-921')
        path = self.transcript(1)
        row = {
            'type': 'assistant',
            'timestamp': self.at.isoformat(),
            'cwd': analyst_cwd,
            'message': {
                'id': 'msg_pre_advisor',
                'model': 'claude-opus-5-5',
                'usage': {
                    'input_tokens': 10,
                    'output_tokens': 50,
                    'cache_read_input_tokens': 1000,
                    'cache_creation_input_tokens': 0,
                    'iterations': [
                        {
                            'type': 'message',
                            'input_tokens': 10,
                            'output_tokens': 50,
                            'cache_read_input_tokens': 1000,
                            'cache_creation_input_tokens': 0,
                        },
                        {
                            'type': 'advisor_message',
                            'model': 'claude-fable-5-2',
                            'input_tokens': 10000,
                            'output_tokens': 500,
                            'cache_read_input_tokens': 0,
                            'cache_creation_input_tokens': 0,
                        },
                    ],
                },
            },
        }
        size = self.write(path, [row])
        info = path.stat()
        file_id = 'claude:' + token_usage.hashlib.sha256(os.fsencode(path)).hexdigest()
        token_usage._ensure_schema(self.db)
        self.db.execute('INSERT INTO price_pin VALUES (?)', (token_prices.AS_OF,))
        self.db.execute(
            'INSERT INTO files VALUES (?, ?, ?, ?, ?, ?, ?)',
            (file_id, f'{info.st_dev}:{info.st_ino}', info.st_mtime_ns, size, size,
             json.dumps({'cwd': analyst_cwd, 'place': ['other', ''], 'session': path.stem}), info.st_mtime),
        )
        self.db.execute(
            'INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            ('claude', 'message:msg_pre_advisor', file_id, self.at.timestamp(), 'other', '',
             'claude-opus-5-5', 1060, 1_240_000, 10, 50, 1000, 0),
        )
        self.db.commit()

        # Under a tiny budget, replay is bounded: marks partial and retains existing main totals.
        bounded, bounded_bytes = self.gather(budget=64)
        self.assertLessEqual(bounded_bytes, 64)
        self.assertTrue(bounded['api_value']['providers'][0]['partial'])
        self.assertEqual(bounded['api_value']['providers'][0]['tokens'], 1060)

        # Next pass completes the bounded replay, backfills claude-fable-5-2, and never double-counts opus.
        backfilled, replay_bytes = self.gather()
        self.assertEqual(replay_bytes, size)
        claude = backfilled['api_value']['providers'][0]
        self.assertFalse(claude['partial'])
        self.assertEqual(claude['tokens'], 1060 + 10500)
        self.assertEqual(
            [(m['model'], m['tokens'], m['priced']) for m in claude['models']],
            [('claude-fable-5-2', 10500, True), ('claude-opus-5-5', 1060, True)],
        )
        self.assertEqual(backfilled['by_project'], [{
            'kind': 'seat', 'name': 'analysts',
            'usd': (1_240_000 + 100_000_000) / 1_000_000_000,
            'claude_tokens': 11560, 'codex_tokens': None, 'agy_tokens': None,
            'claude_share_percent': 100, 'codex_share_percent': None, 'agy_share_percent': None,
        }])

        # Steady state after backfill reads 0 bytes.
        steady, steady_bytes = self.gather()
        self.assertEqual(steady_bytes, 0)
        self.assertEqual(steady, backfilled)

    def test_claude_malformed_iterations_and_cache_creation_fail_closed(self):
        cwd = str(self.home / 'worktrees/alpha/task')
        malformed_cases = {
            'missing_iteration_type': {
                'input_tokens': 10, 'output_tokens': 10,
                'iterations': [{'model': 'claude-fable-5-2', 'input_tokens': 100}],
            },
            'empty_iteration_type': {
                'input_tokens': 10, 'output_tokens': 10,
                'iterations': [{'type': '', 'model': 'claude-fable-5-2', 'input_tokens': 100}],
            },
            'non_list_iterations': {
                'input_tokens': 10, 'output_tokens': 10,
                'iterations': {'type': 'advisor_message', 'input_tokens': 100},
            },
            'non_dict_iteration_item': {
                'input_tokens': 10, 'output_tokens': 10,
                'iterations': ['advisor_message'],
            },
            'advisor_cache_creation_list': {
                'input_tokens': 10, 'output_tokens': 10,
                'iterations': [{
                    'type': 'advisor_message', 'model': 'claude-fable-5-2',
                    'input_tokens': 50, 'output_tokens': 10,
                    'cache_creation_input_tokens': 100,
                    'cache_creation': [100],
                }],
            },
            'advisor_cache_creation_str': {
                'input_tokens': 10, 'output_tokens': 10,
                'iterations': [{
                    'type': 'advisor_message', 'model': 'claude-fable-5-2',
                    'input_tokens': 50, 'output_tokens': 10,
                    'cache_creation_input_tokens': 100,
                    'cache_creation': '1h',
                }],
            },
        }
        for index, (name, bad_usage) in enumerate(malformed_cases.items(), start=1):
            with self.subTest(name):
                db = sqlite3.connect(':memory:')
                self.addCleanup(db.close)
                path = self.transcript(index)
                self.write(path, [{
                    'type': 'assistant',
                    'timestamp': self.at.isoformat(),
                    'cwd': cwd,
                    'message': {'id': f'msg_bad_{index}', 'model': 'claude-opus-5-5', 'usage': bad_usage},
                }])
                out, _ = token_usage.collect(
                    db, home=self.home, owner=os.getuid(), now=NOW + 1, registered=('alpha',),
                )
                claude = out['api_value']['providers'][0]
                self.assertTrue(claude['partial'])
                self.assertIsNone(claude['tokens'])
                path.unlink()

        # Real Claude Code emits "iterations": null on zero-token rows; this must not falsely mark partial.
        self.write(self.transcript(99), [{
            'type': 'assistant',
            'timestamp': self.at.isoformat(),
            'cwd': cwd,
            'message': {
                'id': 'msg_null_iterations',
                'model': 'claude-opus-5-5',
                'usage': {
                    'input_tokens': 0, 'output_tokens': 0,
                    'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0,
                    'iterations': None,
                },
            },
        }])
        clean, _ = self.gather()
        self.assertFalse(clean['api_value']['providers'][0]['partial'])
        self.assertIsNone(clean['api_value']['providers'][0]['tokens'])


class ClockHygieneTests(unittest.TestCase):
    """#392: every test here reads a NOW taken when it runs, however long ago the module was imported."""

    def test_every_test_class_takes_its_own_clock(self):
        classes = [c for c in globals().values() if isinstance(c, type) and issubclass(c, unittest.TestCase)
                   and c.__module__ == __name__ and c not in (Case, ClockHygieneTests)]
        self.assertTrue(classes)
        self.assertEqual([c.__name__ for c in classes if not issubclass(c, Case)], [],
                         'a test class here derives from Case, so NOW is taken when its test runs')

    def test_a_now_taken_long_ago_is_renewed_before_a_test_runs(self):
        global NOW
        seen = []

        class Probe(Case):
            def test_now(self):
                seen.append(NOW)
        aged, NOW = NOW, time.time() - 10 * usage.FRESH          # as if many modules ran after the import
        try:
            result = unittest.TestResult()
            Probe('test_now').run(result)
        finally:
            NOW = aged
        self.assertTrue(result.wasSuccessful())
        self.assertLess(abs(seen[0] - time.time()), usage.FRESH / 10, 'the test saw the import-time clock')


if __name__ == '__main__':
    unittest.main()
