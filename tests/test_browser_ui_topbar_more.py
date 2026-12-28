"""Focused regressions and More menu state for #851 slice 1 (narrowed shared More menu navigation)."""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import unittest

import support  # noqa: F401
import om_core
import om_browser_instances as instances
from om_browser_ui import server

import test_browser_ui
import test_browser_ui_s0

ROOT = pathlib.Path(__file__).resolve().parents[1]
SYSTEM_ROUTE = f'/system/{om_core.DEV_HOST}'


class TopBarMoreMarkupTests(unittest.TestCase):
    def test_legacy_phone_renders_shared_more_links_with_route_boundaries(self):
        assets = server.Assets(server.UI_ROOT)
        main_phone = assets.page(server.PHONE_PAGE, 'csrf', om_core.OWNER, instance=instances.MAIN, path='/phone').decode('utf-8')
        self.assertIn('data-om-place="phone"', main_phone)
        self.assertIn('app/om-site.js', main_phone)
        self.assertIn('app/om-phone.js', main_phone)
        self.assertNotIn('data-more-meta', main_phone)
        self.assertNotIn('more-site-meta', main_phone)
        self.assertNotIn('title="System"', main_phone)
        self.assertNotIn('title="More"', main_phone)
        self.assertNotIn('data-tip="More"', main_phone)

    def test_deferred_more_metadata_endpoint_is_absent(self):
        self.assertNotIn(('GET', '/api/topbar/more'), server.API)
        self.assertFalse(hasattr(server.App, 'api_topbar_more'))


class TopBarMoreServerTests(test_browser_ui.Harness):
    async def test_normal_routes_omit_deferred_more_api_meta_and_endpoint(self):
        cookie, csrf = await self.session()
        for path in ('/', '/agents', '/releases', '/steps', '/usage', SYSTEM_ROUTE,
                     '/system/machine', '/previews', '/browser', '/files', '/passwords/sign-ins'):
            st, _, body = await self.call('GET', path, cookie=cookie)
            self.assertEqual(st, 200, path)
            self.assertNotIn(b'name="om-more-api"', body, path)
            self.assertNotIn(b'/api/topbar/more', body, path)
        st, _, _ = await self.call('GET', '/api/topbar/more', cookie=cookie, csrf=csrf)
        self.assertEqual(st, 404)


@unittest.skipUnless(
    shutil.which('node') and test_browser_ui_s0.chromium_reason()[0] is not None,
    test_browser_ui_s0.chromium_reason()[1] or 'needs Node.js and Chromium',
)
class TopBarMoreChromiumTests(unittest.TestCase):
    def test_shared_more_menu_routes_viewer_a46_and_menu_state(self):
        modules_dir, _ = test_browser_ui_s0.chromium_reason()
        env = dict(os.environ, MODULES=str(modules_dir), OM_UI_V3_FIXTURE_MODE='test')
        # Run the same proof from its module directory with the configured fixture literals.
        driver = ROOT / 'tests/ui/topbar-more.mjs'
        proof = driver.read_text()
        self.assertEqual(proof.count("'/system/forge'"), 2)
        self.assertEqual(proof.count("account_label: 'j3w1'"), 1)
        self.assertEqual(proof.count("csrf, 'j3w1'"), 1)
        proof = proof.replace("'/system/forge'", json.dumps(SYSTEM_ROUTE))
        proof = proof.replace("'/home/j3w1/Downloads/om-browser'", json.dumps(str(om_core.HOME / 'Downloads/om-browser')))
        proof = proof.replace("account_label: 'j3w1'", f"account_label: {json.dumps(om_core.GITHUB_USER)}")
        proof = proof.replace("csrf, 'j3w1'", f"csrf, {json.dumps(om_core.OWNER)}")
        proc = subprocess.run(
            ['node', '--input-type=module', '-'], input=proof,
            cwd=driver.parent, env=env, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(report['ok'])
        scroll = report['a62OverflowScroll']['browser']
        self.assertGreater(scroll['scrollHeight'], scroll['clientHeight'], 'browser')
        self.assertGreater(scroll['endScrollTop'], 0, 'browser')
        self.assertEqual(scroll['reopenScrollTop'], 0, 'browser')
        self.assertEqual(report['a63Tooltips']['phone'], {
            'compact800Presenters': 0,
            'normal1280Presenters': 0,
        })
        self.assertEqual(report['a63Tooltips']['browser'], {
            'compact800Presenters': 1,
            'normal1280Presenters': 0,
        })
        self.assertEqual(report['moreMenuState'], {'deferredBadgeCount': 0, 'deferredApiCalls': 0})


if __name__ == '__main__':
    unittest.main()
