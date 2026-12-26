"""Releases page on the v3.2.4 renovation template (#790 R1, R3, R4, R5, R6), mocked.

Replaces retired legacy om-releases.js tests in tests/test_om_ui.py, tests/test_om_layout.py,
tests/test_om_releases_chart.py, and tests/test_om_board.py:
- test_om_releases_chart.py -> ReleasesChromiumTests.test_releases_chart_scale_and_d56_combobox
- test_om_ui.py::EndpointTests.test_release_history_keeps_catalog_rows_beyond_the_first_page_budget -> ReleasesChromiumTests.test_releases_behavior_filters_search_and_notices
- test_om_ui.py::EndpointTests.test_release_tab_reads_a_small_first_page_without_a_live_board_read -> test_om_board.py::test_retired_releases_and_steps_tabs_are_refused + ReleasesChromiumTests.test_releases_behavior_filters_search_and_notices
- test_om_ui.py::WarmPaintTests.test_history_refusal_leaves_one_explicit_retry_with_the_control_in_view -> ReleasesChromiumTests.test_releases_refusal_latch_and_partial_reads
- test_om_ui.py::WorkboardRenderingTests.test_releases_filters_and_opens_a_settled_operation -> ReleasesChromiumTests.test_releases_behavior_filters_search_and_notices
- test_om_ui.py::WorkboardRenderingTests.test_releases_keep_dated_notes_and_exact_host_evidence_separate -> ReleasesChromiumTests.test_releases_behavior_filters_search_and_notices
- test_om_ui.py::WorkboardRenderingTests.test_digest_links_select_only_a_verified_install_row -> test_om_digest.py + ReleasesChromiumTests.test_releases_behavior_filters_search_and_notices
- test_om_ui.py::WorkboardRenderingTests.test_clipped_release_seed_preserves_show_all_and_history_while_keeping_older_payloads -> ReleasesChromiumTests.test_releases_behavior_filters_search_and_notices
- test_om_layout.py::WorkboardBarTests.test_tall_linked_steps_and_releases_start_below_the_bar -> ReleasesChromiumTests.test_releases_screens_desk + test_releases_screens_touch
"""
import subprocess
import unittest

import support  # noqa: F401
from support import (
    BANNED_JS_SINKS as BANNED_SINKS,
    RETIRED_WORKBOARD_PATHS,
    ROOT,
    WORKBOARD_ROUTER_PATHS,
    run_node_driver,
)
import test_browser_ui as tbu
from ce_browser_ui import server
from test_browser_ui_layout import chromium_reason

STATIC = ROOT / 'kit/browser/ui/static'
RENOVATION = ROOT / 'kit/browser/ui/pages/renovation'


class ReleasesSourceTests(unittest.TestCase):
    """PoD#7 & R5/R6 static checks: deleted legacy files/paths unreferenced, shared reader imported, zero banned sinks."""

    def test_receipt_chart_renders_four_install_days_despite_omitted_notes(self):
        script = """
import assert from 'node:assert/strict';
import { buildInstallSeries, computeOnTrain } from './kit/browser/ui/static/ce-work-read.js';
import { renderChartBody, renderChartHeaderTotal } from './kit/browser/ui/static/ce-releases.js';
globalThis.CEUI = { esc: String };
const build = {
  gaps: ['Release catalog: rows omitted to fit the reply', 'Release notes: 780 entries omitted to fit the reply'],
  shipped_14d: [
    { date: '2026-12-06', dev: null, edge: 1, released: 3, train: 2 },
    ...[2, 3, 4, 5].map((dev, i) => ({ date: `2026-12-${String(7 + i).padStart(2, '0')}`, dev, edge: dev, train: [0, 0, 1, null][i] })),
  ],
};
const shipped = buildInstallSeries(build, Date.parse('2026-12-10T18:00:00+08:00'));
const model = { shipped };
const chart = renderChartBody(model);
assert.equal(shipped.total14, 14);
assert.deepEqual(shipped.days.slice(-4).map(d => d.dev), [2, 3, 4, 5]);
assert.equal([...chart.matchAll(/class="fbar-seg s1"/g)].length, 4);
assert.equal([...chart.matchAll(/class="fbar-seg s3"/g)].length, 2, 'a day still awaiting publication has its own colour');
assert.equal([...chart.matchAll(/class="fbar-seg s4"/g)].length, 1, 'a day of unknown place has neither colour');
assert.match(chart, /dev installs: 4 · 3 shipped, 1 awaiting publication/);
assert.match(chart, /dev installs: 5 · shipped or awaiting publication: not known/);
for (const name of ['shipped', 'awaiting publication', 'not known', 'edge installs']) assert.ok(chart.includes(`<span>${name}</span>`), name);
assert.equal([...chart.matchAll(/class="ship-edge-mark"/g)].length, 5);
assert.match(chart, /3 released · dev installs: no data · 1 shipped, 2 awaiting publication · edge installs recorded: 1/);
assert.match(renderChartHeaderTotal(model), /14 recorded on dev · 5 today · install history incomplete/);
// The chart knows a place exactly when "Awaiting publication" does.
const at = Date.parse('2026-12-10T18:00:00+08:00');
const notes = ['5.0.586', '5.0.585', '5.0.584', '5.0.583'].map((version, i) => ({
  version, date: '2026-12-10', publication: i < 2 ? 'prepared' : 'published' }));
const release_history = { train_version: '5.0.586', notes, gaps: ['Release notes: heading limit reached'] };
const waiting = computeOnTrain([], { ...build, release_history }, at);
assert.deepEqual([waiting.known, waiting.exact, waiting.count], [true, true, 2], 'a cut old tail leaves the count exact');
for (const doubt of [{ stale: true }, { release_notes_retained: true }, ...[
  'Release publication: origin/main VERSION unavailable', 'Release notes: last refresh failed; showing cached reading',
  'Release notes: canonical train unavailable', 'Release notes: current train VERSION has no unique dated note',
].map(gap => ({ gaps: [gap] }))]) {
  const doubtful = { ...build, release_history, ...doubt };
  assert.equal(computeOnTrain([], doubtful, at).known, false, JSON.stringify(doubt));
  assert.ok(buildInstallSeries(doubtful, at).days.every(d => d.train === null), JSON.stringify(doubt));
}
const quiet = buildInstallSeries({ stale: true, shipped_14d: [{ date: '2026-12-10', dev: 0, train: 0 }] }, at);
assert.deepEqual([quiet.days.at(-1).dev, quiet.todayKnown], [null, false], 'an old reading does not say 0 today');
const complete = { shipped_14d: Array.from({ length: 14 }, (_, i) => ({
  date: `2026-12-${String(i + 1).padStart(2, '0')}`, dev: i === 3 ? 5 : i === 13 ? 2 : 0, edge: 7,
})) };
const now = Date.parse('2026-12-14T18:00:00+08:00');
const full = buildInstallSeries(complete, now);
assert.equal(full.busiestIndex, 3);
assert.match(renderChartBody({ shipped: full }), /is-busiest/);
complete.shipped_14d[3].dev_lower_bound = true;
const incomplete = buildInstallSeries(complete, now);
assert.equal(incomplete.busiestIndex, -1);
assert.match(renderChartBody({ shipped: incomplete }), /dev installs: at least 5/);
assert.match(renderChartHeaderTotal({ shipped: incomplete }), /install history incomplete/);
"""
        result = subprocess.run(['node', '--input-type=module', '-'], input=script, cwd=ROOT,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_legacy_issue_labels_allow_nested_parens_and_reject_prose(self):
        script = """
import assert from 'node:assert/strict';
import { isLegacyIssueLabel } from './kit/browser/ui/static/ce-work-read.js';
import { buildDashboardModel } from './kit/browser/ui/static/ce-dashboard.js';
import { buildReleasesModel } from './kit/browser/ui/static/ce-releases.js';

// Balanced nested parentheses are accepted on single and multi-segment compact labels.
assert.equal(isLegacyIssueLabel('#691 (Search popup (updated))'), true);
assert.equal(isLegacyIssueLabel('#691 (Search popup (v2 (final)))'), true);
assert.equal(isLegacyIssueLabel('#691 (Search popup (updated)) · #993 (Keep rollback hook (edge-only))'), true);
assert.equal(isLegacyIssueLabel('#748 (Agent Map legend below)'), true);

// Prose, unbalanced parens, empty parens, and over-limit strings are rejected.
assert.equal(isLegacyIssueLabel('#691 (first) fixed bug and (second)'), false);
assert.equal(isLegacyIssueLabel('Fixed #691 (Search popup)'), false);
assert.equal(isLegacyIssueLabel('#691 (Search popup) trailing prose'), false);
assert.equal(isLegacyIssueLabel('Long untitled prose with no issue refs.'), false);
assert.equal(isLegacyIssueLabel('#691 (Search popup (updated)'), false);
assert.equal(isLegacyIssueLabel('#691 (Search popup (updated)))'), false);
assert.equal(isLegacyIssueLabel('#691 ()'), false);
assert.equal(isLegacyIssueLabel('#691 (())'), false);
assert.equal(isLegacyIssueLabel(`#691 (${'a'.repeat(160)})`), false);

// Production Dashboard formatting: legacy issue ref path, legacy summary path, and prose rejection.
const nowMs = Date.parse('2026-12-11T12:00:00+08:00');
const releaseRows = [
  { id: 'omctl:5.0.340', product: 'OS', version: '5.0.340', date: '2026-12-11', publication: 'published',
    issues: ['#691 (Search popup (updated))'], summary: 'Prose that must not appear.' },
  { id: 'omctl:5.0.339', product: 'OS', version: '5.0.339', date: '2026-12-11', publication: 'published',
    issues: [], summary: '#691 (Search popup (updated)) · #993 (Rollback (edge-only))' },
  { id: 'omctl:5.0.338', product: 'OS', version: '5.0.338', date: '2026-12-11', publication: 'published',
    issues: ['#691 (first) prose in between (second)'], summary: '#691 (first) prose in between (second)' },
  { id: 'omctl:5.0.337', product: 'OS', version: '5.0.337', date: '2026-12-11', publication: 'published',
    issues: ['#691'], issue_names: { '#691': 'Search popup (updated)' }, summary: 'Multi-line prose.' },
];
const boardPayload = {
  ok: true,
  state: 'ok',
  current: true,
  as_of: '2026-12-11T12:00:00+08:00',
  board: {
    work: [],
    build: [{
      release_rows: releaseRows,
      release_history: { train_version: '5.0.340', notes: [], gaps: [] },
      gaps: [],
    }],
    gaps: [],
  },
};
const dashModel = buildDashboardModel(boardPayload, null, nowMs);
const dashByVer = new Map(dashModel.releases.rows.map(r => [r.version, r]));
assert.equal(dashByVer.get('5.0.340')?.summary, '#691 (Search popup (updated))');
assert.equal(dashByVer.get('5.0.339')?.summary, '#691 (Search popup (updated)) · #993 (Rollback (edge-only))');
assert.equal(dashByVer.get('5.0.338')?.summary, 'OS release');
assert.equal(dashByVer.get('5.0.337')?.summary, '#691 (Search popup (updated))');

// Production Releases model keeps Releases behavior and preserves nested-paren legacy summaries.
const relModel = buildReleasesModel(boardPayload, null, nowMs);
const relByVer = new Map(relModel.rows.map(r => [r.version, r]));
assert.equal(relByVer.get('5.0.339')?.title, '#691 (Search popup (updated)) · #993 (Rollback (edge-only))');
assert.equal(relByVer.get('5.0.338')?.title, 'OS release');
assert.equal(relByVer.get('5.0.337')?.title, '');
assert.equal(relByVer.get('5.0.337')?.issues[0]?.label, '#691 (Search popup (updated))');
"""
        result = subprocess.run(['node', '--input-type=module', '-'], input=script, cwd=ROOT,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_legacy_releases_module_redirects_and_shim_branches_are_retired(self):
        self.assertFalse((STATIC / 'om-releases.js').exists(), 'om-releases.js must be deleted')
        self.assertFalse((ROOT / 'tests/test_om_releases_chart.py').exists(), 'test_om_releases_chart.py must be deleted')
        self.assertNotIn('releases', server.WORKBOARD_SECTIONS)
        self.assertNotIn('/releases', server.MAIN_ROUTES)
        self.assertNotIn('/work/releases', server.MAIN_LEGACY_REDIRECTS)
        self.assertNotIn('/om/releases', server.MAIN_LEGACY_REDIRECTS)
        self.assertNotIn('/api/om?view=releases', server.OM_TAB_TARGETS)
        self.assertNotIn('/api/om?view=release-history', server.OM_TAB_TARGETS)
        self.assertEqual(server.RENOVATION_ROUTES.get('/releases'), 'renovation/releases.html')
        self.assertEqual(server.RELEASES_PAGE, 'renovation/releases.html')

        # Retired Workboard shell/bundle files must not return; surviving routers stay free of legacy releases code.
        for gone in RETIRED_WORKBOARD_PATHS:
            self.assertFalse((ROOT / gone).exists(), f'{gone} must be deleted')
        for rel in WORKBOARD_ROUTER_PATHS:
            text = (ROOT / rel).read_text(encoding='utf-8')
            for dead in ('om-releases.js', 'pageReleases', 'releasePops', 'release-history', 'release_first', 'release_more'):
                self.assertNotIn(dead, text, f'leftover {dead!r} in {rel}')
        self.assertNotIn('WORK_HASH_VIEWS', (STATIC / 'routes.js').read_text(encoding='utf-8'))

        board_src = (ROOT / 'kit/lib/ce_work/board.py').read_text(encoding='utf-8')
        for dead in ('FIRST_RELEASE_ROWS', 'release_first', "'release-history'", "tab == 'releases'",
                     'steps_revision', 'release_catalog_revision', 'step_expectations'):
            self.assertNotIn(dead, board_src, f'leftover {dead!r} in board.py')

        proj_src = (ROOT / 'kit/lib/ce_work/projection.py').read_text(encoding='utf-8')
        for dead in ('_matching_release_catalog', "'release-history'", "'releases'", 'release_total: int | None'):
            self.assertNotIn(dead, proj_src, f'leftover {dead!r} in projection.py')

    def test_releases_shared_reader_and_no_banned_sinks(self):
        releases_js = (STATIC / 'ce-releases.js').read_text(encoding='utf-8')
        work_read_js = (STATIC / 'ce-work-read.js').read_text(encoding='utf-8')
        work_pages_js = (STATIC / 'ce-work-pages.js').read_text(encoding='utf-8')
        dashboard_js = (STATIC / 'ce-dashboard.js').read_text(encoding='utf-8')
        fragment = (RENOVATION / 'releases.html').read_text(encoding='utf-8')
        for name, text in (
            ('ce-releases.js', releases_js),
            ('ce-work-read.js', work_read_js),
            ('ce-work-pages.js', work_pages_js),
            ('releases.html', fragment),
        ):
            for api in BANNED_SINKS:
                self.assertEqual(text.count(api), 0, f'{name} uses banned sink {api}')
        self.assertNotRegex(fragment, r'<style\b|\sstyle=')
        self.assertIn("from './ce-work-read.js'", releases_js)
        self.assertIn("from './ce-work-read.js'", dashboard_js)
        self.assertIn('renderShippedBarChart', releases_js)
        self.assertIn('renderShippedBarChart', dashboard_js)
        self.assertIn("window.CESite.mount('releases-page', mountReleases)", releases_js)
        self.assertIn('/api/om?view=board', work_read_js)
        self.assertIn('/api/om?view=answers', work_read_js)
        self.assertNotIn('/api/om?view=releases', releases_js)
        self.assertNotIn('release-history', releases_js)


class ReleasesRouteTests(tbu.Harness):
    async def test_releases_route_serves_renovation_template_and_assets(self):
        status, headers, body = await self.call('GET', '/releases')
        self.assertEqual(status, 200)
        self.assertEqual(headers['content-type'], ['text/html; charset=utf-8'])
        self.assertIn(b'data-ce-mount="releases-page"', body)
        self.assertIn(b'app/ce-font.css', body)
        self.assertIn(b'app/ce-ui.css', body)
        self.assertIn(b'app/ce-releases.css', body)
        self.assertIn(b'app/ce-ui.js', body)
        self.assertIn(b'app/ce-site.js', body)
        self.assertIn(b'app/ce-releases.js', body)
        self.assertNotIn(b'app/om.css', body)
        self.assertNotIn(b'app/om-releases.js', body)
        self.assertNotIn(b'<style', body)

    async def test_releases_route_enforces_http_session_contract_and_retires_legacy_redirects(self):
        cookie, csrf = await self.session()
        status, headers, body = await self.call('GET', '/releases', cookie=cookie)
        self.assertEqual(status, 200)
        self.assertNotIn('set-cookie', headers)
        self.assertIn(f'content="{csrf}"'.encode(), body)
        self.assertIn("script-src 'self';", headers['content-security-policy'][0])
        image = (('Sec-Fetch-Site', 'cross-site'), ('Sec-Fetch-Dest', 'image'))
        self.assertEqual((await self.call('GET', '/releases', headers=image))[0], 403)
        self.assertEqual((await self.call('GET', '/releases', login=None))[0], 403)
        self.assertEqual((await self.call('GET', '/releases', host='other.example.com'))[0], 403)
        self.assertEqual((await self.call('POST', '/releases', cookie=cookie))[0], 405)
        for retired in ('/work/releases', '/om/releases'):
            with self.subTest(path=retired):
                r_status, r_headers, r_body = await self.call('GET', retired, cookie=cookie)
                self.assertEqual(r_status, 404)
                self.assertIn(f'<code class="notfound-path">{retired}</code>'.encode(), r_body)
                self.assertNotIn('location', r_headers)
                self.assertNotIn('set-cookie', r_headers)

RELEASES_DRIVER = r"""
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import assert from 'node:assert/strict';
import {
  FIXED_NOW_ISO, FIXED_NOW_MS, FIXTURES_DIR, TOUCH_WIDTHS as TOUCH,
  assertInformativeTooltips, assertReleaseSeriesColours, attachBlinkMpaErrorFilter,
  filterWorkScreens, fixtureNeedsYouCard, fixtureShipped14, fixtureStep750, fixtureWorkAgents,
  loadFixtureJson, openWorkPage, runLayoutV3Check, runPythonWriter,
  startWorkHarnessServer, topPlatformFontFamily, withWorkBrowser,
} from './tests/ui/harness.mjs';
import { compactTouchLayout } from './tests/ui/compact-layout.mjs';
import { checkPageAlignment } from './tests/ui/live-alignment.mjs';
import { buildDashboardModel } from './kit/browser/ui/static/ce-dashboard.js';
import { buildReleasesModel } from './kit/browser/ui/static/ce-releases.js';

function makeFixtureBoard({ stale = false, extraRows = [], omitted = 0, gaps = [], needsCoverage = 'complete', useFixtureWhere = true } = {}) {
  const fx = loadFixtureJson();
  const shipped14 = fixtureShipped14(fx);
  const times = ['2026-12-03T15:52:00+08:00', '2026-12-03T13:14:00+08:00', '2026-12-03T10:08:00+08:00', '2026-12-03T08:40:00+08:00'];
  const release_rows = [
    ...fx.releases.rows.map((r, i) => ({
      version: r.v,
      product: r.project === 'pod' ? 'Pod' : 'OS',
      repo: r.project,
      date: '2026-12-03',
      at: times[i],
      title: r.title,
      summary: r.title,
      issues: [r.issue],
      publication: i < 2 ? 'prepared' : 'published',
      dev: i === 0 ? 'now' : i === 1 ? 'earlier' : null,
      edge: i === 2 ? 'now' : null,
      ...(useFixtureWhere ? { where: r.where } : {}),
    })),
    ...extraRows,
  ];
  const work = [
    ...Array.from({ length: 29 }, (_, i) => ({ id: `os#${800 + i}`, stage: 'working', state: 'open', item: `Item ${i}` })),
    { id: 'os#741', stage: 'working', state: 'open', item: 'Agent Map parenting', work_state: 'failed' },
  ];
  const agents = fixtureWorkAgents();
  const steps = [fixtureStep750({
    why: 'Apply Orca update.',
    parts: [
      { kind: 'instruction', text: 'Check active builds.' },
      { kind: 'command', where: 'on dev, in your SSH terminal', text: 'omctl host update plan --orca' },
    ],
  })];
  const needs_you = {
    coverage: needsCoverage,
    omitted_cards: 0,
    telegram_url: 'https://t.me/CeFixtureBot',
    cards: [fixtureNeedsYouCard({ card_id: '2'.repeat(64), card_proof: '1'.repeat(64) })],
    posts: fx.needsYou.posts.map(p => ({ ...p, href: String(p.href || '').replace(/^#/, '') })),
  };
  const edgeCurrent = {
    state: 'verified',
    version: '5.0.143',
    date: '2026-12-03',
    commit: '6'.repeat(40),
    manifest_digest: 'e'.repeat(64),
    source: 'edge.release.install',
    record: 'op-000000000143',
  };
  return {
    ok: true,
    snapshot: stale ? 'stale' : 'fresh',
    board: {
      work,
      agents,
      steps,
      releases: [],
      build: [{
        id: 'build',
        at: FIXED_NOW_ISO,
        records_at: FIXED_NOW_ISO,
        stale,
        shipped_14d: shipped14,
        release_rows,
        release_rows_omitted: omitted,
        release_history: {
          train_version: '5.0.145',
          current: {
            dev: {
              state: 'verified',
              version: '5.0.145',
              date: '2026-12-03',
              at: '2026-12-03T15:52:00+08:00',
              commit: 'a1e4ee0abcdef0123456789abcdef01234567890',
              source: 'release-update-status.json',
              record: 'op-dev145',
            },
            edge: edgeCurrent,
          },
          history: { dev: [], edge: [] },
          gaps: [],
        },
        needs_you,
        usage: {
          providers: [{ provider: 'claude', used_percent: 41, weekly: { used_percent: 41 } }],
        },
        previews: [],
        gaps,
      }],
    },
  };
}

function makeFixtureAnswers() {
  return {
    ok: true,
    state: 'complete',
    snapshot: 'fresh',
    answers: { coverage: 'complete', omitted_answers: 0, answers: [] },
  };
}

function startHarnessServer({ boardResponder, answersResponder, delayBoardMs = 0 } = {}) {
  return startWorkHarnessServer({
    pageExprs: { dashboardHtml: "server.MAIN_ROUTES['/']", releasesHtml: 'server.RELEASES_PAGE' },
    resolveHtml: (pathname, real) => (pathname === '/releases' ? real.releasesHtml : null),
    boardResponder,
    answersResponder,
    defaultBoard: makeFixtureBoard,
    defaultAnswers: makeFixtureAnswers,
    delayBoardMs,
  });
}

async function waitReaderIdle(page) {
  await page.waitForFunction(
    () => document.querySelector('.utb-status')?.getAttribute('aria-busy') !== 'true',
    undefined,
    { polling: 20 },
  );
}

async function refreshReleases(page, trigger = () => page.clock.fastForward(30000)) {
  await waitReaderIdle(page);
  const boardDone = page.waitForResponse(r => {
    const u = new URL(r.url());
    return u.pathname === '/api/om' && u.searchParams.get('view') === 'board';
  });
  const answersDone = page.waitForResponse(r => {
    const u = new URL(r.url());
    return u.pathname === '/api/om' && u.searchParams.get('view') === 'answers';
  });
  await trigger();
  const [boardRes, answersRes] = await Promise.all([boardDone, answersDone]);
  await Promise.all([boardRes.finished(), answersRes.finished()]);
  await waitReaderIdle(page);
}

async function flushUiTurn(page) {
  await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
}

async function runBehavior() {
  const longSha = 'a'.repeat(64);
  const longRef = 'j3w1/very-long-repository-name-without-spaces-that-exceeds-the-link-check-limit-1234567890#999999';
  let boardState = makeFixtureBoard({
    omitted: 12,
    gaps: ['Release catalog: 12 older rows omitted to fit the reply'],
    extraRows: [{
      version: '5.0.141',
      product: 'OS',
      repo: 'os',
      date: '2026-12-02',
      at: '2026-12-02T14:22:00+08:00',
      title: 'Oldest catalog entry with <script>alert(1)</script> & refused ref',
      summary: 'Oldest catalog entry with <script>alert(1)</script> & refused ref',
      issues: ['#701', longRef, 'javascript:alert(1)'],
      publication: 'published',
      dev: null,
      edge: null,
    }],
  });
  // Put full 64-char SHA in dev receipt for wrapping check (a2.9).
  boardState.board.build[0].release_history.current.dev.commit = longSha;

  // The installed-only writer reads a synthetic receipt. Historical catalogue and
  // publication fields below exercise the display of old board snapshots.
  const writerPayloads = runPythonWriter(`
from ce_work import board as ob, status as st
from unittest.mock import patch

def note(version, date, summary="", issues=(), publication="published"):
    return dict(version=version, date=date, summary=summary, issues=list(issues), publication=publication)

tool = dict(product="Pod", repo="pod", version="0.23.37", dev="now", summary="Installed tool readback", issues=[])
fallback_note = note("5.0.143", "2026-09-15", "Unique dated OS fallback note for a2.5.", ["#702"])
board_fallback = dict(release_history=ob._release_history(dict(notes=[fallback_note])),
                      release_rows=ob._release_catalog_rows([tool], stale=False))

today = note("5.0.145", "2026-12-03", "Dated OS release notes. " * 15, ["#762"])
catalog = ob._release_catalog_rows([dict(today, product="OS", repo="os"), tool], stale=False)
today_history = dict(notes=[today])
today_build = {"release_history": ob._release_history(today_history, stale=False), "stale": False,
               "records_at": ${JSON.stringify(FIXED_NOW_ISO)}}
baseline = ob.page_reply({"build": [today_build]})
pod, = [row for row in catalog if row['product'] == 'Pod']
limit = ob._wire(baseline) + len(json.dumps(pod)) + 110
with patch.object(ob, 'REPLY_BYTES', limit):
    fitted = ob.page_reply({"build": [dict(today_build, release_rows=catalog)]})
assert [row['product'] for row in fitted['build'][0]['release_rows']] == ['Pod']
assert fitted['build'][0]['release_rows_omitted'] == 1
assert fitted['build'][0]['release_history']['notes'][0]['date'] == '2026-12-03'
assert ob._wire(fitted) <= limit
dashboard_fallback = fitted['build'][0]

dashboard_fallback['release_history']['train_version'] = today['version']

prior_dev_op = {
  "id": "op-000000000001",
  "capability": "dev.release.install",
  "state": "succeeded",
  "history": [{"state": "succeeded", "at": "2026-12-02T10:00:00Z"}],
  "plan": {"facts": {"version": "5.0.145", "commit": "b" * 40}},
  "steps": [{"state": "succeeded", "native": {
    "release": {"version": "5.0.145", "commit": "b" * 40, "tree": "c" * 40},
    "transaction": {
      "status": "complete",
      "to_version": "5.0.145",
      "source_sha": "b" * 40,
      "manifest_sha256": "d" * 64,
      "completed_at": "2026-12-02T10:00:00Z",
    },
  }}],
}

def observed(operations):
    history = ob._release_history(st._release_history({"state": "ok", "version": "5.0.145"}, operations))
    earlier = any(row["version"] == today["version"] for row in history["history"]["dev"])
    row = dict(today, product="OS", repo="os", dev="earlier" if earlier else None)
    return dict(release_history=history, release_rows=ob._release_catalog_rows([row], stale=False))

board_obs_only = observed([])
board_obs_with_prior = observed([prior_dev_op])
# Prior snapshots also included a gateway observation, never a verified install.
board_obs_with_prior["release_history"]["current"]["edge"] = dict(state="observed", version="5.0.145")
board_obs_with_prior["release_rows"][0]["edge"] = None

def snapshot(notes, dev="5.0.144", edge="5.0.144", *, rows=(), gaps=(), stale=False, at="", tip=None):
    def host(version):
        return dict(state="verified", version=version, date="2026-12-03")
    history = dict(train_version=tip or notes[0]["version"], notes=notes, gaps=list(gaps),
                   current={} if stale else dict(dev=host(dev), edge=host(edge)), history=dict(dev=[], edge=[]))
    return dict(release_history=history, release_rows=list(rows), gaps=list(gaps), stale=stale, records_at=at)

older = note("5.0.143", "2026-12-01")
prior = note("5.0.144", "2026-12-02")
prepared = dict(today, publication="prepared", product="OS", repo="os", at="2026-12-03T13:14:00+08:00")
later = dict(prepared, version="5.0.146")
retained = ["Release catalog unavailable; showing last verified catalog"]
a71_fresh_published = snapshot([today, prior], "5.0.145", "5.0.145", rows=[prepared], gaps=retained)
a71_retained_timestamp = snapshot([later, today, prior], "5.0.146", rows=[later, prepared], gaps=retained)
a71_dev_ahead_all_published = snapshot([today, prior], "5.0.145", rows=[prepared], gaps=retained)
a71_retained_notes = snapshot([prepared, prior], "5.0.145", rows=[prepared],
                              gaps=["Release notes: canonical train unavailable; showing cached reading"])
a72_malformed_current = snapshot([prior, older], tip="5.0.145", gaps=["Release notes: malformed dated headings"])
a73_published_tip = snapshot([today, prior, older])
unknown = [dict(n, publication="unknown") for n in (today, prior, older)]
missing = ["Release publication: main unavailable"]
a73_main_unavailable = snapshot(unknown, gaps=missing)
a73_main_unavailable_dev_ahead = snapshot(unknown, "5.0.145", gaps=missing)
yesterday = note("5.0.143", "2026-12-02")
writer_stale_snapshot = snapshot([yesterday], stale=True, at="2026-12-02T23:00:00+08:00")
writer_before_midnight = snapshot([dict(prior, publication="prepared"), yesterday], edge="5.0.143",
                                  at="2026-12-02T23:59:50+08:00")

print(json.dumps({
  "fallback": board_fallback,
  "dashboardFallback": dashboard_fallback,
  "obsOnly": board_obs_only,
  "obsWithPrior": board_obs_with_prior,
  "a71FreshPublished": a71_fresh_published,
  "a71RetainedTimestamp": a71_retained_timestamp,
  "a71DevAheadAllPublished": a71_dev_ahead_all_published,
  "a71RetainedNotes": a71_retained_notes,
  "a72MalformedCurrent": a72_malformed_current,
  "a73PublishedTip": a73_published_tip,
  "a73MainUnavailable": a73_main_unavailable,
  "a73MainUnavailableDevAhead": a73_main_unavailable_dev_ahead,
  "writerStaleSnapshot": writer_stale_snapshot,
  "writerBeforeMidnight": writer_before_midnight,
}))
`);

  const lastBoard = makeFixtureBoard({ useFixtureWhere: false });
  Object.assign(lastBoard.board.build[0], writerPayloads.writerBeforeMidnight,
    { shipped_14d: [{ date: '2026-12-02', dev: 1, edge: null, train: 1 }] });
  const beforeMidnight = Date.parse(writerPayloads.writerBeforeMidnight.records_at);
  const afterMidnight = Date.parse('2026-12-03T00:00:20+08:00');
  assert.equal(buildReleasesModel(lastBoard, null, beforeMidnight).train.onTrain.text, 'Awaiting publication: 1 prepared, not shipped yet');
  const heldDashboard = buildDashboardModel(lastBoard, null, afterMidnight, { readFailed: true });
  const heldReleases = buildReleasesModel(lastBoard, null, afterMidnight, { readFailed: true });
  for (const model of [heldDashboard, heldReleases]) {
    assert.equal(model.current, false);
    assert.equal(model.shipped.days.at(-1).dev, null, 'failed refresh cannot certify the new day');
    assert.equal(model.shipped.days.at(-2).dev, 1, 'retain the previously verified day');
    assert.equal(model.shipped.lowerBound, true);
  }
  assert.equal(heldDashboard.kpis.shippedToday.onTrainText, 'publication status uncertain');
  assert.equal(heldReleases.train.onTrain.status, 'uncertain');

  let boardDelayMs = 0;
  await withWorkBrowser(startHarnessServer({
    boardResponder: () => ({ status: 200, body: boardState }),
    delayBoardMs: () => boardDelayMs,
  }), async (browser, origin) => {
    const { ctx, page, diag } = await openWorkPage(browser, origin, { installClockIso: FIXED_NOW_ISO });
    const unexpectedPageErrors = attachBlinkMpaErrorFilter(page);

    // 1. Load /releases#evidence (a2.7: auto-opens Machine evidence fold)
    await page.goto(`${origin}/releases#evidence`, { waitUntil: 'load' });
    await page.locator('html[data-ready="1"]').waitFor();
    await page.locator('[data-releases-view]').waitFor();

    // Computed one-series summary from 14-day fixture series (D93/D94)
    const totalText = await page.locator('[data-releases-chart-total]').textContent();
    assert.equal(totalText, '50 recorded on dev · 7 today · install history incomplete');

    const trainText = await page.locator('[data-rel-train-slot]').textContent();
    assert.ok(trainText.includes('2 releases apart'), `missing apart count: ${trainText}`);
    const onTrainEl = page.locator('[data-rel-train-slot] [data-on-train]');
    assert.equal(await onTrainEl.getAttribute('data-on-train'), '2');
    assert.equal(await onTrainEl.textContent(), 'Awaiting publication: 2 prepared, not shipped yet · oldest 3h 4m');
    assert.equal(await onTrainEl.evaluate(el => getComputedStyle(el).color), 'rgb(255, 162, 167)');

    // Writer's omission/catalog notice rendered
    const notices = await page.locator('[data-releases-catalog-notice]').textContent();
    assert.match(notices, /12 older releases omitted/i);
    assert.match(notices, /Release catalog: 12 older rows omitted/i);

    // #evidence hash auto-opened Machine evidence fold
    assert.equal(await page.locator('#evidence').evaluate(el => el.open), true, '#evidence fold must auto-open');

    // Refused issue refs drawn as plain text without dropping the row or its valid #701 link
    const row141 = page.locator('[data-release-row="5.0.141"]');
    assert.equal(await row141.count(), 1);
    assert.equal(await row141.locator('a[href="https://github.com/j3w1/os/issues/701"]').count(), 1);
    const refusedTexts = await row141.locator('[data-refused-ref="1"]').allTextContents();
    assert.ok(refusedTexts.includes(longRef), 'long ref rendered as plain text');
    assert.ok(refusedTexts.includes('javascript:alert(1)'), 'unsafe scheme ref rendered as plain text');
    assert.equal(await row141.locator('a[href^="javascript:"]').count(), 0);
    // Escaped once: literal <script> text present, no script element injected
    assert.match(await row141.textContent(), /<script>alert\(1\)<\/script>/);

    // a2.4: release issue link preserves focus across 30-second refresh (never jumps to BODY)
    const issueLink = row141.locator('a.rel-issue-link[href="https://github.com/j3w1/os/issues/701"]');
    await issueLink.focus();
    const focusedBefore = await page.evaluate(() => document.activeElement?.getAttribute('data-focus-id'));
    assert.ok(focusedBefore, 'release issue link must have stable data-focus-id');
    await refreshReleases(page);
    assert.equal(await page.evaluate(() => document.activeElement?.tagName), 'A', 'refresh must not send release issue link focus to BODY');
    assert.equal(await page.evaluate(() => document.activeElement?.getAttribute('data-focus-id')), focusedBefore);

    // a2.4: Needs you drawer carries partial/unavailable owner-card coverage & preserves focus on surviving drawer row
    boardState = makeFixtureBoard({ needsCoverage: 'partial', extraRows: boardState.board.build[0].release_rows.slice(4) });
    await refreshReleases(page);
    await page.locator('.utb-inbox').click();
    await page.locator('[data-inbox]').waitFor();
    assert.equal(await page.locator('[data-inbox]').getAttribute('data-inbox-coverage'), 'partial');
    assert.match(await page.locator('[data-inbox-coverage-notice="partial"]').textContent(), /verified/i);
    const drawerRow = page.locator('[data-inbox] a.lrow').first();
    const drawerKey = await drawerRow.getAttribute('data-inbox-key');
    assert.ok(drawerKey, 'drawer row must carry stable data-inbox-key');
    await drawerRow.focus();
    await refreshReleases(page);
    assert.equal(await page.evaluate(() => document.activeElement?.getAttribute('data-inbox-key')), drawerKey, 'refresh must keep focus on surviving drawer row');
    await page.keyboard.press('Escape');

    // Unavailable owner-card coverage with zero cards/posts must NOT draw green "Nothing needs you"
    boardState = makeFixtureBoard({ needsCoverage: 'unavailable' });
    boardState.board.build[0].needs_you.cards = [];
    boardState.board.build[0].needs_you.posts = [];
    boardState.board.steps = [];
    await refreshReleases(page);
    await page.locator('.utb-inbox').click();
    await page.locator('[data-inbox]').waitFor();
    assert.equal(await page.locator('[data-inbox]').getAttribute('data-inbox-coverage'), 'unavailable');
    assert.ok(!(await page.locator('[data-inbox]').textContent()).includes('Nothing needs you'));
    await page.keyboard.press('Escape');

    // Restore full board for search tests
    boardState = makeFixtureBoard({
      omitted: 12,
      gaps: ['Release catalog: 12 older rows omitted to fit the reply'],
      extraRows: [{
        version: '5.0.141',
        product: 'OS',
        repo: 'os',
        date: '2026-12-02',
        at: '2026-12-02T14:22:00+08:00',
        title: 'Oldest catalog entry with <script>alert(1)</script> & refused ref',
        summary: 'Oldest catalog entry with <script>alert(1)</script> & refused ref',
        issues: ['#701', '#702', longRef, 'javascript:alert(1)'],
        publication: 'published',
        dev: null,
        edge: null,
      }],
    });
    boardState.board.work.push({ id: 'os#701', item: 'Catalog display sample', stage: 'closed' });
    delete boardState.board.build[0].release_rows.at(-1).title;
    const row144Data = boardState.board.build[0].release_rows.find(r => r.version === '5.0.144');
    row144Data.title = 'Ahead/behind diff helper';
    row144Data.summary = 'Multi-line changelog prose that should not replace compact title and issue labels.';
    row144Data.issues = ['#755'];
    row144Data.issue_names = { '#755': 'Diff markers green/red' };
    await refreshReleases(page);
    for (const viewport of [{ width: 1440, height: 900 }, { width: 411, height: 793 }]) {
      await page.setViewportSize(viewport);
      const row = page.locator('[data-release-row="5.0.141"]');
      assert.equal(await row.locator('a.rel-issue-link', { hasText: '#701' }).textContent(), '#701 (Catalog display sample)');
      assert.equal(await row.locator('a.rel-issue-link', { hasText: '#702' }).textContent(), '#702');
      assert.doesNotMatch(await row.textContent(), /Oldest catalog entry/);
      const producerRow = page.locator('[data-release-row="5.0.144"]');
      assert.equal(await producerRow.locator('.rel-row-title').textContent(), 'Ahead/behind diff helper');
      assert.equal(await producerRow.locator('a.rel-issue-link', { hasText: '#755' }).textContent(), '#755 (Diff markers green/red)');
      assert.doesNotMatch(await producerRow.textContent(), /Multi-line changelog prose/);
    }
    await page.setViewportSize({ width: 1440, height: 900 });

    // R1 Search box: filters case-insensitively by version, issue, summary across ALL rows (oldest included),
    // shows empty state on no match, restores all rows on clear
    const search = page.locator('#rel-search-q');
    assert.equal(await search.isVisible(), true);
    await search.fill('OLDEST CATALOG');
    assert.equal(await page.locator('[data-release-row]').count(), 1);
    assert.equal(await page.locator('[data-release-row="5.0.141"]').count(), 1);
    await search.fill('#755');
    assert.equal(await page.locator('[data-release-row]').count(), 1);
    assert.equal(await page.locator('[data-release-row="5.0.144"]').count(), 1);
    await search.fill('no-such-release-xyz');
    assert.equal(await page.locator('[data-release-row]').count(), 0);
    assert.equal(await page.locator('[data-releases-empty]').isVisible(), true);
    await search.fill('');
    assert.equal(await page.locator('[data-release-row]').count(), 5);

    // D48: non-blanking refresh preserves search query, focus, combobox selection, #evidence, and Show numbers open state
    await page.locator('[data-rel-chart-slot] details.ship-nums > summary').click();
    assert.equal(await page.locator('[data-rel-chart-slot] details.ship-nums').evaluate(el => el.open), true);
    await search.fill('5.0.14');
    await search.focus();
    await refreshReleases(page);
    assert.equal(await search.inputValue(), '5.0.14');
    assert.equal(await page.evaluate(() => document.activeElement?.id), 'rel-search-q');
    assert.equal(await page.locator('#evidence').evaluate(el => el.open), true);
    assert.equal(await page.locator('[data-rel-chart-slot] details.ship-nums').evaluate(el => el.open), true, 'Show numbers disclosure must stay open across refresh');
    await page.locator('[data-rel-chart-slot] details.ship-nums > summary').focus();
    await refreshReleases(page);
    assert.equal(await page.locator('[data-rel-chart-slot] details.ship-nums').evaluate(el => el.open), true);
    assert.equal(await page.evaluate(() => document.activeElement?.getAttribute('data-focus-id')), 'ship-nums-summary');
    // Day bar focus on Releases must survive ordinary refresh by day key.
    const focusedRelDayBar = page.locator('[data-rel-chart-slot] .ship-col[data-ship-day="2026-12-01"]');
    await focusedRelDayBar.focus();
    const relDayFocusBefore = await page.evaluate(() => document.activeElement?.getAttribute('data-focus-id'));
    assert.equal(relDayFocusBefore, 'shipped14d-day:2026-12-01');
    await refreshReleases(page);
    assert.equal(await page.evaluate(() => document.activeElement?.getAttribute('data-ship-day')), '2026-12-01', 'Releases day bar focus must survive refresh');
    assert.equal(await page.evaluate(() => document.activeElement?.getAttribute('data-focus-id')), relDayFocusBefore);
    await page.locator('[data-rel-chart-slot] details.ship-nums > summary').click();
    await search.fill('');

    // Missing coverage (all-empty history + canonical train unavailable gap) must stay 14 hatched no-data days, never 14 zeroes.
    boardState = makeFixtureBoard({ useFixtureWhere: false });
    delete boardState.board.build[0].shipped_14d;
    boardState.board.build[0].release_rows = [];
    boardState.board.build[0].release_history = {
      train_version: null,
      notes: [],
      current: {
        dev: { state: 'verified', version: '5.0.145', date: '2026-12-03' },
        edge: { state: 'verified', version: '5.0.145', date: '2026-12-03' },
      },
      history: { dev: [], edge: [] },
      gaps: ['Release notes: canonical train unavailable'],
    };
    await refreshReleases(page);
    await page.waitForFunction(() => document.querySelector('[data-releases-chart-total]')?.textContent === '0 recorded on dev · no install data today · install history incomplete');
    const emptyHistoryCols = await page.locator('[data-rel-chart-slot] .fbar-col.ship-col').evaluateAll(els => els.map(el => ({
      nodata: el.classList.contains('is-nodata'),
      zero: el.classList.contains('is-zero'),
      tip: el.getAttribute('data-tip'),
    })));
    assert.equal(emptyHistoryCols.length, 14);
    assert.ok(emptyHistoryCols.every(c => c.nodata && !c.zero && c.tip.includes('dev installs: no data')), 'all-empty history must render 14 no-data bars');
    assert.equal(await page.locator('[data-on-train]').getAttribute('data-on-train'), 'unavailable', 'equal hosts with unavailable train must not claim Nothing waiting');
    assert.equal(await page.locator('[data-on-train]').textContent(), 'Publication status unavailable');

    // On-the-train uncertainty & oldest-age precision checks on Releases:
    // (a) dev ahead of edge with no loaded OS rows: rollout distance does not certify a prepared release.
    boardState = makeFixtureBoard({ useFixtureWhere: false });
    delete boardState.board.build[0].shipped_14d;
    boardState.board.build[0].release_rows = [];
    boardState.board.build[0].release_history = {
      train_version: '5.0.145',
      notes: [],
      current: {
        dev: { state: 'verified', version: '5.0.145', date: '2026-12-03' },
        edge: { state: 'verified', version: '5.0.143', date: '2026-12-03' },
      },
      history: { dev: [], edge: [] },
      gaps: [],
    };
    await refreshReleases(page);
    await page.waitForFunction(() => document.querySelector('[data-on-train]')?.getAttribute('data-on-train') === 'uncertain');
    assert.equal(await page.locator('[data-on-train]').textContent(), 'Publication status uncertain');

    // (b) Equal host versions (5.0.145 == 5.0.145) with newer canonical train_version 5.0.146 and clipped notes:
    // without a verified prepared witness, publication status is uncertain (never Nothing waiting and never exact 1);
    // with a verified prepared 5.0.146 witness and clipped older tail, it reports bounded "at least 1".
    boardDelayMs = 150;
    boardState.board.build[0].release_history = {
      train_version: '5.0.146',
      notes: [],
      current: {
        dev: { state: 'verified', version: '5.0.145', date: '2026-12-03' },
        edge: { state: 'verified', version: '5.0.145', date: '2026-12-03' },
      },
      history: { dev: [], edge: [] },
      gaps: ['Release notes: 2 entries omitted to fit the reply'],
    };
    await refreshReleases(page);
    await page.waitForFunction(() => document.querySelector('[data-on-train]')?.getAttribute('data-on-train') === 'uncertain');
    assert.equal(await page.locator('[data-on-train]').textContent(), 'Publication status uncertain');

    boardState.board.build[0].release_history = {
      ...boardState.board.build[0].release_history,
      notes: [
        { version: '5.0.146', date: '2026-12-03', summary: 'Verified prepared tip', issues: [], publication: 'prepared' },
      ],
    };
    await refreshReleases(page);
    await page.waitForFunction(() => document.querySelector('[data-on-train]')?.getAttribute('data-on-train') === '1+');
    boardDelayMs = 0;
    assert.equal(await page.locator('[data-on-train]').textContent(), 'Awaiting publication: at least 1 prepared, not shipped yet');

    // (c) Older 5.0.144 dated note without exact timestamp + newer 5.0.145 at 15:52 -> omits exact age (never oldest 26m).
    boardState.board.build[0].release_rows = [
      {
        version: '5.0.145', product: 'OS', repo: 'os', date: '2026-12-03',
        at: '2026-12-03T15:52:00+08:00', title: 'Newer prepared', summary: 'Newer prepared',
        issues: [], publication: 'prepared', dev: 'now', edge: null,
      },
    ];
    boardState.board.build[0].release_history = {
      train_version: '5.0.145',
      notes: [
        { version: '5.0.145', date: '2026-12-03', summary: 'Newer prepared', issues: [], publication: 'prepared' },
        { version: '5.0.144', date: '2026-12-03', summary: 'Older note without exact at', issues: [], publication: 'prepared' },
        { version: '5.0.143', date: '2026-12-03', summary: 'Edge release', issues: [], publication: 'published' },
      ],
      current: {
        dev: { state: 'verified', version: '5.0.145', date: '2026-12-03' },
        edge: { state: 'verified', version: '5.0.143', date: '2026-12-03' },
      },
      history: { dev: [], edge: [] },
      gaps: [],
    };
    await refreshReleases(page);
    await page.waitForFunction(() => document.querySelector('[data-on-train]')?.getAttribute('data-on-train') === '2');
    assert.equal(await page.locator('[data-on-train]').textContent(), 'Awaiting publication: 2 prepared, not shipped yet');

    // (d) Out-of-version-order timestamps (5.0.144 at 15:52, 5.0.145 at 13:14) -> reports oldest 3h 4m, never 26m.
    boardState.board.build[0].release_rows = [
      {
        version: '5.0.145', product: 'OS', repo: 'os', date: '2026-12-03',
        at: '2026-12-03T13:14:00+08:00', title: 'Earlier timestamp newer version', summary: 'Earlier timestamp',
        issues: [], publication: 'prepared', dev: 'now', edge: null,
      },
      {
        version: '5.0.144', product: 'OS', repo: 'os', date: '2026-12-03',
        at: '2026-12-03T15:52:00+08:00', title: 'Later timestamp older version', summary: 'Later timestamp',
        issues: [], publication: 'prepared', dev: 'earlier', edge: null,
      },
      {
        version: '5.0.143', product: 'OS', repo: 'os', date: '2026-12-03',
        at: '2026-12-03T10:08:00+08:00', title: 'Edge release', summary: 'Edge release',
        issues: [], publication: 'published', dev: null, edge: 'now',
      },
    ];
    await refreshReleases(page);
    await page.waitForFunction(() => /Awaiting publication: 2 prepared, not shipped yet · oldest 3h /.test(document.querySelector('[data-on-train]')?.textContent || ''));
    const outOfOrderText = await page.locator('[data-on-train]').textContent();
    assert.match(outOfOrderText, /^Awaiting publication: 2 prepared, not shipped yet · oldest 3h \d+m$/);

    // (e) A day whose only install is still awaiting publication: counted, in the train's colour.
    boardState.board.build[0].shipped_14d = [{ date: '2026-12-03', dev: 1, edge: null, train: 1 }];
    await refreshReleases(page);
    await page.waitForFunction(() => document.querySelector('[data-releases-chart-total]')?.textContent === '1 recorded on dev · 1 today · install history incomplete');
    assert.equal(await page.locator('.sub-tabs a.sub-tab[aria-current="page"] .cnt').textContent(), '1');
    const trainDay = page.locator('[data-rel-chart-slot] .ship-col').last();
    assert.equal(await trainDay.locator('.fbar-seg.s3').count(), 1);
    assert.equal(await trainDay.locator('.fbar-seg.s1').count(), 0);
    assert.match(await trainDay.getAttribute('data-tip'), /dev installs: 1 · 0 shipped, 1 awaiting publication/);

    // a2.5 (legacy snapshot): Pod 0.23.37 as only catalog row still falls back to dated 5.0.143 OS note + coverage notice
    boardState = makeFixtureBoard({ useFixtureWhere: false });
    boardState.board.build[0].release_history = writerPayloads.fallback.release_history;
    boardState.board.build[0].release_rows = writerPayloads.fallback.release_rows;
    delete boardState.board.build[0].shipped_14d;
    await refreshReleases(page);
    await page.locator('[data-release-row="0.23.37"]').waitFor();
    assert.equal(await page.locator('[data-release-row="0.23.37"]').count(), 1, 'genuine Pod readback row retained');
    assert.match(await page.locator('[data-release-row="0.23.37"]').textContent(), /Installed tool readback/);
    assert.equal(await page.locator('[data-release-row="5.0.143"]').count(), 1, 'dated OS note fallback rendered');
    const unlabelledRelease = page.locator('[data-release-row="5.0.143"]');
    assert.doesNotMatch(await unlabelledRelease.textContent(), /Unique dated OS fallback note/);
    assert.equal(await unlabelledRelease.locator('.rel-issue-link').textContent(), '#702');
    await search.fill('Unique dated OS fallback note');
    assert.equal(await page.locator('[data-release-row="5.0.143"]').count(), 1, 'search matches fallback note summary');
    await search.fill('');
    assert.match(await page.locator('[data-releases-catalog-notice]').textContent(), /release notes|catalog/i, 'fallback coverage notice shown');

    // Untitled OS row with no usable refs renders compact neutral fallback, never prose.
    boardState.board.build[0].release_history = {
      ...writerPayloads.fallback.release_history,
      notes: [
        ...writerPayloads.fallback.release_history.notes,
        { version: '5.0.142', date: '2026-09-14', summary: 'Long untitled prose with no issue refs.', issues: [], publication: 'published' },
      ],
    };
    await refreshReleases(page);
    await page.locator('[data-release-row="5.0.142"]').waitFor();
    const neutralRelease = page.locator('[data-release-row="5.0.142"]');
    assert.equal(await neutralRelease.locator('.rel-row-title').textContent(), 'OS release');
    assert.doesNotMatch(await neutralRelease.textContent(), /Long untitled prose/);

    // a2.6 (writer-backed): observed-only dev VERSION lacking commit/manifest never promotes row to green "dev now"
    assert.equal(writerPayloads.obsOnly.release_history.current.dev.state, 'observed');
    assert.equal(writerPayloads.obsOnly.release_rows[0].dev, null);
    boardState = makeFixtureBoard({ useFixtureWhere: false });
    boardState.board.build[0].release_history = writerPayloads.obsOnly.release_history;
    boardState.board.build[0].release_rows = writerPayloads.obsOnly.release_rows;
    await refreshReleases(page);
    await page.locator('[data-release-row="5.0.145"]').waitFor();
    assert.match(await page.locator('[data-rel-train-slot]').textContent(), /VERSION observed/);
    const obsRowText = await page.locator('[data-release-row="5.0.145"]').textContent();
    assert.ok(!obsRowText.includes('dev now'), `observed-only dev must not show dev now: ${obsRowText}`);
    assert.equal(await page.locator('[data-release-row="5.0.145"] .git-done').count(), 0, 'observed-only dev must not mark done=true');

    // a2.6 (writer-backed): observed dev VERSION with earlier verified receipt preserves "dev earlier"; observed edge never promotes to "edge now"
    assert.equal(writerPayloads.obsWithPrior.release_history.current.dev.state, 'observed');
    assert.equal(writerPayloads.obsWithPrior.release_rows[0].dev, 'earlier');
    assert.equal(writerPayloads.obsWithPrior.release_history.current.edge.state, 'observed');
    assert.equal(writerPayloads.obsWithPrior.release_rows[0].edge, null);
    boardState = makeFixtureBoard({ useFixtureWhere: false });
    boardState.board.build[0].release_history = writerPayloads.obsWithPrior.release_history;
    boardState.board.build[0].release_rows = writerPayloads.obsWithPrior.release_rows;
    await refreshReleases(page);
    const priorRowText = await page.locator('[data-release-row="5.0.145"]').textContent();
    assert.ok(priorRowText.includes('dev earlier'), `observed dev with prior verified receipt must preserve dev earlier: ${priorRowText}`);
    assert.ok(!priorRowText.includes('dev now'), `must not promote to dev now: ${priorRowText}`);
    assert.ok(!priorRowText.includes('edge now'), `observed edge must not promote to edge now: ${priorRowText}`);

    // Stale / failed read shows "last read HH:MM", never fresh green installed mark
    boardState = makeFixtureBoard({ stale: true });
    await refreshReleases(page);
    await page.locator('[data-releases-stale]').waitFor();
    const staleTrain = await page.locator('[data-rel-train-slot]').textContent();
    assert.match(staleTrain, /last read 16:1[89]|last read 16:2[0-9]/);
    assert.equal(await page.locator('[data-rel-train-slot] .p-ok').count(), 0, 'stale train must not show fresh green mark');

    // Dashboard uses Board notes when the fitted catalogue only has the installed Pod row.
    // The train count needs no host facts: main's version alone says what has shipped.
    boardState = makeFixtureBoard();
    delete boardState.board.build[0].shipped_14d;
    Object.assign(boardState.board.build[0], writerPayloads.dashboardFallback,
      { shipped_14d: [{ date: '2026-12-03', dev: 1, edge: null, train: 0 }] });
    await page.goto(`${origin}/`, { waitUntil: 'load' });
    const shippedKpi = page.locator('a[data-kpi-shipped-today]');
    await shippedKpi.waitFor();
    assert.equal(await shippedKpi.locator('.kpi-val > span').textContent(), '1');
    assert.equal(await shippedKpi.locator('.kpi-val > small').textContent(), 'at least 1 in 14 days');
    assert.equal(await shippedKpi.locator('.kpi-sub').textContent(), '0 awaiting publication');
    await page.goto(`${origin}/releases`, { waitUntil: 'load' });
    await page.locator('[data-releases-view]').waitFor();
    assert.equal(await page.locator('[data-on-train]').getAttribute('data-on-train'), '0');
    assert.equal(await page.locator('[data-on-train]').textContent(), 'Nothing waiting');
    await page.goto(`${origin}/`, { waitUntil: 'load' });
    await shippedKpi.waitFor();
    assert.equal(await shippedKpi.locator('.kpi-sub').textContent(), '0 awaiting publication');

    // Installs per day come from the receipts; the train line comes from the release notes.
    boardState.board.build[0].shipped_14d = [{ date: '2026-12-03', dev: 3, edge: null, train: 2 }];
    await page.reload({ waitUntil: 'load' });
    await shippedKpi.waitFor();
    assert.equal(await shippedKpi.locator('.kpi-val > span').textContent(), '3');
    assert.equal(await shippedKpi.locator('.kpi-val > small').textContent(), 'at least 3 in 14 days');
    assert.equal(await shippedKpi.locator('.kpi-sub').textContent(), '0 awaiting publication');

    // Dashboard with all-empty release history & dev ahead of edge without OS rows:
    // shows no-data KPI and 14 hatched bars, while canonical train evidence is unavailable.
    delete boardState.board.build[0].shipped_14d;
    boardState.board.build[0].release_rows = [];
    boardState.board.build[0].release_history = {
      train_version: '5.0.145',
      notes: [],
      current: {
        dev: { state: 'verified', version: '5.0.145', date: '2026-12-03' },
        edge: { state: 'verified', version: '5.0.143', date: '2026-12-03' },
      },
      history: { dev: [], edge: [] },
      gaps: ['Release notes: canonical train unavailable'],
    };
    await page.reload({ waitUntil: 'load' });
    await shippedKpi.waitFor();
    assert.equal(await shippedKpi.locator('.kpi-val > span').textContent(), '—');
    assert.equal(await shippedKpi.locator('.kpi-val > small').textContent(), 'no release data');
    assert.equal(await shippedKpi.locator('.kpi-sub').textContent(), 'publication status unavailable');
    assert.equal(await page.locator('[data-shipped-panel] .hd-r').textContent(), '0 recorded on dev · no install data today · install history incomplete');
    assert.equal(await page.locator('[data-shipped-panel] .ship-col.is-nodata').count(), 14);

    // a7.1 (legacy snapshot): fresh published 5.0.145 note wins over stale retained prepared catalog row on both Dashboard and Releases.
    boardState = makeFixtureBoard({ useFixtureWhere: false });
    delete boardState.board.build[0].shipped_14d;
    Object.assign(boardState.board.build[0], writerPayloads.a71FreshPublished);
    await page.reload({ waitUntil: 'load' });
    await shippedKpi.waitFor();
    assert.equal(await shippedKpi.locator('.kpi-sub').textContent(), '0 awaiting publication');
    await page.goto(`${origin}/releases`, { waitUntil: 'load' });
    await page.locator('[data-releases-view]').waitFor();
    assert.equal(await page.locator('[data-on-train]').getAttribute('data-on-train'), '0');
    assert.equal(await page.locator('[data-on-train]').textContent(), 'Nothing waiting');

    // a7.1b (legacy snapshot): dev ahead of edge (5.0.146 vs 5.0.144 = 2 releases apart),
    // retained catalog keeps exact timestamp on still-prepared 5.0.146 while fresh notes supersede 5.0.145 to published ->
    // host comparison says 2 releases apart, Awaiting publication counts ONLY 1 prepared (never counting published 5.0.145).
    boardState = makeFixtureBoard({ useFixtureWhere: false });
    delete boardState.board.build[0].shipped_14d;
    Object.assign(boardState.board.build[0], writerPayloads.a71RetainedTimestamp);
    await page.reload({ waitUntil: 'load' });
    await page.locator('[data-releases-view]').waitFor();
    assert.ok((await page.locator('[data-rel-train-slot]').textContent()).includes('2 releases apart'), 'host comparison stays 2 releases apart');
    assert.equal(await page.locator('[data-on-train]').getAttribute('data-on-train'), '1');
    assert.match(await page.locator('[data-on-train]').textContent(), /^Awaiting publication: 1 prepared, not shipped yet · oldest 3h \d+m$/);

    // a7.1d (legacy snapshot): dev ahead of edge (5.0.145 vs 5.0.144 = 1 release apart),
    // stale retained catalog has 5.0.145 prepared, fresh notes supersede 5.0.145 to published ->
    // host comparison says 1 release apart, Awaiting publication says Nothing waiting / 0 awaiting publication on both pages.
    boardState = makeFixtureBoard({ useFixtureWhere: false });
    delete boardState.board.build[0].shipped_14d;
    Object.assign(boardState.board.build[0], writerPayloads.a71DevAheadAllPublished);
    await page.reload({ waitUntil: 'load' });
    await page.locator('[data-releases-view]').waitFor();
    assert.ok((await page.locator('[data-rel-train-slot]').textContent()).includes('1 release apart'), 'host comparison stays 1 release apart');
    assert.equal(await page.locator('[data-on-train]').getAttribute('data-on-train'), '0');
    assert.equal(await page.locator('[data-on-train]').textContent(), 'Nothing waiting');
    await page.goto(`${origin}/`, { waitUntil: 'load' });
    await shippedKpi.waitFor();
    assert.equal(await shippedKpi.locator('.kpi-sub').textContent(), '0 awaiting publication');
    await page.goto(`${origin}/releases`, { waitUntil: 'load' });
    await page.locator('[data-releases-view]').waitFor();

    // a7.1c (legacy snapshot): retained notes (canonical train unavailable) are NOT equivalent to fresh evidence.
    boardState = makeFixtureBoard({ useFixtureWhere: false });
    delete boardState.board.build[0].shipped_14d;
    Object.assign(boardState.board.build[0], writerPayloads.a71RetainedNotes);
    await page.reload({ waitUntil: 'load' });
    await page.locator('[data-releases-view]').waitFor();
    assert.equal(await page.locator('[data-on-train]').getAttribute('data-on-train'), 'uncertain');
    assert.equal(await page.locator('[data-on-train]').textContent(), 'Publication status uncertain');
    await page.goto(`${origin}/`, { waitUntil: 'load' });
    await shippedKpi.waitFor();
    assert.equal(await shippedKpi.locator('.kpi-sub').textContent(), 'publication status uncertain');

    // a7.2 (legacy snapshot): valid prior notes + malformed current heading on train & main -> uncertain train.
    boardState = makeFixtureBoard({ useFixtureWhere: false });
    delete boardState.board.build[0].shipped_14d;
    Object.assign(boardState.board.build[0], writerPayloads.a72MalformedCurrent);
    await page.reload({ waitUntil: 'load' });
    await shippedKpi.waitFor();
    assert.equal(await shippedKpi.locator('.kpi-sub').textContent(), 'publication status uncertain');
    await page.goto(`${origin}/releases`, { waitUntil: 'load' });
    await page.locator('[data-releases-view]').waitFor();
    assert.equal(await page.locator('[data-on-train]').getAttribute('data-on-train'), 'uncertain');
    assert.equal(await page.locator('[data-on-train]').textContent(), 'Publication status uncertain');

    // a7.3 baseline (legacy snapshot): dev == edge == 5.0.144 with published 5.0.145 on train & main -> 0 on train / Nothing waiting.
    boardState = makeFixtureBoard({ useFixtureWhere: false });
    delete boardState.board.build[0].shipped_14d;
    Object.assign(boardState.board.build[0], writerPayloads.a73PublishedTip);
    await page.reload({ waitUntil: 'load' });
    await page.locator('[data-releases-view]').waitFor();
    assert.equal(await page.locator('[data-on-train]').getAttribute('data-on-train'), '0');
    assert.equal(await page.locator('[data-on-train]').textContent(), 'Nothing waiting');
    await page.goto(`${origin}/`, { waitUntil: 'load' });
    await shippedKpi.waitFor();
    assert.equal(await shippedKpi.locator('.kpi-sub').textContent(), '0 awaiting publication');

    // a7.3 (legacy snapshot): without main's version the page says so and guesses nothing.
    boardState = makeFixtureBoard({ useFixtureWhere: false });
    delete boardState.board.build[0].shipped_14d;
    Object.assign(boardState.board.build[0], writerPayloads.a73MainUnavailable,
      { shipped_14d: [{ date: '2026-12-03', dev: 2, edge: null, train: null }] });
    await page.reload({ waitUntil: 'load' });
    await shippedKpi.waitFor();
    assert.equal(await shippedKpi.locator('.kpi-sub').textContent(), 'publication status uncertain');
    await page.goto(`${origin}/releases`, { waitUntil: 'load' });
    await page.locator('[data-releases-view]').waitFor();
    const unknownDay = page.locator('[data-rel-chart-slot] .ship-col').last();
    assert.match(await unknownDay.getAttribute('data-tip'), /dev installs: 2 · shipped or awaiting publication: not known/);
    assert.equal(await unknownDay.locator('.fbar-seg.s4').count(), 1);
    assert.equal(await unknownDay.locator('.fbar-seg.s1, .fbar-seg.s3').count(), 0);
    assert.equal(await page.locator('[data-on-train]').getAttribute('data-on-train'), 'uncertain');
    assert.equal(await page.locator('[data-on-train]').textContent(), 'Publication status uncertain');

    // a7.3 (legacy snapshot): with origin/main missing AND dev ahead of edge (5.0.145 vs 5.0.144),
    // host comparison still reports 1 release apart, while Awaiting publication stays uncertain (never 1+ prepared).
    boardState = makeFixtureBoard({ useFixtureWhere: false });
    delete boardState.board.build[0].shipped_14d;
    Object.assign(boardState.board.build[0], writerPayloads.a73MainUnavailableDevAhead);
    await page.reload({ waitUntil: 'load' });
    await page.locator('[data-releases-view]').waitFor();
    assert.match(await page.locator('.rel-link').textContent(), /1 release apart/);
    assert.equal(await page.locator('[data-on-train]').getAttribute('data-on-train'), 'uncertain');
    assert.equal(await page.locator('[data-on-train]').textContent(), 'Publication status uncertain');
    await page.goto(`${origin}/`, { waitUntil: 'load' });
    await shippedKpi.waitFor();
    assert.equal(await shippedKpi.locator('.kpi-sub').textContent(), 'publication status uncertain');

    // A stale snapshot keeps its days, but does not certify the train.
    boardState = makeFixtureBoard({ useFixtureWhere: false });
    Object.assign(boardState.board.build[0], writerPayloads.writerStaleSnapshot,
      { shipped_14d: [{ date: '2026-12-02', dev: 1, edge: null, train: 0 }] });
    for (const [path, view, train] of [['/releases', '[data-releases-chart-total]', '[data-on-train]'], ['/', '[data-shipped-panel] .hd-r', 'a[data-kpi-shipped-today] .kpi-sub']]) {
      await page.goto(origin + path, { waitUntil: 'load' });
      await page.locator(train).waitFor();
      assert.equal(await page.locator(view).textContent(), '1 recorded on dev · no install data today · install history incomplete');
      assert.match(await page.locator(train).textContent(), /^publication status uncertain$/i);
    }

    // Dashboard Shipped today KPI click & keyboard activation open /releases?today=1 filtered to China today
    // on a board day with both today's and older release rows, while preserving unfiltered Show all link (/releases).
    boardState = makeFixtureBoard({
      extraRows: [
        {
          version: '5.0.140', product: 'OS', repo: 'os', date: '2026-12-02',
          at: '2026-12-02T14:22:00+08:00', title: 'Yesterday release', summary: 'Yesterday release', issues: [], publication: 'published',
        },
        {
          version: '5.0.139', product: 'OS', repo: 'os', date: '2026-12-01',
          at: '2026-12-01T10:00:00+08:00', title: 'Older release one', summary: 'Older release one', issues: [], publication: 'published',
        },
        {
          version: '5.0.138', product: 'OS', repo: 'os', date: '2026-11-30',
          at: '2026-11-30T09:00:00+08:00', title: 'Older release two', summary: 'Older release two', issues: [], publication: 'published',
        },
      ],
    });
    await page.goto(`${origin}/`, { waitUntil: 'load' });
    await page.locator('html[data-ready="1"]').waitFor();
    await page.locator('a.kpi-card[data-kpi-shipped-today]').waitFor();
    await Promise.all([
      page.waitForURL(`${origin}/releases`),
      page.locator('a[data-show-all="releases"]').click(),
    ]);
    await page.locator('[data-release-row="5.0.140"]').waitFor();
    await page.goto(`${origin}/`, { waitUntil: 'load' });
    // Click Shipped today KPI -> navigates to /releases?today=1 filtered to 2026-12-03
    await Promise.all([
      page.waitForURL(`${origin}/releases?today=1`),
      page.locator('a.kpi-card[data-kpi-shipped-today]').click(),
    ]);
    await page.locator('[data-releases-view]').waitFor();
    assert.equal(await page.locator('[data-release-row="5.0.140"]').count(), 0, 'KPI click ?today=1 hides yesterday row');
    assert.equal(await page.locator('[data-release-row]').count(), 4);
    // Keyboard activation (focus + Enter) also opens /releases?today=1
    await page.goto(`${origin}/`, { waitUntil: 'load' });
    await page.locator('a.kpi-card[data-kpi-shipped-today]').waitFor();
    await page.locator('a.kpi-card[data-kpi-shipped-today]').focus();
    await Promise.all([
      page.waitForURL(`${origin}/releases?today=1`),
      page.keyboard.press('Enter'),
    ]);
    await page.locator('[data-releases-view]').waitFor();
    assert.equal(await page.locator('[data-release-row="5.0.140"]').count(), 0);
    assert.equal(await page.locator('[data-release-row]').count(), 4);

    // Long strings (64-char SHA, long issue ref) wrap inside boxes at 411 px without horizontal overflow
    await page.setViewportSize({ width: 411, height: 793 });
    boardState = makeFixtureBoard({
      extraRows: [{
        version: '5.0.141', product: 'OS', repo: 'os', date: '2026-12-03',
        at: '2026-12-03T07:00:00+08:00', title: 'Long-unbroken-token-' + 'x'.repeat(120),
        summary: 'Long-unbroken-token-' + 'x'.repeat(120), issues: [longRef], publication: 'published',
      }],
    });
    boardState.board.build[0].release_history.current.dev.commit = longSha;
    await page.goto(`${origin}/releases#evidence`, { waitUntil: 'load' });
    await page.locator('[data-releases-view]').waitFor();
    const overflow411 = await page.evaluate(() => ({
      docOver: document.documentElement.scrollWidth - window.innerWidth,
      rowOver: Math.max(0, ...[...document.querySelectorAll('[data-release-row]')].map(r => r.scrollWidth - r.clientWidth)),
      evOver: Math.max(0, ...[...document.querySelectorAll('#evidence dd')].map(d => d.scrollWidth - d.clientWidth)),
    }));
    assert.ok(overflow411.docOver <= 1, `411 px document overflow: ${JSON.stringify(overflow411)}`);
    assert.ok(overflow411.rowOver <= 1, `411 px release row overflow: ${JSON.stringify(overflow411)}`);
    assert.ok(overflow411.evOver <= 1, `411 px evidence overflow: ${JSON.stringify(overflow411)}`);

    assert.deepEqual(unexpectedPageErrors, [], `pageErrors: ${unexpectedPageErrors}`);
    assert.deepEqual(diag.consoleErrors, [], `consoleErrors: ${diag.consoleErrors}`);
    assert.deepEqual(diag.failedAssets, [], `failedAssets: ${diag.failedAssets}`);
    await ctx.close();
  });
}

async function runRefusal() {
  // PoD#2 (R3, a2.1): 403 + 503 together -> 200 + 503 -> local expiry -> 200 + 200 restores inbox & freshness.
  let boardReply = { status: 200, body: makeFixtureBoard() };
  let answersReply = { status: 200, body: makeFixtureAnswers() };
  await withWorkBrowser(startHarnessServer({
    boardResponder: () => boardReply,
    answersResponder: () => answersReply,
  }), async (browser, origin) => {
    const { ctx, page, diag } = await openWorkPage(browser, origin, { installClockIso: FIXED_NOW_ISO });

    await page.goto(`${origin}/releases`, { waitUntil: 'load' });
    await page.locator('html[data-ready="1"]').waitFor();
    await page.locator('[data-release-row="5.0.145"]').waitFor();
    await waitReaderIdle(page);
    assert.equal(await page.locator('.utb-inbox').getAttribute('data-inbox-count'), '5', 'initial authorized inbox count is 5');

    // Step 1: 403 on answers + 503 on board together -> withdraws inbox & marks auth denied
    boardReply = { status: 503, body: { ok: false } };
    answersReply = { status: 403, body: { ok: false } };
    await page.clock.fastForward(30000);
    await page.locator('[data-releases-unavailable="1"]').waitFor();
    assert.equal(await page.locator('.utb-inbox').getAttribute('data-inbox-count'), '0', '403+503 withdraws inbox count');

    // Step 2: 200 on board + 503 on answers -> partial success MUST keep refusal latched (a2.1)
    boardReply = { status: 200, body: makeFixtureBoard() };
    answersReply = { status: 503, body: { ok: false } };
    {
      const boardDone = page.waitForResponse(r => new URL(r.url()).searchParams.get('view') === 'board' && r.status() === 200);
      const answersDone = page.waitForResponse(r => new URL(r.url()).searchParams.get('view') === 'answers' && r.status() === 503);
      await page.locator('[data-work-refresh]').click();
      const [boardRes] = await Promise.all([boardDone, answersDone]);
      await boardRes.finished();
      await flushUiTurn(page);
    }
    assert.equal(await page.locator('[data-releases-unavailable="1"]').count(), 1, '200+503 must keep auth denial latched');
    assert.equal(await page.locator('.utb-inbox').getAttribute('data-inbox-count'), '0', '200+503 keeps inbox withdrawn');

    // Step 3: 403 on board + 200 on answers -> still latched
    boardReply = { status: 403, body: { ok: false } };
    answersReply = { status: 200, body: makeFixtureAnswers() };
    {
      const boardDone = page.waitForResponse(r => new URL(r.url()).searchParams.get('view') === 'board' && r.status() === 403);
      await page.locator('[data-work-refresh]').click();
      await boardDone;
      await flushUiTurn(page);
    }
    assert.equal(await page.locator('[data-releases-unavailable="1"]').count(), 1, '403+200 keeps auth denial latched');

    // Step 4: One refresh where EVERY read succeeds (200 + 200) clears refusal and restores page & inbox
    boardReply = { status: 200, body: makeFixtureBoard() };
    answersReply = { status: 200, body: makeFixtureAnswers() };
    await page.locator('[data-work-refresh]').click();
    await page.locator('[data-release-row="5.0.145"]').waitFor();
    assert.equal(await page.locator('[data-releases-unavailable="1"]').count(), 0);
    assert.equal(await page.locator('.utb-inbox').getAttribute('data-inbox-count'), '5', 'full 200+200 refresh restores inbox count');

    assert.deepEqual(diag.pageErrors, [], `pageErrors: ${diag.pageErrors}`);
    await ctx.close();
  });
}

async function runChartAndCombobox() {
  // PoD#5 (a2.8, a2.10, D56, D93/D94): two-colour chart with a no-data day (null), zero days, the last three days
  // partly awaiting publication, and today (7); D56 combobox width matches widest option at narrow width; alignment sweep > 0 measured controls.
  const distinctDays = [
    ['2026-11-20', 'Fri 20 Nov', '20', null],
    ['2026-11-21', 'Sat 21 Nov', '21', 0],
    ['2026-11-22', 'Sun 22 Nov', '22', 0],
    ['2026-11-23', 'Mon 23 Nov', '23', 4],
    ['2026-11-24', 'Tue 24 Nov', '24', 5],
    ['2026-11-25', 'Wed 25 Nov', '25', 3],
    ['2026-11-26', 'Thu 26 Nov', '26', 6],
    ['2026-11-27', 'Fri 27 Nov', '27', 4],
    ['2026-11-28', 'Sat 28 Nov', '28', 0],
    ['2026-11-29', 'Sun 29 Nov', '29', 2],
    ['2026-11-30', 'Mon 30 Nov', '30', 5],
    ['2026-12-01', 'Tue 1 Dec', '01', 8],
    ['2026-12-02', 'Wed 2 Dec', '02', 6],
    ['2026-12-03', 'Thu 3 Dec', '03', 7],
  ].map(([date, label, dd, dev], i) => ({ date, label, dd, dev, train: dev === null ? null : i > 10 ? 2 : 0, edge: i === 13 ? 1 : null }));
  const board = makeFixtureBoard({
    extraRows: [{
      version: '5.0.141', product: 'OS', repo: 'example-very-wide-project-name',
      date: '2026-12-03', at: '2026-12-03T07:00:00+08:00', title: 'Wide project option', summary: 'Wide project option', issues: [], publication: 'published',
    }],
  });
  board.board.build[0].shipped_14d = distinctDays;
  await withWorkBrowser(startHarnessServer({ boardResponder: () => ({ status: 200, body: board }) }), async (browser, origin) => {
    // Desktop chart geometry & scale verification (D93/D94), alignment states (a2.8), and D86 wide-column date picker proof
    const { ctx, page, diag } = await openWorkPage(browser, origin, { freezeClock: true });
    await page.goto(`${origin}/releases`, { waitUntil: 'load' });
    await page.locator('html[data-ready="1"]').waitFor();
    await page.locator('[data-releases-view]').waitFor();
    await page.evaluate(() => document.fonts.ready);

    // D93/D94: folded "Show numbers" starts closed; verify geometry, axis alignment, labels on today & busiest only, hatch, tooltips.
    const chartGeom = await page.evaluate(() => {
      const chart = document.querySelector('[data-fluid-chart="shipped14d"]');
      if (!chart) return { ok: false, reason: 'no shipped14d chart' };
      const plot = chart.querySelector('.fchart-plot');
      const grid = chart.querySelector('.fgrid');
      const axis = chart.querySelector('.ship-axis');
      const disc = chart.querySelector('details.ship-nums');
      const plotRect = plot.getBoundingClientRect();
      const gridRect = grid.getBoundingClientRect();
      const legendCount = chart.querySelectorAll('.fchart-legend').length;
      const axisLabels = [...(axis?.querySelectorAll('span') || [])].slice(1).map(sp => {
        const r = sp.getBoundingClientRect();
        return { label: sp.textContent.trim(), isToday: sp.classList.contains('is-today'), cx: (r.left + r.right) / 2, width: r.width };
      });
      const ticks = [...chart.querySelectorAll('.fy span')].map(t => {
        const r = t.getBoundingClientRect();
        return { val: Number(t.textContent.trim()), cy: (r.top + r.bottom) / 2 };
      }).sort((a, b) => a.val - b.val);
      const gridLines = [...chart.querySelectorAll('.fgrid i')].map(g => {
        const r = g.getBoundingClientRect();
        return { left: r.left, right: r.right, y: r.bottom };
      });
      const cols = [...chart.querySelectorAll('.fbar-col.ship-col')].map(col => {
        const cr = col.getBoundingClientRect();
        const s3 = col.querySelector('.fbar-seg.s3');
        const s1 = col.querySelector('.fbar-seg.s1');
        const val = col.querySelector('.fbar-val');
        const nodata = col.querySelector('.ship-nodata');
        const rectObj = el => {
          if (!el) return null;
          const r = el.getBoundingClientRect();
          return { top: r.top, bottom: r.bottom, height: r.height, color: getComputedStyle(el).backgroundColor };
        };
        return {
          left: cr.left,
          right: cr.right,
          width: cr.width,
          cx: (cr.left + cr.right) / 2,
          role: col.getAttribute('role'),
          tabindex: col.getAttribute('tabindex'),
          ariaLabel: col.getAttribute('aria-label'),
          tip: col.getAttribute('data-tip'),
          isToday: col.classList.contains('is-today'),
          isBusiest: col.classList.contains('is-busiest'),
          isNodata: col.classList.contains('is-nodata'),
          isZero: col.classList.contains('is-zero'),
          valText: val ? val.textContent.trim() : null,
          valBottom: val ? val.getBoundingClientRect().bottom : null,
          hasNodataHatch: Boolean(nodata),
          train: rectObj(s3),
          shipped: rectObj(s1),
        };
      });
      return {
        ok: true,
        discOpenInitially: Boolean(disc?.open),
        discSummary: disc?.querySelector('summary')?.textContent.trim() || '',
        legendCount,
        plotTop: plotRect.top,
        plotBottom: plotRect.bottom,
        gridTop: gridRect.top,
        gridBottom: gridRect.bottom,
        gridHeight: gridRect.height,
        axisLabels,
        ticks,
        gridLines,
        cols,
      };
    });
    assert.equal(chartGeom.ok, true);
    assert.equal(chartGeom.discOpenInitially, false, 'Show numbers disclosure must start closed');
    assert.equal(chartGeom.discSummary, 'Show numbers');
    assert.equal(chartGeom.legendCount, 1, 'two colours need a legend');
    await assertReleaseSeriesColours(page, 'shipped14d');

    // Open "Show numbers" disclosure and verify the rows + table alignment + no-data cell
    await page.locator('[data-fluid-chart="shipped14d"] details.ship-nums > summary').click();
    const tableGeom = await page.evaluate(() => {
      const chart = document.querySelector('[data-fluid-chart="shipped14d"]');
      const disc = chart.querySelector('details.ship-nums');
      const tableHeads = [...chart.querySelectorAll('.chart-tbl thead th')].slice(1).map(th => {
        const r = th.getBoundingClientRect();
        return { label: th.textContent.trim(), title: th.querySelector('abbr')?.getAttribute('title') || '', cx: (r.left + r.right) / 2, width: r.width };
      });
      const tableRows = [...chart.querySelectorAll('.chart-tbl tbody tr')].map(tr => ({
        name: tr.querySelector('th')?.textContent.trim() || '',
        cells: [...tr.querySelectorAll('td')].map(td => ({
          text: td.textContent.trim(),
          cx: (td.getBoundingClientRect().left + td.getBoundingClientRect().right) / 2,
        })),
      }));
      return { open: Boolean(disc?.open), tableHeads, tableRows };
    });
    assert.equal(tableGeom.open, true);
    assert.deepEqual(tableGeom.tableRows.map(r => r.name), ['dev', 'shipped', 'awaiting publication', 'edge']);
    assert.deepEqual(
      tableGeom.tableRows.slice(0, 3).map(row => row.cells.map(c => c.text)),
      [d => d.dev, d => d.dev - d.train, d => d.train].map(value =>
        distinctDays.map(d => (d.dev === null ? '—no data' : String(value(d))))),
    );
    // Close disclosure back before alignment check
    await page.locator('[data-fluid-chart="shipped14d"] details.ship-nums > summary').click();

    // Absolute scale: top = 8, ticks = [0, 2, 4, 6, 8], gridlines align to [2, 4, 6, 8]
    const scaleTop = 8;
    const baseline = chartGeom.gridBottom;
    const plotH = chartGeom.gridHeight;
    assert.ok(plotH >= 140, `expected real plot height, got ${plotH}`);
    assert.ok(Math.abs(chartGeom.gridTop - (chartGeom.plotTop + 18)) <= 1.5, 'grid top aligns below 18px plot padding');
    assert.ok(Math.abs(baseline - chartGeom.plotBottom) <= 1.5, 'grid bottom aligns with plot baseline');
    assert.deepEqual(chartGeom.ticks.map(t => t.val), [0, 2, 4, 6, 8]);
    for (const tick of chartGeom.ticks) {
      const expectedY = baseline - (tick.val / scaleTop) * plotH;
      assert.ok(Math.abs(tick.cy - expectedY) <= 1.5, `tick ${tick.val} Y ${tick.cy} vs expected ${expectedY}`);
    }
    assert.equal(chartGeom.gridLines.length, 4, 'four non-zero horizontal gridlines');
    const gridTicks = [2, 4, 6, 8];
    for (let i = 0; i < gridTicks.length; i++) {
      const expectedY = baseline - (gridTicks[i] / scaleTop) * plotH;
      const gl = chartGeom.gridLines[i];
      assert.ok(Math.abs(gl.y - expectedY) <= 1.5, `gridline ${gridTicks[i]} Y ${gl.y} vs expected ${expectedY}`);
      assert.ok(Math.abs(gl.left - chartGeom.cols[0].left) <= 1.5, 'gridline starts at first plot column');
      assert.ok(Math.abs(gl.right - chartGeom.cols[13].right) <= 1.5, 'gridline ends at last plot column');
    }

    // Per-day bars: labels only on today (index 13; a day without data leaves the busiest one open), hatched no-data (index 0), baseline zero days, axis alignment
    for (let i = 0; i < distinctDays.length; i++) {
      const day = distinctDays[i];
      const col = chartGeom.cols[i];
      const ax = chartGeom.axisLabels[i];
      const th = tableGeom.tableHeads[i];
      assert.equal(ax.label, day.dd);
      assert.equal(th.label, day.dd);
      assert.equal(th.title, day.label);
      assert.ok(Math.abs(col.cx - ax.cx) <= 1.5, `day ${day.dd} plot center ${col.cx} vs axis center ${ax.cx}`);
      assert.ok(Math.abs(col.cx - th.cx) <= 1.5, `day ${day.dd} plot center ${col.cx} vs table head ${th.cx}`);
      assert.equal(col.role, 'img');
      assert.equal(col.tabindex, '0');
      assert.equal(col.tip, col.ariaLabel);
      const shipped = day.dev - day.train;
      const wantLabel = `${day.label}: dev installs: ${day.dev ?? 'no data'}${day.dev ? ` · ${shipped} shipped, ${day.train} awaiting publication` : ''} · edge installs recorded: ${day.edge ?? 'no data'}${i === 13 ? ' · today' : ''}`;
      assert.equal(col.ariaLabel, wantLabel);
      if (day.dev === null) {
        assert.equal(col.isNodata, true);
        assert.equal(col.hasNodataHatch, true);
        assert.equal(col.shipped, null);
        assert.equal(col.valText, null);
      } else if (day.dev === 0) {
        assert.equal(col.isZero, true);
        assert.equal(col.shipped, null);
        assert.equal(col.valText, null);
      } else {
        assert.ok(col.shipped, `day ${day.dd} missing shipped segment`);
        const expShipH = (shipped / scaleTop) * plotH;
        assert.ok(Math.abs(col.shipped.height - expShipH) <= 1.5, `day ${day.dd} shipped height ${col.shipped.height} vs ${expShipH}`);
        assert.ok(Math.abs(col.shipped.bottom - baseline) <= 1.5, `day ${day.dd} shipped sits at baseline`);
        assert.equal(Boolean(col.train), day.train > 0, `day ${day.dd} train segment`);
        if (col.train) {
          assert.ok(Math.abs(col.train.height - (day.train / scaleTop) * plotH) <= 1.5, `day ${day.dd} train height`);
          assert.ok(col.train.bottom <= col.shipped.top + 0.5, `day ${day.dd} train sits on top of shipped`);
        }
        if (i === 13) {
          assert.equal(col.valText, String(day.dev), `day ${day.dd} expected visible value label`);
          assert.ok(col.valBottom <= (col.train ?? col.shipped).top + 0.5, `day ${day.dd} label sits above bar`);
        } else {
          assert.equal(col.valText, null, `day ${day.dd} non-today bar must omit value label`);
        }
      }
    }

    // Alignment sweep in closed, open combobox, open datepicker, invalid datepicker states (a2.8)
    const closedAlign = await checkPageAlignment(page);
    assert.ok(closedAlign.controls > 0, `expected > 0 measured controls, got ${closedAlign.controls}`);
    assert.deepEqual(closedAlign.faults, [], `closed alignment faults: ${closedAlign.faults}`);

    // Open project combobox
    await page.locator('[data-t-sel-trigger]').click();
    await page.locator('[data-t-sel-list]:not([hidden])').waitFor();
    const openComboAlign = await checkPageAlignment(page);
    assert.ok(openComboAlign.controls > 0);
    assert.deepEqual(openComboAlign.faults, [], `open combobox alignment faults: ${openComboAlign.faults}`);
    await page.keyboard.press('Escape');

    // D86 wide-column proof on non-touch viewports (1440 and 3440): field stays 200 px and open calendar matches it
    for (const [vw, vh] of [[1440, 900], [3440, 1440]]) {
      await page.setViewportSize({ width: vw, height: vh });
      await page.locator('[data-t-date-toggle]').click();
      await page.locator('.t-date-cal:not([hidden])').waitFor();
      const d86 = await page.evaluate(() => {
        const box = document.querySelector('[data-t-date] .t-date-box').getBoundingClientRect();
        const cal = document.querySelector('[data-t-date] .t-date-cal').getBoundingClientRect();
        return { boxW: Math.round(box.width), calW: Math.round(cal.width) };
      });
      assert.equal(d86.boxW, 200, `${vw}x${vh} D86 date field width must stay 200 px: ${JSON.stringify(d86)}`);
      assert.equal(d86.calW, d86.boxW, `${vw}x${vh} D86 open calendar width must match field: ${JSON.stringify(d86)}`);
      if (vw === 1440) {
        const openDateAlign = await checkPageAlignment(page);
        assert.ok(openDateAlign.controls > 0);
        assert.deepEqual(openDateAlign.faults, [], `open datepicker alignment faults: ${openDateAlign.faults}`);
      }
      await page.keyboard.press('Escape');
    }

    // Invalid date state alignment check
    await page.setViewportSize({ width: 1440, height: 900 });
    const dateInput = page.locator('[data-t-date] .t-date-input');
    await dateInput.fill('not-a-date');
    await dateInput.press('Enter');
    await page.locator('[data-t-date] .t-date-input[aria-invalid="true"]').waitFor();
    const invalidDateAlign = await checkPageAlignment(page);
    assert.ok(invalidDateAlign.controls > 0);
    assert.deepEqual(invalidDateAlign.faults, [], `invalid datepicker alignment faults: ${invalidDateAlign.faults}`);

    // D56 narrow width combobox check: trigger width >= widest option text & listbox matches trigger width without clipping
    await page.setViewportSize({ width: 411, height: 793 });
    await page.locator('[data-t-sel-trigger]').click();
    await page.locator('[data-t-sel-list]:not([hidden])').waitFor();
    const d56 = await page.evaluate(() => {
      const btn = document.querySelector('[data-t-sel-trigger]');
      const list = document.querySelector('[data-t-sel-list]');
      const opts = [...list.querySelectorAll('[role="option"]')];
      const br = btn.getBoundingClientRect(), lr = list.getBoundingClientRect();
      return {
        btnW: br.width,
        listW: lr.width,
        clippedOpts: opts.filter(o => o.scrollWidth > o.clientWidth + 1).length,
        inViewport: lr.left >= -0.5 && lr.right <= window.innerWidth + 0.5,
      };
    });
    assert.ok(Math.abs(d56.btnW - d56.listW) <= 1.5, `D56 trigger vs list width mismatch: ${JSON.stringify(d56)}`);
    assert.equal(d56.clippedOpts, 0, `D56 options clipped: ${JSON.stringify(d56)}`);
    assert.equal(d56.inViewport, true, `D56 list outside 411 px viewport: ${JSON.stringify(d56)}`);

    assert.deepEqual(diag.pageErrors, [], `pageErrors: ${diag.pageErrors}`);
    await ctx.close();
  });
}

async function runSlowPaint() {
  await withWorkBrowser(startHarnessServer({ delayBoardMs: 400 }), async (browser, origin) => {
    const { ctx, page, diag } = await openWorkPage(browser, origin, { freezeClock: true });
    await page.goto(`${origin}/releases`, { waitUntil: 'domcontentloaded' });
    // Before API finishes, head stylesheets are already present, zero inline <style>, styled mount frame visible
    const early = await page.evaluate(() => ({
      inlineStyles: document.querySelectorAll('style').length,
      links: [...document.querySelectorAll('link[rel="stylesheet"]')].map(l => l.getAttribute('href')),
      bg: getComputedStyle(document.body).backgroundColor,
    }));
    assert.equal(early.inlineStyles, 0);
    assert.ok(early.links.some(h => h.includes('ce-releases.css')));
    assert.notEqual(early.bg, 'rgb(255, 255, 255)');
    await page.locator('[data-releases-view]').waitFor();
    assert.deepEqual(diag.pageErrors, []);
    await ctx.close();
  });
}

async function runScreens(group) {
  const targets = filterWorkScreens(group);
  const board = makeFixtureBoard({ extraRows: group === 'touch' ? [{
    version: '5.0.141',
    product: 'OS',
    repo: 'os',
    date: '2026-12-02',
    at: '2026-12-02T14:22:00+08:00',
    title: 'Linked issues',
    issues: ['#701', '#702'],
    publication: 'published',
  }] : [] });
  await withWorkBrowser(startHarnessServer({ boardResponder: () => ({ status: 200, body: board }) }), async (browser, origin) => {
    for (const [w, h] of targets) {
      const touch = TOUCH.has(w);
      const { ctx, page, diag } = await openWorkPage(browser, origin, { width: w, height: h, touch, dark: true, freezeClock: true });
      await page.goto(`${origin}/releases`, { waitUntil: 'load' });
      await page.locator('html[data-ready="1"]').waitFor();
      await page.locator('[data-releases-view]').waitFor();
      await page.evaluate(() => document.fonts.ready);

      if (touch && group === 'touch') {
        const issueLinks = page.locator('[data-release-row="5.0.141"] .rel-issue-link');
        await issueLinks.nth(1).waitFor();
        const compact = await compactTouchLayout(page, {
          root: '[data-page-root]', controls: '[data-release-row="5.0.141"] :is(.rel-issues, .rel-issue-link)',
        });
        assert.equal(compact.n.controls, 3);
        assert.deepEqual(compact.faults, [], 'release issue links must stay compact on touch');
        await issueLinks.first().scrollIntoViewIfNeeded();
        const owners = await issueLinks.evaluateAll(([left, right]) => {
          const a = left.getBoundingClientRect();
          const b = right.getBoundingClientRect();
          const middle = (a.right + b.left) / 2;
          const y = a.top + a.height / 2;
          return [-1, 1].map(offset => document.elementFromPoint(middle + offset, y)?.closest('a')?.textContent);
        });
        assert.deepEqual(owners, ['#701', '#702'], 'each issue link must own its side of the invisible hit area');
      }
      if (touch) {
        const compact = await compactTouchLayout(page, { root: '[data-page-root]' });
        assert.ok(compact.n.controls > 0);
        assert.deepEqual(compact.faults, []);
      }
      const layout = await runLayoutV3Check(page, w, h);
      assert.deepEqual(layout.faults || [], [], `${w}x${h} layout faults: ${JSON.stringify(layout.faults)}`);

      // a2.9: default state alignment + verify changed Releases controls were measured
      const restAlign = await checkPageAlignment(page);
      assert.ok(restAlign.controls > 0, `${w}x${h}: expected > 0 measured controls`);
      assert.deepEqual(restAlign.faults, [], `${w}x${h} rest alignment faults: ${JSON.stringify(restAlign.faults)}`);
      const restNames = new Set(restAlign.rows.map(r => r.name));
      for (const req of ['select', 'date field', 'text field', 'disclosure']) {
        assert.ok(restNames.has(req), `${w}x${h} rest sweep must measure ${req}: ${JSON.stringify([...restNames])}`);
      }

      // Open Machine evidence fold first, then Needs you drawer (clicking outside .utb dismisses drawer) + focused/pressed check
      await page.locator('#evidence > summary').click();
      assert.equal(await page.locator('#evidence').evaluate(el => el.open), true);
      await page.locator('.utb-inbox').click();
      await page.locator('[data-inbox]').waitFor();
      await page.locator('#evidence > summary').focus();
      const drawerFoldAlign = await checkPageAlignment(page, {
        forcePseudo: [{ selector: '#evidence > summary, [data-inbox] [data-inbox-toggle]', states: ['active'] }],
      });
      assert.ok(drawerFoldAlign.forcedCount > 0, `${w}x${h}: expected pressed controls forced`);
      assert.deepEqual(drawerFoldAlign.faults, [], `${w}x${h} open drawer/fold alignment faults: ${JSON.stringify(drawerFoldAlign.faults)}`);
      assert.ok(drawerFoldAlign.rows.some(r => r.name === 'inbox group'), `${w}x${h} must measure open inbox group`);
      await page.locator('[data-inbox] [data-inbox-toggle]').click();

      // Open project combobox + focused option + pressed trigger/option
      await page.locator('[data-t-sel-trigger]').click();
      await page.locator('[data-t-sel-list]:not([hidden])').waitFor();
      await page.locator('[data-t-sel-opt]').first().focus();
      const comboAlign = await checkPageAlignment(page, {
        forcePseudo: [{ selector: '[data-t-sel-trigger], [data-t-sel-opt]', states: ['active'] }],
      });
      assert.ok(comboAlign.forcedCount > 0);
      assert.deepEqual(comboAlign.faults, [], `${w}x${h} open combobox alignment faults: ${JSON.stringify(comboAlign.faults)}`);
      assert.ok(comboAlign.rows.some(r => r.name === 'select' && r.state.includes('expanded')), `${w}x${h} must measure expanded select`);
      assert.ok(comboAlign.rows.some(r => r.name === 'select option'), `${w}x${h} must measure select options`);
      await page.keyboard.press('Escape');

      // Open date picker + focused day + pressed calendar controls (+ D86 200 px check ONLY on non-touch wide viewports)
      await page.locator('[data-t-date-toggle]').click();
      await page.locator('.t-date-cal:not([hidden])').waitFor();
      if (!touch && w >= 1280) {
        const d86 = await page.evaluate(() => {
          const box = document.querySelector('[data-t-date] .t-date-box').getBoundingClientRect();
          const cal = document.querySelector('[data-t-date] .t-date-cal').getBoundingClientRect();
          return { boxW: Math.round(box.width), calW: Math.round(cal.width) };
        });
        assert.equal(d86.boxW, 200, `${w}x${h} D86 date field width must stay 200 px: ${JSON.stringify(d86)}`);
        assert.equal(d86.calW, d86.boxW, `${w}x${h} D86 open calendar width must match field: ${JSON.stringify(d86)}`);
      }
      await page.locator('.t-date-day').first().focus();
      const dateOpenAlign = await checkPageAlignment(page, {
        forcePseudo: [{ selector: '.t-date-day, .t-date-nav', states: ['active'] }],
      });
      assert.ok(dateOpenAlign.forcedCount > 0);
      assert.deepEqual(dateOpenAlign.faults, [], `${w}x${h} open datepicker alignment faults: ${JSON.stringify(dateOpenAlign.faults)}`);
      for (const req of ['calendar day', 'calendar head', 'calendar arrow']) {
        assert.ok(dateOpenAlign.rows.some(r => r.name === req), `${w}x${h} must measure ${req}`);
      }
      await page.keyboard.press('Escape');

      // Invalid date picker + focused input
      const dateInput = page.locator('[data-t-date] .t-date-input');
      await dateInput.fill('not-a-date');
      await dateInput.press('Enter');
      await page.locator('[data-t-date] .t-date-input[aria-invalid="true"]').waitFor();
      await dateInput.focus();
      const invalidAlign = await checkPageAlignment(page, {
        forcePseudo: [{ selector: '[data-t-date] .t-date-box', states: ['focus-within'] }],
      });
      assert.deepEqual(invalidAlign.faults, [], `${w}x${h} invalid datepicker alignment faults: ${JSON.stringify(invalidAlign.faults)}`);
      assert.ok(invalidAlign.rows.some(r => r.name === 'date field' && r.state.includes('invalid')), `${w}x${h} must measure invalid date field`);

      // Served font check
      const topFont = await topPlatformFontFamily(page);
      assert.match(topFont, /SourceCodeVF|Source Code Pro/i, `${w}x${h}: expected served SourceCodeVF, got ${topFont}`);

      assert.deepEqual(diag.pageErrors, [], `${w}x${h} pageErrors`);
      assert.deepEqual(diag.consoleErrors, [], `${w}x${h} consoleErrors`);
      assert.deepEqual(diag.failedAssets, [], `${w}x${h} failedAssets`);
      await ctx.close();
    }
  });
}

async function runSummary(screenArg) {
  const ALL = [[390, 844], [411, 793], [750, 665], [1440, 900]];
  const targets = screenArg ? ALL.filter(([w, h]) => `${w}x${h}` === screenArg) : ALL;
  assert.ok(targets.length > 0, `unknown summary screen: ${screenArg}`);

  await withWorkBrowser(startHarnessServer(), async (browser, origin) => {
    for (const [w, h] of targets) {
      const touch = TOUCH.has(w);
      const { ctx, page, diag } = await openWorkPage(browser, origin, { width: w, height: h, touch, dark: true, freezeClock: true });
      await page.goto(`${origin}/releases`, { waitUntil: 'load' });
      await page.locator('html[data-ready="1"]').waitFor();
      await page.locator('[data-releases-view]').waitFor();
      await page.evaluate(() => document.fonts.ready);

      const screen = `${w}x${h}`;
      await assertInformativeTooltips(page);
      assert.equal((await page.locator('[data-releases-chart-total]').textContent()).trim(), '50 recorded on dev · 7 today · install history incomplete', screen + ': computed summary');
      assert.ok((await page.locator('[data-releases-search]').boundingBox())?.width > 0, screen + ': visible search field');
      await assertReleaseSeriesColours(page, 'shipped14d');

      assert.deepEqual(diag.pageErrors, [], `${screen} pageErrors`);
      assert.deepEqual(diag.consoleErrors, [], `${screen} consoleErrors`);
      assert.deepEqual(diag.failedAssets, [], `${screen} failedAssets`);
      await ctx.close();
    }
  });
}

async function runStates() {
  const index = JSON.parse(readFileSync(join(FIXTURES_DIR, 'index.json'), 'utf8'));
  const states = new Set([
    'releases-date-open', 'releases-date-chosen', 'releases-date-invalid',
    'releases-search', 'releases-search-empty', 'releases-search-none',
  ]);
  const frames = index.frames.filter(f => f.page === 'state' && states.has(f.state));
  assert.equal(frames.length, 12, 'expected 12 Releases state frames');
  await withWorkBrowser(startHarnessServer(), async (browser, origin) => {
    for (const frame of frames) {
      const [w] = frame.screen;
      const [viewW, viewH] = frame.size;
      const touch = TOUCH.has(w);
      const { ctx, page, diag } = await openWorkPage(browser, origin, { width: viewW, height: viewH, touch, dark: true, freezeClock: true });
      await page.goto(`${origin}${frame.url}`, { waitUntil: 'load' });
      await page.locator('html[data-ready="1"]').waitFor();
      await page.locator('[data-releases-view]').waitFor();
      await page.evaluate(() => document.fonts.ready);
      if (frame.state === 'releases-date-open') {
        await page.locator('[data-t-date-toggle]').click();
        await page.locator('.t-date-cal:not([hidden])').waitFor();
      } else if (frame.state === 'releases-date-invalid') {
        const input = page.locator('[data-t-date] .t-date-input');
        await input.fill('Dec 40');
        await input.press('Enter');
        await page.locator('[data-t-date] .t-date-input[aria-invalid="true"]').waitFor();
        assert.equal(await page.locator('[data-t-date] .t-date-msg').textContent(), 'Not a date. Try Dec 3.');
      } else if (frame.state === 'releases-search') {
        await page.locator('[data-releases-search] input').fill('waiting');
      } else if (frame.state === 'releases-search-empty') {
        await page.locator('[data-releases-search] input').fill('no-match');
        const empty = page.locator('[data-releases-empty]');
        await empty.waitFor();
        assert.equal(await empty.locator('b').textContent(), 'No release matches “no-match”');
        assert.equal(await empty.locator('span').last().textContent(), 'The search looks at the version, the issue and the summary.');
      } else if (frame.state === 'releases-search-none') {
        await page.locator('[data-releases-search] input').fill('waiting');
        await page.locator('[data-releases-search] input').fill('');
      }
      await page.evaluate(() => document.activeElement?.blur?.());
      assert.deepEqual(diag.pageErrors, [], `${frame.file} pageErrors`);
      assert.deepEqual(diag.consoleErrors, [], `${frame.file} consoleErrors`);
      assert.deepEqual(diag.failedAssets, [], `${frame.file} failedAssets`);
      await ctx.close();
    }
  });
}

const cmd = process.argv[2] || '';
if (cmd === 'behavior') await runBehavior();
else if (cmd === 'refusal') await runRefusal();
else if (cmd === 'chart-d56') await runChartAndCombobox();
else if (cmd === 'slow-paint') await runSlowPaint();
else if (cmd === 'screens') await runScreens(process.argv[3] || '');
else if (cmd === 'summary') await runSummary(process.argv[3] || '');
else if (cmd === 'states') await runStates();
else {
  console.error('usage: behavior|refusal|chart-d56|slow-paint|screens [desk|touch]|summary [WxH]|states');
  process.exit(2);
}
"""


def _run_releases_driver(*args):
    run_node_driver(RELEASES_DRIVER, 'releases', *args)


@unittest.skipUnless(chromium_reason()[0] is not None, chromium_reason()[1] or '')
class ReleasesChromiumTests(unittest.TestCase):
    def test_releases_behavior_filters_search_and_notices(self):
        _run_releases_driver('behavior')

    def test_releases_refusal_latch_and_partial_reads(self):
        _run_releases_driver('refusal')

    def test_releases_chart_scale_and_d56_combobox(self):
        _run_releases_driver('chart-d56')

    def test_releases_slow_first_paint(self):
        _run_releases_driver('slow-paint')

    def test_releases_screens_desk(self):
        _run_releases_driver('screens', 'desk')

    def test_releases_screens_touch(self):
        _run_releases_driver('screens', 'touch')

    def test_releases_summary_390x844(self):
        _run_releases_driver('summary', '390x844')

    def test_releases_summary_411x793(self):
        _run_releases_driver('summary', '411x793')

    def test_releases_summary_750x665(self):
        _run_releases_driver('summary', '750x665')

    def test_releases_summary_1440x900(self):
        _run_releases_driver('summary', '1440x900')

    def test_releases_states(self):
        _run_releases_driver('states')


if __name__ == '__main__':
    unittest.main()
