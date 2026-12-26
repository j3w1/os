"""`omctl host rebuild status`: every stage is read from the machine, never assumed."""
import contextlib
import io
import json
import pathlib
import re
import tempfile
import unittest
from unittest.mock import patch

import support  # noqa: F401
from support import ROOT
import ce_rebuild as rb
from ce_dev import cli, registry


class StageTests(unittest.TestCase):
    def test_workstation_key_readiness_names_the_roster_without_claiming_ownership(self):
        with tempfile.TemporaryDirectory() as directory:
            home = pathlib.Path(directory)
            (home / '.ssh').mkdir()
            keys = home / '.ssh/authorized_keys'
            keys.write_text('# owner enrollment\nssh-ed25519 LAPTOP_ONE_PUBLIC_TEST\nssh-ed25519 LAPTOP_TWO_PUBLIC_TEST\n')
            with patch.object(rb, 'HOME', home), patch.object(rb, 'WORKSTATIONS', ('laptop-1', 'laptop-2', 'DESK2')):
                for role in rb.ROLES:
                    row = rb.workstation_key(role)
                    self.assertEqual(row['state'], rb.OWNER)
                    self.assertEqual(row['id'], 'laptop-1-ssh', 'legacy readers keep their stage id')
                    self.assertIn('2 key(s)', row['evidence'])
                    self.assertIn('independently confirm', row['evidence'])
                    for workstation in ('laptop-1', 'laptop-2', 'DESK2'):
                        self.assertIn(workstation, row['evidence'])
            keys.write_text('')
            with patch.object(rb, 'HOME', home):
                row = rb.workstation_key('dev')
                self.assertEqual(row['state'], rb.PENDING)
                self.assertIn('your workstation', row['next'])
                self.assertIn('interactive', row['next'])

    def test_a_refused_or_failing_probe_is_not_inspectable_never_done(self):
        for error in (PermissionError(13, 'Permission denied', '/var/lib/x'), ValueError('no answer'), OSError('gone')):
            def boom():
                raise error
            row = rb._probe('x', 'X', boom)
            self.assertEqual(row['state'], rb.UNKNOWN, error)

    def test_owner_only_stages_are_never_done(self):
        with patch('ce_auth_registry.check', return_value={'summary': {'required_unhealthy': ['github']},
                                                        'providers': [{'title': 'GitHub', 'state': 'MISSING'}]}):
            self.assertEqual(rb.logins()['state'], rb.OWNER)
        with patch.object(rb, '_active', return_value=True):
            rows = {r['id']: r for r in rb.hermes()}
        self.assertEqual(rows['hermes']['state'], rb.DONE)
        self.assertEqual(rows['hermes-state']['state'], rb.OWNER, 'a restore cannot be proven without the age identity')

    def test_complete_only_without_pending_or_uninspectable_stages(self):
        rows = [rb.stage('a', 'A', rb.DONE), rb.stage('b', 'B', rb.OWNER, next_='step')]
        pending = {'installation': {'state': 'complete', 'missing': []},
                   'setup': [{'id': 'x', 'title': 'X', 'state': rb.PENDING, 'evidence': '', 'next': 'sign in'}]}
        with patch.object(rb, 'role_of_host', return_value='dev'), patch.object(rb, 'stages', return_value=rows), \
             patch.object(rb, 'readiness', return_value=pending):
            d = rb.report('dev')
        self.assertTrue(d['complete'], 'pending setup never makes the rebuild incomplete')
        self.assertEqual(d['next'], {'id': 'b', 'command': 'step'})
        self.assertIn('Setup and sign-in', rb.render(d))
        rows.append(rb.stage('c', 'C', rb.UNKNOWN))
        with patch.object(rb, 'role_of_host', return_value='dev'), patch.object(rb, 'stages', return_value=rows), \
             patch.object(rb, 'readiness', return_value=pending), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(rb.main(['status', '--json']), 1)
        self.assertFalse(json.loads(out.getvalue())['complete'])

    def test_access_needs_the_record_or_root_never_a_guess(self):
        with patch.object(rb, 'VAR', ROOT / 'no-such-dir'), patch.object(rb.os, 'geteuid', return_value=1000):
            self.assertEqual(rb.access('dev')['state'], rb.UNKNOWN)


class ReadinessTests(unittest.TestCase):
    """2.27.0: installed is not signed in. Setup is reported apart and never counts as missing."""
    EMPTY = {'packages': [], 'targets': [], 'package_blocked': None, 'tools': [], 'conflicts': [], 'not_inspectable': []}

    def test_every_declared_setup_step_has_a_probe(self):
        import ce_inventory as inv
        self.assertEqual({s['id'] for s in inv.SETUP}, set(rb.SETUP_PROBES))

    def test_pending_setup_leaves_a_complete_installation_complete(self):
        probes = {k: (lambda: (rb.PENDING, 'absent')) for k in rb.SETUP_PROBES}
        with patch.dict(rb.SETUP_PROBES, probes):
            d = rb.readiness('dev', dict(self.EMPTY))
        self.assertEqual(d['installation']['state'], 'complete')
        self.assertTrue(d['setup'])
        self.assertTrue(all(r['state'] == rb.PENDING and r['next'] for r in d['setup']))

    def test_missing_software_is_installation_and_names_the_command(self):
        with patch.dict(rb.SETUP_PROBES, {k: (lambda: (rb.DONE, 'present')) for k in rb.SETUP_PROBES}):
            d = rb.readiness('dev', dict(self.EMPTY, packages=['passt'], tools=['pod']))
        self.assertEqual(d['installation']['state'], 'incomplete')
        self.assertEqual(d['installation']['missing'], ['passt', 'pod'])
        self.assertIn('--missing', d['installation']['next'])
        self.assertFalse([r for r in d['setup'] if r['next']])

    def test_a_refused_probe_is_not_inspectable_never_done(self):
        def refused():
            raise PermissionError(13, 'Permission denied')
        with patch.dict(rb.SETUP_PROBES, {k: refused for k in rb.SETUP_PROBES}):
            d = rb.readiness('dev', dict(self.EMPTY))
        self.assertEqual({r['state'] for r in d['setup']}, {rb.UNKNOWN})
        with patch('ce_machine_update.missing_components', side_effect=OSError('no pacman')), \
             patch.dict(rb.SETUP_PROBES, {k: refused for k in rb.SETUP_PROBES}):
            self.assertEqual(rb.readiness('dev')['installation']['state'], rb.UNKNOWN)

    def test_probes_read_no_credential_contents(self):
        import inspect
        source = inspect.getsource(rb._file) + inspect.getsource(rb._deploy_key) + inspect.getsource(rb._hermes)
        self.assertNotIn('read_text', source)
        self.assertNotIn('open(', source)

    def test_auth_readiness_needs_live_registry_answer_and_fresh_machine_stays_pending(self):
        import ce_auth_registry as auth
        provider = auth.by_id('vercel')
        with patch.object(rb, '_exists', return_value=False), patch.object(auth, 'probe') as probe:
            self.assertEqual(rb._auth_setup(provider)[0], rb.PENDING)
            probe.assert_not_called()
        for state, expected in ((auth.AUTHENTICATED, rb.DONE), (auth.REAUTH_REQUIRED, rb.PENDING),
                                (auth.UNREACHABLE, rb.UNKNOWN), (auth.NOT_TESTED, rb.UNKNOWN)):
            with patch.object(rb, '_exists', return_value=True), \
                 patch.object(auth, 'probe', return_value=auth.Status(provider.id, state)):
                self.assertEqual(rb._auth_setup(provider)[0], expected)

    def test_live_login_stage_uses_registry(self):
        with patch('ce_auth_registry.check', return_value={'summary': {'required_unhealthy': []},
                                                        'providers': [{'title': 'GitHub', 'state': 'AUTHENTICATED'}]}):
            row = rb.logins()
        self.assertEqual(row['state'], rb.DONE)
        self.assertIn('AUTHENTICATED', row['evidence'])

    def test_env_override_readiness_uses_native_answer_even_without_a_file(self):
        import ce_auth_registry as auth
        for provider_id, variable in [('github', 'GH_TOKEN'), ('doctl', 'DIGITALOCEAN_ACCESS_TOKEN')]:
            provider = auth.by_id(provider_id)
            with patch.object(rb, '_exists', return_value=False), patch.dict('os.environ', {variable: 'SENTINEL_TOKEN_63'}), \
                 patch.object(auth, 'probe', return_value=auth.Status(provider.id, auth.AUTHENTICATED)) as probe:
                self.assertEqual(rb._auth_setup(provider)[0], rb.DONE)
                probe.assert_called_once_with(provider)

    def test_the_foundation_answer_is_asked_once(self):
        import ce_machine_update, ce_kit
        with patch.object(ce_kit, 'installed_release', return_value={'state': 'ok', 'version': '2.26.0'}), \
             patch.object(ce_machine_update, 'missing_components', return_value=dict(self.EMPTY)) as asked:
            seen = {}
            rb.foundation('dev', seen)
            rb.readiness('dev', seen or None)
        self.assertEqual(asked.call_count, 1)


class NextCommandTests(unittest.TestCase):
    def test_every_ce_dev_next_step_is_a_real_command(self):
        text = (ROOT / 'kit/lib/ce_rebuild.py').read_text()
        commands = set(re.findall(r"'(?:sudo )?omctl ([a-z][^']*)'", text))
        commands |= {c.rstrip() for c in re.findall(r"'(?:sudo )?omctl ([a-z][a-z -]+) ' \+", text)}
        self.assertTrue(commands)
        for command in commands:
            words = command.split()
            with self.subTest(command):
                role = registry.DEV
                spec, _ = cli.resolve(words, role)
                self.assertIsNotNone(spec)


if __name__ == '__main__':
    unittest.main()
