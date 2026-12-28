"""Pinned UI assets, checkers, fixtures, and offline harness proofs.

- R1 / L1: the site assets, fixtures, and carried checkers in tests/ui/ match their pinned
  hashes. om-font.css differs from v3.2.3-font.css solely in its served font url() path.
- R3: repo-native runner tests/ui/run-checkers.mjs runs the carried layout, alignment, and escape
  checkers offline against loopback servers using OM Browser's Playwright modules and system Chromium,
  with event waits and full L3 transport/redirect/WebSocket/worker guards:
  - the layout rules (controls do not grow or move on touch, oversized tap areas,
    D19 skipping .lrow, removed D83 names incl. g-behind/sg-behind/.hist staying removed, banned sink words
    staying absent, R1 side-by-side centre line and button-beside-field height, I11 drawn sizes,
    static C30 absence-only mark rules, rule 11 unknown seat state with ? mark
    and "state not reported" / "state not recognised" / "last read", C20 kit hardening, escape check on
    served bytes through CESite.nodes with sinkCalls > 0) pass and reject injected regressions;
  - layout, alignment, and escape checks pass on the real S0 template route (/s0/cells);
  - the Agent Map fits its height budget and shows every zone and waiting agent at 9 screens and 5 fleets.
- Fixture switch: `?fixture=v3.2.1` (existing protocol token serving v3.2.3 fixtures.json, no v3.1.2
  compatibility shim) feeds fixtures.json and freezes the clock at 16:18 only under explicit trusted
  environment mode (test or dev-preview), and is refused elsewhere regardless of headers.
"""
import hashlib
import json
import os
import pathlib
import re
import subprocess
import tempfile
import unittest

import support  # noqa: F401
from support import ROOT
from test_browser_ui_layout import CHROMIUM, chromium_reason

UI_STATIC = ROOT / 'kit/browser/ui/static'
UI_PAGES = ROOT / 'kit/browser/ui/pages'
UI_TESTS = ROOT / 'tests/ui'
FIXTURES = ROOT / 'tests/fixtures/ui-v3'
FRAMES = FIXTURES / 'frames'
KIT_EXPORTS = {'helpers': 101, 'engine': 45}

#: Site asset and fixture SHA-256 pins from the approved design contracts.
#: The live CSS and helpers include the ★98 overlay approved in #970.
EXACT_PINS = {
    'kit/browser/ui/static/om-ui.css':
        '5a7126b9110eb2a2cbd68231053473cafaeb6f40efb6c545e7e0ec0aa81167d1',
    'kit/browser/ui/static/om-ui.js':
        '84a9c95d0769b5b9b2001e1794525b07893d79e62d3d5e655bed013535e2079e',
    'kit/browser/ui/static/om-icons.svg':
        '24569ac47430e0601d639b868d9c02ee26f317fc615e4dd69ae6954be46d3346',
    'kit/browser/ui/static/om-agent-map.js':
        'f2cb8b360f60693307f363d59c59f1a041a5cfa94df1598fddcd6751c2a5e021',
    'kit/browser/ui/static/fonts/SourceCodeVF-Upright.ttf.woff2':
        'd95dc751b4d82141259f5c00c9838addaadd3b4eac30dd7db4a0da4921d77792',
    'tests/fixtures/ui-v3/fixtures.json':
        '918563338f066b12e0c8f6d9be26166bfe7352e5e669b40831b27675bc616621',
    'tests/fixtures/ui-v3/index.json':
        '7583bed59d2ebba6aed28b9a2ec948d763125a7871d44adc65162e76b524da38',
}

#: Exact hashes for the carried checker files under tests/ui/
#: (v3.2.4 layout-check.mjs; v3.2.6 align-check.mjs; v3.2.1 escape-check.mjs, escape-calls.json).
UPSTREAM_CHECKER_PINS = {
    'tests/ui/layout-check-v3.2.14.mjs':
        '63ca4bc8a50c902ce6b8a0d6c71b6328c99c906285a7796e1439947baa4f4bcc',
    'tests/ui/align-check-v3.2.14.mjs':
        'fe58221f84eed527731e1dbbb7ac6ca65adea2a471c0ad92e0eaf2a564c2dacc',
    'tests/ui/escape-check-v3.2.14.mjs':
        'dcd6b4b5b44b8558aedc00c558d859ddac10cd0d205dc95394b68057d655b183',
    'tests/ui/layout-check.mjs':
        'd1fa6c13703da16b7465651fe4cfb0c8721e0dc6a40505b5933019284ee4dcd2',
    'tests/ui/align-check.mjs':
        'd0ae007829f198ed8aa59e8ce06b0cfc9eb098db7fe002d5a47e332c4f2ad615',
    'tests/ui/escape-check.mjs':
        'f374f6f83500f511c5393429e91c1779d19ff2e1af2bab7130b1b8a547dad21e',
    'tests/ui/escape-calls.json':
        'cf044515f97b1320ab301fb8c909a4b7ce25cae72bb97af641d1dc87c78b91e9',
}

#: #1340: align-check.mjs forces each state on all controls together; undoing exactly this gives the carried file.
ALIGN_CHECK_PATH = 'tests/ui/align-check.mjs'
ALIGN_CHECK_UPSTREAM_SHA256 = 'a243b51390e5ca9325aff8553d5a5b98030299f3196fe70466e6cda9f99702d4'
ALIGN_CHECK_REPO_HEADER = '// OS #1340: differs from the carried file only by this line and the two lines that force a state on all controls together and end running transitions before measuring.\n'
ALIGN_CHECK_UPSTREAM_LOOP = (
    "    for (const nodeId of nodeIds) await kc.send('CSS.forcePseudoState', { nodeId, forcedPseudoClasses: st });\n")
ALIGN_CHECK_REPO_LOOP = (
    "    await Promise.all(nodeIds.map(nodeId => kc.send('CSS.forcePseudoState', { nodeId, forcedPseudoClasses: st })));\n"
    '    await kp.evaluate(() => { for (const a of document.getAnimations()) if (a instanceof CSSTransition) a.finish(); });\n')

#: Repo-native JS modules executed inside the repository test harness.
REPO_RUNNER_SCRIPTS = ('harness.mjs', 'run-checkers.mjs', 's0.mjs')

#: L1 exception: om-font.css may change only its url() from upstream v3.2.1-font.css.
FONT_CSS_PATH = 'kit/browser/ui/static/om-font.css'
FONT_CSS_UPSTREAM_SHA256 = '97f3ea358183fb40e7801acf9cd4bc6a4e9770b6b326b1611f4bdf7bb9d37949'
FONT_CSS_REPO_SHA256 = '0a2e9258f0c48a3d1fdf0cc4ff6fa5e0cd186087cc1917dfd540181cf5e92efd'
FONT_CSS_UPSTREAM_URL = b'url("SourceCodeVF-Upright.ttf.woff2")'
FONT_CSS_REPO_URL = b'url("fonts/SourceCodeVF-Upright.ttf.woff2")'

EXPECTED_PAGES = (
    'agent', 'agents', 'browser', 'files', 'machine', 'passwords', 'phone',
    'previews', 'releases', 'step', 'steps', 'system', 'task', 'usage', 'work',
)
EXPECTED_STATES = (
    'state-browser-takeover', 'state-browser-takeover-quickfill', 'state-passwords-removal-gate',
)


def sha256_file(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class PinnedDesignAssetsTests(unittest.TestCase):
    """R1, L1, PoD#1: pinned design assets, fixtures, and upstream checkers match their exact hashes."""

    def test_exact_pinned_assets_and_fixtures_match_hashes(self):
        for rel, expected in EXACT_PINS.items():
            with self.subTest(path=rel):
                path = ROOT / rel
                self.assertTrue(path.is_file(), f'missing pinned file: {rel}')
                self.assertEqual(sha256_file(path), expected)

    def test_latency_labels_escape_configured_workstation_names(self):
        script = r'''
import assert from 'node:assert/strict';

const name = 'Desk & "Lab"';
globalThis.window = {};
globalThis.document = {
    querySelector: () => ({ content: JSON.stringify({ workstations: [name] }) }),
};
await import('./kit/browser/ui/static/om-ui.js');
const { latChip, latMeter, latStrip } = window.CEUI;
for (const render of [latChip, latMeter, latStrip]) {
    const markup = render({ link: name });
    assert.ok(markup.includes('Desk &amp; &quot;Lab&quot;'));
    assert.ok(!markup.includes(name));
}
'''
        result = subprocess.run(['node', '--input-type=module', '-'], input=script,
                                cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_om_font_css_keeps_narrow_l1_url_exception_only(self):
        raw = (ROOT / FONT_CSS_PATH).read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), FONT_CSS_REPO_SHA256)
        self.assertEqual(raw.count(FONT_CSS_REPO_URL), 1)
        reverted = raw.replace(FONT_CSS_REPO_URL, FONT_CSS_UPSTREAM_URL, 1)
        self.assertEqual(hashlib.sha256(reverted).hexdigest(), FONT_CSS_UPSTREAM_SHA256)
        text = raw.decode('utf-8')
        self.assertIn('font-family: "CE Source Code Pro"', text)
        self.assertNotIn('unicode-range', text)
        self.assertTrue((UI_STATIC / 'fonts/SourceCodeVF-Upright.ttf.woff2').is_file())

    def test_align_check_differs_from_the_carried_file_only_in_forcing_states_together(self):
        text = (ROOT / ALIGN_CHECK_PATH).read_text()
        self.assertTrue(text.startswith(ALIGN_CHECK_REPO_HEADER))
        self.assertEqual(text.count(ALIGN_CHECK_REPO_LOOP), 1)
        carried = text.removeprefix(ALIGN_CHECK_REPO_HEADER).replace(ALIGN_CHECK_REPO_LOOP, ALIGN_CHECK_UPSTREAM_LOOP)
        self.assertEqual(hashlib.sha256(carried.encode()).hexdigest(), ALIGN_CHECK_UPSTREAM_SHA256)

    def test_carried_checkers_match_pins_and_repo_runners_stay_hygienic(self):
        for rel, expected_sha in UPSTREAM_CHECKER_PINS.items():
            with self.subTest(path=rel):
                path = ROOT / rel
                self.assertTrue(path.is_file(), rel)
                self.assertEqual(sha256_file(path), expected_sha)
        for name in REPO_RUNNER_SCRIPTS:
            text = (UI_TESTS / name).read_text()
            with self.subTest(hygiene=name):
                self.assertNotRegex(text, r'''(?:~|/home/[^/]+|\$HOME|\$\{(?:process\.env\.HOME|homedir\(\))\})/dev/|(?:homedir\(\)|process\.env\.HOME)\s*,\s*['"]dev(?:/|['"]\s*,)''')
                self.assertNotIn('/usr/bin/chromium', text)
                self.assertNotIn('~/evidence', text)
        self.assertIn('kit/browser/ui/static/om-agent-map.js', EXACT_PINS)

    def test_no_existing_site_page_loads_v3_assets_yet(self):
        references = ('v3.2.3-pages.js', 'v3.2.4-pages.js', 'v3.2.5-pages.js', 'v3.2.4.html', 'v3.2.6.html',
                      'v3.2.6.1-pages.js', 'v3.2.6.1.html', 'v3.2.8-pages.js', 'v3.2.8.html',
                      'v3.2.10-pages.js', 'v3.2.10.html', 'v3.2.11-pages.js', 'v3.2.11.html',
                      'v3.2.14-pages.js', 'v3.2.14.html')
        for page in sorted(UI_PAGES.glob('*.html')):
            text = page.read_text()
            for asset in ('om-ui.css', 'om-font.css', 'om-ui.js', 'om-icons.svg', 'om-agent-map.js', *references):
                self.assertNotIn(asset, text, f'{page.name} must not load {asset}')
        for page in sorted((UI_PAGES / 'renovation').glob('*.html')):
            text = page.read_text()
            for asset in references:
                self.assertNotIn(asset, text, f'{page.name} must never load reference {asset}')
        site_js = (UI_STATIC / 'om-site.js').read_text()
        self.assertIn('C.useSink(nodes);', site_js)
        self.assertLess(site_js.index('C.useSink(nodes);'), site_js.index('C.kitOn(root);'))


class FixtureSwitchGateTests(unittest.TestCase):
    """Exact `?fixture=v3.2.1` requires trusted test/dev-preview env AND exact query on every fixture route (no v3.1.2 shim)."""

    def test_fixture_switch_refused_outside_trusted_env_even_with_spoofed_headers(self):
        script = r"""
import { startHarnessServer, resolveFixtureSwitch, requireFixtureOptIn } from './tests/ui/harness.mjs';

const results = {};
const spoofed = {
  'Host': 'dev-preview.local',
  'X-Forwarded-Host': 'preview.dev.example.com',
  'X-OM-Preview': '1',
  'X-Fixture': 'v3.2.1',
};
const endpoints = [
  ['api', '/api/fixture'],
  ['clock', '/harness/clock'],
  ['kit', '/harness/kit'],
  ['agentMap', '/harness/agent-map'],
];

// 1. Default / untrusted / production-like env must refuse ALL fixture endpoints,
//    both WITH ?fixture=v3.2.1 + spoofed headers AND WITHOUT a query.
for (const [label, mode] of [['unset', undefined], ['empty', ''], ['production', 'production'], ['preview', 'preview']]) {
  const env = { ...process.env };
  if (mode === undefined) delete env.OM_UI_V3_FIXTURE_MODE;
  else env.OM_UI_V3_FIXTURE_MODE = mode;
  const srv = await startHarnessServer({ env });
  try {
    const withQuery = {};
    const noQuery = {};
    for (const [k, p] of endpoints) {
      withQuery[k] = (await fetch(srv.baseUrl + p + '?fixture=v3.2.1', { headers: spoofed })).status;
      noQuery[k] = (await fetch(srv.baseUrl + p, { headers: spoofed })).status;
    }
    results['refused_' + label] = {
      withQuery,
      noQuery,
      gate: resolveFixtureSwitch('/?fixture=v3.2.1', env).allowed,
      optInNoQuery: requireFixtureOptIn('/harness/kit', env).allowed,
    };
  } finally {
    await srv.close();
  }
}

// 2. Trusted env ('test' and 'dev-preview') allows exact ?fixture=v3.2.1 on every fixture route,
//    rejects missing query, legacy v3.1.2 (no compatibility shim), wrong version, and duplicate query,
//    and serves only regular static files.
for (const mode of ['test', 'dev-preview']) {
  const env = { ...process.env, OM_UI_V3_FIXTURE_MODE: mode };
  const srv = await startHarnessServer({ env });
  try {
    const ok = {};
    const missing = {};
    const legacy = {};
    const wrong = {};
    const dup = {};
    for (const [k, p] of endpoints) {
      ok[k] = (await fetch(srv.baseUrl + p + '?fixture=v3.2.1')).status;
      missing[k] = (await fetch(srv.baseUrl + p)).status;
      legacy[k] = (await fetch(srv.baseUrl + p + '?fixture=v3.1.2')).status;
      wrong[k] = (await fetch(srv.baseUrl + p + '?fixture=v9.9.9')).status;
      dup[k] = (await fetch(srv.baseUrl + p + '?fixture=v3.2.1&fixture=v3.2.1')).status;
    }
    const rOk = await fetch(srv.baseUrl + '/api/fixture?fixture=v3.2.1');
    const body = await rOk.json();
    const rStaticDir = await fetch(srv.baseUrl + '/static/fonts');
    const rStaticRoot = await fetch(srv.baseUrl + '/static/');
    const rStaticFile = await fetch(srv.baseUrl + '/static/om-font.css');
    results['allowed_' + mode] = {
      ok,
      missing,
      legacy,
      wrong,
      dup,
      version: body.version,
      mode: body.mode,
      clock: body.clock?.display,
      tz: body.clock?.timezone,
      hasAgents: Boolean(body.fixtures?.agents?.['17']),
      hasNeedsYou: Boolean(body.fixtures?.needsYou),
      staticDirStatus: rStaticDir.status,
      staticRootStatus: rStaticRoot.status,
      staticFileStatus: rStaticFile.status,
    };
  } finally {
    await srv.close();
  }
}

console.log(JSON.stringify(results));
"""
        proc = subprocess.run(
            ['node', '--input-type=module', '-'],
            input=script,
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        keys = ('api', 'clock', 'kit', 'agentMap')
        expected_403 = dict.fromkeys(keys, 403)
        expected_200 = dict.fromkeys(keys, 200)
        expected_400 = dict.fromkeys(keys, 400)
        for label in ('unset', 'empty', 'production', 'preview'):
            got = data['refused_' + label]
            self.assertEqual(got['withQuery'], expected_403, label)
            self.assertEqual(got['noQuery'], expected_403, label)
            self.assertFalse(got['gate'], label)
            self.assertFalse(got['optInNoQuery'], label)
        for mode in ('test', 'dev-preview'):
            got = data['allowed_' + mode]
            self.assertEqual(got['ok'], expected_200, mode)
            self.assertEqual(got['missing'], expected_400, mode)
            self.assertEqual(got['legacy'], expected_400, f'{mode}: v3.1.2 compatibility shim must not exist')
            self.assertEqual(got['wrong'], expected_400, mode)
            self.assertEqual(got['dup'], expected_400, mode)
            self.assertEqual(got['version'], 'v3.2.1', mode)
            self.assertEqual(got['mode'], mode)
            self.assertEqual(got['clock'], '16:18', mode)
            self.assertEqual(got['tz'], 'Asia/Shanghai', mode)
            self.assertTrue(got['hasAgents'], mode)
            self.assertTrue(got['hasNeedsYou'], mode)
            self.assertEqual(got['staticDirStatus'], 404, mode)
            self.assertEqual(got['staticRootStatus'], 404, mode)
            self.assertEqual(got['staticFileStatus'], 200, mode)


class CheckerGuardrailTests(unittest.TestCase):
    """L3 loopback-only refusal, deck-root resolution, and guarded context invariants (no Chromium needed)."""

    def test_url_modes_reject_non_loopback_origins_before_any_io(self):
        cases = [
            (['node', 'tests/ui/run-checkers.mjs', 'layout', '--url', 'http://example.com/harness/kit?fixture=v3.2.1'], 'loopback'),
            (['node', 'tests/ui/run-checkers.mjs', 'align', '--url', 'https://example.com/harness/kit?fixture=v3.2.1'], 'loopback'),
            (['node', 'tests/ui/run-checkers.mjs', 'layout', '--url', 'http://0.0.0.0:8080/harness/kit?fixture=v3.2.1'], 'loopback'),
        ]
        for cmd, needle in cases:
            with self.subTest(cmd=cmd[2]):
                proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=15)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(needle, (proc.stderr + proc.stdout).lower())


    def test_explicit_deck_mode_resolves_sidecars_from_deck_path_or_deck_root(self):
        with tempfile.TemporaryDirectory(prefix='om-ui-v3-deck-') as td:
            root = pathlib.Path(td)
            ver_dir = root / 'versions'
            ver_dir.mkdir()
            fake_deck = ver_dir / 'v3.2.1.html'
            fake_deck.write_text('<!DOCTYPE html><html></html>')
            proc = subprocess.run(
                ['node', 'tests/ui/run-checkers.mjs', 'layout', str(fake_deck)],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertNotEqual(proc.returncode, 0)
            combined = proc.stderr + proc.stdout
            self.assertIn(str(ver_dir / 'v1.0.html'), combined)
            self.assertNotIn('tests/ui/versions/v1.0.html', combined)

            alt_root = root / 'alt-root'
            alt_root.mkdir()
            proc_alt = subprocess.run(
                ['node', 'tests/ui/run-checkers.mjs', 'layout', str(fake_deck), '--deck-root', str(alt_root)],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertNotEqual(proc_alt.returncode, 0)
            combined_alt = proc_alt.stderr + proc_alt.stdout
            self.assertIn(str(alt_root / 'versions' / 'v1.0.html'), combined_alt)
            self.assertNotIn('tests/ui/versions/v1.0.html', combined_alt)

            # Modified prior deck fails exact SHA-256 verification (not just existence).
            (ver_dir / 'v1.0.html').write_text('tampered prior deck bytes')
            proc_tampered = subprocess.run(
                ['node', 'tests/ui/run-checkers.mjs', 'layout', str(fake_deck)],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertNotEqual(proc_tampered.returncode, 0)
            combined_tampered = (proc_tampered.stderr + proc_tampered.stdout).lower()
            self.assertIn('sha-256 mismatch', combined_tampered)
            self.assertIn(str(ver_dir / 'v1.0.html').lower(), combined_tampered)

    def test_runner_rejects_removed_flags_and_keeps_d83_hygiene(self):
        cases = [
            (['node', 'tests/ui/run-checkers.mjs', 'escape', '--version', 'v3.2.1'], 'unsupported --version'),
            (['node', 'tests/ui/run-checkers.mjs', 'escape', '--version=v3.2.1'], 'unsupported --version'),
        ]
        for cmd, needle in cases:
            with self.subTest(cmd=cmd[2:]):
                proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=15)
                self.assertEqual(proc.returncode, 2, proc.stderr + proc.stdout)
                self.assertIn(needle, (proc.stderr + proc.stdout).lower())
        runner_text = (UI_TESTS / 'run-checkers.mjs').read_text()
        self.assertNotIn("import assert from 'node:assert/strict'", runner_text)
        self.assertIsNone(re.search(r'^export\b', runner_text, re.M))
        for dead_field in (
            'd39FullRowChartPassed', 'd40ListsPassed', 'd47TypedPartsPassed',
            'item28ChecksPassed', 'queueFrames', 'healthFrames',
            'PAGE_KEYS_V321', 'pageKeys',
        ):
            self.assertNotIn(dead_field, runner_text)
        for rel, expected_sha in (
            ('v3.2.1-ui.css', 'c175136b519465755edbf84bc70c92fc72733e5b5aa9fea3fa36f77710d6b9e5'),
            ('v3.2.1-helpers.js', '100f51b5ee96b231b02f735d2c482c7555d907fb50e65bac20fd892b394e62cf'),
            ('v3.2.2-helpers.js', '57ffb52306b31c16c55d41a4889a5132c18edcc97417ed5e439c0ad8b83811f6'),
            ('v3.2.3-ui.css', 'aea2b8641319d61dbe70d49f42321211a02345e37123726b86728544e4dd6a84'),
            ('v3.2.3-helpers.js', '0a46b6c88016c7189986c2dd6501b0574ec2d54105e1c638651e962397e99e81'),
            ('v3.2.3-icons.svg', 'b3fd1a9c84a71e77d93bbc9b68efd2fb90ba1b1c0e5b523d16d50e8137894eea'),
            ('v3.2.3-agent-map.js', '903b33d878560c48526708b589d97b2233a99988bdff0ac28aa9f57a4246c91f'),
            ('v3.2.3-font.css', FONT_CSS_UPSTREAM_SHA256),
            ('SourceCodeVF-Upright.ttf.woff2', EXACT_PINS['kit/browser/ui/static/fonts/SourceCodeVF-Upright.ttf.woff2']),
        ):
            self.assertIn(expected_sha, runner_text, f'missing exact shared sidecar pin for {rel}')
        harness_text = (UI_TESTS / 'harness.mjs').read_text()
        self.assertNotIn('injectExtraCss', harness_text)
        self.assertNotIn('injectExtraHtml', harness_text)

    def test_all_repo_checker_runners_use_guarded_contexts_with_no_bare_new_page_calls(self):
        harness_text = (UI_TESTS / 'harness.mjs').read_text()
        self.assertIn('context.routeWebSocket', harness_text)
        self.assertNotIn('connectToServer', harness_text)
        for name in ('run-checkers.mjs', 's0.mjs'):
            text = (UI_TESTS / name).read_text()
            with self.subTest(runner=name):
                self.assertIsNone(re.search(r'\b(?:browser|b2|b3)\.newPage\s*\(', text))
                self.assertIsNone(re.search(r'\.newContext\s*\(', text))
        runner_text = (UI_TESTS / 'run-checkers.mjs').read_text()
        self.assertIn("from './align-check.mjs'", runner_text)
        self.assertIn("from './escape-check.mjs'", runner_text)
        self.assertIn('createGuardedContext', runner_text)


_NODE_SCENARIO_PRELUDE = r"""
import { execFile } from 'node:child_process';
import { cpSync, copyFileSync, existsSync, mkdirSync, readdirSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import {
  AGENT_MAP_CASES, assertInformativeTooltips, assertLoopbackUrl, assertSameLoopbackOrigin, attachPageDiagnostics, CARRIED_AGENT_MAP,
  chromiumExecutable, createGuardedContext, FIXTURES_DIR, loadPlaywright,
  startHarnessServer, STATIC_DIR, waitForPageReady,
} from './tests/ui/harness.mjs';
import { startServer as startS0Server } from './tests/ui/s0.mjs';

const run = (cmd, args, opts) => new Promise(res =>
  execFile(cmd, args, { maxBuffer: 10 * 1024 * 1024, ...opts }, (err, stdout, stderr) =>
    res({ code: err ? (err.code ?? 1) : 0, stdout, stderr }),
  ),
);

const tmpRoot = process.env.TMP_ROOT;
const env = {
  PATH: process.env.PATH || '/usr/bin',
  HOME: process.env.HOME,
  MODULES: process.env.MODULES,
  CHROMIUM: process.env.CHROMIUM,
  OM_UI_V3_FIXTURE_MODE: 'test',
};

const makeStaticCopy = (name, files) => {
  const dir = join(tmpRoot, name);
  mkdirSync(dir, { recursive: true });
  for (const file of files) {
    cpSync(join(STATIC_DIR, file), join(dir, file), { recursive: true });
  }
  return dir;
};

const writeLeakingHelpers = (dest) => {
  const orig = readFileSync(join(STATIC_DIR, 'om-ui.js'), 'utf8');
  const leaking = orig.replace(
    'const badge = (tone, label) => `<span class="badge p-${esc(tone)}">${sgPlain(tone)}<span>${esc(label)}</span></span>`;',
    'const badge = (tone, label) => `<span class="badge p-${esc(tone)}">${sgPlain(tone)}<span>${label}</span></span>`;',
  );
  if (leaking === orig) throw new Error('expected om-ui.js leak replacement to match');
  writeFileSync(dest, leaking);
  return dest;
};

const runLayoutWithServer = async (serverOpts) => {
  const srv = await startHarnessServer({ env, ...serverOpts });
  try {
    const res = await run('node', ['tests/ui/run-checkers.mjs', 'layout', '--url', srv.baseUrl + '/harness/kit?fixture=v3.2.1'], { env });
    return { code: res.code, stdout: res.stdout, stderr: res.stderr };
  } finally {
    await srv.close();
  }
};
"""

_DECK_GUARD_PROBE_JS = r"""
const srvOtherPort = await startHarnessServer({ env });
try {
  const { chromium } = loadPlaywright(env);
  const deckBrowser = await chromium.launch({ executablePath: chromiumExecutable(env) });
  try {
    const probeHttpUrl = srvOtherPort.baseUrl + '/deck-aux-http-probe';
    const probeWsUrl = 'ws://127.0.0.1:' + srvOtherPort.port + '/deck-aux-ws-probe';
    const workerWsUrl = 'ws://127.0.0.1:' + srvOtherPort.port + '/deck-worker-ws-probe';
    const workerSource = `const ws = new WebSocket(${JSON.stringify(workerWsUrl)});
      ws.onopen = () => postMessage('worker-ws-open');
      ws.onerror = () => postMessage('worker-ws-error');`;
    const probeHtml = `<!DOCTYPE html><html><body><script>
      window.__auxProbe = Promise.all([
        fetch(${JSON.stringify(probeHttpUrl)}).then(() => 'http-ok', () => 'http-blocked'),
        new Promise(res => {
          try {
            const ws = new WebSocket(${JSON.stringify(probeWsUrl)});
            ws.onopen = () => res('ws-open');
            ws.onclose = () => res('ws-closed');
            ws.onerror = () => res('ws-error');
          } catch { res('ws-throw'); }
        }),
        new Promise((resolve, reject) => {
          const source = URL.createObjectURL(new Blob(
            [${JSON.stringify(workerSource)}], { type: 'text/javascript' },
          ));
          const worker = new Worker(source);
          const finish = () => {
            worker.terminate();
            URL.revokeObjectURL(source);
          };
          worker.onmessage = event => { finish(); resolve(event.data); };
          worker.onerror = event => { finish(); reject(new Error(event.message)); };
        }),
      ]);
    </script></body></html>`;
    const deckProbeDir = join(tmpRoot, 'deck-probe');
    const deckProbeFile = join(deckProbeDir, 'aux-probe.html');
    mkdirSync(deckProbeDir, { recursive: true });
    writeFileSync(deckProbeFile, probeHtml);

    const fileViolations = [];
    const fileCtx = await createGuardedContext(
      deckBrowser,
      null,
      { viewport: { width: 1440, height: 900 }, colorScheme: 'dark', reducedMotion: 'reduce' },
      { onViolation: msg => fileViolations.push(msg) },
    );
    let fileResults;
    try {
      const fp = await fileCtx.newPage();
      await fp.goto(pathToFileURL(deckProbeFile).href, { waitUntil: 'load', timeout: 15000 });
      fileResults = await fp.evaluate(() => window.__auxProbe);
    } finally {
      await fileCtx.close();
    }

    const contentViolations = [];
    const contentCtx = await createGuardedContext(
      deckBrowser,
      null,
      { colorScheme: 'dark' },
      { onViolation: msg => contentViolations.push(msg) },
    );
    let contentResults;
    try {
      const cp = await contentCtx.newPage();
      await cp.setContent(probeHtml);
      contentResults = await cp.evaluate(() => window.__auxProbe);
    } finally {
      await contentCtx.close();
    }

    console.log(JSON.stringify({
      probeHttpUrl,
      probeWsUrl,
      fileResults,
      fileViolations,
      contentResults,
      contentViolations,
      otherServerRequests: srvOtherPort.requestCount,
      otherServerUpgrades: srvOtherPort.upgradeCount,
    }));
  } finally {
    await deckBrowser.close();
  }
} finally {
  await srvOtherPort.close();
}
"""


def _run_node_scenario(body: str) -> dict:
    """Run one independent offline Chromium UI v3.2.1 scenario inside the guarded 360-second ceiling."""
    modules_dir, reason = chromium_reason()
    assert modules_dir is not None, reason
    with tempfile.TemporaryDirectory(prefix='om-ui-v3-') as tmp_name:
        proc = subprocess.run(
            ['node', '--input-type=module', '-'],
            input=_NODE_SCENARIO_PRELUDE + '\n' + body,
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=360,
            env={
                'PATH': os.environ.get('PATH', '/usr/bin'),
                'HOME': tmp_name,
                'TMP_ROOT': tmp_name,
                'MODULES': str(modules_dir),
                'CHROMIUM': str(CHROMIUM),
            },
        )
        if proc.returncode != 0:
            raise AssertionError(proc.stderr[-3000:] or proc.stdout[-3000:])
        return json.loads(proc.stdout)


@unittest.skipUnless(chromium_reason()[0] is not None, chromium_reason()[1] or '')
class ChromiumV3CoreCheckerTests(unittest.TestCase):
    """R3, PoD#2, PoD#3: offline positive layout, alignment, escape, S0 template, and selector-coverage proofs."""

    def test_tooltip_check_uses_the_visible_label_and_each_tooltip_source(self):
        res = _run_node_scenario(r"""
const { chromium } = loadPlaywright(env);
const browser = await chromium.launch({ executablePath: chromiumExecutable(env) });
try {
  const context = await createGuardedContext(browser, null);
  const page = await context.newPage();
  await page.setContent(`
    <style>
      .utb-status { display: flex; width: 90px; }
      .utb-status > span, [data-mem-row] .mn { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
      [data-mem-row] .mn { display: block; width: 90px; }
    </style>
    <input hidden title="Hidden input">
    <button id="native" title="  SAVE   OTHER "><span>Save</span> <span>Other</span></button>
    <button id="custom" data-tip="SaveOther"><span>Save</span><span>Other</span></button>
    <button id="described" aria-describedby="tip">Password</button>
    <span id="tip" role="tooltip" hidden>PASSWORD</span>
    <div class="utb-status"><span id="status-clipped" data-tip="41% of the week used · resets Mon 09:00">41% of the week used · resets Mon 09:00</span></div>
    <div class="utb-status"><span id="status-fit" data-tip="Short">Short</span></div>
    <div class="mem-row" data-mem-row><span class="mn" id="service-clipped" data-tip="om-monitor-collector.service">om-monitor-collector.service</span></div>
    <div class="mem-row" data-mem-row><span class="mn" id="service-fit" data-tip="nginx">nginx</span></div>
    <button id="icon" title="Close" aria-label="Close"><span hidden>Close</span></button>
    <button id="different" title="Save changes">Save</button>
    <button id="hidden" hidden title="Hidden">Hidden</button>
  `);
  let error = '';
  try { await assertInformativeTooltips(page); } catch (err) { error = err.message; }
  await page.locator('#native, #custom, #described, #status-fit, #service-fit').evaluateAll(nodes => nodes.forEach(node => node.remove()));
  await assertInformativeTooltips(page);
  console.log(JSON.stringify({ error }));
} finally {
  await browser.close();
}
""")
        self.assertEqual(res['error'].splitlines()[1:], [
            '#native title repeats "save other"',
            '#custom data-tip repeats "saveother"',
            '#described aria-describedby repeats "password"',
            '#status-fit data-tip repeats "short"',
            '#service-fit data-tip repeats "nginx"',
        ])

    def test_layout_check_passes_offline_against_local_harness_server(self):
        res = _run_node_scenario(r"""
const lay = await runLayoutWithServer({});
console.log(JSON.stringify({
  code: lay.code,
  stderr: lay.stderr.slice(-1500),
  summary: lay.code === 0 ? JSON.parse(lay.stdout) : null,
}));
""")
        self.assertEqual(res['code'], 0, res['stderr'])
        summary = res['summary']
        self.assertEqual(summary['mode'], 'url')
        self.assertEqual(summary['unlistedHexes'], 0)
        self.assertGreaterEqual(summary['hexesAudited'], 69)
        self.assertGreaterEqual(summary['d32GroupsChecked'], 1)
        self.assertGreater(summary['v325']['k2']['frames'], 0)
        self.assertGreater(summary['v325']['k2']['controls'], 0)
        self.assertGreaterEqual(summary['lrowButtonsSkippedD19'], 2)
        self.assertGreaterEqual(summary['d45AlignedRowsChecked'], 1)
        self.assertGreaterEqual(summary['d12PairsChecked'], 1)
        for removed in ('pageKeys', 'd39FullRowChartPassed', 'd40ListsPassed', 'd47TypedPartsPassed', 'item28ChecksPassed'):
            self.assertNotIn(removed, summary)
        v3 = summary['v3']
        self.assertGreaterEqual(v3['frames'], 4)
        self.assertGreater(v3['elements'], 0)
        self.assertGreater(v3['texts'], 0)
        self.assertGreater(v3['controls'], 0)
        self.assertGreater(v3['touchTargets'], 0)
        self.assertGreaterEqual(v3['d49Bars'], 4)
        self.assertGreaterEqual(v3['d49Bodies'], 4)
        self.assertGreaterEqual(v3['maps'], 2)
        self.assertGreater(v3['mapNodes'], 0)
        self.assertEqual(summary['diagnostics'], {'pageErrors': 0, 'consoleErrors': 0, 'failedAssets': 0, 'originViolations': 0})
        self.assertEqual(summary['v31']['c8Thumb'], '#c81a1a')
        c19 = summary['v31']['c19']
        self.assertGreaterEqual(c19['reviewMarks'], 2)
        self.assertGreaterEqual(c19['inReviewWords'], 1)
        self.assertGreaterEqual(c19['reviewFills'], 2)
        self.assertGreaterEqual(c19['reviewTimelineFills'], 1)
        self.assertGreaterEqual(c19['reviewBarFills'], 1)
        self.assertGreaterEqual(c19['reviewMapNodes'], 1)
        self.assertEqual(summary['v31']['c20']['missing'], [])
        self.assertEqual(summary['v31']['c20']['hosts'], 7)
        self.assertGreaterEqual(summary['v31']['c20']['componentPartsChecked'], 20)
        self.assertEqual(summary['v31']['c25']['moved'], 0)
        c23 = summary['v31']['c23Font']
        self.assertEqual(c23['sha256'], EXACT_PINS['kit/browser/ui/static/fonts/SourceCodeVF-Upright.ttf.woff2'])
        for sample in ('button', 'tab', 'map node', 'field', 'top bar', 'log row'):
            self.assertIn('SourceCodeVF', c23['drawn'][sample], sample)
            self.assertNotIn('(device)', c23['drawn'][sample], sample)
        self.assertIsInstance(summary['v31']['c13Fit'], dict)
        self.assertEqual(len(summary['v31']['c13Fit']), 45)
        fit_checks = summary['v31']['c13FitChecks']
        self.assertEqual(fit_checks['cases'], 45)
        self.assertEqual(fit_checks['widthChecked'], 45)
        self.assertEqual(fit_checks['attnChecked'], 45)
        self.assertEqual(fit_checks['zonesChecked'], 45)
        self.assertEqual(fit_checks['textChecked'], 45)
        self.assertEqual(fit_checks['touchChecked'], 20)
        self.assertGreaterEqual(fit_checks['minTextPx'], 11.99)
        self.assertEqual(fit_checks['minTouchNodeH'], 28)
        self.assertGreaterEqual(summary['v31']['c30']['qhTogglesChecked'], 1)
        self.assertGreaterEqual(summary['v31']['c30']['healthMarksChecked'], 2)
        self.assertNotIn('queueFrames', summary['v31']['c30'])
        self.assertNotIn('healthFrames', summary['v31']['c30'])
        v321 = summary['v321']
        self.assertEqual(v321['exports'], KIT_EXPORTS, 'helpers include CEUI.deployment')
        self.assertGreaterEqual(v321['touchLinks'], 2)
        self.assertEqual(v321['oversizedTapAreas'], 0)
        self.assertGreaterEqual(v321['r1']['fieldButton'], 4)
        self.assertGreaterEqual(v321['i11']['codeRowTouchButtons'], 2)
        self.assertEqual(v321['escape']['engineSource'], 'served')
        self.assertGreaterEqual(v321['escape']['writeMarkup'], 40)
        self.assertGreaterEqual(v321['escape']['hostileCalls'], 1875)
        self.assertEqual(v321['escape']['leaks'], 0)
        self.assertGreater(v321['escape']['sinkCalls'], 0)
        self.assertEqual(v321['escape']['mapDraws'], 5)
        self.assertEqual(v321['escape']['mapFields'], 83 * 5)
        v323 = summary['v323']
        self.assertEqual(v323['sinkWords'], {'helpers': 0, 'engine': 0})
        self.assertGreaterEqual(v323['unknown']['nodes'], 1)
        self.assertTrue(v323['unknown']['legend'])
        self.assertEqual(v323['unknown']['words'], ['state not reported', 'state not recognised', 'last read', 'idle'])
        self.assertEqual(v323['c7']['calendars'], 2)
        self.assertEqual(v323['c7']['days'], 62)
        self.assertEqual(v323['c7']['hit'], 62)
        self.assertEqual(v323['c7']['popover'], ['K.1440: 31/31 days on top', 'K.411: 31/31 days on top'])

    def test_tall_touch_layout_keeps_the_top_bar_40_pixels_high(self):
        report = _run_node_scenario(r"""
const srv = await startS0Server({ env });
const { chromium } = loadPlaywright(env);
const browser = await chromium.launch({ executablePath: chromiumExecutable(env) });
const viewport = { width: 411, height: 793 };
try {
  const context = await createGuardedContext(browser, srv.baseUrl, {
    viewport, hasTouch: true, isMobile: true, deviceScaleFactor: 1,
    colorScheme: 'dark', reducedMotion: 'reduce',
  });
  const page = await context.newPage();
  await page.goto(srv.baseUrl + '/renovation/kit?fixture=v3.2.1');
  await waitForPageReady(page);
  const root = page.locator('[data-page-root]');
  const layout = await root.evaluate(element => {
    element.style.minHeight = '1200px';
    return { root: element.getBoundingClientRect().height, touch: element.hasAttribute('data-touch'),
      bar: element.querySelector('[data-topbar]').getBoundingClientRect().height };
  });
  console.log(JSON.stringify({ layout, viewport: page.viewportSize() }));
} finally {
  await browser.close();
  await srv.close();
}
""")
        self.assertEqual(report['layout'], {'root': 1200, 'touch': True, 'bar': 40})
        self.assertEqual(report['viewport'], {'width': 411, 'height': 793})

    def test_align_check_passes_offline_against_local_harness_server(self):
        res = _run_node_scenario(r"""
const srv = await startHarnessServer({ env });
try {
  const aln = await run('node', ['tests/ui/run-checkers.mjs', 'align', '--url', srv.baseUrl + '/harness/kit?fixture=v3.2.1'], { env });
  console.log(JSON.stringify({ code: aln.code, stdout: aln.stdout, stderr: aln.stderr.slice(-1500) }));
} finally {
  await srv.close();
}
""")
        self.assertEqual(res['code'], 0, res['stderr'])
        self.assertIn('alignment: no control is more than 0.5 px off its centre line', res['stdout'])

    def test_align_check_catches_a_control_that_moves_when_hovered_pressed_or_focused(self):
        # Each fault is animated: measured at its start it would look like no fault.
        res = _run_node_scenario(r"""
const staticDir = makeStaticCopy('moving-controls', readdirSync(STATIC_DIR));
writeFileSync(join(staticDir, 'om-ui.css'), readFileSync(join(STATIC_DIR, 'om-ui.css'), 'utf8') + `
.btn.pri, .btn.sm, .btn.ibtn { position: relative !important; left: 0; transition: left 5s !important; }
.btn.pri:hover { left: 3px; }
.btn.sm:active { left: 3px; }
.btn.ibtn:focus-visible { left: 3px; }
`);
const srv = await startHarnessServer({ env, staticDir });
try {
  const aln = await run('node', ['tests/ui/run-checkers.mjs', 'align', '--url', srv.baseUrl + '/harness/kit?fixture=v3.2.1'], { env });
  console.log(JSON.stringify({ code: aln.code, stdout: aln.stdout, stderr: aln.stderr.slice(-1500) }));
} finally {
  await srv.close();
}
""")
        self.assertEqual(res['code'], 1, res['stderr'])
        for name, state in (('btn pri', 'hover'), ('btn sm', 'hover+active'), ('btn ibtn', 'focus+focus-visible+focus-within')):
            with self.subTest(control=name, state=state):
                self.assertRegex(res['stdout'], rf'forced state: \d+:{name}: {re.escape(state)} moves [^\n]* by 3\.00, 0\.00 px')

    def test_escape_check_passes_on_v321_and_rejects_unescaped_helper(self):
        report = _run_node_scenario(r"""
const badHelpers = writeLeakingHelpers(join(tmpRoot, 'leaking-om-ui.js'));
const escOk = await run('node', ['tests/ui/run-checkers.mjs', 'escape'], { env });
const escBad = await run('node', ['tests/ui/run-checkers.mjs', 'escape', '--helpers', badHelpers], { env });
console.log(JSON.stringify({
  escapeCheck: { code: escOk.code, stderr: escOk.stderr.slice(-1500), result: escOk.stdout.trim() ? JSON.parse(escOk.stdout) : null },
  escapeLeakRejected: { code: escBad.code, stderr: escBad.stderr.slice(-1500), result: escBad.stdout.trim() ? JSON.parse(escBad.stdout) : null },
}));
""")
        ok = report['escapeCheck']
        self.assertEqual(ok['code'], 0, ok['stderr'])
        body = ok['result']
        self.assertEqual(body['markup'], 40)
        self.assertEqual(body['calls'], 1875)
        self.assertEqual(body['leaks'], 0)
        self.assertGreater(body['sinkCalls'], 0)
        self.assertEqual(body['map'], {'fields': 83 * 5, 'draws': 5})
        self.assertEqual(body['faults'], [])

        bad = report['escapeLeakRejected']
        self.assertEqual(bad['code'], 1, bad['stderr'])
        self.assertGreater(bad['result']['leaks'], 0)
        self.assertTrue(any('badge(' in f for f in bad['result']['faults']), bad['result']['faults'])

    def test_real_s0_template_passes_layout_align_and_escape_checks(self):
        res = _run_node_scenario(r"""
const s0Srv = await startS0Server({ env });
try {
  const s0Lay = await run('node', ['tests/ui/run-checkers.mjs', 'layout', '--scope', 'template', '--url', s0Srv.baseUrl + '/s0/cells?fixture=v3.2.1'], { env });
  console.log(JSON.stringify({
    code: s0Lay.code,
    stderr: s0Lay.stderr.slice(-1500),
    summary: s0Lay.code === 0 ? JSON.parse(s0Lay.stdout) : null,
  }));
} finally {
  await s0Srv.close();
}
""")
        self.assertEqual(res['code'], 0, res['stderr'])
        summary = res['summary']
        self.assertEqual(summary['scope'], 'template')
        self.assertEqual(summary['unlistedHexes'], 0)
        self.assertEqual(summary['v3']['frames'], 9)
        self.assertEqual(summary['v3']['d49Bars'], 9)
        self.assertGreater(summary['v3']['touchTargets'], 0)
        self.assertEqual(summary['diagnostics'], {'pageErrors': 0, 'consoleErrors': 0, 'failedAssets': 0, 'originViolations': 0})
        for sample in ('button', 'field', 'top bar'):
            self.assertIn('SourceCodeVF', summary['v31']['c23Font']['drawn'][sample], sample)
            self.assertNotIn('(device)', summary['v31']['c23Font']['drawn'][sample], sample)
        self.assertEqual(summary['v31']['c25']['frames'], 9)
        self.assertEqual(summary['v31']['c25']['moved'], 0)
        self.assertEqual(summary['v31']['c25']['faults'], 0)
        self.assertEqual(summary['v321']['exports']['helpers'], KIT_EXPORTS['helpers'])
        self.assertEqual(summary['v321']['escape']['engineSource'], 'carried')
        self.assertEqual(summary['v321']['escape']['leaks'], 0)
        self.assertGreater(summary['v321']['escape']['sinkCalls'], 0)
        self.assertGreaterEqual(summary['v323']['c7']['calendars'], 1)
        self.assertGreater(summary['v323']['c7']['days'], 0)
        self.assertEqual(summary['v323']['c7']['hit'], summary['v323']['c7']['days'])

    def test_r5_selector_coverage_reaches_all_73_kept_selectors_and_catches_dead_selectors(self):
        res = _run_node_scenario(r"""
const selCov = await run('node', ['tests/ui/selector-coverage.mjs', '--self-test', '--json'], { env });
console.log(JSON.stringify({
  code: selCov.code,
  stderr: selCov.stderr.slice(-1500),
  result: selCov.stdout.trim() ? JSON.parse(selCov.stdout) : null,
}));
""")
        self.assertEqual(res['code'], 0, res['stderr'] or res['result'])
        body = res['result']
        self.assertTrue(body['ok'])
        cov = body['coverage']
        self.assertTrue(cov['ok'], cov.get('faults'))
        self.assertEqual(cov['faults'], [])
        self.assertEqual(cov['css']['unmatchedCount'], 0)
        self.assertEqual(cov['css']['unmatchedSelectors'], [])
        kept = cov['kept']
        self.assertEqual(kept['uniqueTotal'], 69)
        self.assertEqual(kept['instanceTotal'], 73)
        self.assertEqual(kept['domMatched'] + kept['viewTransitionMatched'], 69)
        neg = body['negative']
        self.assertTrue(neg['ok'])
        self.assertGreater(len(neg['probes']), 0)
        self.assertTrue(all(p['caught'] for p in neg['probes']), neg['probes'])
        self.assertTrue(
            any(p['name'] == 'standalone_dead' and p['caught'] for p in neg['probes']),
            neg['probes'],
        )


@unittest.skipUnless(chromium_reason()[0] is not None, chromium_reason()[1] or '')
class ChromiumV3LayoutRegressionTests(unittest.TestCase):
    """R3 negative probes: touch growth, oversized taps, R1/I11, D83 removals, C20, and served escape tamper."""

    def test_layout_rejects_a_control_that_grows_on_touch(self):
        result = _run_node_scenario(r"""
const touchStatic = makeStaticCopy('touch-static', ['om-font.css', 'om-ui.js', 'om-icons.svg', 'fonts']);
writeFileSync(join(touchStatic, 'om-ui.css'), readFileSync(join(STATIC_DIR, 'om-ui.css'), 'utf8') + `
  .vp[data-touch] .ibtn[aria-label="Close"] { width: 32px !important; }
`);
const res = await runLayoutWithServer({ staticDir: touchStatic });
console.log(JSON.stringify({ code: res.code, stderr: res.stderr }));
""")
        self.assertNotEqual(result['code'], 0)
        self.assertRegex(result['stderr'], r'K2 .*Close.*32\.0 × 24\.0 with touch, 24\.0 × 24\.0 with a mouse')

    def test_v321_r3_rules_reject_oversized_tap_areas_r1_and_i11_regressions(self):
        result = _run_node_scenario(r"""
const r3BadStatic = makeStaticCopy('r3-bad-static', ['om-font.css', 'om-ui.js', 'om-icons.svg', 'fonts']);
writeFileSync(join(r3BadStatic, 'om-ui.css'), readFileSync(join(STATIC_DIR, 'om-ui.css'), 'utf8') + `
  .vp[data-touch] .crumbs a::after { width: 300px !important; height: 300px !important; }
  .vp[data-touch] .code-row > .btn { height: 32px !important; margin-top: 8px !important; }
`);
const rR3Bad = await runLayoutWithServer({ staticDir: r3BadStatic });
console.log(JSON.stringify({ code: rR3Bad.code, stderr: rR3Bad.stderr }));
""")
        self.assertNotEqual(result['code'], 0)
        self.assertIn('the tap area of', result['stderr'])
        self.assertIn('R1 controls side by side', result['stderr'])
        self.assertIn('R1 a button beside a field is 32 px, the field is drawn 24 px', result['stderr'])
        self.assertIn('I11 .btn', result['stderr'])
        self.assertIn('not 24', result['stderr'])

    def test_v321_d83_removed_names_cannot_be_reintroduced(self):
        result = _run_node_scenario(r"""
const d83BadStatic = makeStaticCopy('d83-bad-static', ['om-font.css', 'om-icons.svg', 'fonts']);
writeFileSync(join(d83BadStatic, 'om-ui.css'), readFileSync(join(STATIC_DIR, 'om-ui.css'), 'utf8') + '\n.row-btn { height: 24px; }\n');
writeFileSync(
  join(d83BadStatic, 'om-ui.js'),
  readFileSync(join(STATIC_DIR, 'om-ui.js'), 'utf8').replace('window.CEUI = { ', 'const hit = "data-hit-44"; window.CEUI = { hit, '),
);
const rD83Bad = await runLayoutWithServer({ staticDir: d83BadStatic });
console.log(JSON.stringify({ code: rD83Bad.code, stderr: rD83Bad.stderr }));
""")
        self.assertNotEqual(result['code'], 0)
        self.assertIn('removed code is back in om-ui.css: the class .row-btn', result['stderr'])
        self.assertIn('removed code is back in om-ui.js: the attribute data-hit-44', result['stderr'])
        self.assertIn('the helpers export hit again', result['stderr'])

    def test_c20_rejects_italic_field_button_regression(self):
        result = _run_node_scenario(r"""
const c20BadStatic = makeStaticCopy('c20-bad-static', ['om-font.css', 'om-ui.js', 'om-icons.svg', 'fonts']);
writeFileSync(
  join(c20BadStatic, 'om-ui.css'),
  readFileSync(join(STATIC_DIR, 'om-ui.css'), 'utf8') + '\n.fld .btn { font-style: italic; }\n',
);
const rC20Bad = await runLayoutWithServer({ staticDir: c20BadStatic });
console.log(JSON.stringify({ code: rC20Bad.code, stderr: rC20Bad.stderr }));
""")
        self.assertNotEqual(result['code'], 0)
        self.assertIn(
            'C20 .btn:not(.pri) .btn: font-style is italic inside field, normal on its own',
            result['stderr'],
        )

    def test_v323_c7_open_calendar_stacking_catches_obscured_days_and_passes_baseline(self):
        report = _run_node_scenario(r"""
const c7BadStatic = makeStaticCopy('c7-bad-static', ['om-font.css', 'om-ui.js', 'om-icons.svg', 'fonts']);
writeFileSync(
  join(c7BadStatic, 'om-ui.css'),
  readFileSync(join(STATIC_DIR, 'om-ui.css'), 'utf8') + `
  .t-date { position: relative; }
  .t-date-cal { z-index: 0; }
  .t-date::after { content: ""; position: absolute; left: 0; right: 0; top: 100%; height: 400px; z-index: 10; }
`,
);
const c7HiddenStatic = makeStaticCopy('c7-hidden-static', ['om-font.css', 'om-ui.js', 'om-icons.svg', 'fonts']);
writeFileSync(
  join(c7HiddenStatic, 'om-ui.css'),
  readFileSync(join(STATIC_DIR, 'om-ui.css'), 'utf8') + '\n.t-date-cal { display: none !important; }\n',
);
const [baseline, obscured, hidden] = await Promise.all([
  runLayoutWithServer({}),
  runLayoutWithServer({ staticDir: c7BadStatic }),
  runLayoutWithServer({ staticDir: c7HiddenStatic }),
]);
console.log(JSON.stringify({
  baseline: {
    code: baseline.code,
    stderr: baseline.stderr.slice(-1500),
    c7: baseline.code === 0 ? JSON.parse(baseline.stdout).v323.c7 : null,
  },
  obscured: { code: obscured.code, stderr: obscured.stderr },
  hidden: { code: hidden.code, stderr: hidden.stderr },
}));
""")
        base = report['baseline']
        self.assertEqual(base['code'], 0, base['stderr'])
        self.assertEqual(base['c7']['calendars'], 2)
        self.assertEqual(base['c7']['days'], 62)
        self.assertEqual(base['c7']['hit'], 62)

        obs = report['obscured']
        self.assertNotEqual(obs['code'], 0)
        self.assertIn('layout-check violations (2):', obs['stderr'])
        self.assertIn('K.1440: C7 31 of 31 calendar days are under something else', obs['stderr'])
        self.assertIn('K.411: C7 31 of 31 calendar days are under something else', obs['stderr'])

        hid = report['hidden']
        self.assertNotEqual(hid['code'], 0)
        self.assertIn('C7 no visible open calendar was measured', hid['stderr'])

    def test_url_layout_escape_check_tests_served_bytes_and_rejects_tamper(self):
        report = _run_node_scenario(r"""
const escBadStatic = makeStaticCopy('esc-bad-static', ['om-font.css', 'om-ui.css', 'om-icons.svg', 'fonts']);
writeLeakingHelpers(join(escBadStatic, 'om-ui.js'));
const badAgentMap = join(tmpRoot, 'leaking-om-agent-map.js');
const origAgentMap = readFileSync(CARRIED_AGENT_MAP, 'utf8');
const tamperedAgentMap = origAgentMap.replaceAll('<span>${esc(when)}</span>', '<span>${when}</span>');
if (tamperedAgentMap === origAgentMap) throw new Error('expected om-agent-map.js tamper replacement to match');
writeFileSync(badAgentMap, tamperedAgentMap);
const rEscHelpersBad = await runLayoutWithServer({ staticDir: escBadStatic });
const rEscMapBad = await runLayoutWithServer({ carriedAgentMap: badAgentMap });
console.log(JSON.stringify({
  servedEscapeHelpersRejected: { code: rEscHelpersBad.code, stderr: rEscHelpersBad.stderr },
  servedEscapeMapRejected: { code: rEscMapBad.code, stderr: rEscMapBad.stderr },
}));
""")
        helpers_bad = report['servedEscapeHelpersRejected']
        self.assertNotEqual(helpers_bad['code'], 0)
        self.assertIn('badge(', helpers_bad['stderr'])

        map_bad = report['servedEscapeMapRejected']
        self.assertNotEqual(map_bad['code'], 0)
        self.assertIn('Agent Map:', map_bad['stderr'])


@unittest.skipUnless(chromium_reason()[0] is not None, chromium_reason()[1] or '')
class ChromiumV3AgentMapAndClockTests(unittest.TestCase):
    """R3: Agent Map fit at 9 screens and 5 fleets, and frozen 16:18 China-time clock."""

    def test_agent_map_fits_and_shows_every_zone_across_all_45_cases(self):
        res = _run_node_scenario(r"""
const srv = await startHarnessServer({ env });
try {
  const allowedOrigin = assertLoopbackUrl(srv.baseUrl, 'harness base URL').origin;
  const { chromium } = loadPlaywright(env);
  const browser = await chromium.launch({ executablePath: chromiumExecutable(env) });
  try {
    const kitUrl = srv.baseUrl + '/harness/kit?fixture=v3.2.1';
    assertSameLoopbackOrigin(kitUrl, allowedOrigin, 'kit harness URL');
    const kitOriginViolations = [];
    const kitCtx = await createGuardedContext(
      browser,
      allowedOrigin,
      { viewport: { width: 1440, height: 960 }, colorScheme: 'dark' },
      { onViolation: msg => kitOriginViolations.push(msg) },
    );
    try {
      const kp = await kitCtx.newPage();
      const kDiag = attachPageDiagnostics(kp, { originViolations: kitOriginViolations });
      await kp.goto(kitUrl, { waitUntil: 'load', timeout: 30000 });
      await waitForPageReady(kp);
      const deckKeys = [
        'tpl', 'detail', 'zoom', 'logPeek', 'peekPx', 'mapH', 'screenH', 'tight',
        'attnShown', 'zonesShown', 'touch', 'minNodeH', 'minText', 'smallText',
        'stageW', 'mapW', 'used', 'folded', 'nodes',
      ];
      const mmDiffs = [];
      let exactKeyMatches = 0, narrowWidthCases = 0, touchCases = 0;
      for (const ref of AGENT_MAP_CASES) {
        const m = await kp.evaluate(([w, h, n]) => window.__ceMeasureMap(w, h, n), [ref.screen[0], ref.screen[1], ref.agents]);
        const keys = Object.keys(m);
        if (JSON.stringify(keys) === JSON.stringify(deckKeys)) exactKeyMatches++;
        else mmDiffs.push(`${ref.screen.join('x')}@${ref.agents}: keys ${keys.join(',')}`);
        if (!(m.mapH > 0 && m.mapH <= m.screenH + 1)) mmDiffs.push(`${ref.screen.join('x')}@${ref.agents}: mapH ${m.mapH} over screenH ${m.screenH}`);
        if (m.attnShown !== true || m.zonesShown !== true) mmDiffs.push(`${ref.screen.join('x')}@${ref.agents}: attnShown=${m.attnShown} zonesShown=${m.zonesShown}`);
        if (!Number.isFinite(m.mapW) || !Number.isFinite(m.stageW) || m.mapW <= 0 || m.mapW > m.stageW + 1) mmDiffs.push(`${ref.screen.join('x')}@${ref.agents}: mapW=${m.mapW} stageW=${m.stageW}`);
        if (m.mapW < m.stageW) narrowWidthCases++;
        if (!Number.isFinite(m.minText) || m.minText < 11.99 || m.smallText !== '') mmDiffs.push(`${ref.screen.join('x')}@${ref.agents}: minText=${m.minText} smallText=${m.smallText}`);
        if (m.touch) {
          touchCases++;
          if (!(m.minNodeH > 0)) mmDiffs.push(`${ref.screen.join('x')}@${ref.agents}: touch minNodeH ${m.minNodeH}`);
        }
      }
      console.log(JSON.stringify({
        total: AGENT_MAP_CASES.length,
        exactKeyMatches,
        narrowWidthCases,
        touchCases,
        diffs: mmDiffs,
        diagnostics: kDiag.all(),
      }));
    } finally {
      await kitCtx.close();
    }
  } finally {
    await browser.close();
  }
} finally {
  await srv.close();
}
""")
        self.assertEqual(res['total'], 45)
        self.assertEqual(res['exactKeyMatches'], 45)
        self.assertEqual(res['touchCases'], 20)
        self.assertGreater(res['narrowWidthCases'], 0, 'expected mapW = ceil(a.L.cw * a.zoom) < stageW on at least one case')
        self.assertEqual(res['diffs'], [])
        self.assertEqual(res['diagnostics'], [])

    def test_fixture_clock_freezes_at_16_18_china_time_on_all_fixture_pages(self):
        frozen_clocks = _run_node_scenario(r"""
const srv = await startHarnessServer({ env });
try {
  const allowedOrigin = assertLoopbackUrl(srv.baseUrl, 'harness base URL').origin;
  const { chromium } = loadPlaywright(env);
  const browser = await chromium.launch({ executablePath: chromiumExecutable(env) });
  try {
    const readClock = async (path) => {
      const targetUrl = srv.baseUrl + path;
      assertSameLoopbackOrigin(targetUrl, allowedOrigin, 'clock probe URL');
      const cOriginViolations = [];
      const cCtx = await createGuardedContext(
        browser,
        allowedOrigin,
        { viewport: { width: 411, height: 793 }, colorScheme: 'dark', reducedMotion: 'reduce' },
        { onViolation: msg => cOriginViolations.push(msg) },
      );
      try {
        const p = await cCtx.newPage();
        const d = attachPageDiagnostics(p, { originViolations: cOriginViolations });
        await p.goto(targetUrl, { waitUntil: 'load', timeout: 30000 });
        await waitForPageReady(p);
        const val = await p.evaluate(() => {
          const fmt = new Intl.DateTimeFormat('en-GB', {
            timeZone: 'Asia/Shanghai',
            hour: '2-digit',
            minute: '2-digit',
            hour12: false,
          });
          return {
            formatted: fmt.format(new Date()),
            epoch: Date.now(),
            clockOut: document.getElementById('clock-out')?.textContent || null,
            datasetClock: document.documentElement.dataset.clock || null,
            instanceOk: new Date() instanceof Date,
          };
        });
        return { ...val, diagnostics: d.all() };
      } finally {
        await cCtx.close();
      }
    };
    console.log(JSON.stringify({
      clock: await readClock('/harness/clock?fixture=v3.2.1'),
      kit: await readClock('/harness/kit?fixture=v3.2.1'),
      agentMap: await readClock('/harness/agent-map?fixture=v3.2.1'),
    }));
  } finally {
    await browser.close();
  }
} finally {
  await srv.close();
}
""")
        for name, clk in frozen_clocks.items():
            with self.subTest(page=name):
                self.assertEqual(clk['formatted'], '16:18')
                self.assertEqual(clk['epoch'], 1796285880000)
                self.assertTrue(clk['instanceOk'])
                self.assertEqual(clk['diagnostics'], [])
        self.assertEqual(frozen_clocks['clock']['clockOut'], '16:18')
        self.assertEqual(frozen_clocks['clock']['datasetClock'], '16:18')


@unittest.skipUnless(chromium_reason()[0] is not None, chromium_reason()[1] or '')
class ChromiumV3TransportGuardTests(unittest.TestCase):
    """SEAL R1 and L3 guardrails: diagnostics, redirect refusal, WebSocket refusal, null-origin and worker blocks."""

    def test_seal_r1_console_error_and_failed_asset_fail_layout_check_with_diagnostics(self):
        report = _run_node_scenario(r"""
const rCe = await runLayoutWithServer({ injectConsoleError: true });
const rMa = await runLayoutWithServer({ injectMissingAsset: true });
console.log(JSON.stringify({
  consoleErrProbe: { code: rCe.code, out: (rCe.stderr + rCe.stdout).slice(-1500) },
  missingAssetProbe: { code: rMa.code, out: (rMa.stderr + rMa.stdout).slice(-1500) },
}));
""")
        ce = report['consoleErrProbe']
        self.assertNotEqual(ce['code'], 0)
        self.assertIn('console.error', ce['out'])
        self.assertIn('SEAL R1 injected console error probe', ce['out'])

        ma = report['missingAssetProbe']
        self.assertNotEqual(ma['code'], 0)
        self.assertIn('does-not-exist-r1-probe.css', ma['out'])

    def test_l3_redirects_are_refused_and_second_server_receives_zero_requests(self):
        rp = _run_node_scenario(r"""
const srvOtherPort = await startHarnessServer({ env });
const srvRedir = await startHarnessServer({
  env,
  redirectMap: {
    '/harness/redir-external': 'http://example.com/blocked',
    '/harness/redir-other-port': srvOtherPort.baseUrl + '/harness/kit?fixture=v3.2.1',
    '/harness/redir-same-origin': '/harness/kit?fixture=v3.2.1',
    '/harness/chain-hop1': '/harness/chain-hop2',
    '/harness/chain-hop2': srvOtherPort.baseUrl + '/harness/kit?fixture=v3.2.1',
  },
});
const srvSubresRedir = await startHarnessServer({
  env,
  redirectMap: {
    '/static/om-ui.css': '/static/om-ui-hop2.css',
    '/static/om-ui-hop2.css': srvOtherPort.baseUrl + '/static/om-ui.css',
  },
});
try {
  const [rLayExt, rLayPort, rLaySame, rLayChain, rLaySubresChain] = await Promise.all([
    run('node', ['tests/ui/run-checkers.mjs', 'layout', '--url', srvRedir.baseUrl + '/harness/redir-external'], { env }),
    run('node', ['tests/ui/run-checkers.mjs', 'layout', '--url', srvRedir.baseUrl + '/harness/redir-other-port'], { env }),
    run('node', ['tests/ui/run-checkers.mjs', 'layout', '--url', srvRedir.baseUrl + '/harness/redir-same-origin'], { env }),
    run('node', ['tests/ui/run-checkers.mjs', 'layout', '--url', srvRedir.baseUrl + '/harness/chain-hop1'], { env }),
    run('node', ['tests/ui/run-checkers.mjs', 'layout', '--url', srvSubresRedir.baseUrl + '/harness/kit?fixture=v3.2.1'], { env }),
  ]);
  const rAlnPort = await run('node', ['tests/ui/run-checkers.mjs', 'align', '--url', srvRedir.baseUrl + '/harness/redir-other-port'], { env });
  const rAlnChain = await run('node', ['tests/ui/run-checkers.mjs', 'align', '--url', srvRedir.baseUrl + '/harness/chain-hop1'], { env });
  console.log(JSON.stringify({
    layoutExternal: { code: rLayExt.code, out: (rLayExt.stderr + rLayExt.stdout).slice(-2000) },
    layoutOtherPort: { code: rLayPort.code, out: (rLayPort.stderr + rLayPort.stdout).slice(-2000) },
    layoutSameOrigin: { code: rLaySame.code, out: (rLaySame.stderr + rLaySame.stdout).slice(-2000) },
    layoutChain: { code: rLayChain.code, out: (rLayChain.stderr + rLayChain.stdout).slice(-2000) },
    layoutSubresChain: { code: rLaySubresChain.code, out: (rLaySubresChain.stderr + rLaySubresChain.stdout).slice(-2000) },
    alignOtherPort: { code: rAlnPort.code, out: (rAlnPort.stderr + rAlnPort.stdout).slice(-2000) },
    alignChain: { code: rAlnChain.code, out: (rAlnChain.stderr + rAlnChain.stdout).slice(-2000) },
    otherServerRequests: srvOtherPort.requestCount,
    otherServerUpgrades: srvOtherPort.upgradeCount,
    hop2Hits: srvRedir.pathHits['/harness/chain-hop2'] || 0,
    subresHop2Hits: srvSubresRedir.pathHits['/static/om-ui-hop2.css'] || 0,
  }));
} finally {
  await srvSubresRedir.close();
  await srvRedir.close();
  await srvOtherPort.close();
}
""")
        self.assertNotEqual(rp['layoutExternal']['code'], 0)
        self.assertIn('redirect', rp['layoutExternal']['out'].lower())
        self.assertNotEqual(rp['layoutOtherPort']['code'], 0)
        self.assertIn('redirect', rp['layoutOtherPort']['out'].lower())
        self.assertNotEqual(rp['layoutSameOrigin']['code'], 0)
        self.assertIn('redirect', rp['layoutSameOrigin']['out'].lower())
        self.assertNotEqual(rp['layoutChain']['code'], 0)
        self.assertIn('redirect', rp['layoutChain']['out'].lower())
        self.assertNotEqual(rp['layoutSubresChain']['code'], 0)
        self.assertIn('redirect', rp['layoutSubresChain']['out'].lower())
        self.assertNotEqual(rp['alignOtherPort']['code'], 0)
        self.assertNotEqual(rp['alignChain']['code'], 0)
        self.assertEqual(rp['otherServerRequests'], 0)
        self.assertEqual(rp['otherServerUpgrades'], 0)
        self.assertEqual(rp['hop2Hits'], 0)
        self.assertEqual(rp['subresHop2Hits'], 0)

    def test_l3_websockets_are_refused_with_origin_diagnostic_and_zero_upgrades(self):
        wp = _run_node_scenario(r"""
const srvOtherPort = await startHarnessServer({ env });
const wsTargetUrl = 'ws://127.0.0.1:' + srvOtherPort.port + '/ws-probe';
try {
  const rWs = await runLayoutWithServer({ injectWebSocketUrl: wsTargetUrl });
  console.log(JSON.stringify({
    code: rWs.code,
    out: (rWs.stderr + rWs.stdout).slice(-1200),
    targetUrl: wsTargetUrl,
    otherServerRequests: srvOtherPort.requestCount,
    otherServerUpgrades: srvOtherPort.upgradeCount,
  }));
} finally {
  await srvOtherPort.close();
}
""")
        self.assertNotEqual(wp['code'], 0)
        out_lower = wp['out'].lower()
        self.assertIn('blocked websocket request', out_lower)
        self.assertIn(wp['targetUrl'].lower(), out_lower)
        self.assertEqual(wp['otherServerRequests'], 0)
        self.assertEqual(wp['otherServerUpgrades'], 0)

    def test_deck_mode_null_origin_guard_blocks_http_and_websockets_on_auxiliary_pages(self):
        dp = _run_node_scenario(_DECK_GUARD_PROBE_JS)
        self.assertEqual(dp['fileResults'][0], 'http-blocked')
        self.assertNotEqual(dp['fileResults'][1], 'ws-open')
        self.assertEqual(dp['contentResults'][0], 'http-blocked')
        self.assertNotEqual(dp['contentResults'][1], 'ws-open')
        for label, violations in (('file', dp['fileViolations']), ('setContent', dp['contentViolations'])):
            joined = '\n'.join(violations)
            with self.subTest(kind=label):
                self.assertIn('blocked non-file request in deck mode', joined)
                self.assertIn(dp['probeHttpUrl'], joined)
                self.assertIn('blocked WebSocket request', joined)
                self.assertIn(dp['probeWsUrl'], joined)
        self.assertEqual(dp['otherServerRequests'], 0)
        self.assertEqual(dp['otherServerUpgrades'], 0)

    def test_dedicated_worker_websockets_are_refused_before_any_upgrade(self):
        probe = _run_node_scenario(_DECK_GUARD_PROBE_JS)
        self.assertEqual(probe['fileResults'][2], 'worker-ws-error')
        self.assertEqual(probe['contentResults'][2], 'worker-ws-error')
        self.assertEqual(probe['otherServerUpgrades'], 0)


if __name__ == '__main__':
    unittest.main()
