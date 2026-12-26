"""Usage page on the renovation template (renovation slice U, #786), mocked.

Replaces the deleted legacy om-usage.js tests in tests/test_om_ui.py:
- test_antigravity_mark_and_two_pool_usage -> UsageChromiumTests.test_usage_behavior_pools_escaping_and_refresh
- test_usage_rejects_stale_unavailable_live_expired_and_exhausted_session_as_current -> UsageChromiumTests.test_usage_intervals_and_preserved_legacy_cases
- test_usage_renders_native_agy_usage_source_windows_disabled_bucket_and_stale -> UsageChromiumTests.test_usage_intervals_and_preserved_legacy_cases
- test_usage_renders_active_pool_hold_reason_and_until_and_drops_expired_hold -> UsageChromiumTests.test_usage_intervals_and_preserved_legacy_cases
- test_usage_tab_renders_normalized_orca_quota_history_unavailable_and_no_api_prices -> UsageChromiumTests.test_usage_intervals_and_preserved_legacy_cases
- test_usage_chart_draws_real_history_bars_zero_ticks_and_gaps_at_desktop_and_phone_widths -> UsageChromiumTests.test_usage_fluid_widths_at_1440_and_411 + UsageChromiumTests.test_usage_intervals_and_preserved_legacy_cases
- test_usage_chart_chrome_uses_direct_theme_roles_and_keeps_provider_hues -> UsageSourceTests.test_provider_identity_and_no_banned_sinks + UsageChromiumTests.test_usage_behavior_pools_escaping_and_refresh
"""
import subprocess
import unittest

import support  # noqa: F401
from support import ROOT
import test_browser_ui as tbu
from ce_browser_ui import server
from test_browser_ui_layout import chromium_reason

STATIC = ROOT / 'kit/browser/ui/static'
RENOVATION = ROOT / 'kit/browser/ui/pages/renovation'
BANNED_SINKS = ('innerHTML', 'outerHTML', 'insertAdjacentHTML', 'createContextualFragment', 'DOMParser', 'document.write')


class UsageSourceTests(unittest.TestCase):
    def test_legacy_usage_module_redirects_and_shim_branches_are_retired(self):
        self.assertFalse((STATIC / 'om-usage.js').exists(), 'om-usage.js must be deleted')
        self.assertNotIn('usage', server.WORKBOARD_SECTIONS)
        self.assertNotIn('/usage', server.MAIN_ROUTES)
        self.assertNotIn('/work/usage', server.MAIN_LEGACY_REDIRECTS)
        self.assertNotIn('/om/usage', server.MAIN_LEGACY_REDIRECTS)
        self.assertEqual(server.RENOVATION_ROUTES.get('/usage'), 'renovation/usage.html')
        for gone in ('om-shim.js', 'om.js', 'om.css'):
            self.assertFalse((STATIC / gone).exists(), f'{gone} must be deleted')
        self.assertFalse((ROOT / 'kit/browser/ui/om-generated.json').exists(), 'om-generated.json must be deleted')

    def test_provider_identity_and_no_banned_sinks(self):
        adapter = (STATIC / 'ce-usage.js').read_text()
        fragment = (RENOVATION / 'usage.html').read_text()
        for name, text in (('ce-usage.js', adapter), ('usage.html', fragment)):
            for api in BANNED_SINKS:
                self.assertEqual(text.count(api), 0, f'{name} uses banned sink {api}')
        self.assertNotRegex(adapter, r'\bC\.esc\(')
        self.assertNotRegex(fragment, r'<style\b|\sstyle=')
        # v3.2.8 D97: the daily chart is the deck's usage chart (unit switch, cache row, folded numbers), drawn
        # with DOM nodes; it reads only #865's published fields.
        self.assertNotIn('C.barChart(', adapter)
        for marker in ("'fchart uch-chart'", "dataset.usageUnit", "'uch-cache'", "'disc uch-nums'", "'disc api-prov'",
                       "'wt-cost-list'", "'g-now'", 'output_tokens_15m', 'cache_hit_ratio', 'worktree_summary'):
            self.assertIn(marker, adapter)
        self.assertIn('const site = window.CESite;', adapter)
        self.assertIn("site.mount('usage', mount);", adapter)
        self.assertIn('site.nodes(', adapter)

    def test_old_workboard_usage_tab_uses_native_link_and_no_legacy_import(self):
        self.assertFalse((STATIC / 'om-shim.js').exists())
        pages = (STATIC / 'ce-work-pages.js').read_text()
        self.assertIn("usage: 'usage'", (STATIC / 'ce-site.js').read_text())
        self.assertNotIn("import('./om-usage.js')", pages)

    def test_usage_997_source_invariants(self):
        css = (STATIC / 'ce-usage.css').read_text()
        self.assertNotIn('.uch-chart .fbar-val { display: none; }', css)
        self.assertIn('.uch-chart:not([data-usage-active="pct"]) .fbar-val { display: none; }', css)
        adapter = (STATIC / 'ce-usage.js').read_text()
        self.assertIn("const SEAT_ORDER = ['analysts', 'leads', 'director'];", adapter)
        self.assertIn("fcDraw: fc === null ? null : (s.unit === 'pct' ? Math.round(fc) : fc)", adapter)


class UsageRouteTests(tbu.Harness):
    async def test_usage_route_serves_renovation_template_and_script(self):
        status, headers, body = await self.call('GET', '/usage')
        self.assertEqual(status, 200)
        self.assertEqual(headers['content-type'], ['text/html; charset=utf-8'])
        self.assertIn(b'data-ce-mount="usage"', body)
        self.assertIn(b'app/ce-font.css', body)
        self.assertIn(b'app/ce-ui.css', body)
        self.assertIn(b'app/ce-usage.css', body)
        self.assertIn(b'app/ce-ui.js', body)
        self.assertIn(b'app/ce-usage.js', body)
        self.assertNotIn(b'app/om.css', body)
        self.assertNotIn(b'app/om-usage.js', body)

    async def test_usage_route_enforces_http_session_contract_and_retires_legacy_redirects(self):
        cookie, csrf = await self.session()
        status, headers, body = await self.call('GET', '/usage', cookie=cookie)
        self.assertEqual(status, 200)
        self.assertNotIn('set-cookie', headers)
        self.assertIn(f'content="{csrf}"'.encode(), body)
        self.assertNotIn(b'<style', body)
        self.assertIn("script-src 'self';", headers['content-security-policy'][0])
        image = (('Sec-Fetch-Site', 'cross-site'), ('Sec-Fetch-Dest', 'image'))
        self.assertEqual((await self.call('GET', '/usage', headers=image))[0], 403)
        self.assertEqual((await self.call('GET', '/usage', login=None))[0], 403)
        self.assertEqual((await self.call('GET', '/usage', host='other.example.com'))[0], 403)
        self.assertEqual((await self.call('POST', '/usage', cookie=cookie))[0], 405)
        for retired in ('/work/usage', '/om/usage'):
            with self.subTest(path=retired):
                r_status, r_headers, r_body = await self.call('GET', retired, cookie=cookie)
                self.assertEqual(r_status, 404)
                self.assertIn(f'<code class="notfound-path">{retired}</code>'.encode(), r_body)
                self.assertNotIn('location', r_headers)
                self.assertNotIn('set-cookie', r_headers)


def _run_usage_mjs(*args):
    proc = subprocess.run(
        ['node', str(ROOT / 'tests/ui/usage.mjs'), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=90,
    )
    if proc.returncode != 0:
        raise AssertionError(f'usage.mjs {" ".join(args)} failed (exit {proc.returncode}):\n{proc.stdout}\n{proc.stderr}')


@unittest.skipUnless(chromium_reason()[0] is not None, chromium_reason()[1] or '')
class UsageChromiumTests(unittest.TestCase):
    def test_usage_behavior_pools_escaping_and_refresh(self):
        _run_usage_mjs('behavior')

    def test_usage_intervals_and_preserved_legacy_cases(self):
        _run_usage_mjs('cases')

    def test_usage_fluid_widths_at_1440_and_411(self):
        _run_usage_mjs('widths')

    def test_usage_responsive_pricing_and_daily_labels(self):
        _run_usage_mjs('responsive-pricing')

    def test_usage_slow_first_paint(self):
        _run_usage_mjs('slow-paint')

    def test_usage_desktop_screens_layout_and_face(self):
        _run_usage_mjs('screens', 'desk')

    def test_usage_touch_screens_layout_and_face(self):
        _run_usage_mjs('screens', 'touch')

    def test_usage_full_navigation_from_legacy_workboard(self):
        _run_usage_mjs('nav')

    def test_usage_d97_switch_cache_speed_models_and_worktrees(self):
        _run_usage_mjs('d97')

    def test_usage_summary_390x844(self):
        _run_usage_mjs('summary', '390x844')

    def test_usage_summary_411x793(self):
        _run_usage_mjs('summary', '411x793')

    def test_usage_summary_750x665(self):
        _run_usage_mjs('summary', '750x665')

    def test_usage_summary_1440x900(self):
        _run_usage_mjs('summary', '1440x900')

    def test_usage_absent_state(self):
        _run_usage_mjs('absent-state')


if __name__ == '__main__':
    unittest.main()
