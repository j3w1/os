"""What kit/lib/ce_redact.py removes from anything the kit persists or prints.

`RedactionWiringTests` below checks the fleet status surfaces that pass probe
rows and rendered text through redaction before export.
"""
import contextlib, io, json, unittest
from unittest.mock import patch

import support  # noqa: F401  (kit/lib on the path; owner guard)
from ce_redact import credential_literals, sanitize, scrub_json


class RedactionTests(unittest.TestCase):
    def test_private_key(self):
        value = '-----BE' 'GIN OPENSSH PRIVATE KEY-----\nSENSITIVE\n-----END OPENSSH PRIVATE KEY-----'
        self.assertNotIn('SENSITIVE', sanitize(value)[0])

    def test_truncated_private_key(self):
        self.assertNotIn('SENSITIVE', sanitize('-----BE' 'GIN RSA PRIVATE KEY-----\nSENSITIVE')[0])

    def test_pairing(self):
        for v in ('orca://pair?code=abcdef', 'orca%3A%2F%2Fpair%3Fcode%3Dabcdef'):
            self.assertNotIn('abcdef', sanitize(v)[0])

    def test_provider_token(self):
        for prefix in ('ghp_', 'dop_v1_', 'napi_', 'tskey-auth-', 'sk-ant-'):
            self.assertNotIn(prefix + 'A' * 40, sanitize(prefix + 'A' * 40)[0])

    def test_jwt(self):
        token = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJTRU5TSVRJVkUifQ.c2lnbmF0dXJl'
        self.assertNotIn(token, sanitize(token)[0])

    def test_secret_assignment(self):
        for name in ('NEON_API_KEY', 'NAMECHEAP_API_KEY', 'token', 'password', 'client_secret'):
            self.assertNotIn('SENSITIVE', sanitize(f'export {name}=SENSITIVE\n')[0])

    def test_npm(self):
        self.assertNotIn('SENSITIVE', sanitize('//registry.npmjs.org/:_authToken=SENSITIVE\n')[0])

    def test_systemd_env(self):
        self.assertNotIn('SENSITIVE', sanitize('Environment=NAMECHEAP_API_KEY=SENSITIVE\n')[0])

    def test_header(self):
        self.assertNotIn('SENSITIVE', sanitize('extraheader = Authorization: Bearer SENSITIVE\n')[0])

    def test_database_url(self):
        self.assertNotIn('SENSITIVE', sanitize('postgresql://user:SENSITIVE@host/db')[0])

    def test_json(self):
        value = scrub_json({'token': 'SENSITIVE', 'pairing': {'url': 'secret'}, 'state': 'active'})
        self.assertEqual(value['state'], 'active')
        self.assertNotIn('SENSITIVE', json.dumps(value))

    def test_scrub_json_walks_lists(self):
        value = scrub_json({'argv': ['ce-orca', 'pair', 'orca://pair?code=abcdef']})
        self.assertNotIn('abcdef', json.dumps(value))

    def test_scrub_json_walks_tuples(self):
        """net_probes rows are tuples. The audit collector never produced one, so
        the ported implementation walked only lists and let them through whole."""
        value = scrub_json({'rows': [('neon', 'ghp_' + 'A' * 40)]})
        self.assertNotIn('ghp_', json.dumps(value))
        self.assertIn('neon', json.dumps(value))

    def test_preserve_evidence(self):
        """Redaction that eats diagnosable state is a worse bug than the leak."""
        text = 'PermitRootLogin no\nMemoryMax=64424509440\naccess: public\nUser=j3w1\n'
        self.assertEqual(sanitize(text)[0], text)

    def test_idempotent(self):
        once = sanitize('export NEON_API_KEY=SENSITIVE\nghp_' + 'A' * 40 + '\n')[0]
        self.assertEqual(sanitize(once)[0], once)

    def test_reports_whether_it_changed_anything(self):
        self.assertEqual(sanitize('access: public\n')[1], 0)
        self.assertEqual(sanitize('ghp_' + 'A' * 40)[1], 1)



class CredentialLiteralTests(unittest.TestCase):
    """Refusing input: only values that are themselves credentials (4.0.1 refused the harmless lines)."""

    BOT = '123456789:' + 'A' * 20 + 'b_c-' + 'd' * 11          # Telegram's shape: 8-10 digits, colon, 35 characters

    def test_credentials_written_literally_are_found(self):
        for text in ('-----BE' 'GIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----',
                     'gh auth login --with-token <<< ghp_' + 'a' * 36,
                     'export NEON_API_KEY=napi_' + 'b' * 40,
                     'curl https://api.telegram.org/bot' + self.BOT + '/getMe',
                     'token: ' + self.BOT,
                     'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl',
                     'git clone https://j3w1:hunter2hunter2@github.com/j3w1/x',
                     'curl -H "Authorization: Bearer abcdef0123456789xyz" https://x',
                     'curl "https://x.example/api?api_key=abc123def456ghi"',
                     'API_KEY = "s3cr3t-value-123"',
                     "password: 'correct-horse-9'",
                     '{"client_secret": "Zx81kLmq0Pq2Rr"}',
                     'VERCEL_TOKEN=Ab12Cd34Ef56Gh78Ij90 vercel ls',
                     'orca://pair?code=x',
                     # Review (security M3): shapes 4.0.1 refused that a first 4.1.0 draft let through.
                     'PGPASSWORD=Xk29fjq0Lm psql',
                     'password: correct-horse-9',
                     'DB_PASSWORD="ab$cd{ef9"',
                     'https://x.example/api?token=abcdefghijklmnop',
                     'https://bucket.s3.amazonaws.com/f?X-Amz-Signature=deadbeefcafe0123',
                     'https://x.example/f?sig=abcdefghijk',
                     'curl -H "Authorization: Bot abcdefghijklmno" https://x',
                     'curl -H "X-API-Key: abcdefghijkl" https://x',
                     'mysql://root:hunter@db/x',
                     'postgres://app:pw@db/x',
                     'https://u:%41bcdefg@host/x'):
            with self.subTest(text[:40]):
                self.assertTrue(credential_literals(text), text)

    def test_code_that_handles_tokens_without_holding_one_passes(self):
        for text in ('request_token = uuid.uuid5(uuid.NAMESPACE_URL, url)',
                     'token=json.loads(out)["token"]',
                     'token = settings.api_token_value',
                     'TOKEN="$(omctl secrets get vercel VERCEL_TOKEN)" vercel ls',
                     'export GH_TOKEN=$GH_TOKEN',
                     'export GH_TOKEN="${GH_TOKEN}"',
                     'curl -H "Authorization: Bearer $TOKEN" https://x',
                     'git clone https://x-access-token:${TOKEN}@github.com/j3w1/x',
                     'postgres://user:$PGPASSWORD@localhost/db',
                     'API_KEY = os.environ["API_KEY"]',
                     'password = getpass.getpass()',
                     'token_count = 12345678901234567890',
                     'TOKEN=<your token>',
                     'see https://x.example/?token=abc',
                     'version 1.4.219: 12345678:abcdef',
                     'the run id 1234567890:' + 'a' * 34 + ' (34 characters)',
                     'sha256: ' + 'a' * 64,
                     'secret_name = "NEON_API_KEY"[:-1]',
                     'pod.objective.start with delivery merge',
                     'PASSWORD="${DB_PASSWORD}"',
                     'password: None',
                     'token: <redacted>',
                     'api_key = config["api_key"]',
                     'password = os.environ.get("PW")',
                     'export TOKEN=$(cat /run/credentials/x)',
                     # Review (delta N6): ordinary code is not a credential.
                     'if password:\n        return True',
                     'if not secret:\n    continue',
                     'class InstallationCredential:\n    pass',
                     'client.login(username=user, password=password)',
                     'OAuth(client_secret=client_secret, scope=scope)',
                     'def f(password=password):',
                     'dict(password=password_from_vault)',
                     'password: string;',
                     'password: PasswordField',
                     "fetch(url, { credentials: 'include' })",
                     'credentials: aws-prod',
                     "atomic(p,'export NEON_API_KEY='+shlex.quote(key)+'\\n',0o600)"):
            with self.subTest(text[:40]):
                self.assertEqual(credential_literals(text), [], text)


class DetectorCostTests(unittest.TestCase):
    # These synchronous scans are bounded by CPU cost. Scheduler pauses on shared
    # runners should not count toward the existing one- and two-second limits.

    def test_long_runs_are_scanned_in_linear_time(self):
        # Review (delta N7): 20,000 dots took 13 s.
        import time
        for text in ('.' * 50000, '-' * 50000, 'a' * 50000, 'TOKEN.' * 10000):
            start = time.thread_time()
            credential_literals(text)
            self.assertLess(time.thread_time() - start, 1.0, text[:12])

    def test_sanitize_1mib_inputs_remain_bounded_and_redact_credentials(self):
        # Review (#787 a3.7): unanchored USERINFO scheme matching turned 1 MiB text quadratic.
        import time
        token = 'ghp_' + 'Z' * 36
        mib = 1024 * 1024
        ordinary_line = '2026-12-05 INFO worker finished task_12345 url=https://example.com/path/to/report\n'
        ordinary = (ordinary_line * (mib // len(ordinary_line) + 1))[:mib]
        cases = (
            ('letters-1mib', 'a' * mib),
            ('scheme-colons-1mib', 'http://' + ':' * (mib - 7)),
            ('osc-unclosed-1mib', '\x1b]' * (mib // 2)),
            ('ordinary-1mib', ordinary),
        )
        for label, payload in cases:
            with self.subTest(case=label):
                start = time.thread_time()
                clean, changed = sanitize(payload)
                elapsed = time.thread_time() - start
                self.assertLess(elapsed, 2.0, f'{label} took {elapsed:.2f}s')
                if label in ('letters-1mib', 'scheme-colons-1mib', 'ordinary-1mib'):
                    self.assertEqual((clean, changed), (payload, 0))

        embedded = (
            'a' * (mib - 256)
            + '\nurl=git+https://alice:pa:ssword99@github.com/org/repo\n'
            + f'saw {token}\n'
            + 'password=tail-secret-value\n'
        )
        start = time.thread_time()
        clean, changed = sanitize(embedded)
        elapsed = time.thread_time() - start
        self.assertLess(elapsed, 2.0, f'embedded credentials took {elapsed:.2f}s')
        self.assertEqual(changed, 1)
        for secret in ('pa:ssword99', token, 'tail-secret-value'):
            self.assertNotIn(secret, clean)
        self.assertIn('git+https://[REDACTED USERINFO]@github.com/org/repo', clean)
        self.assertIn('[REDACTED TOKEN]', clean)
        self.assertIn('[REDACTED ASSIGNMENT]', clean)

    def test_userinfo_and_ansi_linear_helpers_match_regex_byte_for_byte(self):
        import random
        import ce_redact

        userinfo_cases = (
            'postgresql://user:SENSITIVE@host/db',
            '1https://user:pass@host',
            '.https://user:pass@host',
            '-https://user:pass@host',
            '+https://user:pass@host',
            '1+.-a1://user:pass@host',
            '1+.-://user:pass@host',
            'foo_https://user:pass@host',
            'git+https://u:p:w@host/x',
            'https://a@b:pass@host/path',
            'https://a:b@c:pass@host/path',
            'https://a:b@c@host/path',
            'https://a:b@:c@host/path',
            'https://:c@host',
            'https://::c@host',
            'https://a:@host',
            'https://a:@b:c@host',
            'https://a@:b@host',
            'https://@:b@host',
            'http://foo:bar@baz://x:y@host',
            'http://a:b@:@h',
            '(http://u:p@h) [https://u2:p2@h2] "ftp://u3:p3@h3" <ssh://u4:p4@h4>',
        )
        for sample in userinfo_cases:
            with self.subTest(userinfo=sample):
                expected = ce_redact.USERINFO.sub(r'\1[REDACTED USERINFO]@', sample)
                self.assertEqual(ce_redact._redact_userinfo(sample), expected)
                self.assertEqual(sanitize(sample)[0], expected)

        ansi_cases = (
            '\x1b[31mhi\x1b[0m',
            '\x1b]0;title\x07after',
            '\x1b]0;title\x1b\\after',
            '\x1b]0;a\x1b\\b\x07after',
            '\x1b]0;a\x1b]1;b\x07c',
            '\x1b]0;a\x1b]1;b\x1b\\c',
            '\x1b]0;unclosed',
            '\x1b]0;\x1b[31mred\x1b[0m',
        )
        for sample in ansi_cases:
            with self.subTest(ansi=repr(sample)):
                expected = ce_redact.ANSI.sub('', sample)
                self.assertEqual(ce_redact._strip_ansi(sample), expected)
                self.assertEqual(sanitize(sample)[0], expected)

        rng = random.Random(787)
        u_alpha = ['a', 'Z', '1', '+', '.', '-', '_', '://', ':', '@', '/', ' ', '"', "'", '<', '>']
        for _ in range(500):
            sample = ''.join(rng.choices(u_alpha, k=rng.randint(1, 32)))
            self.assertEqual(
                ce_redact._redact_userinfo(sample),
                ce_redact.USERINFO.sub(r'\1[REDACTED USERINFO]@', sample),
                repr(sample),
            )
        a_alpha = ['\x1b', '[', ']', '0', '3', 'm', ';', 'a', '\x07', '\\', ' ']
        for _ in range(500):
            sample = ''.join(rng.choices(a_alpha, k=rng.randint(1, 28)))
            self.assertEqual(
                ce_redact._strip_ansi(sample),
                ce_redact.ANSI.sub('', sample),
                repr(sample),
            )

    def test_jwt_1mib_near_misses_and_embedded_jwt_remain_bounded(self):
        # Review (#787 a5): repeated `-eyJ` near-misses caused quadratic rescans in JWT matching.
        import time

        mib = 1024 * 1024
        real_jwt = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJTRU5TSVRJVkUifQ.c2lnbmF0dXJl'
        near_misses = (
            ('jwt-dash-repeat-1mib', ('eyJ-' * (mib // 4 + 1))[:mib]),
            ('jwt-12-dash-repeat-1mib', (('eyJ' + 'A' * 12 + '-') * (mib // 16 + 1))[:mib]),
            ('jwt-dash-one-dot-1mib', ('eyJ-' * (mib // 4 - 2)) + '.payload'),
            ('jwt-dash-two-dots-dashes-1mib', ('eyJ-' * (mib // 8)) + '.' + ('a-' * (mib // 8)) + '.' + ('-' * (mib // 4))),
            ('jwt-long-dashes-seg3-1mib', 'eyJ' + 'A' * 12 + '.b.' + '-' * (mib - 20)),
        )
        for label, payload in near_misses:
            with self.subTest(case=label):
                start = time.thread_time()
                clean, changed = sanitize(payload)
                elapsed_san = time.thread_time() - start
                self.assertLess(elapsed_san, 2.0, f'sanitize({label}) took {elapsed_san:.2f}s')
                self.assertEqual((clean, changed), (payload, 0))

                start = time.thread_time()
                kinds = credential_literals(payload)
                elapsed_lit = time.thread_time() - start
                self.assertLess(elapsed_lit, 2.0, f'credential_literals({label}) took {elapsed_lit:.2f}s')
                self.assertEqual(kinds, [])

        embedded = ('eyJ-' * ((mib - 256) // 4)) + '\n' + real_jwt + '\n'
        start = time.thread_time()
        clean, changed = sanitize(embedded)
        elapsed_san = time.thread_time() - start
        self.assertLess(elapsed_san, 2.0, f'sanitize(embedded-jwt) took {elapsed_san:.2f}s')
        self.assertEqual(changed, 1)
        self.assertNotIn(real_jwt, clean)
        self.assertIn('[REDACTED JWT]', clean)
        self.assertTrue(clean.startswith('eyJ-eyJ-'))

        start = time.thread_time()
        kinds = credential_literals(embedded)
        elapsed_lit = time.thread_time() - start
        self.assertLess(elapsed_lit, 2.0, f'credential_literals(embedded-jwt) took {elapsed_lit:.2f}s')
        self.assertEqual(kinds, ['a JWT'])

    def test_jwt_linear_helper_matches_regex_byte_for_byte(self):
        import random
        import ce_redact

        jwt_cases = (
            # Positive and minimum-length boundaries
            'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJTRU5TSVRJVkUifQ.c2lnbmF0dXJl',
            'eyJ' + 'A' * 12 + '.b.c',
            'eyJ' + 'A' * 11 + '.b.c',
            'eyJ' + 'A' * 12 + '..c',
            'eyJ' + 'A' * 12 + '.b.',
            'eyJ' + 'A' * 12 + '.b..c',
            # Hyphen and word-boundary cases
            'eyJ' + 'A' * 12 + '.b.c-',
            'eyJ' + 'A' * 12 + '.b.c---',
            'eyJ' + 'A' * 12 + '.b.---',
            'eyJ' + 'A' * 12 + '.b.---.d',
            'a_eyJ' + 'A' * 12 + '.b.c',
            'a-eyJ' + 'A' * 12 + '.b.c',
            '-eyJ' + 'A' * 12 + '.b.c-',
            'eyJ' + 'A' * 12 + '.b.-c',
            'eyJ' + 'A' * 12 + '.b.-c-',
            # Unicode word / non-word boundaries
            'éeyJ' + 'A' * 12 + '.b.c',
            'é-eyJ' + 'A' * 12 + '.b.c',
            'éeyJAAA-eyJ' + 'B' * 12 + '.c.d',
            'eyJ' + 'A' * 12 + '.b.c-é',
            'eyJ' + 'A' * 12 + '.b.c---é',
            'eyJ' + 'A' * 12 + '.b.-é',
            'eyJ' + 'A' * 12 + '.b.---é',
            'eyJ' + 'A' * 12 + '.b.c1é',
            'eyJ' + 'A' * 12 + '.b.c-1é',
            'eyJ' + 'A' * 12 + '.b.c--1é',
            'eyJ' + 'A' * 12 + '.b.-1é',
            '中eyJ' + 'A' * 12 + '.b.c',
            '中-eyJ' + 'A' * 12 + '.b.c',
            'eyJ' + 'A' * 12 + '.b.c_中',
            'eyJ' + 'A' * 12 + '.b.c-中',
            '²eyJ' + 'A' * 12 + '.b.c',
            '‿eyJ' + 'A' * 12 + '.b.c',
            'eyJ' + 'A' * 12 + '.b.c‿',
            'eyJ' + 'A' * 12 + '.b.c-‿',
            'eyJ' + 'A' * 12 + '.b.c\u0301',
            'eyJ' + 'A' * 12 + '.b.c-\u0301',
            'eyJ' + 'A' * 12 + '.b.c\u200d',
            # Overlap and adjacent candidate cases
            'eyJ' + 'A' * 12 + '.b.c-eyJ' + 'B' * 12 + '.d.e',
            'eyJ' + 'A' * 12 + '.b.c.eyJ' + 'B' * 12 + '.d.e',
            'eyJ' + 'A' * 12 + '.b.-eyJ' + 'B' * 12 + '.d.e',
            'eyJ' + 'A' * 12 + '.b.-eyJ' + 'B' * 12 + 'é.d.e',
            'eyJ' + 'A' * 12 + '.eyJ' + 'B' * 12 + '.---.d',
            'eyJ' + 'A' * 12 + '.eyJ' + 'B' * 12 + '.---.eyJ' + 'C' * 12 + '.d.e',
            'eyJ' + 'A' * 12 + '.eyJ' + 'B' * 12 + '.c---.d.e',
            'eyJAAA-eyJ' + 'B' * 12 + '.c.d',
            'eyJAAA.eyJ' + 'B' * 12 + '.c.d',
        )
        for sample in jwt_cases:
            with self.subTest(jwt=repr(sample)):
                expected = ce_redact.JWT.sub('[REDACTED JWT]', sample)
                self.assertEqual(ce_redact._redact_jwt(sample), expected)
                self.assertEqual(ce_redact._has_jwt(sample), bool(ce_redact.JWT.search(sample)))
                self.assertEqual(sanitize(sample), (expected, int(expected != sample)))
                self.assertEqual('a JWT' in credential_literals(sample), bool(ce_redact.JWT.search(sample)))

        rng = random.Random(787)
        j_alpha = [
            'eyJ', 'AAAA', 'A' * 12, 'a', '1', '_', '-', '--', '.', '..',
            ' ', ':', 'é', '中', '²', '‿', '\u0301', '\n', '/', '!',
        ]
        for _ in range(1000):
            sample = ''.join(rng.choices(j_alpha, k=rng.randint(1, 24)))
            expected = ce_redact.JWT.sub('[REDACTED JWT]', sample)
            self.assertEqual(ce_redact._redact_jwt(sample), expected, repr(sample))
            self.assertEqual(ce_redact._has_jwt(sample), bool(ce_redact.JWT.search(sample)), repr(sample))


class HardeningRegressionTests(unittest.TestCase):
    """Regressions for #717 (#694 split): mixed-text quotes, Unicode line breaks, sensitive siblings."""

    def test_mixed_text_quote_scanning(self):
        # Unmatched earlier quotes never hide a following quoted secret.
        for raw in (
            'WARN unmatched " then X-API-Key: "fixture-717-dq"',
            "WARN unmatched ' then X-API-Key: 'fixture-717-sq'",
            'note: "API-Key": "fixture-717-a" "fixture-717-b"\n',
            'note: "X-API-Key"="fixture-717-a" + "fixture-717-b"',
        ):
            with self.subTest(raw=raw):
                clean, changed = sanitize(raw)
                self.assertEqual(changed, 1)
                self.assertNotIn('fixture-717-', clean)
                self.assertEqual(sanitize(clean), (clean, 0))

        # Benign API-Key mention in JSON string never consumes the next key or shields a real sibling.
        for mention in ('X-API-Key:', 'Try "API-Key": ', 'Ends in \\" and API-Key:'):
            with self.subTest(mention=mention):
                benign = {'note': mention, 'connection_status': 'socket closed'}
                raw_benign = json.dumps(benign)
                clean_benign, changed_benign = sanitize(raw_benign)
                parsed_benign = json.loads(clean_benign)
                self.assertEqual(parsed_benign['connection_status'], 'socket closed')
                if not mention.startswith('X-API-Key'):
                    self.assertEqual((clean_benign, changed_benign), (raw_benign, 0))

                with_secret = dict(benign, **{'X-API-Key': 'fixture-717-actual'})
                raw_secret = json.dumps(with_secret)
                clean, changed = sanitize(raw_secret)
                self.assertEqual(changed, 1)
                self.assertNotIn('fixture-717-actual', clean)
                parsed = json.loads(clean)
                self.assertEqual(parsed['connection_status'], 'socket closed')
                self.assertEqual(parsed['X-API-Key'], '[REDACTED]')
                self.assertEqual(sanitize(clean), (clean, 0))

        # Benign API-Key text in non-JSON mixed text never stops a real value next to it from being scrubbed.
        for raw in (
            'note: "X-API-Key: " X-API-Key: "fixture-717-next"',
            'note: "Try \\"API-Key\\": " X-API-Key: "fixture-717-next"',
            'note: "API-Key: " "fixture-717-next"',
        ):
            with self.subTest(mixed=raw):
                clean, changed = sanitize(raw)
                self.assertEqual(changed, 1)
                self.assertNotIn('fixture-717-next', clean)
                self.assertEqual(sanitize(clean), (clean, 0))

        # Unterminated multiline quoted secret redacts through EOF, including a trailing backslash.
        for quote in ('"', "'"):
            raw = f'X-API-Key: {quote}fixture-717-line1\nfixture-717-line2\\'
            clean, changed = sanitize(raw)
            self.assertEqual(changed, 1)
            self.assertNotIn('fixture-717-', clean)
            self.assertEqual(sanitize(clean), (clean, 0))

    def test_unicode_line_separators(self):
        # Legal unescaped Unicode separators inside JSON strings stay valid JSON.
        for sep in ('\u2028', '\u2029', '\x85'):
            with self.subTest(json_sep=repr(sep)):
                raw = '{"note": "line1' + sep + 'line2", "token": "fixture-717-uni"}'
                clean, changed = sanitize(raw)
                self.assertEqual(changed, 1)
                self.assertNotIn('fixture-717-uni', clean)
                parsed = json.loads(clean)
                self.assertEqual(parsed['note'], 'line1' + sep + 'line2')
                self.assertEqual(parsed['token'], '[REDACTED]')
                self.assertEqual(sanitize(clean), (clean, 0))

        # Plain-text HEADER_SECRET and line splitting agree on Unicode line separators.
        for sep in ('\u2028', '\u2029', '\x85', '\r\n', '\r', '\n'):
            with self.subTest(plain_sep=repr(sep)):
                raw = f'Authorization: Bearer fixture-717-hdr{sep}status: ok{sep}token=fixture-717-next'
                clean, changed = sanitize(raw)
                self.assertEqual(changed, 1)
                self.assertNotIn('fixture-717-', clean)
                self.assertIn(f'{sep}status: ok{sep}', clean)
                self.assertEqual(sanitize(clean), (clean, 0))

    def test_unchecked_sensitive_siblings(self):
        # JSON with already-redacted key, benign sibling, and sensitive or escaped-key sibling.
        for raw in (
            '{"API-Key": "[REDACTED]", "note": "ok", "token": "fixture-717-sib"}',
            '{"API-Key": "fixture-717-first", "note": "ok", "to\\u006ben": "fixture-717-sib"}',
            '{\n  "token": "fixture-717-first",\n  "note": "line1\\nline2",\n  "client_secret": "fixture-717-sib"\n}',
        ):
            with self.subTest(json_raw=raw):
                clean, changed = sanitize(raw)
                self.assertEqual(changed, 1)
                self.assertNotIn('fixture-717-', clean)
                parsed = json.loads(clean)
                self.assertIn('note', parsed)
                self.assertEqual(sanitize(clean), (clean, 0))

        # Duplicate-key JSON does not let an earlier secret survive behind a later [REDACTED].
        dup = '{"token": "fixture-717-dup", "token": "[REDACTED]"}'
        clean, changed = sanitize(dup)
        self.assertEqual(changed, 1)
        self.assertNotIn('fixture-717-dup', clean)

        # JSONL log lines scrub each object independently (including Authorization headers).
        jsonl = (
            '{"API-Key": "fixture-717-1", "ok": true}\n'
            '{"Authorization": "Bearer fixture-717-auth", "note": "kept", "token": "fixture-717-2"}\n'
        )
        clean, changed = sanitize(jsonl)
        self.assertEqual(changed, 1)
        self.assertNotIn('fixture-717-', clean)
        parsed_lines = [json.loads(line) for line in clean.splitlines()]
        self.assertEqual(parsed_lines, [
            {'API-Key': '[REDACTED]', 'ok': True},
            {'Authorization': '[REDACTED]', 'note': 'kept', 'token': '[REDACTED]'},
        ])

        # Non-JSON bare and prefixed lines with multiple sensitive siblings.
        for raw in (
            'X-API-Key: "fixture-717-first" token=fixture-717-sib',
            'note: X-API-Key: "fixture-717-first" token=fixture-717-sib\n',
            '  "API-Key": "[REDACTED]", "note": "ok", "token": "fixture-717-sib"',
            'req: "API-Key": "[REDACTED]", "note": "ok", "token": "fixture-717-sib"',
        ):
            with self.subTest(mixed_raw=raw):
                clean, changed = sanitize(raw)
                self.assertEqual(changed, 1)
                self.assertNotIn('fixture-717-', clean)
                self.assertEqual(sanitize(clean), (clean, 0))

        # scrub_json covers X-API-Key and deviceToken while preserving benign siblings.
        self.assertEqual(
            scrub_json({'X-API-Key': 'fixture-717-x', 'deviceToken': 'fixture-717-d', 'status': 'ok'}),
            {'X-API-Key': '[REDACTED]', 'deviceToken': '[REDACTED]', 'status': 'ok'},
        )

    def test_train_corpus_redactions_never_disappear(self):
        """Monotonicity guard: every input train redacted must stay redacted (same or wider)."""
        corpus = (
            ('pem', '-----BE' 'GIN OPENSSH PRIVATE KEY-----\nFIXTURE-717-VAL\n-----END OPENSSH PRIVATE KEY-----', 'FIXTURE-717-VAL'),
            ('pem-trunc', '-----BE' 'GIN RSA PRIVATE KEY-----\nFIXTURE-717-VAL', 'FIXTURE-717-VAL'),
            ('pair-uri', 'orca://pair?code=fixture717code', 'fixture717code'),
            ('pair-enc', 'orca%3A%2F%2Fpair%3Fcode%3Dfixture717code', 'fixture717code'),
            ('ghp', 'ghp_' + 'F' * 40, 'F' * 40),
            ('dop', 'dop_v1_' + 'F' * 40, 'F' * 40),
            ('napi', 'napi_' + 'F' * 40, 'F' * 40),
            ('tskey', 'tskey-auth-' + 'F' * 40, 'F' * 40),
            ('sk-ant', 'sk-ant-' + 'F' * 40, 'F' * 40),
            ('telegram', 'https://api.telegram.org/bot123456789:' + 'F' * 35 + '/getMe', 'F' * 35),
            ('whatsapp-jid', '12025550123@s.whatsapp.net', '12025550123'),
            ('jwt', 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJmaXh0dXJlIn0.c2lnbmF0dXJl', 'eyJhbGciOiJIUzI1NiJ9'),
            ('userinfo', 'postgresql://user:fixture717pw@host/db', 'fixture717pw'),
            ('query', 'https://example.invalid/api?access_token=fixture717tok&ok=1', 'fixture717tok'),
            ('header', 'extraheader = Authorization: Bearer fixture717hdr\n', 'fixture717hdr'),
            ('hash', '$2b$12$' + 'A' * 53, 'A' * 53),
            ('assign-env', 'export NEON_API_KEY=fixture717key\n', 'fixture717key'),
            ('assign-tok', 'token: fixture717tok\n', 'fixture717tok'),
            ('auth-cfg', '//registry.npmjs.org/:_authToken=fixture717npm\n', 'fixture717npm'),
            ('systemd-env', 'Environment=NAMECHEAP_API_KEY=fixture717svc\n', 'fixture717svc'),
            ('inline-json-device', 'log {"deviceToken": "fixture717dev", "ok": 1}\n', 'fixture717dev'),
            ('inline-json-secret', 'log {"client_secret": "fixture717cs", "ok": 1}\n', 'fixture717cs'),
            ('whole-json-device', '{"deviceToken": "fixture717dev", "ok": 1}', 'fixture717dev'),
            ('whole-json-auth', '{"Authorization": "Bearer fixture717hdr", "ok": 1}', 'fixture717hdr'),
        )
        for label, sample, secret in corpus:
            with self.subTest(case=label):
                clean, changed = sanitize(sample)
                self.assertEqual(changed, 1, f'{label} was not marked changed')
                self.assertNotIn(secret, clean, f'{label} leaked secret')
                self.assertEqual(sanitize(clean), (clean, 0), f'{label} not idempotent')

    def test_hardened_paths_stay_linear(self):
        import time
        gap = ' \t' * 50_000
        deep_json = '[' * 200 + '{"token": "fixture-717-deep"}' + ']' * 200
        for label, payload, secret in (
            ('gap-quoted', '{"API-Key":' + gap + '"fixture-717-gap"}', 'fixture-717-gap'),
            ('gap-nosep', '"API-Key"' + gap + 'no separator', None),
            ('deep-json', deep_json, 'fixture-717-deep'),
            ('long-key-json', '{"' + 'a_' * 50_000 + 'notsecret": "ok"}', None),
        ):
            with self.subTest(case=label):
                start = time.thread_time()
                clean, _ = sanitize(payload)
                self.assertLess(time.thread_time() - start, 2.0, f'{label} took too long')
                if secret is not None:
                    self.assertNotIn(secret, clean)

    def test_a7_review_finding_regressions(self):
        # a7.1: multiline quote scan must not swallow subsequent secrets or corrupt JSONL.
        for raw in (
            'note: X-API-Key: "line1\nline2\nX-API-Key: "FIXTURE717"',
            'note: "Try \'API-Key\': "\nstatus: ok\nX-API-Key: "FIXTURE717"',
            '{"note": "Try \'API-Key\': "}\nX-API-Key: "FIXTURE717"\n',
            '{"note": "Try \'API-Key\': "}\n{"to\\u006ben": "FIXTURE717"}\n',
        ):
            with self.subTest(a7_1=raw):
                clean, changed = sanitize(raw)
                self.assertEqual(changed, 1)
                self.assertNotIn('FIXTURE717', clean)
                self.assertEqual(sanitize(clean), (clean, 0))
        benign_jsonl = '{"note": "Try \'API-Key\': "}\n{"status": "ok"}\n'
        self.assertEqual(sanitize(benign_jsonl), (benign_jsonl, 0))

        # a7.2: camelCase no-separator sensitive JSON keys stay redacted.
        for key in ('accessToken', 'clientSecret', 'ssh_privateKey', 'oauth_refreshToken'):
            with self.subTest(a7_2=key):
                raw = '{\n  "' + key + '": "FIXTURE717"\n}'
                clean, changed = sanitize(raw)
                self.assertEqual(changed, 1)
                self.assertNotIn('FIXTURE717', clean)
                self.assertEqual(json.loads(clean), {key: '[REDACTED]'})
                self.assertEqual(sanitize(clean), (clean, 0))

        # a7.3: duplicate JSON keys are scrubbed structurally and re-serialized.
        for raw in (
            '{"to\\u006ben": "FIXTURE717", "token": "[REDACTED]"}',
            '{"a": 1, "a": 2, "pairing": "FIXTURE717"}',
            '{"token": ["FIXTURE717"], "token": "[REDACTED]"}',
        ):
            with self.subTest(a7_3=raw):
                clean, changed = sanitize(raw)
                self.assertEqual(changed, 1)
                self.assertNotIn('FIXTURE717', clean)
                json.loads(clean)
                self.assertEqual(sanitize(clean), (clean, 0))

        # a7.4: tokens/JWTs embedded in sensitive JSON keys are sanitized (sanitize and scrub_json).
        tok = 'ghp_' + 'F' * 40
        jwt = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJmaXh0dXJlIn0.c2lnbmF0dXJl'
        for raw, secret in (
            (json.dumps({tok + '-token': 'ok'}), tok),
            (json.dumps({jwt + '_token': 'ok'}), jwt),
        ):
            with self.subTest(a7_4=secret[:12]):
                clean, changed = sanitize(raw)
                self.assertEqual(changed, 1)
                self.assertNotIn(secret, clean)
                self.assertEqual(sanitize(clean), (clean, 0))
        self.assertNotIn(tok, json.dumps(scrub_json({tok + '-token': 'ok'})))
        self.assertNotIn(jwt, json.dumps(scrub_json({jwt + '_token': 'ok'})))

        # a7.5: PEM private key split across JSON array elements is redacted in full.
        pem_arr = '["-----BE' 'GIN RSA PRIVATE KEY-----", "FIXTURE717", "-----END RSA PRIVATE KEY-----"]'
        clean, changed = sanitize(pem_arr)
        self.assertEqual(changed, 1)
        self.assertNotIn('FIXTURE717', clean)
        self.assertEqual(sanitize(clean), (clean, 0))

        # a7.6: JSONL lines with legal unescaped Unicode separators stay intact and scrub siblings.
        for sep in ('\u2028', '\u2029', '\x85'):
            with self.subTest(a7_6=repr(sep)):
                raw = '{"note": "a' + sep + 'b", "to\\u006ben": "FIXTURE717"}\n{"ok": true}\n'
                clean, changed = sanitize(raw)
                self.assertEqual(changed, 1)
                self.assertNotIn('FIXTURE717', clean)
                line1, line2 = clean.split('\n')[:2]
                self.assertEqual(json.loads(line1), {'note': 'a' + sep + 'b', 'token': '[REDACTED]'})
                self.assertEqual(json.loads(line2), {'ok': True})
        raw_hdr = '{"note": "a\u2028Authorization: Bearer FIXTURE717", "status": "ok"}\n{"ok": true}\n'
        clean, changed = sanitize(raw_hdr)
        self.assertEqual(changed, 1)
        self.assertNotIn('FIXTURE717', clean)
        line1 = clean.split('\n')[0]
        self.assertEqual(json.loads(line1)['status'], 'ok')

        # a7.7: folded/multiline Authorization headers stay redacted.
        for raw in (
            'Authorization:\r\n Bearer FIXTURE717',
            'Authorization\n: Bearer FIXTURE717',
        ):
            with self.subTest(a7_7=repr(raw)):
                clean, changed = sanitize(raw)
                self.assertEqual(changed, 1)
                self.assertNotIn('FIXTURE717', clean)
                self.assertEqual(sanitize(clean), (clean, 0))

        # a7.8 & a7.9: unterminated concatenated second quote, [REDACTED]VALUE, and inline containers.
        for raw in (
            'note: "API-Key": "fixture-a" "FIXTURE717\n',
            'note: token=[REDACTED]FIXTURE717',
            'log {"token": ["FIXTURE717"], "note": "ok"}',
        ):
            with self.subTest(a7_8=repr(raw)):
                clean, changed = sanitize(raw)
                self.assertEqual(changed, 1)
                self.assertNotIn('FIXTURE717', clean)
                self.assertEqual(sanitize(clean), (clean, 0))

    def test_a8_review_finding_regressions(self):
        # a8.1: adjacent quoted sibling key names followed by `:` or `=` are not swallowed.
        for raw in (
            'log "API-Key": "fixture-a" "token": "FIXTURE717"',
            'note: "API-Key": "[REDACTED]" "token": "FIXTURE717"',
            'note: X-API-Key="fixture-a" "client_secret"="FIXTURE717"',
            'log token="a" \'password\'=\'FIXTURE717\'',
            'note: X-API-Key: "FIXTURE717_A\nline2" "token": "FIXTURE717_B"',
        ):
            with self.subTest(a8_1=repr(raw)):
                clean, changed = sanitize(raw)
                self.assertEqual(changed, 1)
                self.assertNotIn('FIXTURE717', clean)
                self.assertEqual(sanitize(clean), (clean, 0))

        # a8.2: plain lines before JSONL keep their trailing EOL and remain idempotent.
        for raw, expected_line2 in (
            ('note: X-API-Key: "FIXTURE717\n{"status": "ok"}\n', {'status': 'ok'}),
            ('note: X-API-Key: "FIXTURE717\r\n{"status": "ok"}\r\n', {'status': 'ok'}),
            ('note: X-API-Key: "FIXTURE717\n{"note": "Try \'API-Key\': "}\n', {'note': "Try 'API-Key': "}),
            ('note: "Try \'API-Key\': "\n{"note": "Authorization: Bearer FIXTURE717"}\n',
             {'note': 'Authorization= [REDACTED ASSIGNMENT]\n'}),
        ):
            with self.subTest(a8_2=repr(raw)):
                clean, changed = sanitize(raw)
                self.assertEqual(changed, 1)
                self.assertNotIn('FIXTURE717', clean)
                lines = [ln for ln in clean.splitlines() if ln]
                self.assertEqual(len(lines), 2, clean)
                self.assertEqual(json.loads(lines[1]), expected_line2)
                self.assertEqual(sanitize(clean), (clean, 0))

        # a9.1 & a9.2: quoted sibling keys after benign mentions/empty quotes never leak or break idempotency.
        for raw in (
            'log {"note": "Try \'API-Key\': "} {"token": "FIXTURE717"}',
            'note: "Try \'API-Key\': " "token": "FIXTURE717"',
            'note: "Try \'API-Key\': " {"X-API-Key": "FIXTURE717"}',
            'log "token": ""API-Key": "FIXTURE717"',
        ):
            with self.subTest(a9_1=repr(raw)):
                clean, changed = sanitize(raw)
                self.assertEqual(changed, 1)
                self.assertNotIn('FIXTURE717', clean)
                self.assertEqual(sanitize(clean), (clean, 0))
        for raw in (
            'note: token="a"FIXTURE1 "FIXTURE2"',
            'note: token="a"FIXTURE1 + "FIXTURE2"',
            'note: token="status": "ok"',
        ):
            with self.subTest(a9_2=repr(raw)):
                clean, _ = sanitize(raw)
                self.assertEqual(sanitize(clean), (clean, 0))


class RedactionWiringTests(unittest.TestCase):
    """Fleet status JSON and text reports must redact probe output before export."""

    TOKEN = 'ghp_' + 'A' * 40

    def test_report_json_scrubs_probe_rows(self):
        from ce_dev import net_machines as machines, net_probes as probes, net_report as report
        fleet = machines.fleet()
        ctx = probes.Probe('context', probes.NA, 'owner shell', data={'owner': True})
        leaky = probes.Probe('auth', probes.OK, 'present', rows=[('neon', self.TOKEN)])
        next(iter(fleet.values())).probes['auth'] = leaky
        buf = io.StringIO()
        with patch.object(report, 'gather', return_value=(fleet, ctx, [], True)), \
             contextlib.redirect_stdout(buf):
            report.main(as_json=True)
        self.assertNotIn(self.TOKEN, buf.getvalue())
        self.assertIn('auth', buf.getvalue())

    def test_report_text_is_redacted(self):
        from ce_dev import net_machines as machines, net_probes as probes, net_report as report
        fleet = machines.fleet()
        ctx = probes.Probe('context', probes.NA, 'owner shell', data={'owner': True})
        text = report.render(fleet, ctx, [{'id': 'dns-unhealthy', 'detail': self.TOKEN}], owner=True)
        self.assertNotIn(self.TOKEN, text)
        self.assertIn('dns-unhealthy', text)


if __name__ == '__main__':
    unittest.main()
