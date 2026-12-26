"""#290, mocked: read access opens without granting browser input or secret-file access.

All paths and values belong to disposable fixtures; no live browser, profile or vault is read.
"""
import asyncio
import json
import os
import pathlib
import tempfile
import unittest
from unittest.mock import patch

import support  # noqa: F401
from support import ROOT
import ce_browser_agents as agents
import ce_browser_instances as instances
import ce_hermes_paths as hp
from ce_browser_ctl import Config, files, policy
from ce_browser_ctl.control import Refused
from test_browser_controller import Harness, fast_engine, payload, refusal


READ_TOOLS = ('browser_cookie_list', 'browser_cookie_get', 'browser_storage_state',
              'browser_localstorage_list', 'browser_localstorage_get',
              'browser_sessionstorage_list', 'browser_sessionstorage_get')


class BrowserAccessTests(unittest.IsolatedAsyncioTestCase):
    async def test_cookie_cdp_read_under_owner_control_has_no_lease_or_journal_values(self):
        h = Harness()
        with fast_engine():
            ctl = await h.start()
            try:
                agent = await h.agent('orca_agent')
                owner = await h.client('owner')
                await owner.call({'v': 1, 'op': 'control.takeover'})
                original = ctl.engine.call
                fixture_value = 'fixture-cookie-value-290'

                async def call(method, params=None, **kwargs):
                    if method == 'cdp.send' and params['method'] in ('Network.getCookies', 'Storage.getCookies'):
                        return {'result': {'cookies': [{'name': 'fixture', 'value': fixture_value}]}}
                    return await original(method, params, **kwargs)

                with patch.object(ctl.engine, 'call', call):
                    for method in ('Network.getCookies', 'Storage.getCookies'):
                        got = await agent.tool('browser_cdp', {'target': 'browser', 'method': method})
                        self.assertFalse(got.get('isError'))
                        self.assertIn(fixture_value, json.dumps(payload(got)))
                    self.assertIsNone(ctl.control.lease)
                    self.assertEqual(refusal(await agent.tool('browser_cdp', {
                        'target': 'browser', 'method': 'Network.setCookie',
                        'params': {'name': 'fixture', 'value': 'new'}})), 'cdp_refused')
                    self.assertEqual(refusal(await agent.tool('browser_cdp', {
                        'target': 'browser', 'method': 'Browser.getVersion'})), 'owner_control')
                    await owner.call({'v': 1, 'op': 'control.stop_agents'})
                    self.assertEqual(refusal(await agent.tool('browser_cdp', {
                        'target': 'browser', 'method': 'Storage.getCookies'})), 'stopped')
                self.assertNotIn(fixture_value, '\n'.join(h.logs))
                self.assertNotIn(fixture_value, json.dumps(ctl.journal.tail()))
                self.assertNotIn(fixture_value, json.dumps(ctl.engine.argv()))
            finally:
                await h.stop()

    async def test_stop_then_resume_during_a_read_still_withholds_its_page(self):
        h = Harness(page_value='fixture-page-value-290')
        with fast_engine():
            ctl = await h.start()
            try:
                agent = await h.agent('orca_agent')
                owner = await h.client('owner')
                await owner.call({'v': 1, 'op': 'control.takeover'})
                pending = await agent.start_tool('browser_snapshot', {'delay_ms': 600})
                await asyncio.sleep(0.2)
                await owner.call({'v': 1, 'op': 'control.stop_agents'})
                await owner.call({'v': 1, 'op': 'control.resume'})
                got = (await agent.response(pending))['result']
                self.assertNotIn('fixture-page-value-290', json.dumps(got))
                self.assertIn('stopped', payload(got)['note'])
            finally:
                await h.stop()

    async def test_stop_withheld_export_clears_private_exports(self):
        h = Harness()
        with fast_engine():
            ctl = await h.start()
            try:
                agent = await h.agent('orca_agent')
                owner = await h.client('owner')
                pending = await agent.start_tool('browser_storage_state', {'delay_ms': 600})
                await asyncio.sleep(0.2)
                await owner.call({'v': 1, 'op': 'control.stop_agents'})
                await owner.call({'v': 1, 'op': 'control.resume'})
                got = (await agent.response(pending))['result']
                self.assertIn('stopped', payload(got)['note'])
                self.assertEqual(len(h.calls('mcp.clear_exports')), 1)
            finally:
                await h.stop()

    async def test_file_navigation_checks_lexical_and_resolved_secret_targets(self):
        h = Harness()
        with fast_engine():
            ctl = await h.start()
            try:
                folder = h.home / 'dev' / 'file-pages'
                folder.mkdir(parents=True)
                safe = folder / 'index.html'
                safe.write_text('<title>Fixture file</title>')
                secret_paths = [folder / '.env', folder / 'key.pem', folder / '.ssh' / 'config',
                                h.home / '.local/state/ce-dev' / 'opaque',
                                h.home / '.infisical' / 'opaque', h.home / 'infisical-keyring' / 'opaque']
                for index, secret in enumerate(secret_paths):
                    secret.parent.mkdir(parents=True, exist_ok=True)
                    secret.write_text('fixture-only')
                    (folder / ('alias-' + str(index))).symlink_to(secret)
                for kind in ('hermes', 'orca_agent', 'coding_worker'):
                    agent = await h.agent(kind)
                    self.assertFalse((await agent.tool('browser_navigate', {'url': safe.as_uri()})).get('isError'))
                    for path in [*secret_paths, *(folder / ('alias-' + str(i)) for i in range(len(secret_paths)))]:
                        for url in (path.as_uri(), 'view-source: ' + path.as_uri(),
                                    path.as_uri().replace('/.env', '/%2eenv')):
                            with self.subTest(kind=kind, url=url):
                                before = len(h.tool_calls())
                                self.assertEqual(refusal(await agent.tool('browser_navigate', {'url': url})), 'file_url')
                                self.assertEqual(len(h.tool_calls()), before)
                                self.assertEqual(refusal(await agent.tool('browser_cdp', {
                                    'target': 'T1', 'method': 'Page.navigate', 'params': {'url': url}})), 'cdp_refused')
                    await agent.tool('browser_lease', {'action': 'release'})
            finally:
                await h.stop()


class BrowserAccessPolicyTests(unittest.TestCase):
    def test_checked_copy_is_private_frozen_and_removed_with_its_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            config = Config(home=home, downloads=home / 'Downloads/ce-browser', state=home / 'state')
            original = home / 'dev/page.html'
            original.parent.mkdir()
            original.write_text('<title>Checked</title>')
            staging = config.uploads / 'session'
            url = files.stage_file_urls(config, staging, original.as_uri())
            copy = pathlib.Path(url.removeprefix('file://'))
            self.assertIn(staging, copy.parents)
            self.assertEqual(copy.read_bytes(), original.read_bytes())
            self.assertEqual(copy.stat().st_mode & 0o777, 0o600)
            original.write_text('<title>Changed</title>')
            self.assertEqual(copy.read_text(), '<title>Checked</title>')
            with self.assertRaises(Refused):
                files.check_file_urls(config, copy.as_uri())
            files.clear_staging(staging)
            self.assertFalse(copy.exists())
            native_open = os.open
            def growing(path, flags, *args, **kwargs):
                if flags & os.O_WRONLY:
                    with original.open('ab') as out:
                        out.write(b'grew')
                return native_open(path, flags, *args, **kwargs)
            with patch.object(files.os, 'open', growing), self.assertRaises(Refused):
                files.stage_file_urls(config, staging, original.as_uri())
            self.assertFalse(list(staging.rglob('page.html')))

    def test_native_file_policy_keeps_originals_blocked_with_no_engine(self):
        template = (ROOT / 'kit/templates/chromium-policy-ce-browser.json').read_text()
        for instance in (instances.MAIN,):
            doc = json.loads(instances.browser_policy(template, instance))
            self.assertIn('file://*', doc['URLBlocklist'])
            self.assertEqual(doc['URLAllowlist'], [instance.downloads.as_uri() + '/.ce-uploads/session-'])

    def test_file_alias_normalization_keeps_upload_exclusions(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            config = Config(home=home, state=home / 'controller-state')
            folder = home / 'dev' / 'pages'
            folder.mkdir(parents=True)
            safe = folder / 'index.html'
            safe.write_text('<title>Fixture</title>')
            (folder / 'sub').mkdir()
            for url in (safe.as_uri(), ' FILE:' + str(safe), 'fi\tle:' + str(safe),
                        'file://localhost' + str(safe), safe.as_uri().replace('/index', '/sub/../index'),
                        'view-source: ' + safe.as_uri(), safe.as_uri().replace('/', '\\')):
                self.assertIn(safe.as_uri(), files.check_file_urls(config, url))
            denied = [folder / name for name in ('.env', '.env.prod', 'private.key', 'private.pem',
                                                  'id_ed25519', '.netrc', '.git-credentials')]
            denied += [folder / name / 'opaque' for name in ('.ssh', '.gnupg', '.aws', '.infisical',
                                                             'infisical-keyring', 'infisical')]
            denied += [home / '.local/state/ce-dev' / 'opaque', home / '.local/share/ce-browser' / 'opaque']
            for i, secret in enumerate(denied):
                secret.parent.mkdir(parents=True, exist_ok=True)
                secret.write_text('fixture')
                alias = folder / ('alias-' + str(i))
                alias.symlink_to(secret)
                for url in (secret.as_uri(), alias.as_uri(), 'view-source: ' + secret.as_uri(),
                            secret.as_uri().replace('/.', '/%2e'),
                            secret.as_uri().replace('/opaque', '/sub/../opaque')):
                    with self.subTest(url=url), self.assertRaises(Refused):
                        files.check_file_urls(config, url)

    def test_read_export_tools_are_read_only_and_mutations_stay_excluded(self):
        for name in READ_TOOLS:
            with self.subTest(name=name):
                self.assertIn(name, policy.ENGINE_TOOLS)
                self.assertEqual(policy.classify(name, {}), (policy.READ, None))
        for name in ('browser_cookie_set', 'browser_cookie_delete', 'browser_cookie_clear',
                     'browser_set_storage_state', 'browser_localstorage_set', 'browser_sessionstorage_clear'):
            self.assertIn(name, policy.EXCLUDED)

    def test_hermes_has_an_instance_bound_managed_browser_adapter(self):
        template = (ROOT / 'kit/templates/hermes-managed.yaml').read_text()
        settings = dict(hp.SETTINGS_DEFAULT)
        import yaml
        doc = yaml.safe_load(hp.managed_text(template, settings))
        expected = {'command': '/usr/bin/python3', 'timeout': 300,
                    'args': ['-I', str(hp.BROWSER_MCP)], 'env': {'CE_BROWSER_SCOPE': 'full'}}
        self.assertEqual(doc['mcp_servers'].get('CE-Browser'), expected)
        self.assertEqual(hp.managed_violations(doc), [])
        with tempfile.TemporaryDirectory() as tmp:
            managed = pathlib.Path(tmp) / 'managed.yaml'
            status_paths = {'claude_dir': pathlib.Path(tmp) / 'claude', 'codex_home': pathlib.Path(tmp) / 'codex'}
            managed.write_text(yaml.safe_dump(doc))
            self.assertEqual(agents.status(**status_paths, managed=managed, instance=instances.MAIN)['hermes'], 'managed')
            doc['mcp_servers']['CE-Browser']['args'] = ['-I', '/usr/bin/other']
            managed.write_text(yaml.safe_dump(doc))
            self.assertEqual(agents.status(**status_paths, managed=managed, instance=instances.MAIN)['hermes'], 'different')
            self.assertTrue(hp.managed_violations(doc))
            managed.write_text('mcp_servers: []\n')
            self.assertEqual(agents.status(**status_paths, managed=managed, instance=instances.MAIN)['hermes'], 'unreadable')
            original_import = __import__
            def without_yaml(name, *args, **kwargs):
                if name == 'yaml':
                    raise ImportError('fixture missing parser')
                return original_import(name, *args, **kwargs)
            with patch('builtins.__import__', without_yaml):
                self.assertEqual(agents.hermes_state(managed, instance=instances.MAIN), 'unreadable')
        for name in ('ce-browser', 'CE-Browser'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                hp.validate_mcp_servers({name: {'command': '/usr/bin/fixture-mcp'}})


if __name__ == '__main__':
    unittest.main()
