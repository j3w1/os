"""The Password Manager's interface module (ce_pm_api): principals, the operation table, codes, exact values,
private hosts, origins, sites and the one slug rule. Pure functions; no IO, no broker, no values but synthetic ones.
"""
import support  # noqa: F401  (first: guards pwd and the network)
import unittest

import ce_pm_api as a
import ce_secrets as s

#: R3's special-character passwords, synthetic.
SPECIAL = ['"P@ss-1 #+>"":)"', 'P@ss-1 #+>":)', ' leading', 'trailing ', '${HOME}', 'back\\slash,comma:)',
           'Ünïcödé', '😀 emoji', 'שלום עולם', 'ce-enc:b64:QQ==', 'line\nbreak', 'tab\tinside']


class PrincipalTests(unittest.TestCase):
    def test_modes_map_to_principals(self):
        admin_unit = '0::/ce.slice/ce-workloads.slice/ce-admin-0123456789ab.service'
        cases = [
            (a.MODE_LOGIN, '0::/user.slice/user-1000.slice/session-3.scope', None, a.OWNER),
            (a.MODE_ADMIN_AGENT, admin_unit, None, a.ADMIN_AGENT),
            (a.MODE_ADMIN_AGENT, admin_unit, 'owner_ui', a.ADMIN_AGENT),
            (a.MODE_ORCA, '0::/ce.slice/ce-workloads.slice/orca-serve.service', None, a.ORCA_AGENT),
            (a.MODE_ORCA, '0::/ce.slice/ce-workloads.slice/orca-serve.service/x.scope', None, a.ORCA_AGENT),
            (a.MODE_CODING, '0::/ce.slice/ce-workloads.slice/ce-agent-0123456789ab.service', None, a.CODING_WORKER),
            (a.MODE_ROOT_STEP, '0::/ce.slice/ce-gov.slice/ce-govr-0123456789ab-1.service', None, a.HERMES),
            (a.MODE_CONTROLLER, '0::/ce.slice/ce-browser.slice/ce-browser-controller.service', 'owner_ui', a.OWNER_UI),
            (a.MODE_CONTROLLER, '0::/ce.slice/ce-browser.slice/ce-browser-controller.service', 'hermes', a.CONTROLLER),
            (a.MODE_CONTROLLER, '0::/ce.slice/ce-browser.slice/ce-browser-controller.service', None, a.CONTROLLER),
            (a.MODE_RELAY, '0::/system.slice/ce-telegram-relay.service', None, a.RELAY),
        ]
        for mode, cgroup, behalf, expected in cases:
            with self.subTest(mode=mode, behalf=behalf):
                self.assertEqual(a.principal(mode, cgroup, behalf), expected)

    def test_a_served_name_in_the_wrong_place_is_served_nothing(self):
        """ce_context.classify matches several names anywhere in the path; the Password Manager also needs the place
        systemd starts them, so a user unit or a nested cgroup that borrows a name gets nothing."""
        cases = [
            (a.MODE_ORCA, '0::/user.slice/user-1000.slice/user@1000.service/app.slice/orca-serve.service'),
            (a.MODE_ORCA, '0::/system.slice/orca-serve.service'),
            (a.MODE_ORCA, '0::/ce.slice/ce-workloads.slice/orca-serve.service.d'),
            (a.MODE_CODING, '0::/user.slice/user-1000.slice/user@1000.service/ce-agent-0123456789ab.service'),
            (a.MODE_CODING, '0::/ce.slice/ce-workloads.slice/ce-agent-x.service'),
            (a.MODE_ROOT_STEP, '0::/system.slice/ce-govr-0123456789ab-1.service'),
            (a.MODE_ROOT_STEP, '0::/ce.slice/ce-gov.slice/ce-govx-0123456789ab-1.service'),
            (a.MODE_RELAY, '0::/user.slice/user-1000.slice/user@1000.service/ce-telegram-relay.service'),
            (a.MODE_CONTROLLER, '0::/system.slice/orca-serve.service/ce.slice/ce-browser.slice/ce-browser-controller.service'),
            (a.MODE_LOGIN, '0::/user.slice/user-1000.slice/user@1000.service/app.slice/session-1.scope'),
            (a.MODE_ADMIN_AGENT, '0::/user.slice/ce-admin-0123456789ab.service'),
        ]
        for mode, cgroup in cases:
            with self.subTest(mode=mode, cgroup=cgroup):
                self.assertIsNone(a.principal(mode, cgroup, 'owner_ui'))

    def test_everything_else_is_served_nothing(self):
        for mode in ('CE BROWSER', 'CE GOVERNED EXECUTOR', 'OM Hermes SERVICE', 'OM Hermes TASK SANDBOX',
                     'RESTRICTED / UNCLASSIFIED', 'ROOT ADMIN SESSION', 'UNCLASSIFIED SESSION',
                     'CE BROWSER CONTROLLER — ISOLATION MISMATCH',
                     'CE ADMIN AGENT — BROKEN (NNP set; sudo cannot work)', '', None):
            with self.subTest(mode=mode):
                self.assertIsNone(a.principal(mode, '0::/x.service', 'owner_ui'))

    def test_the_matrix(self):
        """R8: agents read, write and propose; only the owner and the owner's UI change the Default directly;
        only the relay and the owner's UI confirm; fill and TOTP are the controller's."""
        ops = a.OPERATIONS
        for agent in a.AGENTS:
            with self.subTest(agent=agent):
                for op in ('pm.tree', 'pm.search', 'pm.get', 'pm.write', 'pm.propose', 'pm.import', 'pm.sync',
                           'pm.audit', 'pm.removed', 'pm.resolve', 'pm.proposal'):
                    self.assertIn(agent, ops[op][2], op)
                for op in ('pm.confirm', 'pm.fill', 'pm.totp', 'pm.login_result'):
                    self.assertNotIn(agent, ops[op][2], op)
        self.assertEqual(ops['pm.confirm'][2], {a.RELAY, a.OWNER_UI})
        self.assertNotIn(a.OWNER, ops['pm.propose'][2])
        self.assertNotIn(a.RELAY, set().union(*(v[2] for k, v in ops.items() if k != 'pm.confirm')))
        self.assertEqual(ops['pm.totp'][2], {a.CONTROLLER})
        self.assertEqual(ops['pm.fill'], ({'alias', 'account', 'field', 'origin'}, {'entry', 'browser_login'},
                                          frozenset({a.CONTROLLER, a.OWNER_UI})))
        self.assertEqual(a.WRITE_FIELDS['allow_retry'], ({'entry', 'failed_at'}, {'failure_id', 'expected_version'}))
        self.assertEqual(a.WRITE_OPTIONAL, frozenset(f for r, o in a.WRITE_FIELDS.values() for f in r | o))

    def test_certificate_exceptions(self):
        """R12 c (PR B): owners, agents and the controller for an agent's tab accept and revoke; only the controller
        and the owner's UI check an exception or open the one-host policy window; the relay gets none of it."""
        ops = a.OPERATIONS
        self.assertEqual(ops['pm.cert'][2], a.WRITERS | {a.CONTROLLER})
        self.assertEqual(ops['pm.cert'][:2], ({'alias', 'account', 'action', 'host'}, {'sha256', 'error'}))
        for op in ('pm.cert_check', 'pm.cert_window'):
            with self.subTest(op=op):
                self.assertEqual(ops[op][2], {a.CONTROLLER, a.OWNER_UI})
                self.assertNotIn('alias', ops[op][0] | ops[op][1], 'an exception check spans both partitions')
        self.assertEqual(a.CERT_ACTIONS, ('accept', 'revoke'))
        self.assertEqual(a.CERT_WINDOW_STATES, ('prepare', 'open', 'close', 'reset'))
        self.assertEqual(ops['pm.cert_window'][:2], ({'state'}, {'host', 'sha256', 'permit'}))
        self.assertLessEqual(a.CERT_WINDOW_S, 60)
        self.assertEqual(a.CERT_WINDOW_KEY, 'SSLErrorOverrideAllowedForOrigins')
        self.assertTrue(a.CERT_WINDOW_FILE.startswith('/etc/ce-dev/browser-policies/'))

    def test_codes_have_messages(self):
        self.assertIn('login_failed_before', a.CODES)
        self.assertIn('login_failed_before', a.MESSAGES)
        self.assertTrue(a.CODES <= s.CODES)
        self.assertFalse([c for c in s.CODES if c not in s.MESSAGES])
        for code, text in a.MESSAGES.items():
            self.assertIn(code, a.CODES)
            self.assertLess(len(text), 300)


class ValueTests(unittest.TestCase):
    def test_round_trip_is_exact(self):
        for value in SPECIAL:
            with self.subTest(value=value):
                self.assertEqual(a.from_b64(a.to_b64(value)), value)

    def test_refused_encodings(self):
        nul = a.to_b64('a\x00b')
        not_utf8 = 'gA=='
        noncanonical = 'QUJD='
        too_long = a.to_b64('x' * (a.MAX_PASSWORD + 1))
        for bad in ('', 'AA', noncanonical, nul, not_utf8, too_long, None, 7):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError) as caught:
                    a.from_b64(bad)
                self.assertNotIn('x' * 20, str(caught.exception))

    def test_note_limit(self):
        note = 'n' * a.MAX_NOTE
        self.assertEqual(a.from_b64(a.to_b64(note), a.MAX_NOTE), note)
        with self.assertRaises(ValueError):
            a.from_b64(a.to_b64(note + 'n'), a.MAX_NOTE)


class OriginTests(unittest.TestCase):
    ACCEPTED = {
        'prod': ['https://example.com', 'https://example.com:8443', 'https://192.168.99.1', 'http://192.168.99.1',
                 'http://10.0.0.5:8080', 'http://172.31.255.255', 'http://169.254.1.1', 'http://camera.lan',
                 'http://nas.local', 'http://router.home.arpa', 'https://[fd00::1]', 'http://[fd12:3456::1]',
                 'http://[fe80::1]', 'https://[2001:db8::1]:8443'],
        'dev': ['http://localhost', 'http://127.0.0.1:3000'],
    }
    REFUSED = ['http://172.32.0.1', 'http://100.64.0.10', 'http://8.8.8.8', 'http://lan', 'http://example.com',
               'http://[2001:db8::1]', 'https://[FD00::1]', 'https://[fd00::0001]', 'https://example.com:443',
               'http://192.168.99.1:80', 'http://192.168.001.001', 'https://Example.com', 'https://example.com/',
               'http://[fe80::1%25eth0]', 'https://user@example.com', 'ftp://example.com', 'https://', '',
               'http://.lan', 'http://x..lan', 'https://example.com.', None, 'https://' + 'a' * 300]

    def test_accepted(self):
        for partition in ('prod', 'dev'):
            for origin in self.ACCEPTED['prod'] + (self.ACCEPTED['dev'] if partition == 'dev' else []):
                with self.subTest(partition=partition, origin=origin):
                    self.assertEqual(a.checked_origin(origin, partition), origin)

    def test_refused(self):
        for partition in ('prod', 'dev'):
            for origin in self.REFUSED + (self.ACCEPTED['dev'] if partition == 'prod' else []):
                with self.subTest(partition=partition, origin=origin):
                    with self.assertRaises(ValueError):
                        a.checked_origin(origin, partition)

    def test_private_hosts(self):
        for host in ('10.1.2.3', '172.16.0.1', '192.168.0.1', '169.254.0.1', 'fd00::1', 'fe80::1',
                     '::ffff:192.168.99.1', 'printer.local', 'a.b.home.arpa', 'nas.lan'):
            with self.subTest(host=host):
                self.assertTrue(a.private_host(host))
        for host in ('100.64.0.10', '100.127.255.254', '8.8.8.8', 'fc00::1', '2001:db8::1', '127.0.0.1', 'localhost',
                     'lan', 'local', 'example.com', 'evil.lan.example.com', 'fe80::1%eth0', '', None):
            with self.subTest(host=host):
                self.assertFalse(a.private_host(host))


class SiteTests(unittest.TestCase):
    def test_site_kinds(self):
        cases = [
            ('https://www.Example.com/login?x=1', 'https', 'https://www.example.com'),
            ('https://example.com:443/', 'https', 'https://example.com'),
            ('http://192.168.99.1/', 'private_http', 'http://192.168.99.1'),
            ('http://Camera.LAN:8080/a', 'private_http', 'http://camera.lan:8080'),
            ('http://[FD00::0001]/', 'private_http', 'http://[fd00::1]'),
            ('https://bücher.de/', 'https', 'https://xn--bcher-kva.de'),
            ('http://8.8.8.8/', 'public_http', None),
            ('http://example.com/', 'public_http', None),
            ('android://AbC@com.example.app/', 'non_web', None),
            ('ftp://x.y/', 'non_web', None),
            ('http://user:pw@192.168.99.1/', 'invalid', None),
            ('', 'invalid', None),
            ('not a url', 'invalid', None),
        ]
        for url, kind, origin in cases:
            with self.subTest(url=url):
                site = a.site_of(url)
                self.assertEqual((site['kind'], site['origin'], site['text']), (kind, origin, url))

    def test_suggested_paths(self):
        github = a.site_of('https://www.github.com/login')
        self.assertEqual(a.suggested_path(github, 'j3w1@example.com'), '/web/github-com/j3w1-example-com/')
        self.assertEqual(a.suggested_path(a.site_of('http://192.168.99.1:8080/'), ''), '/web/192-168-99-1-8080/default/')
        self.assertEqual(a.suggested_path(github, 'j3w1', {'/web/github-com/j3w1/', '/web/github-com/j3w1-2/'}),
                         '/web/github-com/j3w1-3/')
        self.assertEqual(a.suggested_path(a.site_of('android://x@com.app/'), 'u', name='My App'), '/web/my-app/u/')
        self.assertEqual(a.suggested_path(a.site_of('https://[fd00::1]:8443'), 'admin'), '/web/fd00-1-8443/admin/')
        for path in ('/web/github-com/j3w1-example-com/', '/web/my-app/u/'):
            parts = path.strip('/').split('/')
            self.assertTrue(all(a.SEGMENT.fullmatch(p) for p in parts))
        long_user = 'u' * 80
        path = a.suggested_path(github, long_user, {a.suggested_path(github, long_user)})
        self.assertTrue(all(a.SEGMENT.fullmatch(p) for p in path.strip('/').split('/')), path)


if __name__ == '__main__':
    unittest.main()
