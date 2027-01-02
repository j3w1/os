"""System and Machine pages, on-request adapter and guarded Chromium proof (#791), mocked.

Proves:
- Fragment hygiene: system.html (`system-network`) and machine.html (`system-machine`) declare
  `data-om-bar-owner` (preventing any background top-bar polling timer) and have no inline styles,
  scripts, fixture switches or banned markup sinks.
- Adapter & backend hygiene (PoD#2): om-system.js registers both mounts via CESite.mount before
  DOMContentLoaded and uses CESite.nodes as its sole HTML sink. Machine storage and pressure
  readouts use the existing request. The adapter adds no timers, polling, SSE, separate history
  requests, link latency, swap, or collector code. system_view.py adds no background tasks.
- Pinned om-ui.js remains byte exact.
- Split guarded Chromium proofs (tests/ui/system.mjs):
  1. Separate System and Machine layout units (S1-S3, M1), I8/I11 and exact page counts across all 9 screens.
  2. 0.5 px alignment sweep (align-check.mjs) on System across all 9 screens.
  3. 0.5 px alignment sweep (align-check.mjs) on Machine across all 9 screens.
  6. First paint with delayed kit stylesheet on both routes.
  7. Behavior: PoD#1 R1 sources + R4 monitor_findings + left-out absences, R2 no-timer/on-request
     Refresh, R3 /home states, R5 Dashboard top bar / System tab / stale & failed-refresh working count /
     Close to /system, R6 held & failed first read, never-blank and < & " escaping once.
  8. Published certificate and reboot states, disk threshold display, and compact offline edge fit.
"""
import hashlib
import os
import subprocess
import unittest

import support  # noqa: F401
from support import ROOT
from test_browser_ui_layout import chromium_reason
from test_browser_ui_v3 import EXACT_PINS

_, CHROMIUM_SKIP = chromium_reason()

RENOVATION = ROOT / 'kit/browser/ui/pages/renovation'
STATIC = ROOT / 'kit/browser/ui/static'
SYSTEM_HTML = RENOVATION / 'system.html'
MACHINE_HTML = RENOVATION / 'machine.html'
ADAPTER_JS = STATIC / 'om-system.js'
OM_UI_JS = STATIC / 'om-ui.js'
SYSTEM_VIEW_PY = ROOT / 'kit/lib/om_browser_ui/system_view.py'
PROOF_MJS = ROOT / 'tests/ui/system.mjs'

BANNED_SINKS = (
    'innerHTML',
    'outerHTML',
    'insertAdjacentHTML',
    'createContextualFragment',
    'DOMParser',
    'document.write',
)
SAMPLE_ONLY_CEUI = ('latSample', 'latNext', 'LAT_STREAM')


class SystemAdapterSourceTests(unittest.TestCase):
    def test_fragments_declare_unique_mounts_bar_owner_and_no_inline_style_or_script(self):
        for path, mount_name in ((SYSTEM_HTML, 'system-network'), (MACHINE_HTML, 'system-machine')):
            text = path.read_text(encoding='utf-8')
            self.assertRegex(mount_name, r'^[a-z][a-z0-9-]{0,63}$')
            self.assertIn(f'data-om-mount="{mount_name}"', text)
            self.assertIn('data-om-bar-owner', text)
            self.assertIn('data-sys-shell', text)
            self.assertIn('aria-busy="true"', text)
            self.assertNotRegex(text, r'<style\b', path.name)
            self.assertNotRegex(text, r'\sstyle=', path.name)
            self.assertNotRegex(text, r'<script\b', path.name)
            self.assertNotRegex(text, r'fixture|OM_UI_V3', path.name)
            for api in BANNED_SINKS:
                self.assertNotIn(api, text, f'{path.name} uses banned sink {api}')

    def test_adapter_renders_machine_readouts_on_request_without_collectors(self):
        text = ADAPTER_JS.read_text(encoding='utf-8')
        for api in BANNED_SINKS:
            self.assertNotIn(api, text, f'om-system.js must not reference banned sink {api}')
        self.assertIn("S.mount('system-network'", text)
        self.assertIn("S.mount('system-machine'", text)
        self.assertIn('S.nodes(', text)
        self.assertIn("'X-OM-CSRF'", text)
        self.assertIn("'/api/system'", text)
        self.assertIn('data-sys-refresh', text)
        self.assertIn('data-disk-forecast', text)
        self.assertIn('data-space-scan', text)
        self.assertIn('data-biggest-files', text)
        self.assertIn('data-mem-box', text)
        self.assertIn('Memory by service', text)
        self.assertIn('Memory by tool', text)
        self.assertIn('summed RSS', text)
        machine = text.split('const renderMachine = async el => {', 1)[1]
        self.assertIn('el.replaceChildren(nodes(html));', machine)
        self.assertIn('C.utbStatusTips(el);', machine)
        self.assertNotIn('C.wbTabs(', text, 'adapter must not render demo tab counts via C.wbTabs')
        self.assertNotIn('role="img" aria-label="Network topology', text, 'interactive topology SVG must not use role="img"')
        self.assertIn("'/api/om/comms/stream?scope=links'", text)
        self.assertIn('latency_snapshot', text)
        for forbidden in (
            'setInterval', 'setTimeout', '?view=live', '?view=history',
            'lat-sheet', 'latPath', 'One sampler measures every link',
            'live · 5 s',
            'evidence/', 'worth a look',
            'TLS 64', '64 days', 'behind', 'data-more-toggle', 'edgeDiffers',
        ):
            self.assertNotIn(forbidden, text, f'om-system.js must not contain left-out/collector token {forbidden!r}')
        self.assertNotRegex(text, r'\bkitOn\b|\blightbox\b', 'adapter must not activate kitOn or lightbox')
        self.assertNotRegex(text, r'fixture|OM_UI_V3', 'production adapter must not reference fixture switches')
        self.assertNotRegex(text, r'\bswap\b', 'D28: no swap anywhere')
        for sample_name in SAMPLE_ONLY_CEUI:
            self.assertNotIn(sample_name, text, f'adapter must not call deck sample helper {sample_name}')

    def test_dashboard_links_system_tab_after_usage_with_workboard_count_and_keeps_shared_more(self):
        dash_src = (STATIC / 'om-dashboard.js').read_text(encoding='utf-8')
        self.assertIn("patchWorkTabsInPlace(element, 'work', tabs)", dash_src)
        self.assertIn('C.wbTabs(active,', (STATIC / 'om-site.js').read_text(encoding='utf-8'))
        self.assertNotIn("bar.querySelector('.utb-more')", dash_src)

    def test_backend_system_view_adds_no_thread_timer_background_task_or_collector(self):
        text = SYSTEM_VIEW_PY.read_text(encoding='utf-8')
        for forbidden in (
            'threading', 'to_thread', 'create_task', 'ensure_future', 'call_later',
            'link_sampler', 'machine_care', 'slow_inputs', 'fleet.json', 'links.json',
            'sudo', 'ssh', 'SwapTotal', 'SwapFree', 'edge_behind',
        ):
            self.assertNotIn(forbidden, text, f'system_view.py must not reference {forbidden!r}')

    def test_pinned_om_ui_js_is_byte_exact(self):
        source = OM_UI_JS.read_bytes()
        self.assertRegex(source, rb'window\.CEUI\s*=\s*\{[^}]*\bdeployment\b')
        digest = hashlib.sha256(source).hexdigest()
        self.assertEqual(digest, EXACT_PINS[OM_UI_JS.relative_to(ROOT).as_posix()])

    def test_proof_uses_served_assets_and_never_reads_evidence(self):
        proof_src = PROOF_MJS.read_text(encoding='utf-8')
        self.assertNotIn('analysts/dev-renovation', proof_src)
        self.assertNotIn('evidence/os', proof_src)
        self.assertNotIn('v3.2.2.html', proof_src)
        self.assertIn('assets = server.Assets()', proof_src)
        self.assertIn('assets.page(name,', proof_src)
        self.assertNotIn('FALLBACK_OM_SITE_JS', proof_src)
        self.assertNotIn('buildSpecimenHtml', proof_src)
        self.assertNotIn('/specimen/', proof_src)


@unittest.skipIf(CHROMIUM_SKIP is not None, CHROMIUM_SKIP or '')
class SystemChromiumProofTests(unittest.TestCase):
    def _run_proof(self, subcommand: str) -> None:
        env = dict(os.environ)
        env['OM_UI_V3_FIXTURE_MODE'] = 'test'
        proc = subprocess.run(
            ['node', str(PROOF_MJS), subcommand],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f'system.mjs {subcommand} failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}',
        )

    def test_layout_i8_i11_and_page_counts_at_all_nine_screens(self):
        self._run_proof('layout-system')

    def test_machine_layout_i8_i11_and_page_counts_at_all_nine_screens(self):
        self._run_proof('layout-machine')

    def test_alignment_sweep_system_all_nine_screens(self):
        self._run_proof('align-system')

    def test_alignment_sweep_machine_all_nine_screens(self):
        self._run_proof('align-machine')


    def test_behavior_r1_r2_r3_r4_r5_r6_never_blank_and_escaping(self):
        self._run_proof('behavior')

    def test_published_certificate_and_reboot_boot_marks_and_narrow_offline_node(self):
        self._run_proof('readings')

    def test_both_routes_block_first_paint_until_the_kit_sheet_is_ready(self):
        self._run_proof('first-paint')

    def test_topology_private_viewer_gateway_variants_and_reading_ages(self):
        self._run_proof('topology')


if __name__ == '__main__':
    unittest.main()
