"""#433 regressions, disposable files and mocked browser only."""
import json
import pathlib
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import support  # noqa: F401
from support import ROOT
import om_core
import om_browser_instances as instances
import om_browser_launch as launch
import test_browser_launch as launcher
from test_browser_controller import Harness, fast_engine
from om_browser_ctl import Config, files, policy
from om_browser_ctl.control import Refused


class StagingPolicyTests(unittest.TestCase):
    def test_guides_describe_the_actual_file_link_boundary(self):
        for filename in ('docs/browser/BROWSER.md', 'docs/secure/SECURITY.md', 'kit/browser/guide.md', 'kit/browser/engine/README.md'):
            text = (ROOT / filename).read_text()
            self.assertNotIn('absolute file links remain blocked', text)
            self.assertNotIn('absolute file links\n  stay blocked', text)
            self.assertIn('outside the staging prefix', text)
        self.assertIn('disclosed sibling URL', (ROOT / 'docs/browser/BROWSER.md').read_text())

    def test_file_policy_is_required_without_extension_or_native_host(self):
        with launcher.Layout(policy=False) as lay, patch.object(launch, '_root_owned', return_value=True), patch.object(launch, 'keystore_state', launcher.unlocked):
            lay.chromium()
            profile = lay.profile()
            marker = json.loads((profile / launch.MARKER).read_text())
            self.assertEqual(marker['profile'], om_core.OWNER)
            with self.assertRaisesRegex(launch.Refusal, 'the Chromium policy') as refused:
                launch.preflight(dict(launch.DEFAULT_SETTINGS), trusted_uid=0)
            self.assertEqual(refused.exception.code, launch.EXIT_EXTENSION)

    def test_correctly_shaped_other_directory_prefix_is_refused(self):
        template = (ROOT / 'kit/templates/chromium-policy-om-browser.json').read_text()
        with launcher.Layout() as lay, patch.object(instances, 'current', return_value=instances.MAIN):
            rendered = json.loads(instances.browser_policy(template, instances.MAIN))
            rendered['URLAllowlist'] = ['file:///other/.om-uploads/session-']
            self.assertTrue(rendered['URLAllowlist'][0].endswith('/.om-uploads/session-'))
            lay.paths['CHROMIUM_POLICY'].write_text(json.dumps(rendered))
            self.assertFalse(launch.policy_in_place())

    def test_policy_fixture_permissions_do_not_depend_on_umask(self):
        import os
        previous = os.umask(0o002)
        try:
            with launcher.Layout() as lay:
                self.assertTrue(launch.policy_in_place())
        finally:
            os.umask(previous)

    def test_native_prefix_cannot_list_session_parent_and_matches_launcher(self):
        template = (ROOT / 'kit/templates/chromium-policy-om-browser.json').read_text()
        for instance in (instances.MAIN,):
            with self.subTest(instance=instance.name), launcher.Layout() as lay:
                rendered = json.loads(instances.browser_policy(template, instance))
                parent = instance.downloads.as_uri() + '/.om-uploads/'
                prefix, = rendered['URLAllowlist']
                self.assertEqual(prefix, parent + 'session-')
                for directory in (parent, instance.downloads.as_uri() + '/', 'file:///'):
                    self.assertFalse(directory.startswith(prefix), directory)
                policy = lay.paths['CHROMIUM_POLICY']
                policy.parent.mkdir(parents=True, exist_ok=True)
                policy.write_text(json.dumps(rendered))
                with patch.object(instances, 'current', return_value=instance), patch.object(launch, '_root_owned', return_value=True):
                    self.assertTrue(launch.policy_in_place())
                    rendered['URLAllowlist'] = [parent]
                    policy.write_text(json.dumps(rendered))
                    self.assertFalse(launch.policy_in_place())


class StagingConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_later_file_staging_refusal_removes_the_upload_batch(self):
        h = Harness()
        with fast_engine():
            ctl = await h.start()
            try:
                agent = await h.agent()
                conn = list(ctl.connections.values())[-1]
                ctl.control.observed(conn.session, 'chooser', ctl.control.epoch)
                original = h.home / 'dev/page.html'
                original.write_bytes(b'12345')
                with patch.object(policy, 'MAX_UPLOAD_BYTES', 8):
                    got = await agent.tool('browser_file_upload', {'paths': [str(original)], 'url': original.as_uri()})
                self.assertTrue(got.get('isError'), got)
                self.assertFalse(list(conn.engine.staging.rglob('page.html')))
            finally:
                await h.stop()

    async def test_stop_cleanup_names_only_the_withheld_export_request(self):
        h = Harness()
        with fast_engine():
            ctl = await h.start()
            try:
                agent = await h.agent()
                owner = await h.client('owner')
                pending = await agent.start_tool('browser_storage_state', {'delay_ms': 300})
                await h.until(lambda: any(c['name'] == 'browser_storage_state' for c in h.tool_calls()))
                await owner.call({'v': 1, 'op': 'control.stop_agents'})
                await owner.call({'v': 1, 'op': 'control.resume'})
                await agent.response(pending)
                cleanup = h.calls('mcp.clear_exports')[-1]['params']
                export = [c['params'] for c in h.calls('mcp.message')
                          if c['params']['message'].get('params', {}).get('name') == 'browser_storage_state'][-1]
                self.assertEqual(cleanup, {'session': export['session'], 'request_id': export['message']['id']})
            finally:
                await h.stop()

    async def test_refused_mcp_and_raw_cdp_remove_only_the_new_copies(self):
        h = Harness()
        with fast_engine():
            ctl = await h.start()
            try:
                agent = await h.agent()
                original = h.home / 'dev/page.html'
                original.write_text('fixture')
                await agent.tool('browser_navigate', {'url': original.as_uri()})
                prior = set(ctl.config.uploads.rglob('page.html'))
                self.assertEqual(len(prior), 1)
                async def refuse(*args, **kwargs):
                    raise Refused('fixture', 'refused after staging')
                with patch.object(ctl.control, 'run_input', refuse):
                    for tool, args in (
                        ('browser_navigate', {'url': original.as_uri()}),
                        ('browser_cdp', {'target': 'browser', 'method': 'Target.createTarget', 'params': {'url': original.as_uri()}}),
                    ):
                        got = await agent.tool(tool, args)
                        self.assertTrue(got.get('isError'), got)
                        self.assertEqual(set(ctl.config.uploads.rglob('page.html')), prior)
            finally:
                await h.stop()

    async def test_random_session_capability_is_shared_by_mcp_and_raw_cdp(self):
        h = Harness()
        with fast_engine():
            ctl = await h.start()
            try:
                original = h.home / 'dev/page.html'
                original.write_text('<title>synthetic</title>')
                roots = []
                for _ in range(2):
                    agent = await h.agent()
                    conn = list(ctl.connections.values())[-1]
                    root = conn.engine.staging
                    self.assertRegex(root.name, r'^session-[a-f0-9]{64}$')
                    self.assertNotIn(conn.session.id, root.name)
                    roots.append(root)
                    got = await agent.tool('browser_navigate', {'url': original.as_uri()})
                    self.assertFalse(got.get('isError'), got)
                    mcp_url = h.tool_calls()[-1]['arguments']['url']
                    self.assertIn(root, pathlib.Path(mcp_url.removeprefix('file://')).parents)
                    got = await agent.tool('browser_cdp', {'target': 'browser', 'method': 'Target.createTarget',
                                                         'params': {'url': original.as_uri()}})
                    self.assertFalse(got.get('isError'), got)
                    cdp_url = h.calls('cdp.send')[-1]['params']['params']['url']
                    self.assertIn(root, pathlib.Path(cdp_url.removeprefix('file://')).parents)
                    await agent.tool('browser_lease', {'action': 'release'})
                self.assertNotEqual(*roots)
            finally:
                await h.stop()


class StagingBudgetTests(unittest.TestCase):
    def test_concurrent_calls_share_one_byte_budget_and_empty_files_have_a_count_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            config = Config(home=home, downloads=home / 'downloads', state=home / 'state')
            original = home / 'page.html'
            original.write_bytes(b'12345')
            staging = config.uploads / 'session-fixture'
            def stage(_):
                try:
                    files.stage_file_urls(config, staging, original.as_uri())
                    return True
                except Refused:
                    return False
            with patch.object(policy, 'MAX_UPLOAD_BYTES', 8), ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual(sorted(pool.map(stage, range(2))), [False, True])
            original.write_bytes(b'')
            with patch.object(policy, 'MAX_SESSION_UPLOAD_FILES', 2):
                files.stage_file_urls(config, staging, original.as_uri())
                with self.assertRaises(Refused):
                    files.stage_file_urls(config, staging, original.as_uri())
            self.assertEqual(len(list(staging.rglob('page.html'))), 2)

    def test_session_byte_budget_applies_across_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            config = Config(home=home, downloads=home / 'Downloads/om-browser', state=home / 'state')
            original = home / 'page.html'
            original.write_bytes(b'12345')
            staging = config.uploads / 'session-fixture'
            with patch.object(policy, 'MAX_UPLOAD_BYTES', 8):
                files.stage_file_urls(config, staging, original.as_uri())
                with self.assertRaises(Refused):
                    files.stage_file_urls(config, staging, original.as_uri())
            self.assertEqual(len(list(staging.rglob('page.html'))), 1)

    def test_later_invalid_file_does_not_leave_an_earlier_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            config = Config(home=home, downloads=home / 'Downloads/om-browser', state=home / 'state')
            original = home / 'page.html'
            original.write_text('fixture')
            staging = config.uploads / 'session-fixture'
            with self.assertRaises(Refused):
                files.stage_file_urls(config, staging, [original.as_uri(), (home / '.env').as_uri()])
            self.assertFalse(list(staging.rglob('page.html')))


if __name__ == '__main__':
    unittest.main()
