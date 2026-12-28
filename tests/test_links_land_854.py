"""Regression tests for #854: Telegram and Plan so far links land where they point.

Covers:
- /files/evidence/<path> strict route/path validation, ~/evidence containment, symlink refusal,
  redacted preview API reuse, ancestor expansion, highlight, and mark-read only on successful open.
- Telegram owner card links resolving to /steps/<slug>, preserving valid step detail links and
  special cases (Recovery -> /agents).
- Release rows (Dashboard and Releases) linking to /releases/<v>, validated lookup, and missing-entry handling.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib import parse as urllib_parse

import support  # noqa: F401
import om_evidence as evidence
from om_browser_ui import server, web
from om_owner_requests import workboard_card_id, workboard_card_slug
from om_telegram_relay import Relay, WORKBOARD, telegram_link, telegram_parts


ROOT = Path(__file__).resolve().parents[1]
SETTINGS = {
    'schema_version': 1,
    'owner_login': 'j3w1@example.com',
    'origin': 'https://forge.tail1234.ts.net',
    'port': 8443,
    'frame_ancestors': [],
    'self_addresses': [],
    'refused_peers': {},
}


def _find_node() -> str | None:
    return shutil.which('node')


class EvidencePathContainmentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.ev_root = self.home / 'evidence'
        self.ev_root.mkdir()
        self.reports_root = self.home / '.local/state/om/reports'
        self.reports_root.mkdir(parents=True)
        stub = patch.object(evidence, 'HOME', self.home)
        stub.start()
        self.addCleanup(stub.stop)

    def test_resolve_evidence_path_allows_nested_file_under_evidence_only(self):
        target = self.ev_root / 'os' / 'analysts' / 'PLAN-SO-FAR-v15.md'
        target.parent.mkdir(parents=True)
        target.write_text('# Plan\npassword=top-secret-854\n', encoding='utf-8')
        resolved = evidence.resolve_evidence_path(('os', 'analysts', 'PLAN-SO-FAR-v15.md'))
        self.assertEqual(resolved, target)
        text = evidence.read_file(resolved)
        self.assertIn('# Plan', text)
        self.assertNotIn('top-secret-854', text)

    def test_resolve_evidence_path_refuses_traversal_controls_and_symlinks(self):
        outside = self.home / 'private'
        outside.mkdir()
        secret = outside / 'secret.txt'
        secret.write_text('do-not-leak', encoding='utf-8')
        (self.ev_root / 'file-link.md').symlink_to(secret)
        (self.ev_root / 'dir-link').symlink_to(outside, target_is_directory=True)
        (self.reports_root / 'report.md').write_text('report only', encoding='utf-8')

        for bad in (
            (),
            ('',),
            ('.',),
            ('..',),
            ('repo', '..', 'secret.txt'),
            ('repo/sub', 'file.md'),
            ('repo\\sub', 'file.md'),
            ('bad\x00name.md',),
            ('bad\nname.md',),
            ('a' * 256,),
            ('file-link.md',),
            ('dir-link', 'secret.txt'),
            ('..', '.local', 'state', 'omctl', 'reports', 'report.md'),
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(evidence.EvidenceError) as ctx:
                    evidence.resolve_evidence_path(bad)
                self.assertEqual(ctx.exception.code, 'not_allowed')

        # reports/ under /files/evidence/ points to ~/evidence/reports/..., NOT ~/.local/state/om/reports/...
        report_candidate = evidence.resolve_evidence_path(('reports', 'report.md'))
        self.assertEqual(report_candidate, self.ev_root / 'reports' / 'report.md')
        with self.assertRaises(FileNotFoundError):
            evidence.read_file(report_candidate)


class RouteValidatorTests(unittest.TestCase):
    def test_files_evidence_route_validation(self):
        self.assertEqual(
            server.parse_files_evidence_path('/files/evidence/os/analysts/PLAN-SO-FAR-v15.md'),
            ('os', 'analysts', 'PLAN-SO-FAR-v15.md'),
        )
        self.assertEqual(
            server.parse_files_evidence_path('/files/evidence/repo/my%20file.md'),
            ('repo', 'my file.md'),
        )
        for bad in (
            '/files/evidence',
            '/files/evidence/',
            '/files/evidence/repo/',
            '/files/evidence/repo//file.md',
            '/files/evidence/../secret',
            '/files/evidence/%2e%2e/secret',
            '/files/evidence/repo/%2e%2e/secret',
            '/files/evidence/repo/%2e/file.md',
            '/files/evidence/repo/a%2fb.md',
            '/files/evidence/repo/a%2Fb.md',
            '/files/evidence/repo/a%5cb.md',
            '/files/evidence/repo/a%00b.md',
            '/files/evidence/repo/a%0ab.md',
            '/files/evidence/repo/bad%ZZ.md',
            '/files/evidence/repo/' + 'x' * 256,
            '/files/evidence/' + 'a/' * 1100 + 'f.md',
        ):
            with self.subTest(bad=bad):
                self.assertIsNone(server.parse_files_evidence_path(bad))

    def test_evidence_query_path_validation(self):
        self.assertEqual(
            server.parse_evidence_query_path('os/analysts/PLAN.md'),
            ('os', 'analysts', 'PLAN.md'),
        )
        for bad in (
            '',
            '/etc/passwd',
            'repo/',
            'repo//file.md',
            '../secret',
            'repo/../secret',
            'repo/./file.md',
            'repo\\file.md',
            'repo/bad\x00.md',
            'repo/' + 'x' * 256,
        ):
            with self.subTest(bad=bad):
                self.assertIsNone(server.parse_evidence_query_path(bad))

    def test_steps_and_releases_route_validation(self):
        card_slug = 'card-' + 'a' * 64
        self.assertEqual(server.releases_steps_page('/steps'), server.STEPS_PAGE)
        self.assertEqual(server.releases_steps_page('/steps/' + card_slug), server.STEPS_PAGE)
        self.assertEqual(server.releases_steps_page('/steps/750-orca-update'), server.STEP_DETAIL_PAGE)
        self.assertIsNone(server.releases_steps_page('/steps/card-' + 'a' * 65))
        self.assertIsNone(server.releases_steps_page('/steps/BadUpper'))
        self.assertIsNone(server.releases_steps_page('/steps/../etc'))
        self.assertIsNone(server.releases_steps_page('/steps/a%2fb'))

        for good_ver in ('5.0.229', '0.23.42', 'v0.22.4', '5.0.229-rc.1', '5.0.229+build.1', '5.0.229-rc.1+build.1'):
            with self.subTest(good_ver=good_ver):
                encoded = '/releases/' + urllib_parse.quote(good_ver, safe='')
                self.assertTrue(server.is_release_version_path('/releases/' + good_ver))
                self.assertTrue(server.is_release_version_path(encoded))
                self.assertEqual(server.parse_release_version_path(encoded), good_ver)
                self.assertEqual(server.releases_steps_page(encoded), server.RELEASES_PAGE)
        for bad_ver in (
            '',
            '..',
            '%2e%2e',
            '5.0.229-..',
            '5.0.229/extra',
            '5.0.229%2fextra',
            '5.0.229%ZZ',
            'not-a-version',
            '5.0',
            '5.0.229-',
            '5.0.229+',
        ):
            with self.subTest(bad_ver=bad_ver):
                self.assertFalse(server.is_release_version_path('/releases/' + bad_ver))
                self.assertIsNone(server.releases_steps_page('/releases/' + bad_ver))

    def test_unicode_evidence_route_validation(self):
        self.assertEqual(
            server.parse_files_evidence_path('/files/evidence/repo/%E4%B8%AD%E6%96%87-%F0%9F%9A%80.md'),
            ('repo', '中文-🚀.md'),
        )
        self.assertEqual(
            server.parse_evidence_query_path('repo/中文-🚀.md'),
            ('repo', '中文-🚀.md'),
        )


class TelegramOwnerCardLinkTests(unittest.TestCase):
    def test_owner_row_link_uses_stable_steps_card_slug_and_preserves_special_cases(self):
        ident = 'oq-' + '12ab34cd' * 3
        slug = workboard_card_slug(ident)
        self.assertEqual(slug, 'card-' + workboard_card_id(ident))
        self.assertRegex(slug, r'^card-[0-9a-f]{64}$')

        row = {'id': ident, 'thread': {'project': 'os', 'task': 'issue-854', 'issue': 854}}
        self.assertEqual(
            Relay._owner_row_link(row),
            telegram_link(WORKBOARD + 'steps/' + slug, 'os#854 on the Workboard'),
        )
        # Recovery admin special case stays on /agents
        recovery = {'id': ident, 'thread': {'project': 'os', 'task': 'Recovery', 'route': 'admin'}}
        self.assertEqual(
            Relay._owner_row_link(recovery),
            telegram_link(WORKBOARD + 'agents', 'Post-boot seat report (Agent Map)'),
        )
        # Missing/non-IDENT id falls back cleanly
        self.assertEqual(
            Relay._owner_row_link({'thread': {'project': 'os', 'task': 'issue-854', 'issue': 854}}),
            telegram_link(WORKBOARD + '#row=os%23854', 'os#854 on the Workboard'),
        )
        self.assertEqual(
            Relay._owner_row_link({'thread': {'project': 'os', 'task': 'review'}}),
            telegram_link(WORKBOARD + 'steps', 'Open the Workboard'),
        )

    def _multipart_row(self, ident):
        return {
            'id': ident,
            'kind': 'question',
            'state': 'open',
            'question': 'Review this long plan:\n' + ('detail line ' * 420),
            'options': ['Approve', 'Decline'],
            'thread': {'project': 'os', 'task': 'issue-854', 'issue': 854},
            'delivery': {},
            'card': {'nonce': 'a' * 16, 'message_id': 777},
        }

    def _make_stub_relay(self, receipts):
        relay = Relay.__new__(Relay)
        relay.owner = 123456
        relay._lock = __import__('threading').RLock()
        relay._notice_sending = __import__('threading').Lock()
        relay._notice_parts = dict(receipts)
        relay._progress_messages = set()
        relay._clock = lambda: 1700000000.0
        relay.edited = []
        relay.sent_parts = []
        relay.admissions = []

        def fake_api(method, payload):
            relay.edited.append((method, payload))
            return {'ok': True, 'result': {'message_id': payload['message_id']}}

        def fake_send_om_parts(parts, *, silent=False, reply_to=None, receipt=None, owner_card=False,
                               work_result=False, result_id=None):
            relay.sent_parts.append((parts, receipt))
            if receipt is not None:
                while len(receipt['messages']) < len(parts):
                    receipt['messages'].append(800 + len(receipt['messages']))
                return list(receipt['messages'])
            return [800 + i for i in range(len(parts))]

        relay._api = fake_api
        relay._send_om_parts = fake_send_om_parts
        relay._admission = lambda req, **kw: (relay.admissions.append(req) or {'ok': True})
        return relay

    def test_edit_owner_card_upgrade_resumes_pre_854_both_layouts_and_preserves_uncertainty(self):
        ident = 'oq-' + '12ab34cd' * 3
        row = self._multipart_row(ident)
        key = f'owner-edit:{ident}:open'

        # 1. Pre-#854 stored layout 1 (no 'layout' key, legacy=True, #row= link)
        old_legacy_text = Relay._owner_text(row, legacy=True, legacy_link=True)
        old_legacy_parts = telegram_parts(old_legacy_text, legacy=True)
        self.assertGreater(len(old_legacy_parts), 1)
        fp_legacy = Relay._notice_fingerprint(old_legacy_text, True, 777)
        relay_legacy = self._make_stub_relay({
            key: {'since': 1699999000.0, 'fingerprint': fp_legacy, 'messages': [777], 'uncertain': False},
        })
        relay_legacy._edit_owner_card(row, None)
        self.assertEqual(relay_legacy.admissions[-1]['status'], 'edited')
        self.assertEqual(relay_legacy.sent_parts[0][0], old_legacy_parts)
        self.assertIn('#row=os%23854', ''.join(p[0] for p in relay_legacy.sent_parts[0][0]))

        # 2. Pre-#854 stored layout 2 ('layout': 2, modern layout, #row= link)
        old_modern_text = Relay._owner_text(row, legacy=False, legacy_link=True)
        old_modern_parts = telegram_parts(old_modern_text)
        self.assertGreater(len(old_modern_parts), 1)
        fp_modern = Relay._notice_fingerprint(old_modern_text, True, 777)
        relay_modern = self._make_stub_relay({
            key: {'since': 1699999000.0, 'fingerprint': fp_modern, 'messages': [777], 'uncertain': False, 'layout': 2},
        })
        relay_modern._edit_owner_card(row, None)
        self.assertEqual(relay_modern.admissions[-1]['status'], 'edited')
        self.assertEqual(relay_modern.sent_parts[0][0], old_modern_parts)
        self.assertIn('#row=os%23854', relay_modern.sent_parts[0][0][-1][0])

        # 3. Pre-#854 uncertain receipt preserves uncertainty instead of resending
        relay_uncertain = self._make_stub_relay({
            key: {'since': 1699999000.0, 'fingerprint': fp_modern, 'messages': [777], 'uncertain': True, 'layout': 2},
        })
        relay_uncertain._edit_owner_card(row, None)
        self.assertEqual(relay_uncertain.sent_parts, [])
        self.assertEqual(relay_uncertain.admissions[-1]['status'], 'unknown')

        # 4. Fresh edit with no prior receipt uses the new #854 /steps/card-<id> URL
        relay_fresh = self._make_stub_relay({})
        relay_fresh._edit_owner_card(row, None)
        self.assertEqual(relay_fresh.admissions[-1]['status'], 'edited')
        self.assertIn('steps/' + workboard_card_slug(ident), relay_fresh.sent_parts[0][0][-1][0])


class MockedServerDeepLinkTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.ev_root = self.home / 'evidence'
        self.ev_root.mkdir()
        self.reports_root = self.home / '.local/state/om/reports'
        self.reports_root.mkdir(parents=True)
        stub = patch.object(evidence, 'HOME', self.home)
        stub.start()
        self.addCleanup(stub.stop)
        self.state_dir = self.home / 'controller-state'
        self.state_dir.mkdir()
        self.session_state = self.state_dir / 'viewer-sessions-serve.json'
        self.board_doc = {
            'inbox': {'posts': []},
            'build': [{'needs_you': {'posts': []}}],
        }
        om_stub = patch.object(server, 'OM_PROJECTION_PATH', self.home / 'no-om.json')
        om_stub.start()
        self.addCleanup(om_stub.stop)

        async def _om_board(cached=True):
            return self.board_doc

        async def _om_now():
            return self.board_doc

        async def _om_status():
            return {'text': 'status ok'}

        self.facade = SimpleNamespace(om_board=_om_board, om_now=_om_now, om_status=_om_status)
        self.app = server.App(self.facade, SETTINGS, session_state=self.session_state)

    async def call(self, method, target, *, cookie=None, csrf=None, headers=None, body=b''):
        hdrs = {'host': 'forge.tail1234.ts.net', 'tailscale-user-login': 'j3w1@example.com', 'sec-fetch-site': 'same-origin'}
        if method != 'GET':
            hdrs['origin'] = SETTINGS['origin']
            hdrs['content-type'] = 'application/json'
            hdrs['content-length'] = str(len(body))
        if cookie:
            hdrs['cookie'] = cookie
        if csrf:
            hdrs['x-om-csrf'] = csrf
        if headers:
            hdrs.update(headers)
        reader = asyncio.StreamReader()
        if body:
            reader.feed_data(body)
        reader.feed_eof()
        req = web.Request(method, target, hdrs, b'')
        req.reader = reader
        req.remaining = len(body)
        req.origin = SETTINGS['origin']
        buf = bytearray()

        class _Writer:
            def write(self, data):
                buf.extend(data)

            async def drain(self):
                pass

        await self.app.route(req, _Writer(), SETTINGS, 'j3w1@example.com')
        head, _, body = bytes(buf).partition(b'\r\n\r\n')
        status = int(head.split(b'\r\n', 1)[0].split()[1])
        return status, head.decode('latin1'), body

    async def start_session(self):
        status, head, body = await self.call('GET', '/files', headers={'sec-fetch-dest': 'document'})
        self.assertEqual(status, 200)
        cookie = ''
        for line in head.split('\r\n'):
            if line.lower().startswith('set-cookie:'):
                cookie = line.split(':', 1)[1].strip().split(';', 1)[0]
        marker = b'<meta name="om-csrf" content="'
        pos = body.index(marker) + len(marker)
        csrf = body[pos:body.index(b'"', pos)].decode('ascii')
        return cookie, csrf

    async def test_deep_link_pages_and_evidence_api_containment(self):
        plan = self.ev_root / 'os' / 'analysts' / 'PLAN-SO-FAR-v15.md'
        plan.parent.mkdir(parents=True)
        plan.write_text('# Plan v15\npassword=super-secret-value\n', encoding='utf-8')
        binary = self.ev_root / 'os' / 'bin.dat'
        binary.write_bytes(b'\x00\x01\x02')
        outside = self.home / 'private' / 'secret.txt'
        outside.parent.mkdir()
        outside.write_text('outside-secret', encoding='utf-8')
        (self.ev_root / 'escape.md').symlink_to(outside)
        (self.reports_root / 'only-report.md').write_text('report body', encoding='utf-8')

        cookie, csrf = await self.start_session()

        # Valid deep-link pages serve 200 HTML (including encoded '+' release version and Unicode evidence path)
        for valid_route in (
            '/files/evidence/os/analysts/PLAN-SO-FAR-v15.md',
            '/files/evidence/os/%E4%B8%AD%E6%96%87-%F0%9F%9A%80.md',
            '/steps/card-' + 'a' * 64,
            '/steps/750-orca-update',
            '/releases/5.0.229',
            '/releases/5.0.229-rc.1',
            '/releases/5.0.229%2Bbuild.1',
            '/releases/5.0.229-rc.1%2Bbuild.1',
        ):
            with self.subTest(valid_route=valid_route):
                status, _, _ = await self.call('GET', valid_route, cookie=cookie, headers={'sec-fetch-dest': 'document'})
                self.assertEqual(status, 200)

        # Access log helper redacts raw evidence path to fixed route label (a2.3)
        self.assertEqual(
            server._safe_access_log_path('/files/evidence/os/secret-token/PLAN.md'),
            '/files/evidence/<path>',
        )
        self.assertEqual(server._safe_access_log_path('/releases/5.0.229%2Bbuild.1'), '/releases/5.0.229%2Bbuild.1')

        # Invalid/traversal deep-link pages return 404
        for invalid_route in (
            '/files/evidence/',
            '/files/evidence/../private/secret.txt',
            '/files/evidence/%2e%2e/private/secret.txt',
            '/files/evidence/os%2f..%2fprivate/secret.txt',
            '/files/evidence/os%5csecret.txt',
            '/releases/..',
            '/releases/%2e%2e',
            '/releases/5.0.1-..',
            '/releases/not-a-version',
            '/steps/card-' + 'a' * 65,
            '/steps/a%2fb',
        ):
            with self.subTest(invalid_route=invalid_route):
                status, _, _ = await self.call('GET', invalid_route, cookie=cookie, headers={'sec-fetch-dest': 'document'})
                self.assertEqual(status, 404)

        # /api/evidence/file?path=... requires CSRF/session
        with self.assertRaises(web.HTTPError) as auth_err:
            await self.call('GET', '/api/evidence/file?path=os/analysts/PLAN-SO-FAR-v15.md')
        self.assertEqual(auth_err.exception.status, 403)

        # Valid ~/evidence file returns redacted preview + matching opaque handle + folder_ids + size from fstat (a2.4)
        real_read = evidence.read_file_with_meta
        with patch.object(evidence, 'read_file_with_meta', side_effect=real_read) as mocked_read:
            status, _, body = await self.call(
                'GET', '/api/evidence/file?path=os/analysts/PLAN-SO-FAR-v15.md',
                cookie=cookie, csrf=csrf,
            )
        self.assertEqual(status, 200)
        self.assertEqual(mocked_read.call_count, 1)
        doc = json.loads(body)
        self.assertTrue(doc['ok'])
        self.assertRegex(doc['id'], r'^[0-9a-f]{32}$')
        self.assertEqual(doc['size'], plan.stat().st_size)
        self.assertIn('# Plan v15', doc['text'])
        self.assertNotIn('super-secret-value', doc['text'])
        self.assertEqual(doc['parts'], ['evidence', 'os', 'analysts', 'PLAN-SO-FAR-v15.md'])
        self.assertEqual(len(doc['folder_ids']), 3)

        # Symlink -> 404 not_allowed; reports -> 404 not_found; missing -> 404 not_found; binary -> 409 binary
        for qpath, exp_status, exp_code in (
            ('escape.md', 404, 'not_allowed'),
            ('reports/only-report.md', 404, 'not_found'),
            ('os/missing.md', 404, 'not_found'),
            ('os/bin.dat', 409, 'binary'),
        ):
            with self.subTest(qpath=qpath):
                st_code, _, raw = await self.call('GET', '/api/evidence/file?path=' + qpath, cookie=cookie, csrf=csrf)
                self.assertEqual(st_code, exp_status)
                self.assertEqual(json.loads(raw)['code'], exp_code)

        # Traversal query paths -> 400
        for bad_q in ('../private/secret.txt', '%2e%2e/private/secret.txt', '/etc/passwd', 'a//b.md', ''):
            with self.subTest(bad_q=bad_q):
                with self.assertRaises(web.HTTPError) as err:
                    await self.call('GET', '/api/evidence/file?path=' + bad_q, cookie=cookie, csrf=csrf)
                self.assertEqual(err.exception.status, 400)

        # Populate board with #853-shaped posts and fetch before preview/mark-read
        post_v15 = {
            'href': '/files/evidence/os/analysts/PLAN-SO-FAR-v15.md',
            'title': 'Plan so far v15',
            'plan': 'os',
            'sub': 'analysts',
            'age': '1m',
        }
        post_v14 = {
            'href': '/files/evidence/os/analysts/PLAN-SO-FAR-v14.md',
            'title': 'Plan so far v14',
            'plan': 'os',
            'age': '10m',
        }
        self.board_doc = {
            'inbox': {'posts': [dict(post_v15), dict(post_v14)]},
            'build': [{'needs_you': {'posts': [dict(post_v15)]}}],
        }
        st_b0, _, body_b0 = await self.call('GET', '/api/om?view=board', cookie=cookie, csrf=csrf)
        self.assertEqual(st_b0, 200)
        self.assertEqual(len(json.loads(body_b0)['board']['inbox']['posts']), 2)

        # Re-open preview while post_v15 is published to obtain an opaque open proof
        st_p1, _, body_p1 = await self.call(
            'GET', '/api/evidence/file?path=os/analysts/PLAN-SO-FAR-v15.md',
            cookie=cookie, csrf=csrf,
        )
        self.assertEqual(st_p1, 200)
        proof_v15 = json.loads(body_p1)['read_proof']
        self.assertRegex(proof_v15, r'^[0-9a-f]{32}$')

        # POST /api/evidence/read refuses unknown proofs, persists receipt without echoing raw href (a2.2, a2.3)
        st_unopened, _, _ = await self.call(
            'POST', '/api/evidence/read', cookie=cookie, csrf=csrf,
            body=json.dumps({'proof': '0' * 32}).encode('utf-8'),
        )
        self.assertEqual(st_unopened, 404)
        st_read, _, raw_read = await self.call(
            'POST', '/api/evidence/read', cookie=cookie, csrf=csrf,
            body=json.dumps({'proof': proof_v15}).encode('utf-8'),
        )
        self.assertEqual(st_read, 200)
        read_doc = json.loads(raw_read)
        self.assertEqual(read_doc, {'ok': True})
        self.assertNotIn('href', read_doc)

        # Idempotent retry succeeds
        st_retry, _, _ = await self.call(
            'POST', '/api/evidence/read', cookie=cookie, csrf=csrf,
            body=json.dumps({'proof': proof_v15}).encode('utf-8'),
        )
        self.assertEqual(st_retry, 200)

        # Persisted receipt file exists, is private (0o600), and stores no raw path/title
        receipt_file = self.state_dir / 'evidence-read-receipts.json'
        self.assertTrue(receipt_file.exists())
        self.assertEqual(receipt_file.lstat().st_mode & 0o777, 0o600)
        receipt_raw = receipt_file.read_text(encoding='utf-8')
        self.assertNotIn('PLAN-SO-FAR-v15.md', receipt_raw)
        self.assertNotIn('Plan so far v15', receipt_raw)

        # Board routes (/api/om?view=board, /api/om?view=now, /api/om) filter the read post even when age ticks
        self.board_doc = {
            'inbox': {'posts': [dict(post_v15, age='5m'), dict(post_v14)]},
            'build': [{'needs_you': {'posts': [dict(post_v15, age='5m')]}}],
        }
        for route in ('/api/om?view=board', '/api/om?view=now', '/api/om'):
            st_b, _, body_b = await self.call('GET', route, cookie=cookie, csrf=csrf)
            self.assertEqual(st_b, 200)
            b = json.loads(body_b)['board']
            self.assertEqual([p['title'] for p in b['inbox']['posts']], ['Plan so far v14'])
            self.assertEqual(b['build'][0]['needs_you']['posts'], [])

        # Survives App/controller restart (a2.2)
        self.app = server.App(self.facade, SETTINGS, session_state=self.session_state)
        cookie2, csrf2 = await self.start_session()
        st_restart, _, body_restart = await self.call('GET', '/api/om?view=board', cookie=cookie2, csrf=csrf2)
        self.assertEqual(st_restart, 200)
        self.assertEqual([p['title'] for p in json.loads(body_restart)['board']['inbox']['posts']], ['Plan so far v14'])

        # Repost with new post identity/revision at the same path stays UNREAD (a2.2)
        self.board_doc = {
            'inbox': {'posts': [dict(post_v15, revision='rev-2', age='0m'), dict(post_v14)]},
            'build': [{'needs_you': {'posts': [dict(post_v15, revision='rev-2', age='0m')]}}],
        }
        st_repost, _, body_repost = await self.call('GET', '/api/om?view=board', cookie=cookie2, csrf=csrf2)
        self.assertEqual(st_repost, 200)
        self.assertEqual(len(json.loads(body_repost)['board']['inbox']['posts']), 2)

        # New file content revision at the same path stays UNREAD even with identical post metadata (a2.2)
        self.board_doc = {
            'inbox': {'posts': [dict(post_v15, age='6m'), dict(post_v14)]},
            'build': [{'needs_you': {'posts': [dict(post_v15, age='6m')]}}],
        }
        plan.write_text('# Plan v15 revised\nnew content\n', encoding='utf-8')
        st_rev, _, body_rev = await self.call('GET', '/api/om?view=board', cookie=cookie2, csrf=csrf2)
        self.assertEqual(st_rev, 200)
        self.assertEqual(len(json.loads(body_rev)['board']['inbox']['posts']), 2)

        # Persistence failure returns 503 and does not pretend success
        st_f2, _, body_f2 = await self.call(
            'GET', '/api/evidence/file?path=os/analysts/PLAN-SO-FAR-v15.md',
            cookie=cookie2, csrf=csrf2,
        )
        self.assertEqual(st_f2, 200)
        proof2 = json.loads(body_f2)['read_proof']
        real_write_private = web._write_private_json

        def fail_receipt_write(path, value):
            if Path(path).name == 'evidence-read-receipts.json':
                raise OSError('disk full')
            return real_write_private(path, value)

        with patch.object(web, '_write_private_json', side_effect=fail_receipt_write):
            st_fail, _, body_fail = await self.call(
                'POST', '/api/evidence/read', cookie=cookie2, csrf=csrf2,
                body=json.dumps({'proof': proof2}).encode('utf-8'),
            )
        self.assertEqual(st_fail, 503)
        self.assertEqual(json.loads(body_fail)['code'], 'unavailable')

    async def test_a4_1_open_proof_binds_preview_revision_and_fails_open_on_digest_failure(self):
        """Regression a4.1: bind opaque open proof at preview time, reject absent/stale/digest-failed posts."""
        plan = self.ev_root / 'os' / 'analysts' / 'PLAN-SO-FAR-v16.md'
        plan.parent.mkdir(parents=True)
        plan.write_text('# Plan v16\nbody v1\n', encoding='utf-8')
        cookie, csrf = await self.start_session()

        # 1. Post absent at preview -> later published post must stay UNREAD
        self.board_doc = {'inbox': {'posts': []}, 'build': [{'needs_you': {'posts': []}}]}
        st0, _, raw0 = await self.call(
            'GET', '/api/evidence/file?path=os/analysts/PLAN-SO-FAR-v16.md',
            cookie=cookie, csrf=csrf,
        )
        self.assertEqual(st0, 200)
        doc0 = json.loads(raw0)
        self.assertNotIn('read_proof', doc0)

        post_q1 = {
            'href': '/files/evidence/os/analysts/PLAN-SO-FAR-v16.md',
            'title': 'Plan so far v16',
            'plan': 'os',
            'sub': 'analysts',
            'questions': 1,
            'age': '1m',
        }
        self.board_doc = {
            'inbox': {'posts': [dict(post_q1)]},
            'build': [{'needs_you': {'posts': [dict(post_q1)]}}],
        }
        # Attempting to mark read with file handle id (no open proof) must fail and leave post unread
        st_bad, _, _ = await self.call(
            'POST', '/api/evidence/read', cookie=cookie, csrf=csrf,
            body=json.dumps({'proof': doc0['id']}).encode('utf-8'),
        )
        self.assertEqual(st_bad, 404)
        st_b1, _, body_b1 = await self.call('GET', '/api/om?view=board', cookie=cookie, csrf=csrf)
        self.assertEqual(st_b1, 200)
        self.assertEqual(len(json.loads(body_b1)['board']['inbox']['posts']), 1)

        # 2. Preview while questions=1, then questions changes to 2 before receipt POST -> stays UNREAD
        st1, _, raw1 = await self.call(
            'GET', '/api/evidence/file?path=os/analysts/PLAN-SO-FAR-v16.md',
            cookie=cookie, csrf=csrf,
        )
        self.assertEqual(st1, 200)
        proof_q1 = json.loads(raw1).get('read_proof')
        self.assertRegex(proof_q1 or '', r'^[0-9a-f]{32}$')

        post_q2 = dict(post_q1, questions=2, age='2m')
        self.board_doc = {
            'inbox': {'posts': [dict(post_q2)]},
            'build': [{'needs_you': {'posts': [dict(post_q2)]}}],
        }
        st_r1, _, _ = await self.call(
            'POST', '/api/evidence/read', cookie=cookie, csrf=csrf,
            body=json.dumps({'proof': proof_q1}).encode('utf-8'),
        )
        self.assertEqual(st_r1, 200)
        st_b2, _, body_b2 = await self.call('GET', '/api/om?view=board', cookie=cookie, csrf=csrf)
        self.assertEqual(st_b2, 200)
        self.assertEqual(len(json.loads(body_b2)['board']['inbox']['posts']), 1)

        # 3. Preview while file is v1, then file changes to v2 before receipt POST -> stays UNREAD
        st2, _, raw2 = await self.call(
            'GET', '/api/evidence/file?path=os/analysts/PLAN-SO-FAR-v16.md',
            cookie=cookie, csrf=csrf,
        )
        self.assertEqual(st2, 200)
        proof_f1 = json.loads(raw2).get('read_proof')
        self.assertRegex(proof_f1 or '', r'^[0-9a-f]{32}$')
        plan.write_text('# Plan v16\nbody v2\n', encoding='utf-8')
        st_r2, _, _ = await self.call(
            'POST', '/api/evidence/read', cookie=cookie, csrf=csrf,
            body=json.dumps({'proof': proof_f1}).encode('utf-8'),
        )
        self.assertEqual(st_r2, 200)
        st_b3, _, body_b3 = await self.call('GET', '/api/om?view=board', cookie=cookie, csrf=csrf)
        self.assertEqual(st_b3, 200)
        self.assertEqual(len(json.loads(body_b3)['board']['inbox']['posts']), 1)

        # 4. Preview current revision & file -> marks read; missing/failed digest check fails open as UNREAD
        st3, _, raw3 = await self.call(
            'GET', '/api/evidence/file?path=os/analysts/PLAN-SO-FAR-v16.md',
            cookie=cookie, csrf=csrf,
        )
        self.assertEqual(st3, 200)
        proof_cur = json.loads(raw3).get('read_proof')
        self.assertRegex(proof_cur or '', r'^[0-9a-f]{32}$')
        st_r3, _, _ = await self.call(
            'POST', '/api/evidence/read', cookie=cookie, csrf=csrf,
            body=json.dumps({'proof': proof_cur}).encode('utf-8'),
        )
        self.assertEqual(st_r3, 200)
        st_b4, _, body_b4 = await self.call('GET', '/api/om?view=board', cookie=cookie, csrf=csrf)
        self.assertEqual(st_b4, 200)
        self.assertEqual(json.loads(body_b4)['board']['inbox']['posts'], [])

        # Missing/failed current digest check fails open as UNREAD
        plan.unlink()
        st_b5, _, body_b5 = await self.call('GET', '/api/om?view=board', cookie=cookie, csrf=csrf)
        self.assertEqual(st_b5, 200)
        self.assertEqual(len(json.loads(body_b5)['board']['inbox']['posts']), 1)

    async def test_a4_2_tree_open_by_id_marks_proven_revision_read_and_excludes_reports(self):
        """Regression a4.2: ordinary Evidence tree open by opaque id marks post read; reports & failed previews excluded."""
        plan = self.ev_root / 'os' / 'analysts' / 'PLAN-SO-FAR-v17.md'
        plan.parent.mkdir(parents=True)
        plan.write_text('# Plan v17\n', encoding='utf-8')
        report = self.reports_root / 'daily.md'
        report.write_text('# Report\n', encoding='utf-8')
        binary = self.ev_root / 'os' / 'bad.bin'
        binary.write_bytes(b'\x00\x01\x02')

        post_v17 = {
            'href': '/files/evidence/os/analysts/PLAN-SO-FAR-v17.md',
            'title': 'Plan so far v17',
            'plan': 'os',
            'sub': 'analysts',
            'age': '1m',
        }
        self.board_doc = {
            'inbox': {'posts': [dict(post_v17)]},
            'build': [{'needs_you': {'posts': [dict(post_v17)]}}],
        }
        cookie, csrf = await self.start_session()

        st_list, _, body_list = await self.call('GET', '/api/evidence', cookie=cookie, csrf=csrf)
        self.assertEqual(st_list, 200)
        by_name = {item['name']: item['id'] for item in json.loads(body_list)['files']}
        self.assertIn('PLAN-SO-FAR-v17.md', by_name)
        self.assertIn('daily.md', by_name)
        self.assertIn('bad.bin', by_name)

        # Reports root never gets a read_proof
        st_rep, _, body_rep = await self.call('GET', '/api/evidence/file?id=' + by_name['daily.md'], cookie=cookie, csrf=csrf)
        self.assertEqual(st_rep, 200)
        self.assertNotIn('read_proof', json.loads(body_rep))

        # Failed binary preview never gets a read_proof
        st_bin, _, body_bin = await self.call('GET', '/api/evidence/file?id=' + by_name['bad.bin'], cookie=cookie, csrf=csrf)
        self.assertEqual(st_bin, 409)
        self.assertNotIn('read_proof', json.loads(body_bin))

        # Ordinary Evidence tree open by opaque id gets eligible read_proof and marks post read
        st_tree, _, body_tree = await self.call('GET', '/api/evidence/file?id=' + by_name['PLAN-SO-FAR-v17.md'], cookie=cookie, csrf=csrf)
        self.assertEqual(st_tree, 200)
        tree_doc = json.loads(body_tree)
        proof = tree_doc.get('read_proof')
        self.assertRegex(proof or '', r'^[0-9a-f]{32}$')
        st_mark, _, _ = await self.call(
            'POST', '/api/evidence/read', cookie=cookie, csrf=csrf,
            body=json.dumps({'proof': proof}).encode('utf-8'),
        )
        self.assertEqual(st_mark, 200)
        st_b, _, body_b = await self.call('GET', '/api/om?view=board', cookie=cookie, csrf=csrf)
        self.assertEqual(st_b, 200)
        self.assertEqual(json.loads(body_b)['board']['inbox']['posts'], [])

    async def test_a6_1_long_and_nested_post_revision_suffix_change_marks_unread(self):
        """Regression a6.1: full long string and nested stable post values affect post_rev even when the file is unchanged."""
        plan = self.ev_root / 'os' / 'analysts' / 'PLAN-SO-FAR-v18.md'
        plan.parent.mkdir(parents=True)
        plan.write_text('# Plan v18\nfixed body\n', encoding='utf-8')
        cookie, csrf = await self.start_session()

        long_prefix = 'Plan so far v18: ' + ('shared-context-segment-' * 14)
        self.assertGreater(len(long_prefix), 256)
        nested_sections = [f'section-{i:02d}-' + ('detail-' * 5) for i in range(16)]
        self.assertGreater(len(json.dumps(nested_sections)), 512)

        def deep(value):
            for _ in range(40):
                value = {"child": value}
            return value

        post_v1 = {
            'href': '/files/evidence/os/analysts/PLAN-SO-FAR-v18.md',
            'title': long_prefix + 'suffix-alpha',
            'plan': 'os',
            'sub': 'analysts',
            'age': '1m',
            'details': {'sections': list(nested_sections), 'tail': deep('nested')},
        }
        self.board_doc = {
            'inbox': {'posts': [dict(post_v1)]},
            'build': [{'needs_you': {'posts': [dict(post_v1)]}}],
        }

        # Preview and mark read through production routes
        st_p1, _, body_p1 = await self.call(
            'GET', '/api/evidence/file?path=os/analysts/PLAN-SO-FAR-v18.md',
            cookie=cookie, csrf=csrf,
        )
        self.assertEqual(st_p1, 200)
        proof1 = json.loads(body_p1)['read_proof']
        st_r1, _, _ = await self.call(
            'POST', '/api/evidence/read', cookie=cookie, csrf=csrf,
            body=json.dumps({'proof': proof1}).encode('utf-8'),
        )
        self.assertEqual(st_r1, 200)

        # Volatile age tick keeps the same post read
        self.board_doc = {
            'inbox': {'posts': [dict(post_v1, age='4m')]},
            'build': [{'needs_you': {'posts': [dict(post_v1, age='4m')]}}],
        }
        st_b0, _, body_b0 = await self.call('GET', '/api/om?view=board', cookie=cookie, csrf=csrf)
        self.assertEqual(st_b0, 200)
        self.assertEqual(json.loads(body_b0)['board']['inbox']['posts'], [])

        # Changed suffix past char 256 must make the post UNREAD even with file unchanged
        post_suffix = dict(post_v1, title=long_prefix + 'suffix-beta', age='5m')
        self.board_doc = {
            'inbox': {'posts': [dict(post_suffix)]},
            'build': [{'needs_you': {'posts': [dict(post_suffix)]}}],
        }
        st_b1, _, body_b1 = await self.call('GET', '/api/om?view=board', cookie=cookie, csrf=csrf)
        self.assertEqual(st_b1, 200)
        b1 = json.loads(body_b1)['board']
        self.assertEqual(len(b1['inbox']['posts']), 1)
        self.assertEqual(len(b1['build'][0]['needs_you']['posts']), 1)

        # Changed nested value past 512 JSON chars must also make the post UNREAD with file unchanged
        post_nested = dict(
            post_v1,
            age='6m',
            details={'sections': list(nested_sections), 'tail': deep('nested ')},
        )
        self.board_doc = {
            'inbox': {'posts': [dict(post_nested)]},
            'build': [{'needs_you': {'posts': [dict(post_nested)]}}],
        }
        st_b2, _, body_b2 = await self.call('GET', '/api/om?view=board', cookie=cookie, csrf=csrf)
        self.assertEqual(st_b2, 200)
        b2 = json.loads(body_b2)['board']
        self.assertEqual(len(b2['inbox']['posts']), 1)
        self.assertEqual(len(b2['build'][0]['needs_you']['posts']), 1)

        # Re-previewing and acknowledging the updated post marks it read again
        st_p2, _, body_p2 = await self.call(
            'GET', '/api/evidence/file?path=os/analysts/PLAN-SO-FAR-v18.md',
            cookie=cookie, csrf=csrf,
        )
        self.assertEqual(st_p2, 200)
        proof2 = json.loads(body_p2)['read_proof']
        st_r2, _, _ = await self.call(
            'POST', '/api/evidence/read', cookie=cookie, csrf=csrf,
            body=json.dumps({'proof': proof2}).encode('utf-8'),
        )
        self.assertEqual(st_r2, 200)
        st_b3, _, body_b3 = await self.call('GET', '/api/om?view=board', cookie=cookie, csrf=csrf)
        self.assertEqual(st_b3, 200)
        self.assertEqual(json.loads(body_b3)['board']['inbox']['posts'], [])

    async def test_preview_has_no_read_proof_for_href_and_age_only(self):
        plan = self.ev_root / 'plan.md'
        plan.write_text('# Plan\n', encoding='utf-8')
        self.board_doc['inbox']['posts'] = [{'href': '/files/evidence/plan.md', 'age': '1m'}]
        cookie, csrf = await self.start_session()
        status, _, body = await self.call('GET', '/api/evidence/file?path=plan.md', cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertNotIn('read_proof', json.loads(body))

    async def test_a6_2_older_preview_proof_does_not_regress_newer_acknowledged_revision(self):
        """Regression a6.2: acknowledging an older preview proof after a newer one preserves the newer read receipt."""
        plan = self.ev_root / 'os' / 'analysts' / 'PLAN-SO-FAR-v19.md'
        plan.parent.mkdir(parents=True)
        plan.write_text('# Plan v19\nrevision 1\n', encoding='utf-8')
        post_v19 = {
            'href': '/files/evidence/os/analysts/PLAN-SO-FAR-v19.md',
            'title': 'Plan so far v19',
            'plan': 'os',
            'sub': 'analysts',
            'age': '1m',
        }
        self.board_doc = {
            'inbox': {'posts': [dict(post_v19)]},
            'build': [{'needs_you': {'posts': [dict(post_v19)]}}],
        }
        cookie, csrf = await self.start_session()

        # Hold the old preview after the real read captures revision 1, then finish revision 2 first.
        captured_old = asyncio.Event()
        release_old = asyncio.Event()
        to_thread = asyncio.to_thread

        async def hold_first_read(fn, *args):
            result = await to_thread(fn, *args)
            if fn is evidence.read_file_with_meta and not captured_old.is_set():
                captured_old.set()
                await release_old.wait()
            return result

        path = '/api/evidence/file?path=os/analysts/PLAN-SO-FAR-v19.md'
        with patch.object(server.asyncio, 'to_thread', side_effect=hold_first_read):
            old_preview = asyncio.create_task(self.call('GET', path, cookie=cookie, csrf=csrf))
            try:
                await asyncio.wait_for(captured_old.wait(), timeout=5)
                plan.write_text('# Plan v19\nrevision 2\n', encoding='utf-8')
                st_new_p, _, body_new_p = await self.call('GET', path, cookie=cookie, csrf=csrf)
                self.assertEqual(st_new_p, 200)
                self.assertIn('revision 2', json.loads(body_new_p)['text'])
            finally:
                release_old.set()
                st_old_p, _, body_old_p = await old_preview
            self.assertEqual(st_old_p, 200)
            self.assertIn('revision 1', json.loads(body_old_p)['text'])
        proof_old = json.loads(body_old_p)['read_proof']
        proof_new = json.loads(body_new_p)['read_proof']
        self.assertNotEqual(proof_old, proof_new)

        # Acknowledge newer proof first -> post is READ
        st_r_new, _, _ = await self.call(
            'POST', '/api/evidence/read', cookie=cookie, csrf=csrf,
            body=json.dumps({'proof': proof_new}).encode('utf-8'),
        )
        self.assertEqual(st_r_new, 200)
        st_b1, _, body_b1 = await self.call('GET', '/api/om?view=board', cookie=cookie, csrf=csrf)
        self.assertEqual(st_b1, 200)
        self.assertEqual(json.loads(body_b1)['board']['inbox']['posts'], [])

        # Now submit older proof in reverse order -> newer read MUST stay READ
        st_r_old, _, _ = await self.call(
            'POST', '/api/evidence/read', cookie=cookie, csrf=csrf,
            body=json.dumps({'proof': proof_old}).encode('utf-8'),
        )
        self.assertEqual(st_r_old, 200)
        st_b2, _, body_b2 = await self.call('GET', '/api/om?view=board', cookie=cookie, csrf=csrf)
        self.assertEqual(st_b2, 200)
        self.assertEqual(json.loads(body_b2)['board']['inbox']['posts'], [])

        # Newer read stays persisted across App restart
        self.app = server.App(self.facade, SETTINGS, session_state=self.session_state)
        cookie2, csrf2 = await self.start_session()
        st_b3, _, body_b3 = await self.call('GET', '/api/om?view=board', cookie=cookie2, csrf=csrf2)
        self.assertEqual(st_b3, 200)
        self.assertEqual(json.loads(body_b3)['board']['inbox']['posts'], [])

        # Prior receipt format without observed_ns still loads cleanly and can be superseded
        receipt_file = self.state_dir / 'evidence-read-receipts.json'
        stored = json.loads(receipt_file.read_text(encoding='utf-8'))
        for row in stored['receipts'].values():
            row.pop('observed_ns', None)
        web._write_private_json(receipt_file, stored)
        self.app = server.App(self.facade, SETTINGS, session_state=self.session_state)
        cookie3, csrf3 = await self.start_session()
        st_b4, _, body_b4 = await self.call('GET', '/api/om?view=board', cookie=cookie3, csrf=csrf3)
        self.assertEqual(st_b4, 200)
        self.assertEqual(json.loads(body_b4)['board']['inbox']['posts'], [])

        # Advance file to revision 3, verify write failure rolls back and retry succeeds
        plan.write_text('# Plan v19\nrevision 3\n', encoding='utf-8')
        st_p3, _, body_p3 = await self.call(
            'GET', '/api/evidence/file?path=os/analysts/PLAN-SO-FAR-v19.md',
            cookie=cookie3, csrf=csrf3,
        )
        self.assertEqual(st_p3, 200)
        proof_v3 = json.loads(body_p3)['read_proof']
        real_write_private = web._write_private_json

        def fail_receipt_write(path, value):
            if Path(path).name == 'evidence-read-receipts.json':
                raise OSError('disk full')
            return real_write_private(path, value)

        with patch.object(web, '_write_private_json', side_effect=fail_receipt_write):
            st_fail, _, _ = await self.call(
                'POST', '/api/evidence/read', cookie=cookie3, csrf=csrf3,
                body=json.dumps({'proof': proof_v3}).encode('utf-8'),
            )
        self.assertEqual(st_fail, 503)
        # Rolled back: revision 3 is still UNREAD
        st_b5, _, body_b5 = await self.call('GET', '/api/om?view=board', cookie=cookie3, csrf=csrf3)
        self.assertEqual(st_b5, 200)
        self.assertEqual(len(json.loads(body_b5)['board']['inbox']['posts']), 1)

        # Retry succeeds once disk recovers
        st_ok3, _, _ = await self.call(
            'POST', '/api/evidence/read', cookie=cookie3, csrf=csrf3,
            body=json.dumps({'proof': proof_v3}).encode('utf-8'),
        )
        self.assertEqual(st_ok3, 200)
        st_b6, _, body_b6 = await self.call('GET', '/api/om?view=board', cookie=cookie3, csrf=csrf3)
        self.assertEqual(st_b6, 200)
        self.assertEqual(json.loads(body_b6)['board']['inbox']['posts'], [])


class FrontendDeepLinkUnitTests(unittest.TestCase):
    def test_js_validators_mark_read_and_release_detail(self):
        node = _find_node()
        self.assertIsNotNone(node, 'node is required for frontend unit tests')
        script = r"""
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';

const root = process.env.OM_ROOT;
const staticDir = path.join(root, 'kit/browser/ui/static');

// Provide minimal browser globals for importing page modules
const store = new Map();
globalThis.localStorage = {
  getItem: k => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => { store.set(k, String(v)); },
  removeItem: k => { store.delete(k); },
};
globalThis.window = globalThis;
globalThis.document = { querySelector: s => s === 'meta[name="om-deployment"]' ? { content: '{"timeZone":"Asia/Shanghai"}' } : null, addEventListener: () => {} };
vm.runInThisContext(fs.readFileSync(path.join(staticDir, 'om-ui.js'), 'utf8'));
globalThis.CEUI = globalThis.window.CEUI;

const filesMod = await import(path.join(staticDir, 'om-files.js'));
const readMod = await import(path.join(staticDir, 'om-work-read.js'));
const stepsMod = await import(path.join(staticDir, 'om-page-steps.js'));
const releasesMod = await import(path.join(staticDir, 'om-page-releases.js'));

// 1. om-files.js parseEvidenceDeepLink strict & Unicode-aware validation
assert.deepEqual(
  filesMod.parseEvidenceDeepLink('/files/evidence/os/analysts/PLAN-SO-FAR-v15.md'),
  { relPath: 'os/analysts/PLAN-SO-FAR-v15.md' },
);
assert.deepEqual(
  filesMod.parseEvidenceDeepLink('/files/evidence/repo/with%20space.md'),
  { relPath: 'repo/with space.md' },
);
assert.deepEqual(
  filesMod.parseEvidenceDeepLink('/files/evidence/repo/%E4%B8%AD%E6%96%87-%F0%9F%9A%80.md'),
  { relPath: 'repo/中文-🚀.md' },
);
for (const bad of [
  '/files',
  '/files/evidence/',
  '/files/evidence/../secret',
  '/files/evidence/%2e%2e/secret',
  '/files/evidence/a/%2f/b',
  '/files/evidence/a%5cb',
  '/files/evidence/a%00b',
  '/files/evidence/bad%ZZ',
  '/files/evidence/repo/lone-\uD800.md',
]) {
  assert.equal(filesMod.parseEvidenceDeepLink(bad), null, `must reject ${bad}`);
}

// 2. Unused client-only receipt state removed; validateInboxPosts validates evidence hrefs (a2.2, a2.3)
assert.equal('markEvidencePostRead' in readMod, false);
assert.equal('readEvidencePosts' in readMod, false);
const postA = { href: '/files/evidence/os/analysts/PLAN-SO-FAR-v15.md', title: 'Plan v15' };
const postBad = { href: '/files/evidence/../secret.md', title: 'Traversal' };
const postEmoji = { href: '/files/evidence/repo/%F0%9F%9A%80.md', title: 'Emoji plan' };
const validatedPosts = readMod.validateInboxPosts([postA, postBad, postEmoji], 10);
assert.equal(validatedPosts.length, 2);
assert.equal(validatedPosts[0].href, postA.href);
assert.equal(validatedPosts[1].href, postEmoji.href);

// 3. om-page-steps.js /steps/<card-slug> vs /steps/<step-id>
const cardSlug = 'card-' + 'b'.repeat(64);
assert.equal(stepsMod.stepIdFromLocation({ pathname: `/steps/${cardSlug}` }), '');
assert.equal(stepsMod.landedSlugFromLocation({ pathname: `/steps/${cardSlug}`, hash: '' }), cardSlug);
assert.equal(stepsMod.stepIdFromLocation({ pathname: '/steps/750-orca-update' }), '750-orca-update');
assert.equal(stepsMod.landedSlugFromLocation({ pathname: '/steps', hash: `#step-${cardSlug}` }), cardSlug);

// 4. om-page-releases.js + build metadata round-trip, single row hit area, history fallback, omitted vs missing (a2.5, a2.6)
const plusVer = '5.0.229+build.1';
const plusHref = readMod.releaseDetailHref(plusVer);
assert.equal(plusHref, '/releases/5.0.229%2Bbuild.1');
assert.equal(releasesMod.releaseVersionFromLocation({ pathname: plusHref }), plusVer);
assert.equal(releasesMod.releaseVersionFromLocation({ pathname: '/releases/5.0.229+build.1' }), plusVer);
assert.equal(releasesMod.releaseVersionFromLocation({ pathname: '/releases/5.0.229-rc.1%2Bbuild.1' }), '5.0.229-rc.1+build.1');
assert.equal(releasesMod.releaseVersionFromLocation({ pathname: '/releases/5.0.229-..' }), '');
assert.equal(releasesMod.releaseVersionFromLocation({ pathname: '/releases/not-a-ver' }), '');

const nowIso = '2026-12-06T12:00:00+08:00';
const model = releasesMod.buildReleasesModel({
  snapshot: 'fresh',
  board: {
    build: [{
      stale: false,
      release_rows_omitted: 3,
      release_rows: [{
        version: plusVer,
        product: 'OS',
        date: '2026-12-06',
        at: nowIso,
        summary: 'Links land where they point',
        issues: ['#854'],
        publication: 'prepared',
        dev: 'now',
      }],
      release_history: {
        current: { dev: { version: plusVer, state: 'verified', commit: '69da5b81e513920dcead198b29b7545c45f8e516', date: '2026-12-06' } },
        history: { dev: [], edge: [] },
        notes: [{
          version: '5.0.200',
          date: '2026-12-01',
          summary: 'Older OS release retained in history',
          issues: ['#700'],
          publication: 'published',
        }],
        gaps: [],
      },
      needs_you: { cards: [], coverage: 'complete', omitted_cards: 0 },
    }],
    work: [],
    agents: [],
    steps: [],
  },
}, null, Date.parse(nowIso));

const listHtml = releasesMod.renderReleaseList(model, {});
assert.match(listHtml, /class="data-row rel-row-clickable"/);
assert.match(listHtml, /href="\/releases\/5\.0\.229%2Bbuild\.1"/);
assert.equal((listHtml.match(/class="rel-row-link"/g) || []).length, 1, 'one row hit area link per release row');
const detailHtml = releasesMod.renderReleaseDetailMarkup(model, plusVer);
assert.match(detailHtml, /data-release-detail="5\.0\.229\+build\.1"/);
assert.match(detailHtml, /Links land where they point/);
assert.match(detailHtml, /69da5b8/);
assert.match(detailHtml, /https:\/\/github\.com\/j3w1\/os\/issues\/854/);

// Fallback to exact retained release_history entry when omitted from fitted catalog (a2.5)
const historyDetailHtml = releasesMod.renderReleaseDetailMarkup(model, '5.0.200');
assert.match(historyDetailHtml, /data-release-notes-fallback/);
assert.match(historyDetailHtml, /data-release-detail="5\.0\.200"/);
assert.match(historyDetailHtml, /Older OS release retained in history/);

// Omitted/stale snapshot distinguished from genuinely missing release (a2.5)
const omittedHtml = releasesMod.renderReleaseDetailMarkup(model, '4.9.0');
assert.match(omittedHtml, /data-release-omitted="1"/);
assert.match(omittedHtml, /Release not in this snapshot/);

const completeModel = releasesMod.buildReleasesModel({
  snapshot: 'fresh',
  board: {
    build: [{
      stale: false,
      release_rows_omitted: 0,
      release_rows: [{
        version: '5.0.229',
        product: 'OS',
        date: '2026-12-06',
        at: nowIso,
        summary: 'Complete catalog',
        issues: [],
        publication: 'prepared',
      }],
      release_history: { current: {}, history: { dev: [], edge: [] }, notes: [], gaps: [] },
      needs_you: { cards: [], coverage: 'complete', omitted_cards: 0 },
    }],
    work: [],
    agents: [],
    steps: [],
  },
}, null, Date.parse(nowIso));
const missingHtml = releasesMod.renderReleaseDetailMarkup(completeModel, '9.9.9');
assert.match(missingHtml, /data-release-missing="1"/);
assert.match(missingHtml, /Release not found/);
console.log('OK');
"""
        env = dict(os.environ, OM_ROOT=str(ROOT))
        proc = subprocess.run([node, '--input-type=module', '-'], input=script, capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn('OK', proc.stdout)

    def test_a4_2_files_js_tree_open_marks_read_proof(self):
        """Regression a4.2 (frontend): openEvidenceFile uses the same eligible read_proof helper on successful render."""
        files_src = (ROOT / 'kit/browser/ui/static/om-files.js').read_text(encoding='utf-8')
        # openEvidenceFile must mark eligible read_proof after successful render, using the same proof field as deep-link
        open_fn_start = files_src.index('async function openEvidenceFile(')
        open_fn_end = files_src.index('function renderEvidenceFile(', open_fn_start)
        open_fn = files_src[open_fn_start:open_fn_end]
        self.assertIn('doc.read_proof', open_fn)
        self.assertIn('markEvidencePostRead', open_fn)
        self.assertIn('{ proof }', files_src)

    def test_a4_3_long_validated_release_version_identity_and_fallback(self):
        """Regression a4.3: 44-char validated version with 32-char build suffix keeps full identity across Dashboard, Releases and history fallback."""
        node = _find_node()
        self.assertIsNotNone(node, 'node is required for frontend unit tests')
        script = r"""
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';

const root = process.env.OM_ROOT;
const staticDir = path.join(root, 'kit/browser/ui/static');

const store = new Map();
globalThis.localStorage = {
  getItem: k => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => { store.set(k, String(v)); },
  removeItem: k => { store.delete(k); },
};
globalThis.window = globalThis;
globalThis.document = { querySelector: s => s === 'meta[name="om-deployment"]' ? { content: '{"timeZone":"Asia/Shanghai"}' } : null, addEventListener: () => {} };
vm.runInThisContext(fs.readFileSync(path.join(staticDir, 'om-ui.js'), 'utf8'));
globalThis.CEUI = globalThis.window.CEUI;

const readMod = await import(path.join(staticDir, 'om-work-read.js'));
const dashMod = await import(path.join(staticDir, 'om-dashboard.js'));
const releasesMod = await import(path.join(staticDir, 'om-page-releases.js'));

const longVer = '5.0.229-pre+' + 'a1b2c3d4'.repeat(4);
const longHistVer = '5.0.200-pre+' + 'deadbeef'.repeat(4);
assert.equal(longVer.length, 44);
assert.equal(longHistVer.length, 44);
assert.equal(readMod.isValidReleaseVersion(longVer), true);
assert.equal(readMod.isValidReleaseVersion(longHistVer), true);

const nowIso = '2026-12-06T12:00:00+08:00';
const payload = {
  snapshot: 'fresh',
  board: {
    build: [{
      stale: false,
      release_rows_omitted: 2,
      release_rows: [{
        version: longVer,
        product: 'OS',
        date: '2026-12-06',
        at: nowIso,
        summary: 'Full 44-char build suffix release',
        issues: ['#854'],
        publication: 'prepared',
        dev: 'now',
      }],
      release_history: {
        current: {
          dev: { version: longVer, state: 'verified', commit: '69da5b81e513920dcead198b29b7545c45f8e516', date: '2026-12-06' },
        },
        history: {
          dev: [{ version: longHistVer, state: 'verified', date: '2026-12-01', commit: '1111111111111111111111111111111111111111' }],
          edge: [],
        },
        notes: [{
          version: longHistVer,
          date: '2026-12-01',
          summary: 'Retained 44-char note',
          issues: ['#700'],
          publication: 'published',
        }],
        gaps: [],
      },
      needs_you: { cards: [], coverage: 'complete', omitted_cards: 0 },
    }],
    work: [],
    agents: [],
    steps: [],
  },
};

const dashModel = dashMod.buildDashboardModel(payload, null, Date.parse(nowIso));
assert.equal(dashModel.releases.rows[0].version, longVer);
assert.equal(dashModel.versions.dev.version, longVer);
const dashHtml = dashMod.renderDashboardMarkup(dashModel, {});
assert.ok(dashHtml.includes(`href="${readMod.releaseDetailHref(longVer)}"`), 'Dashboard must emit real link for 44-char version');

const relModel = releasesMod.buildReleasesModel(payload, null, Date.parse(nowIso));
assert.equal(relModel.rows[0].version, longVer);
assert.equal(relModel.train.dev.version, longVer);
assert.equal(relModel.historyRows[0]?.version, longHistVer);

const listHtml = releasesMod.renderReleaseList(relModel, {});
assert.ok(listHtml.includes(`href="${readMod.releaseDetailHref(longVer)}"`), 'Releases list must emit real link for 44-char version');

const detailHtml = releasesMod.renderReleaseDetailMarkup(relModel, longVer);
assert.ok(detailHtml.includes(`data-release-detail="${longVer}"`), 'Releases detail must match full 44-char catalog version');
assert.ok(detailHtml.includes('69da5b8'), 'Releases detail must match dev host evidence for full 44-char version');

const fallbackHtml = releasesMod.renderReleaseDetailMarkup(relModel, longHistVer);
assert.ok(fallbackHtml.includes('data-release-notes-fallback'), 'Retained history fallback must match full 44-char version');
assert.ok(fallbackHtml.includes(`data-release-detail="${longHistVer}"`), 'Fallback detail must carry full 44-char version');
assert.ok(fallbackHtml.includes('Retained 44-char note'));
console.log('OK');
"""
        env = dict(os.environ, OM_ROOT=str(ROOT))
        proc = subprocess.run([node, '--input-type=module', '-'], input=script, capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn('OK', proc.stdout)

    def test_a4_4_steps_arrival_pulse_survives_separate_redraws_and_paired_route_events(self):
        """Regression a4.4: arrival pulse survives separate Board/Answers redraws and avoids double-arming on paired popstate+hashchange."""
        node = _find_node()
        self.assertIsNotNone(node, 'node is required for frontend unit tests')
        script = r"""
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';

const root = process.env.OM_ROOT;
const staticDir = path.join(root, 'kit/browser/ui/static');

let fakeNow = 1765000000000;
const realDateNow = Date.now;
Date.now = () => fakeNow;

const winListeners = new Map();
const docListeners = new Map();
const store = new Map();
globalThis.localStorage = {
  getItem: k => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => { store.set(k, String(v)); },
  removeItem: k => { store.delete(k); },
};

const cardSlug1 = 'card-' + '1'.repeat(64);
const cardSlug2 = 'card-' + '2'.repeat(64);
const currentLoc = {
  origin: 'https://dev.local',
  pathname: `/steps/${cardSlug1}`,
  search: '',
  hash: '',
};
globalThis.window = {
  location: currentLoc,
  history: {
    pushState(_s, _t, url) {
      const u = new URL(url, currentLoc.origin);
      currentLoc.pathname = u.pathname;
      currentLoc.search = u.search;
      currentLoc.hash = u.hash;
    },
  },
  addEventListener(type, fn) {
    if (!winListeners.has(type)) winListeners.set(type, new Set());
    winListeners.get(type).add(fn);
  },
  removeEventListener(type, fn) {
    winListeners.get(type)?.delete(fn);
  },
  dispatchEvent(ev) {
    for (const fn of [...(winListeners.get(ev.type) || [])]) fn(ev);
  },
};
globalThis.CSS = { escape: s => s };

const scrollCalls = [];
let renderedMarkup = '';
const landedStyles = new Map();
const fakeLandedNodes = new Map();

function extractCardAttr(html, slug) {
  const re = new RegExp(`<article[^>]*id="step-${slug}"[^>]*>`);
  const m = re.exec(html);
  if (!m) return null;
  const tag = m[0];
  if (tag.includes('data-arrived="settled"')) return 'settled';
  if (tag.includes('data-arrived')) return '';
  return null;
}

const element = {
  isConnected: true,
  closest: () => null,
  removeAttribute() {},
  addEventListener() {},
  replaceChildren(frag) {
    renderedMarkup = frag.__html || '';
    fakeLandedNodes.clear();
    for (const slug of [cardSlug1, cardSlug2]) {
      const attr = extractCardAttr(renderedMarkup, slug);
      if (attr !== null) {
        const styleProps = new Map();
        fakeLandedNodes.set(`#step-${slug}`, {
          slug,
          arrived: attr,
          style: {
            setProperty(k, v) { styleProps.set(k, v); landedStyles.set(slug, v); },
            getPropertyValue(k) { return styleProps.get(k) || ''; },
          },
          scrollIntoView() { scrollCalls.push({ slug, at: fakeNow }); },
        });
      }
    }
  },
  querySelector(sel) {
    return fakeLandedNodes.get(sel) || null;
  },
  querySelectorAll() { return []; },
};

globalThis.document = {
  hidden: false,
  activeElement: null,
  querySelector: s => s === 'meta[name="om-deployment"]' ? { content: '{"timeZone":"Asia/Shanghai"}' } : null,
  addEventListener(type, fn) {
    if (!docListeners.has(type)) docListeners.set(type, new Set());
    docListeners.get(type).add(fn);
  },
  removeEventListener(type, fn) {
    docListeners.get(type)?.delete(fn);
  },
};
globalThis.window.CESite = {
  nodes(html) {
    return { __html: html, querySelectorAll: () => [] };
  },
  setStatus() {},
  patchWorkTabsInPlace() {},
};
globalThis.CESite = globalThis.window.CESite;

vm.runInThisContext(fs.readFileSync(path.join(staticDir, 'om-ui.js'), 'utf8'));
globalThis.CEUI = globalThis.window.CEUI;

let resolveAnswers;
const answersDeferred = new Promise(r => { resolveAnswers = r; });

const boardBody = {
  ok: true,
  snapshot: 'fresh',
  board: {
    build: [{
      stale: false,
      needs_you: {
        coverage: 'complete',
        omitted_cards: 0,
        telegram_url: 'https://t.me/om_bot',
        cards: [
          { card_id: '1'.repeat(64), kind: 'question', title: 'First card', opened_at: Math.floor(fakeNow / 1000) - 60, expires_at: Math.floor(fakeNow / 1000) + 3600 },
          { card_id: '2'.repeat(64), kind: 'question', title: 'Second card', opened_at: Math.floor(fakeNow / 1000) - 30, expires_at: Math.floor(fakeNow / 1000) + 3600 },
        ],
      },
    }],
    work: [],
    agents: [],
    steps: [],
  },
};
const answersBody = {
  ok: true,
  snapshot: 'fresh',
  state: 'complete',
  answers: { coverage: 'complete', omitted_answers: 0, answers: [] },
};

let answersCallCount = 0;
globalThis.fetch = async url => {
  const u = String(url);
  if (u.includes('view=answers')) {
    answersCallCount += 1;
    if (answersCallCount === 1) {
      await answersDeferred;
    }
    return {
      ok: true,
      status: 200,
      headers: { get: () => null },
      json: async () => answersBody,
    };
  }
  return {
    ok: true,
    status: 200,
    headers: { get: () => null },
    json: async () => boardBody,
  };
};

const stepsMod = await import(path.join(staticDir, 'om-page-steps.js'));
const refreshPromise = stepsMod.mountSteps(element);

// Wait a tick for Board to resolve while Answers is still pending
await new Promise(r => setTimeout(r, 20));
assert.equal(extractCardAttr(renderedMarkup, cardSlug1), '', 'Board draw starts arrival pulse');
assert.equal(scrollCalls.length, 1, 'Board draw scrolls once');

// Answers resolves 40ms later -> pulse must NOT be cut short to settled, and must NOT re-scroll
fakeNow += 40;
resolveAnswers();
await refreshPromise;
assert.equal(extractCardAttr(renderedMarkup, cardSlug1), '', 'Answers redraw must not cut short the 2s arrival pulse');
assert.equal(scrollCalls.length, 1, 'Answers redraw must not re-scroll');
assert.equal(landedStyles.get(cardSlug1), '-40ms', 'Answers redraw preserves remaining animation progress via negative delay');

// Paired popstate + hashchange on one history traversal to legacy hash route must arm & scroll ONCE
fakeNow += 3000;
currentLoc.pathname = '/steps';
currentLoc.hash = `#step-${cardSlug2}`;
globalThis.window.dispatchEvent({ type: 'popstate' });
globalThis.window.dispatchEvent({ type: 'hashchange' });
assert.equal(extractCardAttr(renderedMarkup, cardSlug2), '', 'Legacy hash route pulses on arrival');
assert.equal(scrollCalls.length, 2, 'Paired popstate + hashchange must scroll once, not twice');
assert.equal(scrollCalls[1].slug, cardSlug2);

// Genuine new hashchange to card 1 arms a fresh single pulse
fakeNow += 3000;
currentLoc.hash = `#step-${cardSlug1}`;
globalThis.window.dispatchEvent({ type: 'hashchange' });
assert.equal(extractCardAttr(renderedMarkup, cardSlug1), '', 'New legacy hash arrival pulses once');
assert.equal(scrollCalls.length, 3);

// Cleanup mounted interval
element.isConnected = false;
Date.now = realDateNow;
console.log('OK');
process.exit(0);
"""
        env = dict(os.environ, OM_ROOT=str(ROOT))
        proc = subprocess.run([node, '--input-type=module', '-'], input=script, capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn('OK', proc.stdout)


if __name__ == '__main__':
    unittest.main()
