"""Steps (/steps) and Step detail (/steps/<id>) on the v3.2.4 renovation template (#790 R2, R3, R4, R5, R6), mocked.

Replaces retired legacy om-steps.js tests in tests/test_om_ui.py, tests/test_om_layout.py, and tests/test_om_board.py:
- test_om_board.py::test_steps_tab_from_page_reuses_one_observation_across_board_change -> test_om_board.py::test_retired_releases_and_steps_tabs_are_refused
- test_om_ui.py::WarmPaintTests.test_mounted_compact_workboard_reads_exact_live_answers_and_store_overdue -> StepsChromiumTests.test_steps_behavior_cards_answers_and_detail
- test_om_ui.py::WorkboardRenderingTests.test_draft_work_lanes_use_existing_data_and_fold_superseded_requests -> StepsChromiumTests.test_steps_behavior_cards_answers_and_detail
- test_om_ui.py::WorkboardRenderingTests.test_telegram_link_expires_while_the_card_stays_open -> StepsChromiumTests.test_steps_refusal_latch_and_expiry
- test_om_ui.py::WorkboardRenderingTests.test_owner_cards_on_now_and_steps_at_phone_fold_and_desktop_widths -> StepsChromiumTests.test_steps_behavior_cards_answers_and_detail + test_steps_screens_touch
- test_om_ui.py::WorkboardRenderingTests.test_steps_follow_only_their_blocker_whatever_the_release_evidence -> StepsChromiumTests.test_steps_behavior_cards_answers_and_detail
- test_om_ui.py::WorkboardRenderingTests.test_stale_workboard_is_read_only_at_phone_and_desktop_widths -> StepsChromiumTests.test_steps_refusal_latch_and_expiry
- test_om_ui.py::WorkboardRenderingTests.test_digest_links_select_the_exact_owner_step -> test_om_digest.py + StepsChromiumTests.test_steps_behavior_cards_answers_and_detail
- test_om_ui.py::WorkboardRenderingTests.test_copy_control_at_phone_fold_and_desktop_widths -> StepsChromiumTests.test_steps_typed_parts_copy_and_typed_word
- test_om_ui.py::AnswersRenderingTests.test_full_workboard_reads_and_discards_private_answers_with_the_route -> StepsChromiumTests.test_steps_behavior_cards_answers_and_detail
- test_om_ui.py::AnswersRenderingTests.test_static_workboard_without_a_session_never_requests_owner_answers -> StepsChromiumTests.test_steps_behavior_cards_answers_and_detail
- test_om_ui.py::TypedPartsUiTests.test_steps_page_and_needs_you_card_render_typed_parts_in_chromium -> StepsChromiumTests.test_steps_typed_parts_copy_and_typed_word
- test_om_layout.py::WorkboardBarTests.test_a_fresh_row_link_waits_for_the_measured_bar -> StepsChromiumTests.test_steps_behavior_cards_answers_and_detail
- test_om_layout.py::WorkboardBarTests.test_tall_linked_steps_and_releases_start_below_the_bar -> StepsChromiumTests.test_steps_wrap_and_touch_hit_ownership
"""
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


class StepsSourceTests(unittest.TestCase):
    """PoD#7 & R5/R6 static checks: deleted legacy files/paths unreferenced, shared reader imported, zero banned sinks."""

    def test_legacy_steps_module_redirects_and_shim_branches_are_retired(self):
        self.assertFalse((STATIC / 'om-steps.js').exists(), 'om-steps.js must be deleted')
        self.assertNotIn('steps', server.WORKBOARD_SECTIONS)
        self.assertNotIn('/steps', server.MAIN_ROUTES)
        self.assertNotIn('/work/steps', server.MAIN_LEGACY_REDIRECTS)
        self.assertNotIn('/om/steps', server.MAIN_LEGACY_REDIRECTS)
        self.assertNotIn('/api/om?view=steps', server.OM_TAB_TARGETS)
        self.assertEqual(server.RENOVATION_ROUTES.get('/steps'), 'renovation/steps.html')
        self.assertEqual(server.STEPS_PAGE, 'renovation/steps.html')
        self.assertEqual(server.STEP_DETAIL_PAGE, 'renovation/step-detail.html')

        # Retired Workboard shell/bundle files must not return; surviving routers stay free of legacy steps code.
        for gone in RETIRED_WORKBOARD_PATHS:
            self.assertFalse((ROOT / gone).exists(), f'{gone} must be deleted')
        for rel in WORKBOARD_ROUTER_PATHS:
            text = (ROOT / rel).read_text(encoding='utf-8')
            for dead in ('om-steps.js', 'pageSteps', 'renderParts', 'undeliveredCards', 'timelineItems', 'timelineNotes', 'saidLines'):
                self.assertNotIn(dead, text, f'leftover {dead!r} in {rel}')

        board_src = (ROOT / 'kit/lib/ce_work/board.py').read_text(encoding='utf-8')
        for dead in ('steps_tab_from_page', "tab == 'steps'"):
            self.assertNotIn(dead, board_src, f'leftover {dead!r} in board.py')

        proj_src = (ROOT / 'kit/lib/ce_work/projection.py').read_text(encoding='utf-8')
        self.assertNotIn("'steps':", proj_src)

    def test_steps_shared_reader_and_no_banned_sinks(self):
        steps_js = (STATIC / 'ce-steps.js').read_text(encoding='utf-8')
        work_read_js = (STATIC / 'ce-work-read.js').read_text(encoding='utf-8')
        steps_html = (RENOVATION / 'steps.html').read_text(encoding='utf-8')
        detail_html = (RENOVATION / 'step-detail.html').read_text(encoding='utf-8')
        for name, text in (
            ('ce-steps.js', steps_js),
            ('steps.html', steps_html),
            ('step-detail.html', detail_html),
        ):
            for api in BANNED_SINKS:
                self.assertEqual(text.count(api), 0, f'{name} uses banned sink {api}')
        self.assertNotRegex(steps_html, r'<style\b|\sstyle=')
        self.assertNotRegex(detail_html, r'<style\b|\sstyle=')
        self.assertIn("from './ce-work-read.js'", steps_js)
        self.assertIn("window.CESite.mount('steps-page',", steps_js)
        self.assertIn("window.CESite.mount('step-detail',", steps_js)
        self.assertIn('/api/om?view=board', work_read_js)
        self.assertIn('/api/om?view=answers', work_read_js)
        self.assertNotIn('/api/om?view=steps', steps_js)

    def test_published_board_recovers_usage_tab_badge_from_tabs_usage(self):
        import json
        import pathlib
        import tempfile
        import time
        from ce_work import projection

        now = time.time()
        fresh = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now + 3600))
        resets = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now + 86400))
        doc = {
            'schema': projection.SCHEMA,
            'generated_at': now,
            'max_age_s': 300,
            'board': {
                'work': [],
                'agents': [],
                'steps': [],
                'build': [{'stale': False, 'needs_you': {'coverage': 'complete', 'cards': []}}],
            },
            'tabs': {
                'usage': {
                    'build': {
                        'stale': False,
                        'usage': {
                            'ok': True,
                            'state': 'ok',
                            'stale': False,
                            'source': 'orca-account-list',
                            'providers': [
                                {
                                    'provider': 'claude',
                                    'state': 'ok',
                                    'available': True,
                                    'stale': False,
                                    'used_percent': 41,
                                    'resets_at': resets,
                                    'fresh_until': fresh,
                                    'weekly': {'used_percent': 41, 'resets_at': resets, 'expired': False},
                                },
                            ],
                        },
                    },
                },
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'om.json'
            path.write_text(json.dumps(doc), encoding='utf-8')
            published = projection.read_published(path, now=now + 1)
            self.assertIsNotNone(published)
            board_usage = published['board']['build'][0].get('usage')
            self.assertIsInstance(board_usage, dict)
            self.assertNotIn('by_worktree', board_usage)
            self.assertEqual(board_usage['providers'][0]['provider'], 'claude')
            self.assertEqual(board_usage['providers'][0]['used_percent'], 41)
            expired = projection.read_published(path, now=now + 600)
            self.assertIsNotNone(expired)
            self.assertNotIn('usage', expired['board']['build'][0])

            stale_tab_doc = json.loads(json.dumps(doc))
            stale_tab_doc['tabs']['usage']['build']['stale'] = True
            path.write_text(json.dumps(stale_tab_doc), encoding='utf-8')
            stale_tab_read = projection.read_published(path, now=now + 1)
            self.assertIsNotNone(stale_tab_read)
            self.assertFalse(stale_tab_read['board']['build'][0]['stale'])
            self.assertNotIn('usage', stale_tab_read['board']['build'][0])


class StepsRouteTests(tbu.Harness):
    async def test_steps_and_detail_routes_serve_renovation_templates_and_assets(self):
        for path, mount in (('/steps', b'data-ce-mount="steps-page"'),
                            ('/steps/750-orca-update', b'data-ce-mount="step-detail"'),
                            ('/steps/741', b'data-ce-mount="step-detail"'),
                            ('/steps/pod.741', b'data-ce-mount="step-detail"')):
            with self.subTest(path=path):
                status, headers, body = await self.call('GET', path)
                self.assertEqual(status, 200)
                self.assertEqual(headers['content-type'], ['text/html; charset=utf-8'])
                self.assertIn(mount, body)
                self.assertIn(b'app/ce-font.css', body)
                self.assertIn(b'app/ce-ui.css', body)
                self.assertIn(b'app/ce-steps.css', body)
                self.assertIn(b'app/ce-ui.js', body)
                self.assertIn(b'app/ce-site.js', body)
                self.assertIn(b'app/ce-steps.js', body)
                self.assertNotIn(b'app/om.css', body)
                self.assertNotIn(b'app/om-steps.js', body)
                self.assertNotIn(b'<style', body)

    async def test_steps_routes_enforce_session_invalid_slugs_and_retire_legacy_redirects(self):
        cookie, csrf = await self.session()
        for path in ('/steps', '/steps/750-orca-update'):
            status, headers, body = await self.call('GET', path, cookie=cookie)
            self.assertEqual(status, 200)
            self.assertNotIn('set-cookie', headers)
            self.assertIn(f'content="{csrf}"'.encode(), body)
            self.assertIn("script-src 'self';", headers['content-security-policy'][0])
            self.assertEqual((await self.call('GET', path, login=None))[0], 403)
            self.assertEqual((await self.call('GET', path, host='other.example.com'))[0], 403)
            self.assertEqual((await self.call('POST', path, cookie=cookie))[0], 405)

        for bad in ('/work/steps', '/om/steps', '/steps/bad!slug', '/steps/a/b'):
            with self.subTest(path=bad):
                r_status, r_headers, _ = await self.call('GET', bad, cookie=cookie)
                self.assertEqual(r_status, 404)
                self.assertNotIn('location', r_headers)

STEPS_DRIVER = r"""
import assert from 'node:assert/strict';
import {
  FIXED_NOW_ISO, FIXED_NOW_MS, TOUCH_WIDTHS as TOUCH,
  assertInformativeTooltips, attachBlinkMpaErrorFilter, filterWorkScreens,
  fixtureNeedsYouCard, fixtureShipped14, fixtureStep750, fixtureWorkAgents,
  loadFixtureJson, openWorkPage, runLayoutV3Check, runPythonWriter,
  startWorkHarnessServer, topPlatformFontFamily, withWorkBrowser,
} from './tests/ui/harness.mjs';
import { compactTouchLayout } from './tests/ui/compact-layout.mjs';
import { checkPageAlignment } from './tests/ui/live-alignment.mjs';

function makeFixtureBoard({ includeStuck = true, stale = false, extraSteps = [], extraCards = [], needsCoverage = 'complete', omittedCards = 0, taskRows = null, timeline = undefined, gaps = undefined } = {}) {
  const fx = loadFixtureJson();
  const step750Parts = fx.steps.step750.map(p => {
    if (p.kind === 'instruction' && Array.isArray(p.steps)) {
      return { kind: 'instruction', text: p.steps.join('\n') };
    }
    if (p.kind === 'prompt') {
      return { kind: 'prompt', to: p.to, text: p.text };
    }
    return { ...p };
  });
  const shipped14 = fixtureShipped14(fx);
  const work = [
    ...Array.from({ length: 28 }, (_, i) => ({ id: `os#${800 + i}`, stage: 'working', state: 'open', item: `Item ${i}` })),
    { id: '716-top-bar-option', stage: 'working', state: 'open', item: '#716 (Lean look on every page)' },
    ...(taskRows || [{ id: 'os#741', stage: 'working', state: 'open', item: 'Agent Map parenting', work_state: 'failed' }]),
  ];
  const agents = fixtureWorkAgents();
  const steps = [fixtureStep750({ parts: step750Parts }), ...extraSteps];
  const needs_you = {
    coverage: needsCoverage,
    omitted_cards: omittedCards,
    telegram_url: 'https://t.me/CeFixtureBot',
    cards: [fixtureNeedsYouCard({ card_id: '1'.repeat(64), card_proof: 'a'.repeat(64) }), ...extraCards],
    posts: fx.needsYou.posts.map(p => ({ ...p, href: String(p.href || '').replace(/^#/, '') })),
  };
  const buildEntry = {
    id: 'build',
    at: FIXED_NOW_ISO,
    records_at: FIXED_NOW_ISO,
    stale,
    shipped_14d: shipped14,
    release_rows: [],
    needs_you,
    usage: { providers: [{ provider: 'claude', used_percent: 41, weekly: { used_percent: 41 } }] },
    previews_count: 0,
    system_count: 1,
  };
  if (includeStuck) buildEntry.stuck = fx.stuck;
  if (timeline !== undefined) buildEntry.timeline = timeline;
  if (gaps !== undefined) buildEntry.gaps = gaps;
  return {
    ok: true,
    snapshot: stale ? 'stale' : 'fresh',
    board: { work, agents, steps, releases: [], build: [buildEntry] },
  };
}

function makeFixtureAnswers({ answers = null, omitted = 319 } = {}) {
  const fx = loadFixtureJson();
  const rows = answers ?? fx.dashboard.recentAnswers.map((r, i) => ({
    title: r.q,
    answer: r.a,
    answered_at: Date.parse(`2026-12-03T${r.time}:00+08:00`) / 1000,
    card_proof: `${i + 1}`.repeat(64),
  }));
  return {
    ok: true,
    state: 'complete',
    snapshot: 'fresh',
    answers: { coverage: 'complete', omitted_answers: omitted, answers: rows },
  };
}

function startHarnessServer({ boardResponder, answersResponder, delayBoardMs = 0 } = {}) {
  return startWorkHarnessServer({
    pageExprs: {
      dashboardHtml: "server.MAIN_ROUTES['/']",
      stepsHtml: 'server.STEPS_PAGE',
      detailHtml: 'server.STEP_DETAIL_PAGE',
    },
    resolveHtml: (pathname, real) => {
      if (pathname === '/steps' || /^\/steps\/card-[a-f0-9]{64}$/.test(pathname)) return real.stepsHtml;
      if (/^\/steps\/[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(pathname)) return real.detailHtml;
      return null;
    },
    boardResponder,
    answersResponder,
    defaultBoard: makeFixtureBoard,
    defaultAnswers: makeFixtureAnswers,
    delayBoardMs,
  });
}

async function runBehavior() {
  const answeredProof = 'b'.repeat(64);
  const secretAnswer = 'PRIVATE-ANSWER-FIXTURE-790';
  let boardState = makeFixtureBoard({
    includeStuck: false, // X4 absent-state proof on live data
    needsCoverage: 'partial',
    omittedCards: 1,
    extraCards: [
      {
        kind: 'question',
        title: 'Already answered card (must be suppressed)',
        from: 'Director',
        work_id: 'answered-card',
        opened_at: Date.parse('2026-12-03T15:05:00+08:00') / 1000,
        expires_at: Date.parse('2026-12-03T22:00:00+08:00') / 1000,
        options: ['Yes'],
        card_proof: answeredProof,
      },
      {
        kind: 'question',
        title: 'Undelivered Telegram card fixture',
        from: 'Director',
        opened_at: Date.parse('2026-12-03T15:10:00+08:00') / 1000,
        expires_at: null,
        not_delivered: true,
      },
    ],
    extraSteps: [
      {
        id: 'waiting-step-1',
        title: 'Waiting step blocked on merge',
        why: 'Waits for train cut.',
        from: 'Director',
        created: '2026-12-03T14:00:00+08:00',
        _updated: '2026-12-03T14:00:00+08:00',
        status: 'open',
        order: 1,
        notes: '',
        blocker: 'Wait for #800 to merge',
        parts: [{ kind: 'command', where: 'on dev', text: 'git status --short' }],
      },
      {
        id: 'settled-step-1',
        title: 'Settled step completed earlier',
        why: 'Verified.',
        from: 'Director',
        created: '2026-12-02T10:00:00+08:00',
        _updated: '2026-12-03T11:00:00+08:00',
        status: 'done',
        order: 2,
        notes: 'Verified by j3w1',
        blocker: '',
        parts: [{ kind: 'command', where: 'on dev', text: 'echo settled' }],
      },
    ],
  });
  let answersState = makeFixtureAnswers({
    answers: [
      { title: 'Already answered card (must be suppressed)', answer: secretAnswer, answered_at: Date.parse('2026-12-03T15:40:00+08:00') / 1000, card_proof: answeredProof },
    ],
    omitted: 0,
  });

  await withWorkBrowser(startHarnessServer({
    boardResponder: () => ({ status: 200, body: boardState }),
    answersResponder: () => ({ status: 200, body: answersState }),
  }), async (browser, origin) => {
    const { ctx, page, diag } = await openWorkPage(browser, origin, { installClockIso: FIXED_NOW_ISO });

    const expectedCardSlug = `card-${'1'.repeat(64)}`;
    await page.goto(`${origin}/steps#step-${expectedCardSlug}`, { waitUntil: 'load' });
    await page.locator('html[data-ready="1"]').waitFor();
    await page.locator('[data-steps-view]').waitFor();

    // X4 absent-state proof: #stuck absent when build.stuck is absent
    assert.equal(await page.locator('#stuck').count(), 0, 'live Steps omits #stuck when build.stuck is absent');
    // Confirmed R2: live payload without signin wait omits GitHub sign-in card
    assert.equal(await page.locator('[data-wait-kind="signin"]').count(), 0, 'live Steps omits GitHub sign-in card when absent');
    // Real System and Previews tab counts render on shared Work tabs
    assert.equal(await page.locator('.sub-tabs .sub-tab', { hasText: 'System' }).locator('.cnt').textContent(), '1');
    assert.equal(await page.locator('.sub-tabs .sub-tab', { hasText: 'Previews' }).locator('.cnt').textContent(), '0');

    // Omitted system_count / previews_count never fabricate 0; reliable 0 renders explicitly
    const prevBoard = boardState;
    boardState = structuredClone(prevBoard);
    delete boardState.board.build[0].system_count;
    delete boardState.board.build[0].previews_count;
    await page.clock.fastForward(30000);
    await page.waitForFunction(() => !document.querySelector('.sub-tabs a[href="/previews"] .cnt'));
    assert.equal(await page.locator('.sub-tabs .sub-tab', { hasText: 'System' }).locator('.cnt').count(), 0);
    assert.equal(await page.locator('.sub-tabs .sub-tab', { hasText: 'Previews' }).locator('.cnt').count(), 0);
    boardState = structuredClone(prevBoard);
    boardState.board.build[0].system_count = 0;
    boardState.board.build[0].previews_count = 2;
    await page.clock.fastForward(30000);
    await page.waitForFunction(() => document.querySelectorAll('.sub-tabs .sub-tab')[6]?.querySelector('.cnt')?.textContent === '2');
    assert.equal(await page.locator('.sub-tabs .sub-tab', { hasText: 'System' }).locator('.cnt').textContent(), '0');
    assert.equal(await page.locator('.sub-tabs .sub-tab', { hasText: 'Previews' }).locator('.cnt').textContent(), '2');
    boardState = prevBoard;
    await page.clock.fastForward(30000);
    await page.waitForFunction(() => document.querySelectorAll('.sub-tabs .sub-tab')[6]?.querySelector('.cnt')?.textContent === '0');

    // Private answer suppresses matching card_proof and appears inside recent answers disclosure (not in storage)
    await page.waitForFunction(() => document.querySelectorAll('[data-wait-kind="card"]').length === 1);
    assert.equal(await page.locator('[data-wait-kind="card"]').filter({ hasText: 'Already answered card' }).count(), 0);
    await page.locator('[data-recent-answers] summary').click();
    assert.match(await page.locator('[data-recent-answers]').textContent(), new RegExp(secretAnswer));
    assert.equal(await page.evaluate(s => JSON.stringify(localStorage).includes(s) || JSON.stringify(sessionStorage).includes(s), secretAnswer), false);

    // Undelivered card and partial coverage notice preserved (a2.4)
    assert.match(await page.locator('[data-cards-notice]').textContent(), /omitted|verified/i);
    assert.match(await page.locator('[data-undelivered-cards]').textContent(), /Undelivered Telegram card fixture/);

    // a2.2 + a2.4: verified card lands on stable per-card identity #step-<slug>, never work_id or bare /steps
    assert.equal(await page.locator(`#step-${expectedCardSlug}[data-arrived]`).count(), 1);
    await page.locator('.utb-inbox').click();
    await page.locator('[data-inbox]').waitFor();
    assert.equal(await page.locator('[data-inbox]').getAttribute('data-inbox-coverage'), 'partial');
    assert.match(await page.locator('[data-inbox-coverage-notice="partial"]').textContent(), /omitted|verified/i);
    const inboxHrefs = await page.locator('[data-inbox] a[data-inbox-row="card"][href]').evaluateAll(els => els.map(e => e.getAttribute('href')));
    assert.ok(inboxHrefs.includes(`/steps/${expectedCardSlug}`), `card inbox href must use stable per-card slug, got ${JSON.stringify(inboxHrefs)}`);
    assert.ok(!inboxHrefs.includes('/steps'), `card inbox href must never be bare /steps: ${JSON.stringify(inboxHrefs)}`);
    await page.keyboard.press('Escape');

    // #854: direct /steps/<card-slug> URL opens the card highlighted, not "Step no longer on the board"
    await page.goto(`${origin}/steps/${expectedCardSlug}`, { waitUntil: 'load' });
    await page.locator('html[data-ready="1"]').waitFor();
    await page.locator(`#step-${expectedCardSlug}[data-arrived]`).waitFor();
    assert.equal(await page.locator('[data-step-missing]').count(), 0);

    // A supplied GitHub sign-in wait keeps its action on Passwords.
    boardState = makeFixtureBoard({
      includeStuck: false,
      extraCards: [{
        kind: 'signin',
        title: 'github.com · enter the 6-digit code',
        meta: 'Passwords · os',
        href: '/passwords',
        opened_at: Date.parse('2026-12-03T15:02:00+08:00') / 1000,
      }],
    });
    await page.clock.fastForward(30000);
    await page.locator('[data-wait-kind="signin"]').waitFor();
    assert.equal(await page.locator('[data-wait-kind="signin"] a.brand-btn[data-identity="github"]').getAttribute('href'), '/passwords');
    assert.match(await page.locator('[data-wait-kind="signin"]').textContent(), /Open GitHub sign-in/);
    // Restore original boardState without signin card
    boardState = makeFixtureBoard({
      includeStuck: false,
      needsCoverage: 'partial',
      omittedCards: 1,
      extraSteps: [
        {
          id: 'waiting-step-1',
          title: 'Waiting step blocked on merge',
          why: 'Waits for train cut.',
          from: 'Director',
          created: '2026-12-03T14:00:00+08:00',
          _updated: '2026-12-03T14:00:00+08:00',
          status: 'open',
          order: 1,
          notes: '',
          blocker: 'Wait for #800 to merge',
          parts: [{ kind: 'command', where: 'on dev', text: 'git status --short' }],
        },
        {
          id: 'settled-step-1',
          title: 'Settled step completed earlier',
          why: 'Verified.',
          from: 'Director',
          created: '2026-12-02T10:00:00+08:00',
          _updated: '2026-12-03T11:00:00+08:00',
          status: 'done',
          order: 2,
          notes: 'Verified by j3w1',
          blocker: '',
          parts: [{ kind: 'command', where: 'on dev', text: 'echo settled' }],
        },
      ],
    });
    await page.clock.fastForward(30000);
    await page.waitForFunction(() => document.querySelectorAll('[data-wait-kind="signin"]').length === 0);

    // Focus preservation across D48 non-blanking refresh (a2.4)
    const openBtn = page.locator('[data-step-nav="750-orca-update"]').first();
    await openBtn.focus();
    await page.clock.fastForward(30000);
    await page.waitForTimeout(100);
    assert.equal(await page.evaluate(() => document.activeElement?.getAttribute('data-step-nav')), '750-orca-update');

    // Waiting step opens read-only on detail (a7.8: parts shown, NO Copy buttons)
    await page.goto(`${origin}/steps/waiting-step-1`, { waitUntil: 'load' });
    await page.locator('[data-step-detail-view]').waitFor();
    assert.equal(await page.locator('[data-task-brief]').count(), 0, 'live detail omits task-brief when build.stuck is absent');
    assert.match(await page.locator('[data-step-detail-view]').textContent(), /Wait for #800 to merge/);
    assert.match(await page.locator('[data-step-detail-view]').textContent(), /git status --short/);
    assert.equal(await page.locator('[data-step-copy]').count(), 0, 'waiting step detail must not render Copy buttons');

    // Settled step opens read-only on detail (a7.8: parts shown, NO Copy buttons)
    await page.goto(`${origin}/steps/settled-step-1`, { waitUntil: 'load' });
    await page.locator('[data-step-detail-view]').waitFor();
    assert.match(await page.locator('[data-step-detail-view]').textContent(), /echo settled/);
    assert.match(await page.locator('[data-step-detail-view]').textContent(), /Verified by j3w1/);
    assert.equal(await page.locator('[data-step-copy]').count(), 0, 'settled step detail must not render Copy buttons');

    // Missing step shows notice + link back to /steps
    await page.goto(`${origin}/steps/no-such-step`, { waitUntil: 'load' });
    await page.locator('[data-step-missing="1"]').waitFor();
    assert.equal(await page.locator('[data-step-missing="1"] a[href="/steps"]').count(), 1);

    // Private answers cleared on pagehide
    await page.goto(`${origin}/steps`, { waitUntil: 'load' });
    await page.locator('[data-steps-view]').waitFor();
    await page.evaluate(() => window.dispatchEvent(new Event('pagehide')));
    assert.equal(await page.evaluate(s => document.body.textContent.includes(s), secretAnswer), false, 'private answers must clear on pagehide');

    assert.deepEqual(diag.pageErrors, [], `pageErrors: ${diag.pageErrors}`);
    assert.deepEqual(diag.consoleErrors, [], `consoleErrors: ${diag.consoleErrors}`);
    assert.deepEqual(diag.failedAssets, [], `failedAssets: ${diag.failedAssets}`);
    await ctx.close();
  });
}

async function runTypedParts() {
  // PoD#3: instruction, command, prompt, typed word ("Then type DRAINED") rendered by kind;
  // typed word has NO button, never pre-filled/copied/sent; copy & clipboard refusal fallback; escaping once.
  const board = makeFixtureBoard({
    includeStuck: false,
    extraSteps: [{
      id: 'escape-parts',
      title: 'Step with <tag> & "quotes"',
      why: 'Verify PoD#3.',
      from: 'Director',
      created: '2026-12-03T15:30:00+08:00',
      _updated: '2026-12-03T15:30:00+08:00',
      status: 'open',
      order: 1,
      notes: '',
      blocker: '',
      parts: [
        { kind: 'instruction', text: 'Read <step> & "verify" carefully.' },
        { kind: 'command', where: 'on dev <ssh> & "root"', text: 'echo "<ok>" & true' },
        { kind: 'instruction', text: 'Then type DRAINED' },
        { kind: 'prompt', to: 'Director · Director tab', text: 'Confirm <result> & "done".' },
      ],
    }],
  });
  await withWorkBrowser(startHarnessServer({ boardResponder: () => ({ status: 200, body: board }) }), async (browser, origin) => {
    const { ctx, page, diag } = await openWorkPage(browser, origin, {
      freezeClock: true,
      initScripts: [() => {
        window.__copied = [];
        window.__clipboardFail = false;
        Object.defineProperty(navigator, 'clipboard', {
          configurable: true,
          value: {
            async writeText(text) {
              if (window.__clipboardFail) throw new Error('denied');
              window.__copied.push(text);
            },
          },
        });
      }],
    });
    await page.goto(`${origin}/steps/escape-parts`, { waitUntil: 'load' });
    await page.locator('[data-step-detail-view]').waitFor();

    // All 4 parts rendered by kind; typed word callout has NO button and no input
    assert.equal(await page.locator('[data-part="instruction"]').count(), 2);
    assert.equal(await page.locator('[data-part="command"]').count(), 1);
    assert.equal(await page.locator('[data-part="prompt"]').count(), 1);
    const typedCallout = page.locator('[data-typed-word]');
    assert.equal(await typedCallout.count(), 1);
    assert.equal(await typedCallout.locator('button, input, textarea, [data-step-copy]').count(), 0, 'typed word must have no button or pre-filled input');
    assert.equal(await typedCallout.locator('kbd.typed-w').textContent(), 'DRAINED');

    // Escaped once: literal characters present, zero double-escaping
    const text = await page.locator('[data-step-detail-view]').textContent();
    assert.ok(text.includes('Step with <tag> & "quotes"'));
    assert.ok(text.includes('Read <step> & "verify" carefully.'));
    assert.ok(text.includes('echo "<ok>" & true'));
    assert.ok(text.includes('Confirm <result> & "done".'));
    assert.ok(!text.includes('&amp;'));

    // Copy command & copy prompt
    const copyBtns = page.locator('[data-step-copy]');
    assert.equal(await copyBtns.count(), 2);
    await copyBtns.nth(0).click();
    await copyBtns.nth(1).click();
    assert.deepEqual(await page.evaluate(() => window.__copied), [
      'echo "<ok>" & true',
      'Confirm <result> & "done".',
    ]);
    assert.ok(!(await page.evaluate(() => window.__copied.includes('DRAINED'))), 'typed word never copied');

    // Clipboard refusal fallback selects text cleanly
    await page.evaluate(() => { window.__clipboardFail = true; });
    await copyBtns.nth(0).click();
    const selected = await page.evaluate(() => window.getSelection()?.toString() || '');
    assert.equal(selected, 'echo "<ok>" & true', 'clipboard refusal selects command text');

    assert.deepEqual(diag.pageErrors, []);
    await ctx.close();
  });
}

async function runRefusal() {
  // PoD#2 (R3, a7.1, a7.4): 403 + 503 -> 200 + 503 -> local expiry -> 200 + 200 restores Telegram, Copy, inbox;
  // Stale reads keep local Copy usable while live actions are paused.
  let boardReply = { status: 200, body: makeFixtureBoard({ includeStuck: false }) };
  let answersReply = { status: 200, body: makeFixtureAnswers() };
  let heldBoard;
  await withWorkBrowser(startHarnessServer({
    boardResponder: async () => {
      await heldBoard;
      return boardReply;
    },
    answersResponder: () => answersReply,
  }), async (browser, origin) => {
    const { ctx, page, diag } = await openWorkPage(browser, origin, {
      installClockIso: FIXED_NOW_ISO,
      initScripts: [() => {
        Object.defineProperty(navigator, 'clipboard', {
          value: { async writeText(text) { window.__copiedStepText = text; } },
        });
      }],
    });

    // Part A: Steps list refusal latch
    await page.goto(`${origin}/steps`, { waitUntil: 'load' });
    await page.locator('html[data-ready="1"]').waitFor();
    await page.locator('a.brand-btn[data-identity="telegram"]').waitFor();
    assert.equal(await page.locator('.utb-inbox').getAttribute('data-inbox-count'), '5');

    // 403 + 503 together withdraws Telegram link and inbox
    boardReply = { status: 503, body: { ok: false } };
    answersReply = { status: 403, body: { ok: false } };
    await page.clock.fastForward(30000);
    await page.locator('[data-steps-unavailable="1"]').waitFor();
    assert.equal(await page.locator('a.brand-btn[data-identity="telegram"]').count(), 0);
    assert.equal(await page.locator('.utb-inbox').getAttribute('data-inbox-count'), '0');

    // 200 + 503 keeps refusal latched (a7.1)
    boardReply = { status: 200, body: makeFixtureBoard({ includeStuck: false }) };
    answersReply = { status: 503, body: { ok: false } };
    await page.locator('[data-work-refresh]').click();
    await page.waitForTimeout(150);
    assert.equal(await page.locator('[data-steps-unavailable="1"]').count(), 1);
    assert.equal(await page.locator('a.brand-btn[data-identity="telegram"]').count(), 0);

    // Local expiry while latched keeps refusal latched
    await page.clock.fastForward(7 * 3600 * 1000);
    assert.equal(await page.locator('[data-steps-unavailable="1"]').count(), 1);

    // Full 200 + 200 restores Telegram link & inbox (reset clock to unexpired fixture time)
    await page.clock.setFixedTime(new Date(FIXED_NOW_ISO));
    boardReply = { status: 200, body: makeFixtureBoard({ includeStuck: false }) };
    answersReply = { status: 200, body: makeFixtureAnswers() };
    await page.locator('[data-work-refresh]').click();
    await page.locator('a.brand-btn[data-identity="telegram"]').waitFor();
    assert.equal(await page.locator('.utb-inbox').getAttribute('data-inbox-count'), '5');

    // Part B: Step detail refusal latch + stale "last read HH:MM" (a7.4)
    await page.goto(`${origin}/steps/750-orca-update`, { waitUntil: 'load' });
    await page.locator('[data-step-detail-view]').waitFor();
    assert.equal(await page.locator('[data-step-copy]:not([disabled])').count(), 3);
    const copy = page.locator('[data-part="prompt"] [data-step-copy]').first();
    const source = await page.locator('[data-part="prompt"] [data-step-copy-text]').first().textContent();
    await copy.focus();
    const assertFocusedCopy = async mode => {
      assert.ok(await copy.evaluate(el => el === document.activeElement && !el.disabled), `${mode} keeps focus on the same Copy control`);
      await page.evaluate(() => { window.__copiedStepText = null; });
      await page.keyboard.press('Enter');
      assert.equal(await page.evaluate(() => window.__copiedStepText), source, `${mode} supports keyboard Copy`);
    };

    // Board and Answers each redraw the step. Until both are in, a located Copy can be replaced before it is checked.
    const refreshFinished = () => page.locator('.utb-status:not([aria-busy])').waitFor();

    const freshCopy = await copy.elementHandle();
    await page.clock.fastForward(30000);
    await page.waitForFunction(el => !el.isConnected, freshCopy);
    await freshCopy.dispose();
    await refreshFinished();
    await assertFocusedCopy('fresh refresh');

    // The same focused Copy works with a stale snapshot and after a failed refresh.
    boardReply = { status: 200, body: makeFixtureBoard({ includeStuck: false, stale: true }) };
    await page.clock.fastForward(30000);
    await page.locator('[data-steps-stale]').waitFor();
    assert.match(await page.locator('[data-steps-stale]').textContent(), /last read 16:18/);
    await refreshFinished();
    await assertFocusedCopy('stale snapshot');

    boardReply = { status: 503, body: { ok: false } };
    await page.clock.fastForward(30000);
    await page.getByRole('status').filter({ hasText: 'Refresh failed. Showing last read' }).waitFor();
    await refreshFinished();
    await assertFocusedCopy('failed refresh');

    // Answers can finish first on page return. Cached Copy stays disabled until the board also succeeds.
    for (const status of [503, 403]) {
      let releaseBoard;
      heldBoard = new Promise(resolve => { releaseBoard = resolve; });
      boardReply = { status, body: { ok: false } };

      const cachedCopy = await copy.elementHandle();
      await page.evaluate(() => {
        window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true }));
        window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
      });
      let pendingCopy;
      try {
        await page.waitForFunction(el => !el.isConnected, cachedCopy);
        assert.ok(await copy.isDisabled(), `Copy stays disabled after Answers succeeds with Board ${status} pending`);
        pendingCopy = await copy.elementHandle();
      } finally {
        releaseBoard();
        await cachedCopy.dispose();
      }
      await page.waitForFunction(el => !el.isConnected, pendingCopy);
      await pendingCopy.dispose();
      if (status === 503) {
        assert.ok(await copy.isDisabled(), 'failed reauthorization keeps Copy disabled');
      } else {
        await page.locator('[data-step-unavailable="1"]').waitFor();
      }
    }
    assert.equal(await page.locator('[data-step-copy]').count(), 0, 'authorization denial withdraws Copy');

    // 200+503 keeps refusal latched; 200+200 restores Copy.
    boardReply = { status: 200, body: makeFixtureBoard({ includeStuck: false }) };
    answersReply = { status: 503, body: { ok: false } };
    await page.locator('[data-work-refresh]').click();
    await page.waitForTimeout(150);
    assert.equal(await page.locator('[data-step-unavailable="1"]').count(), 1);
    answersReply = { status: 200, body: makeFixtureAnswers() };
    await page.locator('[data-work-refresh]').click();
    await page.locator('[data-step-copy]:not([disabled])').first().waitFor();
    assert.equal(await page.locator('[data-step-copy]:not([disabled])').count(), 3, 'full refresh restores Copy buttons');

    assert.deepEqual(diag.pageErrors, []);
    await ctx.close();
  });
}

async function runWrapAndTouch() {
  // PoD#4 (a7.5, a7.6): max-length strings (200-char unbroken where/to, 500-char prompt, 64-char SHA) wrap inside boxes at 411 px;
  // Controls keep their drawn size on touch, and the intended control owns each sampled tap.
  const longWhere = 'w'.repeat(200);
  const longTo = 't'.repeat(200);
  const longPrompt = 'p'.repeat(500);
  const longSha = 'a'.repeat(64);
  const board = makeFixtureBoard({
    includeStuck: false,
    extraSteps: [{
      id: 'max-len-step',
      title: 'Step with ' + longSha + ' and ' + 'x'.repeat(80),
      why: 'Test max lengths.',
      from: 'Director',
      created: '2026-12-03T15:30:00+08:00',
      _updated: '2026-12-03T15:30:00+08:00',
      status: 'open',
      order: 1,
      notes: '',
      blocker: '',
      parts: [
        { kind: 'instruction', text: 'SHA ' + longSha + ' ' + 'i'.repeat(180) },
        { kind: 'command', where: longWhere, text: 'omctl --sha ' + longSha + ' --token ' + 'c'.repeat(120) },
        { kind: 'prompt', to: longTo, text: longPrompt },
        { kind: 'instruction', text: 'Then type REPLACE' },
      ],
    }, {
      id: 'blocked-step',
      title: 'Blocked step',
      created: '2026-12-03T14:00:00+08:00',
      status: 'open',
      blocker: 'Waiting for a merge',
      parts: [{ kind: 'instruction', text: 'Check the train.' }],
    }, {
      id: 'settled-step',
      title: 'Settled step',
      created: '2026-12-03T13:00:00+08:00',
      _updated: '2026-12-03T14:00:00+08:00',
      status: 'done',
    }],
  });
  await withWorkBrowser(startHarnessServer({ boardResponder: () => ({ status: 200, body: board }) }), async (browser, origin) => {
    const { ctx, page, diag } = await openWorkPage(browser, origin, { width: 411, height: 793, touch: true, dark: true, freezeClock: true });

    for (const path of ['/steps', '/steps/max-len-step']) {
      await page.goto(`${origin}${path}`, { waitUntil: 'load' });
      await page.locator(path === '/steps' ? '[data-steps-view]' : '[data-step-detail-view]').waitFor();
      await page.evaluate(() => document.fonts.ready);

      // Wrapping check (a7.6): zero horizontal document overflow and every part box stays inside viewport
      const wrap = await page.evaluate(() => {
        const docOver = document.documentElement.scrollWidth - window.innerWidth;
        const boxes = [...document.querySelectorAll('.wait-card, .part-inst, .part-cmd, .part-prompt, .part-cmd-box, .part-cmd-where, .part-prompt-to, .part-prompt-prose, .step-title')];
        const bad = boxes
          .filter(el => el.getClientRects().length > 0 && el.scrollWidth - el.clientWidth > 1)
          .map(el => `${el.className}:${el.scrollWidth - el.clientWidth}`);
        return { docOver, bad };
      });
      assert.ok(wrap.docOver <= 1, `${path} 411 px doc overflow: ${JSON.stringify(wrap)}`);
      assert.deepEqual(wrap.bad, [], `${path} 411 px box overflow: ${JSON.stringify(wrap)}`);

      if (path === '/steps') {
        await page.locator('[data-recent-answers] > summary').click();
        const controls = '[data-waiting-step], .ans-row, .ans-row a[href]';
        const historyLink = page.locator('.ans-row a[href$="/settled-step"]');
        await historyLink.waitFor();
        await page.locator('[data-waiting-step="blocked-step"]').waitFor();
        const compact = await compactTouchLayout(page, { root: '[data-page-root]', controls });
        assert.ok(compact.n.controls >= 3);
        assert.deepEqual(compact.faults, [], 'waiting and history rows must stay compact on touch');
        await historyLink.scrollIntoViewIfNeeded();
        assert.equal(await historyLink.evaluate(link => {
          const r = link.getBoundingClientRect();
          const x = r.left + r.width / 2;
          return [-2, 2].some(offset => {
            const y = offset < 0 ? r.top + offset : r.bottom + offset;
            return document.elementFromPoint(x, y)?.closest('a') === link;
          });
        }), true, 'the settled step link must own a tap outside its drawn box');
      }

      // Compare at the same width, then verify that each drawn control owns its center and edges.
      const hits = await page.evaluate(() => {
        const root = document.querySelector('.vp[data-touch]');
        if (!root) throw new Error('missing touch page root');
        const controls = [...document.querySelectorAll('main a, main button, main summary')].filter(el => {
          const r = el.getBoundingClientRect();
          return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden';
        });
        const issues = [];
        const touchBoxes = controls.map(el => el.getBoundingClientRect());
        const touch = root.getAttribute('data-touch');
        root.removeAttribute('data-touch');
        const mouseBoxes = controls.map(el => el.getBoundingClientRect());
        root.setAttribute('data-touch', touch);
        for (const [i, el] of controls.entries()) {
          const { width, height } = touchBoxes[i];
          if (width > mouseBoxes[i].width + 0.5 || height > mouseBoxes[i].height + 0.5) {
            issues.push(`control grows on touch: ${el.className} ${el.textContent.trim().slice(0, 30)}`);
          }
        }
        for (const el of controls) {
          el.scrollIntoView({ block: 'center', inline: 'nearest' });
          const rect = el.getBoundingClientRect();
          const x = rect.left + rect.width / 2;
          for (const [label, y] of [['center', rect.top + rect.height / 2], ['top', rect.top + 2], ['bottom', rect.bottom - 2]]) {
            const hit = document.elementFromPoint(x, y);
            if (!hit || (hit !== el && !el.contains(hit))) {
              issues.push(`${label} tap missed ${el.className} (${el.textContent.trim().slice(0, 25)}): hit ${hit?.tagName}.${hit?.className}`);
            }
          }
        }
        const rects = controls.map(el => [el, el.getBoundingClientRect()]);
        for (let i = 0; i < rects.length; i++) {
          for (let j = i + 1; j < rects.length; j++) {
            const [a, ra] = rects[i], [b, rb] = rects[j];
            if (a.contains(b) || b.contains(a)) continue;
            const ox = Math.min(ra.right, rb.right) - Math.max(ra.left, rb.left);
            const oy = Math.min(ra.bottom, rb.bottom) - Math.max(ra.top, rb.top);
            if (ox > 1 && oy > 1) issues.push(`overlapping controls: ${a.textContent.trim().slice(0, 20)} vs ${b.textContent.trim().slice(0, 20)}`);
          }
        }
        return { count: controls.length, issues };
      });
      assert.ok(hits.count > 0, `${path}: expected > 0 touch controls`);
      assert.deepEqual(hits.issues, [], `${path} touch target / hit ownership issues: ${JSON.stringify(hits.issues)}`);
    }

    assert.deepEqual(diag.pageErrors, []);
    await ctx.close();
  });
}

async function runSlowPaint() {
  await withWorkBrowser(startHarnessServer({ delayBoardMs: 400 }), async (browser, origin) => {
    const { ctx, page, diag } = await openWorkPage(browser, origin, { freezeClock: true });
    await page.goto(`${origin}/steps`, { waitUntil: 'domcontentloaded' });
    const early = await page.evaluate(() => ({
      inlineStyles: document.querySelectorAll('style').length,
      links: [...document.querySelectorAll('link[rel="stylesheet"]')].map(l => l.getAttribute('href')),
      bg: getComputedStyle(document.body).backgroundColor,
    }));
    assert.equal(early.inlineStyles, 0);
    assert.ok(early.links.some(h => h.includes('ce-steps.css')));
    assert.notEqual(early.bg, 'rgb(255, 255, 255)');
    await page.locator('[data-steps-view]').waitFor();
    assert.deepEqual(diag.pageErrors, []);
    await ctx.close();
  });
}

async function runWriterBackedFlows() {
  // Real writer-backed proofs for a2.1 (Dashboard -> /steps/<id>), a2.2 (two cards bound to os#183
  // across initial/fresh/expiry), a2.3 (Board 503 retains readable details without stale "1 waiting on j3w1" or
  // highlighted Steps count), and a2.4 (drawer row focus across 30s refresh and expiry leaving another item).
  const writerData = runPythonWriter(`
import pathlib, tempfile, types
from unittest.mock import patch
import ce_admin, ce_admin_store as st, ce_owner_requests as reqs
from ce_work import board as ob

now = ${FIXED_NOW_MS / 1000}
with tempfile.TemporaryDirectory() as tmp:
  root = pathlib.Path(tmp)
  store = st.Store(root / 'admin', root / 'anchor')
  store.init()
  store.update_state(lambda s: s.update(mode='normal', epoch=1, setup={'release': '5.0.145'}, monitoring={'state': 'active'}))
  mon = root / 'monitor'
  mon.mkdir()
  work_row = {'id': 'os#183', 'repo': 'os', 'number': 183, 'lane': 'now', 'stage': 'working',
              'status': 'Working', 'title': 'Writer bound work item', 'item': '#183 (Writer bound work item)',
              'worktree': str(root / 'wt/183')}
  (mon / 'om-status.json').write_text(json.dumps({
    'generated_at': now - 20,
    'board': {'work': [work_row], 'agents': [], 'releases': [], 'gaps': [], 'incomplete': [],
              'public_bot': {'username': 'CeFixtureBot', 'fresh_until': now + 7200}},
  }), encoding='utf-8')
  admin = types.SimpleNamespace(store=store, registered=('os',))
  # Real step writer (a2.1 & a2.3)
  ob._step_change(
    admin,
    {'v': 1, 'op': 'board.step', 'action': 'add', 'sender': {},
     'step': {'id': 'writer-step-183', 'title': 'Verify writer step #183',
              'why': 'Confirm dashboard link lands on detail',
              'parts': [{'kind': 'command', 'where': 'on dev', 'text': 'omctl status'}]}},
    'Director',
    now - 300,
  )
  # Real owner-card writer: two distinct open cards bound to the SAME work row os#183 (a2.2 & a2.4)
  pane1 = {'handle': 'term_1', 'incarnationId': 'inc_1', 'worktreePath': str(root / 'wt/183'),
           'executionHostId': 'local', 'agentIdentity': 'codex', 'tabId': 'tab_1', 'leafId': 'leaf_1'}
  pane2 = {'handle': 'term_2', 'incarnationId': 'inc_2', 'worktreePath': str(root / 'wt/183'),
           'executionHostId': 'local', 'agentIdentity': 'codex', 'tabId': 'tab_2', 'leafId': 'leaf_2'}
  r1 = reqs.Requests(store, clock=lambda: now - 20)
  c1 = r1.create(
    thread={'route': 'standalone', 'project': 'os', 'task': 'a3-card-1', 'terminal': 'term_1', 'incarnation': 'inc_1', 'host': 'local'},
    source={'kind': 'orca', 'observed': pane1, 'answer_run': 'run_fixture_1'},
    reference='ref-card-1',
    question='First card for os#183: approve plan A?',
    options=['Approve A', 'Hold'],
    expires_in_s=60,
    epoch=1,
  )
  r1.claim_card(c1['id'])
  r1.bind_card(c1['id'], nonce=c1['card']['nonce'], owner=123456, message_id=1001, destination_verified=True)

  r2 = reqs.Requests(store, clock=lambda: now - 10)
  c2 = r2.create(
    thread={'route': 'standalone', 'project': 'os', 'task': 'a3-card-2', 'terminal': 'term_2', 'incarnation': 'inc_2', 'host': 'local'},
    source={'kind': 'orca', 'observed': pane2, 'answer_run': 'run_fixture_2'},
    reference='ref-card-2',
    question='Second card for os#183: approve plan B?',
    options=['Approve B', 'Defer'],
    expires_in_s=3600,
    epoch=1,
  )
  r2.claim_card(c2['id'])
  r2.bind_card(c2['id'], nonce=c2['card']['nonce'], owner=123456, message_id=1002, destination_verified=True)

  with patch.object(ce_admin, 'owner_telegram_id', return_value='123456'), \
       patch.object(ob, '_recovery_row', return_value=(None, '')), \
       patch.object(ob, '_pending_pod_runs', return_value=None), \
       patch.object(ob, '_owner_card_question_row', return_value='os#183'):
    initial_page = ob.view(admin, now=now, part='page', initial=True)
    fresh_page = ob.view(admin, now=now, part='page', initial=False)

  # Two separately written requests with identical public facts and no answer proof.
  r1.retire(c1['id'], 'closed')
  r2.retire(c2['id'], 'closed')
  proofless = reqs.Requests(store, clock=lambda: now - 10)
  def sent(reference, message_id):
    record = proofless.create(
      thread={'route': 'standalone', 'project': 'os', 'task': 'same-display'},
      source={'kind': 'ce'}, reference=reference, question='Review the same plan?',
      options=['Approve', 'Hold'], expires_in_s=3600, epoch=1,
    )
    proofless.claim_card(record['id'])
    proofless.bind_card(record['id'], nonce=record['card']['nonce'], owner=123456,
                        message_id=message_id, destination_verified=True)
    return record
  first, second = sent('first-revision', 20391871), sent('second-revision', 20391872)
  old, survivor = sorted((first, second), key=lambda row: row['id'])
  assert old['id'] != survivor['id']
  with patch.object(ce_admin, 'owner_telegram_id', return_value='123456'), \
       patch.object(ob, '_recovery_row', return_value=(None, '')), \
       patch.object(ob, '_pending_pod_runs', return_value=None):
    same_display_page = ob.view(admin, now=now, part='page', initial=True)
    proofless.retire(old['id'], 'closed')
    survivor_page = ob.view(admin, now=now, part='page', initial=True)
  cards = same_display_page['build'][0]['needs_you']['cards']
  assert len(cards) == 2
  assert 'card_proof' not in cards[0] and 'card_proof' not in cards[1]
  assert {k: v for k, v in cards[0].items() if k != 'card_id'} == {
      k: v for k, v in cards[1].items() if k != 'card_id'}
  remaining, = survivor_page['build'][0]['needs_you']['cards']
  settled, = [card for card in cards if card != remaining]
  for record, message_id in ((first, 20391871), (second, 20391872)):
    public = json.dumps(cards)
    assert all(private not in public for private in
               (record['id'], record['card']['nonce'], str(message_id)))

  # Single-step-only board for a2.3 (Board 503 readiness check)
  step_only_page = json.loads(json.dumps(fresh_page))
  step_only_page['build'][0]['needs_you'] = {'cards': [], 'coverage': 'complete', 'omitted_cards': 0}
  print(json.dumps({
    'initial': {'ok': True, 'snapshot': 'fresh', 'board': initial_page},
    'fresh': {'ok': True, 'snapshot': 'fresh', 'board': fresh_page},
    'sameDisplay': {'ok': True, 'snapshot': 'fresh', 'board': same_display_page},
    'survivor': {'ok': True, 'snapshot': 'fresh', 'board': survivor_page},
    'settledCardId': settled['card_id'],
    'stepOnly': {'ok': True, 'snapshot': 'fresh', 'board': step_only_page},
  }))
`);

  // Sanity-check writer payloads: initial deferred work_id=None, fresh bound BOTH cards to os#183
  const initCards = writerData.initial.board.build[0].needs_you.cards;
  const freshCards = writerData.fresh.board.build[0].needs_you.cards;
  assert.equal(initCards.length, 2, 'writer returned two open cards on initial read');
  assert.equal(freshCards.length, 2, 'writer returned two open cards on fresh read');
  assert.equal(initCards[0].work_id, null);
  assert.equal(initCards[1].work_id, null);
  assert.equal(freshCards[0].work_id, 'os#183');
  assert.equal(freshCards[1].work_id, 'os#183');
  assert.notEqual(freshCards[0].card_proof, freshCards[1].card_proof);
  const slug1 = `card-${freshCards[0].card_id}`;
  const slug2 = `card-${freshCards[1].card_id}`;
  assert.notEqual(slug1, slug2);

  let boardReply = { status: 200, body: writerData.initial };
  let answersReply = { status: 200, body: makeFixtureAnswers({ answers: [], omitted: 0 }) };
  let boardCalls = 0;
  await withWorkBrowser(startHarnessServer({
    boardResponder: (req, u) => {
      boardCalls++;
      return typeof boardReply === 'function' ? boardReply(req, u) : boardReply;
    },
    answersResponder: () => answersReply,
  }), async (browser, origin) => {
    const { ctx, page, diag } = await openWorkPage(browser, origin, { installClockIso: FIXED_NOW_ISO });
    const unexpectedPageErrors = attachBlinkMpaErrorFilter(page);

    // 1. a2.1: Dashboard links for writer-created owner step both lead directly to /steps/<id> and mount detail
    boardReply = { status: 200, body: writerData.fresh };
    await page.goto(`${origin}/`, { waitUntil: 'load' });
    await page.locator('html[data-ready="1"]').waitFor();
    const dashCardLink = page.locator('[data-wait-kind="step"] a.wait-act');
    assert.equal(await dashCardLink.getAttribute('href'), '/steps/writer-step-183');
    await Promise.all([
      page.waitForURL(`${origin}/steps/writer-step-183`),
      dashCardLink.click(),
    ]);
    await page.locator('[data-step-detail-view]').waitFor();
    assert.match(await page.locator('[data-step-detail-view]').textContent(), /Verify writer step #183/);

    // Also test Dashboard Needs you inbox link for the writer-created owner step
    await page.goto(`${origin}/`, { waitUntil: 'load' });
    await page.locator('html[data-ready="1"]').waitFor();
    await page.locator('.utb-inbox').click();
    await page.locator('[data-inbox]').waitFor();
    const dashInboxStep = page.locator('[data-inbox] a.lrow[href="/steps/writer-step-183"]');
    assert.equal(await dashInboxStep.count(), 1, 'Dashboard Needs you inbox must link directly to /steps/writer-step-183');
    await Promise.all([
      page.waitForURL(`${origin}/steps/writer-step-183`),
      dashInboxStep.click(),
    ]);
    await page.locator('[data-step-detail-view]').waitFor();
    assert.match(await page.locator('[data-step-detail-view]').textContent(), /Verify writer step #183/);

    // 2. a2.2 + a2.4: Two writer-bound cards for os#183 across initial -> fresh -> expiry
    boardReply = (req, u) => ({ status: 200, body: u.searchParams.get('fresh') === '1' ? writerData.fresh : writerData.initial });
    await page.goto(`${origin}/steps`, { waitUntil: 'load' });
    await page.locator('html[data-ready="1"]').waitFor();
    await page.locator(`#step-${slug1}`).waitFor();
    await page.locator(`#step-${slug2}`).waitFor();
    assert.equal(await page.locator('#step-os-183').count(), 0, 'card slug must never derive from work_id');

    // Open Needs you drawer on initial read, check both distinct links, and focus card 2 link
    await page.locator('.utb-inbox').click();
    await page.locator('[data-inbox]').waitFor();
    const link1 = page.locator(`[data-inbox] a.lrow[href="/steps/${slug1}"]`);
    const link2 = page.locator(`[data-inbox] a.lrow[href="/steps/${slug2}"]`);
    assert.equal(await link1.count(), 1);
    assert.equal(await link2.count(), 1);
    assert.equal(await link1.getAttribute('data-inbox-key'), `card:${slug1}`);
    assert.equal(await link2.getAttribute('data-inbox-key'), `card:${slug2}`);

    // Trigger 30s refresh -> fresh=1 binds both cards to os#183; slugs & focused card 2 link MUST stay intact!
    await link2.focus();
    await page.clock.fastForward(30000);
    await page.waitForTimeout(100);
    assert.equal(await page.locator(`#step-${slug1}`).count(), 1, 'card 1 keeps stable slug after fresh work_id binding');
    assert.equal(await page.locator(`#step-${slug2}`).count(), 1, 'card 2 keeps stable slug after fresh work_id binding');
    assert.equal(await page.evaluate(() => document.activeElement?.getAttribute('data-inbox-key')), `card:${slug2}`, '30s refresh keeps focus on surviving drawer row');

    // Click card 2 inbox link -> lands specifically on card 2 (#step-slug2[data-arrived]), NOT card 1!
    await link2.click();
    assert.equal(await page.locator(`#step-${slug2}[data-arrived]`).count(), 1);
    assert.equal(await page.locator(`#step-${slug1}[data-arrived]`).count(), 0);
    // Click card 1 inbox link -> lands specifically on card 1 (#step-slug1[data-arrived])!
    await page.locator('.utb-inbox').click();
    await page.locator('[data-inbox]').waitFor();
    await page.locator(`[data-inbox] a.lrow[href="/steps/${slug1}"]`).click();
    assert.equal(await page.locator(`#step-${slug1}[data-arrived]`).count(), 1);
    assert.equal(await page.locator(`#step-${slug2}[data-arrived]`).count(), 0);

    // Expiry transition (a2.2 & a2.4): focus card 1 in open drawer; fast-forward past card 1's 60s expiry (card 2 survives).
    // Card 1 disappears, card 2 keeps its exact slug & focus moves to surviving card 2 (never BODY)!
    await page.locator('.utb-inbox').click();
    await page.locator('[data-inbox]').waitFor();
    await page.locator(`[data-inbox] a.lrow[data-inbox-key="card:${slug1}"]`).focus();
    await page.clock.fastForward(20000); // now = +50s > card1 expires_at (+40s from FIXED_NOW_MS)
    await page.waitForTimeout(150);
    assert.equal(await page.locator(`#step-${slug1}`).count(), 0, 'expired card 1 removed');
    assert.equal(await page.locator(`#step-${slug2}`).count(), 1, 'surviving card 2 keeps exact slug after expiry');
    assert.equal(await page.evaluate(() => document.activeElement?.getAttribute('data-inbox-key')), `card:${slug2}`, 'focus moves to surviving card 2 on expiry, never BODY');
    await page.keyboard.press('Escape');

    // Save both exact links from a real writer read before one of the identical cards settles.
    boardReply = { status: 200, body: writerData.sameDisplay };
    await page.goto(`${origin}/`, { waitUntil: 'load' });
    await page.locator('html[data-ready="1"]').waitFor();
    await page.locator('.utb-inbox').click();
    const identicalLinks = await page.locator('[data-inbox] a[data-inbox-row="card"]')
      .filter({ hasText: 'Review the same plan?' }).evaluateAll(links => links.map(link => link.getAttribute('href')));
    const oldSlug = `card-${writerData.settledCardId}`;
    const survivorSlug = `card-${writerData.survivor.board.build[0].needs_you.cards[0].card_id}`;
    const oldHref = `/steps/${oldSlug}`;
    const survivorHref = `/steps/${survivorSlug}`;
    assert.deepEqual(new Set(identicalLinks), new Set([oldHref, survivorHref]));
    await page.goto(origin + oldHref, { waitUntil: 'load' });
    await page.locator(`#step-${oldSlug}[data-arrived]`).waitFor();
    await page.goto(origin + survivorHref, { waitUntil: 'load' });
    await page.locator(`#step-${survivorSlug}[data-arrived]`).waitFor();

    boardReply = { status: 200, body: writerData.survivor };
    await page.goto(origin + oldHref, { waitUntil: 'load' });
    await page.reload({ waitUntil: 'load' });
    await page.locator(`#step-${survivorSlug}`).waitFor();
    assert.equal(await page.locator('[data-wait-kind="card"][data-arrived]').count(), 0);
    assert.equal(await page.locator(`#step-${oldSlug}`).count(), 0);
    await page.goto(origin + survivorHref, { waitUntil: 'load' });
    const survivorCard = page.locator(`#step-${survivorSlug}[data-arrived]`);
    await survivorCard.waitFor();
    assert.match(await survivorCard.textContent(), /Review the same plan/);
    await page.locator('.utb-inbox').click();
    assert.equal(await page.locator(`[data-inbox] a[href="${survivorHref}"]`).count(), 1);
    assert.equal(await page.locator(`[data-inbox] a[href="${oldHref}"]`).count(), 0);

    const ambiguous = structuredClone(writerData.survivor);
    const projected = ambiguous.board.build[0].needs_you.cards;
    projected.push(
      { ...projected[0], expires_at: FIXED_NOW_MS / 1000 }, // expired duplicate still makes the ID ambiguous
      { ...projected[0], card_id: undefined },
      { ...projected[0], card_id: 'invalid' },
    );
    boardReply = { status: 200, body: ambiguous };
    await page.reload({ waitUntil: 'load' });
    await page.locator('[data-steps-view]').waitFor();
    assert.equal(await page.locator('[data-wait-kind="card"]').count(), 3);
    assert.equal(await page.locator('[data-wait-kind="card"][id]').count(), 0);
    await page.locator('.utb-inbox').click();
    assert.equal(await page.locator('[data-inbox] a[href^="/steps/card-"]').count(), 0);

    // 3. a2.3: Board 503 after a real writer-created open step keeps cached details readable with last read time,
    // withdraws Copy & inbox, removes the Steps badge, and never shows "1 waiting on j3w1"!
    boardReply = { status: 200, body: writerData.stepOnly };
    await page.goto(`${origin}/steps`, { waitUntil: 'load' });
    await page.locator('html[data-ready="1"]').waitFor();
    await page.locator('[data-steps-view]').waitFor();
    assert.equal(await page.locator('a.sub-tab[aria-current="page"] .cnt.has-wait').textContent(), '1');
    assert.match(await page.locator('.wait-panel .panel-hd').textContent(), /1 waiting on j3w1/);

    // Now Board returns HTTP 503
    boardReply = { status: 503, body: { ok: false } };
    await page.clock.fastForward(30000);
    await page.locator('[data-steps-stale]').waitFor();
    assert.equal(await page.locator('a.sub-tab[aria-current="page"] .cnt').count(), 0, 'Steps count must be omitted on Board 503');
    assert.equal(await page.locator('.sub-tab .cnt.has-wait').count(), 0, 'Steps tab must not stay highlighted on Board 503');
    assert.equal(await page.locator('.utb-inbox').getAttribute('data-inbox-count'), '0', 'inbox count withdrawn on Board 503');
    const cachedText = await page.locator('[data-steps-view]').textContent();
    assert.ok(!cachedText.includes('1 waiting on j3w1'), `Board 503 must not keep old detail under "1 waiting on j3w1": ${cachedText}`);
    assert.ok(cachedText.includes('Verify writer step #183'), 'cached step detail remains readable');
    assert.match(cachedText, /last read 16:1[89]|last read 16:2[0-9]/, 'last successful read time shown');
    assert.equal(await page.locator('[data-steps-cached="1"]').count(), 1);
    // Navigating in-page to the cached step detail keeps its text and local Copy available.
    await page.locator('a[data-step-nav="writer-step-183"]').click();
    await page.locator('[data-step-detail-view]').waitFor();
    assert.match(await page.locator('[data-step-detail-view]').textContent(), /omctl status/);
    assert.equal(await page.locator('[data-step-copy]:enabled').count(), 1, 'cached detail can copy its visible command');

    assert.deepEqual(unexpectedPageErrors, [], `pageErrors: ${unexpectedPageErrors}`);
    const unexpectedConsole = diag.consoleErrors.filter(e => !e.includes('503 (Service Unavailable)'));
    assert.deepEqual(unexpectedConsole, [], `consoleErrors: ${unexpectedConsole}`);
    const unexpectedAssets = diag.failedAssets.filter(e => !e.includes('/api/om?view=board'));
    assert.deepEqual(unexpectedAssets, [], `failedAssets: ${unexpectedAssets}`);
    await ctx.close();
  });
}

async function runScreens(group) {
  const targets = filterWorkScreens(group);
  await withWorkBrowser(startHarnessServer({
    boardResponder: () => ({ status: 200, body: makeFixtureBoard({ includeStuck: false }) }),
  }), async (browser, origin) => {
    for (const [w, h] of targets) {
      const touch = TOUCH.has(w);
      const { ctx, page, diag } = await openWorkPage(browser, origin, { width: w, height: h, touch, dark: true, freezeClock: true });
      for (const path of ['/steps', '/steps/750-orca-update']) {
        await page.goto(`${origin}${path}`, { waitUntil: 'load' });
        await page.locator('html[data-ready="1"]').waitFor();
        await page.locator(path === '/steps' ? '[data-steps-view]' : '[data-step-detail-view]').waitFor();
        await page.evaluate(() => document.fonts.ready);
        await assertInformativeTooltips(page);

        const layout = await runLayoutV3Check(page, w, h);
        assert.deepEqual(layout.faults || [], [], `${path} ${w}x${h} layout faults: ${JSON.stringify(layout.faults)}`);
        if (touch) {
          const compact = await compactTouchLayout(page, { root: '[data-page-root]' });
          assert.ok(compact.n.controls > 0, `${path} ${w}x${h}: expected measured touch controls`);
          assert.deepEqual(compact.faults, [], `${path} ${w}x${h}: same-width touch faults`);
        }

        // a2.9: rest state + open drawer/disclosure + focused & pressed states asserting changed controls were measured
        const restAlign = await checkPageAlignment(page);
        assert.ok(restAlign.controls > 0, `${path} ${w}x${h}: expected > 0 measured controls`);
        assert.deepEqual(restAlign.faults, [], `${path} ${w}x${h} rest alignment faults: ${JSON.stringify(restAlign.faults)}`);
        const restNames = new Set(restAlign.rows.map(r => r.name));
        if (path === '/steps') {
          assert.ok(restNames.has('brand button'), `${path} ${w}x${h} must measure brand button`);
          assert.ok(restNames.has('disclosure'), `${path} ${w}x${h} must measure Recent answers disclosure`);

          // Open Recent answers fold first, then Needs you drawer (clicking outside .utb dismisses drawer) + focused & pressed controls
          await page.locator('[data-recent-answers] > summary').click();
          assert.equal(await page.locator('[data-recent-answers]').evaluate(el => el.open), true);
          await page.locator('.utb-inbox').click();
          await page.locator('[data-inbox]').waitFor();
          await page.locator('.brand-btn[data-identity="telegram"]').focus();
          const openAlign = await checkPageAlignment(page, {
            forcePseudo: [{ selector: '.brand-btn[data-identity="telegram"], [data-recent-answers] > summary', states: ['active'] }],
          });
          assert.ok(openAlign.forcedCount > 0, `${path} ${w}x${h}: expected pressed controls forced`);
          assert.deepEqual(openAlign.faults, [], `${path} ${w}x${h} open/pressed alignment faults: ${JSON.stringify(openAlign.faults)}`);
          assert.ok(openAlign.rows.some(r => r.name === 'inbox group'), `${path} ${w}x${h} must measure open inbox group`);
          await page.locator('[data-inbox] [data-inbox-toggle]').click();
        } else {
          assert.ok(restNames.has('button'), `${path} ${w}x${h} must measure step detail Copy buttons`);

          // Measure the open drawer and pressed controls.
          await page.locator('.utb-inbox').click();
          await page.locator('[data-inbox]').waitFor();
          const detailAlign = await checkPageAlignment(page, {
            forcePseudo: [{ selector: '[data-step-copy], [data-inbox] [data-inbox-toggle]', states: ['active'] }],
          });
          assert.ok(detailAlign.forcedCount > 0);
          assert.deepEqual(detailAlign.faults, [], `${path} ${w}x${h} detail open/pressed alignment faults: ${JSON.stringify(detailAlign.faults)}`);
          assert.ok(detailAlign.rows.some(r => r.name === 'inbox group'), `${path} ${w}x${h} must measure open inbox group`);
          await page.keyboard.press('Escape');

          const copy = page.locator('[data-step-copy].part-prompt-copy');
          await copy.focus();
          assert.ok(await copy.evaluate(el => el.matches(':focus-visible')), `${path} ${w}x${h} Copy must have visible keyboard focus`);
          const focusedAlign = await checkPageAlignment(page);
          assert.deepEqual(focusedAlign.faults, [], `${path} ${w}x${h} focused Copy alignment faults: ${JSON.stringify(focusedAlign.faults)}`);
          assert.ok(focusedAlign.rows.some(r => r.cls.split('.').includes('part-prompt-copy')), `${path} ${w}x${h} must measure the focused Copy button`);
        }

        const topFont = await topPlatformFontFamily(page);
        assert.match(topFont, /SourceCodeVF|Source Code Pro/i, `${path} ${w}x${h}: expected served SourceCodeVF, got ${topFont}`);
      }
      assert.deepEqual(diag.pageErrors, [], `${w}x${h} pageErrors`);
      assert.deepEqual(diag.consoleErrors, [], `${w}x${h} consoleErrors`);
      assert.deepEqual(diag.failedAssets, [], `${w}x${h} failedAssets`);
      await ctx.close();
    }
  });
}

const TASK_DAY = '2026-12-03';

// spec.tasks: [{ id, repository, objective, lane, records: [[aid, role, dispatched, accepted|null, verdict|null]],
//   reports: [[hh:mm, state, initial]] }]; spec.stale, spec.omittedRows, spec.raw ({ rowId: entry } verbatim).
function taskTimeline(spec) {
  return runPythonWriter(`
import dataclasses, datetime as dt, types
import ce_pod_reads as pr
from ce_work import board as ob

spec = json.loads(${JSON.stringify(JSON.stringify(spec))})
day = ${JSON.stringify(TASK_DAY)}
now = int(dt.datetime.fromisoformat(day + 'T16:18:00+08:00').timestamp())
at = lambda hm: int(dt.datetime.fromisoformat(day + 'T' + hm + ':00+08:00').timestamp())
route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high', 'fallback_tag': None}
history, rows = {}, []
for task in spec['tasks']:
    records, unaccepted = [], []
    for aid, role, dispatched, accepted, verdict in task['records']:
        events = [{'kind': 'dispatched', 'at': at(dispatched), 'detail': 'PRIVATE-DISPATCH-DETAIL'}]
        if accepted:
            events.append({'kind': 'accepted', 'at': at(accepted),
                           'detail': 'read, succeeded' if role == 'review' else 'integrated, succeeded'})
            if verdict:
                events.append({'kind': 'review_verdict', 'at': at(accepted), 'detail': verdict})
        else:
            unaccepted.append((aid, 'task_' + aid, 'ctx_' + aid))
        records.append({'assignment': aid, 'role': role, 'profile': 'review-deep' if role == 'review' else 'build-deep',
                        'title': 'PRIVATE-ASSIGNMENT-TITLE', 'void': False, 'requested_route': route,
                        'effective_route': route, 'events': events})
    row = pr.Row(objective=task['objective'], repository=task['repository'],
                 worktree='/home/j3w1/worktrees/' + task['repository'].split('/')[1] + '/' + task['objective'],
                 branch='orca/' + task['objective'], run='run_fx' + task['objective'].replace('-', ''),
                 opened=day + 'T' + task.get('opened', '09:00') + ':00+08:00', unaccepted=tuple(unaccepted),
                 assignment_records=tuple(records), events=())
    merged, items = ob._pod_assignment_chronology(row, task['repository'], now)
    assert len(items) == len(records), task['id']
    events = [ob._event('pod', 'opened', row.opened), *merged]
    reports = task.get('reports') or []
    if reports:
        read = types.SimpleNamespace(status_history=lambda _item, reports=reports: {'events': [
            {'updated_at': day + 'T' + hm + ':00+08:00', 'state': state, 'initial': initial, 'reason': 'Fixture report'}
            for hm, state, initial in reports]})
        events.extend(ob._report_events(read, {}, None))
    history[task['id']] = ob._timeline_entry(events, earlier=False, binding=not reports, assignments=items)
    rows.append({'id': task['id'], 'lane': task.get('lane', 'now')})
history.update(spec.get('raw') or {})
rows.extend({'id': ident, 'lane': 'now'} for ident in (spec.get('raw') or {}) if ident not in {r['id'] for r in rows})
stored = {'work': history, 'omitted_rows': spec.get('omittedRows', 0), 'omitted_events': 0}
print(json.dumps(ob._view_timeline(stored, rows, stale=bool(spec.get('stale')), observed=now)))
`);
}

const TASK_741 = {
  id: 'pod#741', repository: 'j3w1/pod', objective: 'issue-741', opened: '15:00',
  records: [['a1', 'implement', '15:09', '15:29', null], ['a2', 'review', '15:29', '15:41', 'fail'],
            ['a3', 'implement', '15:41', '15:57', null], ['a4', 'review', '15:57', '16:08', 'fail']],
};
const TASK_762 = {
  id: 'os#762', repository: 'j3w1/os', objective: 'issue-762', opened: '14:10',
  records: [['a1', 'implement', '14:22', '15:07', null], ['a2', 'review', '15:07', '15:35', 'pass']],
};
const TASK_745 = {
  id: 'os#745', repository: 'j3w1/os', objective: 'issue-745', opened: '09:30',
  records: [['a1', 'implement', '13:10', null, null]],
  reports: [['13:00', 'blocked', false], ['13:10', 'working', false]],
};
const ROW_741 = { id: 'pod#741', repo: 'pod', number: 741, kind: 'issue', item: 'Agent Map parenting', title: 'Agent Map parenting',
  lane: 'now', stage: 'working', status: 'Failed', state: 'open', url: 'https://github.com/j3w1/pod/issues/741' };
const ROW_762 = { id: 'os#762', repo: 'os', number: 762, kind: 'issue', item: 'Status line aligned',
  title: 'Status line aligned', lane: 'now', stage: 'working', status: 'Delivered', state: 'open',
  url: 'https://github.com/j3w1/os/issues/762' };
const ROW_745 = { id: 'os#745', repo: 'os', number: 745, kind: 'issue', item: 'Waiting panel flicker',
  title: 'Waiting panel flicker', lane: 'now', stage: 'working', status: 'Working', state: 'open',
  url: 'https://github.com/j3w1/os/issues/745' };

function taskBoard({ tasks = [TASK_741, TASK_762, TASK_745], rows = [ROW_741, ROW_762, ROW_745], stale = false, omittedRows = 0,
  raw = undefined, timeline = undefined, gaps = undefined, extraSteps = [] } = {}) {
  const tl = timeline !== undefined ? timeline : taskTimeline({ tasks, stale, omittedRows, raw });
  return makeFixtureBoard({ includeStuck: false, stale, taskRows: rows, timeline: tl, gaps, extraSteps });
}

async function openTaskPage(browser, origin, path, { w = 1440, h = 900, touch = false } = {}) {
  const { ctx, page, diag } = await openWorkPage(browser, origin, { width: w, height: h, touch, dark: true, freezeClock: true });
  await page.goto(`${origin}${path}`, { waitUntil: 'load' });
  await page.locator('html[data-ready="1"]').waitFor();
  await page.locator('[data-step-detail-view], [data-steps-view]').first().waitFor();
  await page.evaluate(() => document.fonts.ready);
  return { ctx, page, diag };
}

function withBoard(board, fn, answers) {
  return withWorkBrowser(startHarnessServer({
    boardResponder: () => ({ status: 200, body: board }),
    answersResponder: answers ? () => ({ status: 200, body: answers }) : undefined,
  }), fn);
}

async function runTaskAuditGap(gap) {
  const timeline = taskTimeline({ tasks: [TASK_741] });
  const entry = timeline.work[ROW_741.id];
  entry.task_worktree = 'pod/accounting';
  const review = entry.assignments.find(a => a.assignment === 'a2');
  review.review_route.fallback_reason = 'Fallback from a held model pool. '.repeat(5).trim();
  const longReason = 'The report covers the assigned files and explains why the published data is incomplete. '.repeat(2)
    + 'Read the attached evidence for the remaining details.';
  if (gap === 'long-reason') review.review_reason = longReason;
  const board = taskBoard({ timeline, rows: [ROW_741], extraSteps: [{
    id: 'settled-csp-hashes', title: '#749 (CSP hashes)', status: 'done',
    _updated: '2026-11-30T21:30:00+08:00',
  }] });
  board.board.build[0].task_usage = { by_worktree: [{
    worktree: entry.task_worktree,
    task_cost: {
      work_id: ROW_741.id, window_start: `${TASK_DAY}T15:00:00+08:00`, window_end: FIXED_NOW_ISO,
      tokens: 500, usd: 14, partial: true,
      models: [
        { provider: 'claude', model: 'opus-5-5', usd: 8.5999 },
        { provider: 'codex', model: 'gpt-6.2-sol', usd: 5.4001 },
      ],
      rounds: [{ assignments: ['a2'], usd: 0.3975, partial: true }],
      attribution: { build: { tokens: 100, usd: 13.6025 } },
    },
  }] };
  const answers = makeFixtureAnswers({ answers: [{
    title: 'Earlier decision', answer: 'Done', card_proof: 'a'.repeat(64),
    answered_at: Date.parse('2026-11-30T21:33:00+08:00') / 1000,
  }] });
  await withBoard(board, async (browser, origin) => {
    for (const [w, h, touch] of [[1440, 900, false], [411, 793, true]]) {
      const { ctx, page } = await openTaskPage(browser, origin, gap === 'answers' ? '/steps' : '/steps/741', { w, h, touch });
      if (gap === 'cost') {
        const cost = page.locator('[data-task-cost="ok"]');
        assert.match(await cost.locator('h3').textContent(), /≈ \$14.*≈ estimates at API list prices/s);
        assert.equal(await cost.getByRole('img', { name: 'estimate at API list prices', exact: true }).count(), 5);
        assert.equal(await cost.locator('[data-tip="estimate at API list prices"]').count(), 5);
        assert.equal(await cost.locator('[title]').count(), 0);
        assert.match(await cost.textContent(), /By model.*≈ \$8\.60.*≈ \$5\.40.*By review round.*Build.*Round 1 · FAIL.*≈ \$0\.40.*partial/s);
        const fills = await cost.locator('.tc-row[data-identity] .tc-bar i').evaluateAll(nodes =>
          nodes.map(node => getComputedStyle(node).backgroundColor));
        assert.equal(new Set(fills).size, 2, 'provider bars use distinct identity colours');
        assert.equal(await cost.locator('.tc-lbl .prov-ic path').count(), 2);
        assert.deepEqual(await cost.locator('.tc-lbl .vh').allTextContents(), ['claude ', 'codex ']);
        assert.equal(await cost.locator('.tc-lbl [data-tip], .tc-lbl [title]').count(), 0);
        assert.ok(await cost.locator('.tc-usd').evaluateAll(nodes =>
          nodes.every(node => node.scrollWidth <= node.clientWidth)), `${w}: cost amounts fit`);
      } else if (gap === 'rounds') {
        const rounds = page.locator('.sk-rounds');
        assert.equal(await rounds.locator('.task-round-reason').count(), 0, 'empty review reason is omitted');
        assert.equal(await rounds.getByText('Reason unavailable').count(), 0);
        const first = rounds.locator('[data-round="1"]');
        const route = first.getByText('gpt-6.2-sol · high', { exact: true });
        assert.match(await route.getAttribute('data-tip'), /^codex\/gpt-6\.2-sol\/high.*Fallback from a held model pool/s);
        assert.equal(await rounds.locator('[title]').count(), 0);
        const [routeBox, timeBox, rowBox] = await Promise.all([
          route.boundingBox(), first.locator('.wt-when').boundingBox(), first.boundingBox(),
        ]);
        assert.ok(Math.abs(routeBox.y - timeBox.y) <= 3, `${w}: time stays beside route`);
        assert.ok(Math.abs(rowBox.x + rowBox.width - timeBox.x - timeBox.width - 10) <= 1,
          `${w}: metadata is right-aligned`);
        assert.ok(rowBox.height <= 31, `${w}: empty reason and fallback route do not add a line`);
      } else if (gap === 'long-reason') {
        const reason = page.locator('.task-round-reason');
        assert.equal(await reason.textContent(), longReason);
        assert.ok(await reason.evaluate(node => {
          const range = document.createRange();
          range.selectNodeContents(node);
          const bounds = node.getBoundingClientRect();
          return [...range.getClientRects()].every(rect => rect.right <= bounds.right + 1);
        }), `${w}: the full review reason is visible`);
      } else {
        const history = page.locator('[data-recent-answers]');
        await history.locator('summary').click();
        assert.equal(await history.locator('a[data-step-nav="settled-csp-hashes"]').innerText(), '#749 (CSP hashes)');
        const row = history.locator('.ans-row').filter({ hasText: 'Earlier decision' });
        const time = row.getByText('Mon 21:33', { exact: true });
        assert.ok(await time.evaluate(node => {
          const range = document.createRange();
          range.selectNodeContents(node);
          return range.getClientRects().length === 1 && node.scrollWidth <= node.clientWidth;
        }), `${w}: date and time fit on one line`);
        assert.equal(await row.locator('.ans-a').textContent(), ' Done');
      }
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), w);
      await ctx.close();
    }
  }, answers);
}

async function runTask() {
  // Producer-backed board: two failed reviews, a passed task and an active build.
  const board = taskBoard();
  const raw = JSON.stringify(board);
  for (const secret of ['PRIVATE-ASSIGNMENT-TITLE', 'PRIVATE-DISPATCH-DETAIL', 'task_a1', 'ctx_a1']) {
    assert.ok(!raw.includes(secret), `producer leaked ${secret}`);
  }
  await withBoard(board, async (browser, origin) => {
    // 741: failed row, four Pod assignments, two recorded FAIL verdicts.
    let { ctx, page, diag } = await openTaskPage(browser, origin, '/steps/741');
    const task = page.locator('[data-task="741"]');
    assert.equal(await task.getAttribute('data-task-row'), 'pod#741');
    assert.equal((await page.locator('.crumbs b').textContent()).trim(), '#741 (Agent Map parenting)');
    assert.equal((await task.locator('.step-title').textContent()).trim(), '#741 (Agent Map parenting): time and cost');
    assert.match(await task.locator('.panel-hd .hd-r').textContent(), /pod.*failed/);
    assert.equal(await task.locator('.panel-hd .hd-r .wt-when').count(), 0, 'no open stage: no since');
    assert.equal(await task.locator('[data-round]').count(), 2);
    assert.deepEqual(await task.locator('[data-round]').evaluateAll(n => n.map(e => [e.dataset.round, e.dataset.roundState, e.querySelector('.wt-when').textContent])),
      [['1', 'fail', '15:41'], ['2', 'fail', '16:08']]);
    const body = await task.textContent();
    assert.deepEqual(await task.locator('[data-round] .st').allTextContents(), ['FAIL', 'FAIL']);
    assert.match(body, /gpt-6\.2-sol · high/);
    const route = task.locator('[data-round="1"] .task-round-route');
    assert.equal(await route.getAttribute('data-tip'), 'codex/gpt-6.2-sol/high');
    assert.equal(await route.getAttribute('title'), null);
    assert.equal(await page.locator('[data-two-fail]').count(), 0);
    assert.equal(await task.locator('.sk-tbl tbody tr').count(), 2, 'only stages with produced time');
    assert.deepEqual(await task.locator('.sk-tbl tbody tr').evaluateAll(n => n.map(r => [...r.children].map(c => c.textContent.trim()))),
      [['working', '36m', '61%', 'slowest · 2 times'], ['in review', '23m', '39%', '2 times']]);
    assert.deepEqual(await task.locator('.sk-tbl tfoot tr > *').evaluateAll(n => n.map(c => c.textContent.trim())), ['Total', '59m', '100%', '']);
    assert.equal(await task.locator('.sk-bar .tl-seg').count(), 4);
    assert.equal(await task.locator('[data-task-cost="unavailable"]').count(), 1);
    assert.equal(await task.locator('[data-task-cost] .tc-row').count(), 0, 'no per-task cost producer');
    assert.equal(await task.locator('[data-time-note]').count(), 0);
    assert.match(await page.locator('.utb').textContent(), /Task · 59m so far/);
    assert.deepEqual(diag.pageErrors, []);
    assert.deepEqual(diag.consoleErrors, []);
    await ctx.close();

    // 745: active build open-ended through now, a blocked report span that is not a Pod stage.
    ({ ctx, page, diag } = await openTaskPage(browser, origin, '/steps/745'));
    const t745 = page.locator('[data-task="745"]');
    assert.match(await t745.locator('.panel-hd .hd-r').textContent(), /os.*working.*since 13:10/);
    assert.equal(await t745.locator('.sk-rounds').count(), 0);
    assert.match(await t745.locator('.empty.inline').first().textContent(), /No review yet/);
    assert.equal((await t745.locator('[data-time-note]').textContent()).trim(), 'Not counted: 10m blocked.');
    assert.deepEqual(diag.pageErrors, []);
    await ctx.close();

    // Steps list: live "Where work gets stuck" rows from the same timeline, links to the task pages.
    ({ ctx, page, diag } = await openTaskPage(browser, origin, '/steps'));
    const stuck = page.locator('[data-stuck]');
    assert.deepEqual(await stuck.locator('[data-stuck-row]').evaluateAll(n => n.map(e => [e.dataset.stuckRow, e.querySelector('a').getAttribute('href')])),
      [['745', '/steps/745'], ['762', '/steps/762'], ['741', '/steps/741']]);
    assert.match(await stuck.locator('.hd-n').textContent(), /3 in flight today/);
    assert.ok(!/FAIL|PASS/.test(await stuck.textContent()));
    await stuck.locator('[data-stuck-row="741"] a').click();
    await page.locator('[data-task="741"]').waitFor();
    assert.equal(new URL(page.url()).pathname, '/steps/741');
    await ctx.close();
  });
}

async function runTaskPassed() {
  await withBoard(taskBoard(), async (browser, origin) => {
    for (const [w, h, touch] of [[411, 793, true], [1440, 900, false]]) {
      const { ctx, page, diag } = await openTaskPage(browser, origin, '/steps/762', { w, h, touch });
      const task = page.locator('[data-task="762"]');
      assert.match(await task.locator('.panel-hd .hd-r').textContent(), /os.*delivered/);
      assert.equal(await task.locator('.panel-hd .st.p-ok').count(), 1);
      assert.deepEqual(await task.locator('[data-round]').evaluateAll(n => n.map(e => [e.dataset.roundState, e.querySelector('.wt-when').textContent])),
        [['pass', '15:35']]);
      assert.equal(await task.locator('.p-review').count(), 0, 'nothing is reviewing');
      assert.equal(await page.locator('[data-two-fail], .alert.warn').count(), 0);
      assert.deepEqual(await task.locator('.sk-tbl tbody tr').evaluateAll(n => n.map(r => r.firstElementChild.textContent.trim())), ['working', 'in review']);
      assert.equal(await task.locator('tr[data-slowest] th').textContent(), 'working');
      assert.match(await page.locator('.utb').textContent(), /Task · 1h 13m so far/);
      assert.equal(await task.locator('[data-round] .st').textContent(), 'PASS');
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
      assert.equal(overflow, 0, `${w}: no sideways scroll`);
      assert.deepEqual(diag.pageErrors, []);
      await ctx.close();
    }
  });
}

async function runTaskCoverage() {
  const pages = async (board, checks, answers) => withBoard(board, async (browser, origin) => {
    for (const [path, check] of checks) {
      const { ctx, page, diag } = await openTaskPage(browser, origin, path);
      await check(page);
      assert.deepEqual(diag.pageErrors, [], path);
      await ctx.close();
    }
  }, answers);

  // A settled Pod worker with no review_verdict still has no verdict, even with an effective route.
  const noVerdict = {
    ...TASK_762, records: TASK_762.records.map(([id, role, start, end]) => [id, role, start, end, null]),
  };
  await pages(taskBoard({ tasks: [noVerdict], rows: [ROW_762] }), [
    ['/steps/762', async page => {
      assert.equal(await page.locator('[data-round-state="finished"]').count(), 1);
      assert.equal(await page.locator('[data-round-state="pass"]').count(), 0);
    }],
  ]);

  const timeline = taskTimeline({ tasks: [TASK_741] });
  const taskEntry = timeline.work[ROW_741.id];
  taskEntry.task_worktree = 'pod/accounting';
  taskEntry.task_stage_coverage = 'today-partial';
  taskEntry.review_limit = { failed: 2, cap: 2, rescope_left: 0, auto_round_left: 0 };
  taskEntry.assignments.find(a => a.assignment === 'a2').review_reason = 'Review summary';
  const verified = taskBoard({ timeline, rows: [ROW_741] });
  const facts = verified.board.build[0];
  const reviewCard = {
    kind: 'question', title: 'Review decision', card_proof: 'e'.repeat(64),
    work_id: ROW_741.id, review_limit: true, opened_at: Date.parse(`${TASK_DAY}T16:09:00+08:00`) / 1000,
    expires_at: Date.parse(`${TASK_DAY}T17:00:00+08:00`) / 1000,
  };
  facts.needs_you.cards.push(reviewCard);
  facts.task_usage = { by_worktree: [
    { worktree: 'pod/accounting', task_cost: {
      work_id: ROW_741.id, window_start: `${TASK_DAY}T15:00:00+08:00`, window_end: `${TASK_DAY}T16:18:00+08:00`,
      tokens: 500, usd: 1.25, partial: true,
      models: [{ provider: 'claude', model: 'claude-sonnet-5-5', usd: 1.25, priced: true }],
      rounds: [{ assignments: ['a2'], usd: 0.25 }],
      attribution: { build: { tokens: 100, usd: 0.5 }, unmatched: { tokens: 50, usd: 0.25 },
        ambiguous: { tokens: 25, usd: 0.25 } },
    } },
  ] };
  await pages(verified, [
    ['/steps/741', async page => {
      assert.match(await page.locator('[data-two-fail]').textContent(), /2 reviews failed.*card is open/);
      assert.match(await page.locator('[data-round="1"]').textContent(), /Review summary/);
      const stage = page.locator('[data-task-time]');
      assert.match(await stage.textContent(), /queuedUnknown.*awaiting publicationUnknown/s);
      assert.match(await stage.textContent(), /Earlier time and gaps are unknown/);
      const cost = page.locator('[data-task-cost="ok"]');
      assert.match(await cost.textContent(), /\$1\.25.*rolling 7-day.*partial/s);
      assert.match(await cost.textContent(), /claude.*Build.*Round 1 · FAIL.*Unmatched.*Ambiguous/s);
    }],
  ]);
  const cost = facts.task_usage.by_worktree[0].task_cost;
  cost.attribution.review = { tokens: 325, usd: 0.25 };
  cost.rounds = null;
  await pages(verified, [
    ['/steps/741', async page => {
      await page.getByText('A decision card was answered.', { exact: false }).waitFor();
      assert.match(await page.locator('[data-task-cost="ok"]').textContent(), /Reviews combined/);
    }],
  ], makeFixtureAnswers({ answers: [{ title: reviewCard.title, answer: 'Split', card_proof: reviewCard.card_proof,
    answered_at: Date.parse(`${TASK_DAY}T16:12:00+08:00`) / 1000 }] }));
  reviewCard.expires_at = Date.parse(`${TASK_DAY}T16:10:00+08:00`) / 1000;
  await pages(verified, [
    ['/steps/741', async page => assert.match(await page.locator('[data-two-fail]').textContent(), /Card status is unverified/)],
  ]);
  facts.task_usage.by_worktree[0].worktree = 'pod/unrelated';
  delete taskEntry.review_limit;
  await pages(verified, [
    ['/steps/741', async page => {
      assert.equal(await page.locator('[data-task-cost="unavailable"]').count(), 1);
      assert.equal(await page.locator('[data-two-fail]').count(), 0, 'two fail verdicts do not prove Pod reached its cap');
    }],
  ]);

  // No timeline in the read (the page fit dropped it): rows still identify the task, nothing claims "no review".
  await pages(taskBoard({ timeline: null }), [
    ['/steps/741', async page => {
      assert.equal(await page.locator('[data-rounds-unavailable]').count(), 1);
      assert.equal(await page.locator('[data-task-time="unavailable"]').count(), 1);
      assert.equal(await page.locator('text=No review yet').count(), 0);
      assert.match(await page.locator('.utb').textContent(), /Task · no stage times/);
    }],
    ['/steps', async page => assert.equal(await page.locator('[data-stuck]').count(), 0)],
    ['/steps/999', async page => assert.match(await page.locator('[data-task-missing]').textContent(), /not in this Workboard read/)],
  ]);
  // work_unavailable and only counts after a tight page fit.
  await pages(taskBoard({ timeline: { work: {}, work_unavailable: true, omitted_rows: 0, omitted_events: 0 } }), [
    ['/steps/741', async page => assert.equal(await page.locator('[data-task-time="unavailable"]').count(), 1)],
  ]);
  // Rows and timeline entries left out to fit: the missing task says so; the stuck panel says it is partial.
  await pages(taskBoard({ omittedRows: 4, gaps: ['Board: 3 work omitted to fit the reply'] }), [
    ['/steps/999', async page => assert.match(await page.locator('[data-task-missing]').textContent(), /left some work out/)],
    ['/steps', async page => assert.match(await page.locator('[data-stuck] .panel-foot').textContent(), /Partial read/)],
  ]);
  // Segments that the producer could not project, and malformed or overlapping segments, fail closed.
  const base = taskTimeline({ tasks: [TASK_741] });
  const entry = base.work['pod#741'];
  const overlap = structuredClone(entry);
  overlap.segments[1].start_at = overlap.segments[0].start_at;
  await pages(taskBoard({ rows: [ROW_741], timeline: { ...base, work: { 'pod#741': { ...entry, segments: undefined, segments_unavailable: true } } } }), [
    ['/steps/741', async page => {
      assert.equal(await page.locator('[data-task-time="unavailable"]').count(), 1);
      assert.equal(await page.locator('[data-round]').count(), 2, 'Pod rounds stay');
    }],
  ]);
  await pages(taskBoard({ rows: [ROW_741], timeline: { ...base, work: { 'pod#741': overlap } } }), [
    ['/steps/741', async page => assert.equal(await page.locator('[data-task-time="unavailable"]').count(), 1)],
  ]);
  // Stale snapshot: the producer strips segments and active assignments; settled rounds stay, labelled last read.
  await pages(taskBoard({ stale: true }), [
    ['/steps/741', async page => {
      assert.equal(await page.locator('[data-steps-stale]').count(), 1);
      assert.equal(await page.locator('[data-task-time="none"]').count(), 1);
      assert.match(await page.locator('[data-task-time]').textContent(), /next fresh read/);
      assert.equal(await page.locator('[data-round]').count(), 2);
    }],
    ['/steps/745', async page => assert.match(await page.locator('[data-task="745"]').textContent(), /No finished review in the last read/)],
  ]);
}

async function runTaskIdentity() {
  // Two repositories share #741: the bare number is ambiguous; each repository-qualified slug names one row exactly.
  const dup = { ...TASK_741, id: 'os#741', repository: 'j3w1/os' };
  const dupRow = { ...ROW_741, id: 'os#741', repo: 'os', item: 'Other 741', title: 'Other 741' };
  // Rows that do not carry their exact identity never match: wrong repo field, wrong number, duplicate ids.
  const badRows = [
    { ...ROW_762, id: 'os#763', number: 764 },
    { ...ROW_762, id: 'other#765', repo: 'os', number: 765 },
  ];
  const ownerStep = {
    id: '762', title: '#762 owner step with a bare number id', why: '', from: 'Director',
    created: '2026-12-03T15:20:00+08:00', _updated: '2026-12-03T15:20:00+08:00', status: 'open', order: 1, notes: '', blocker: '',
    parts: [{ kind: 'instruction', text: 'Fixture step' }],
  };

  const board = taskBoard({ tasks: [TASK_741, dup, TASK_762], rows: [ROW_741, dupRow, ROW_762, ...badRows], extraSteps: [ownerStep] });
  await withBoard(board, async (browser, origin) => {
    let { ctx, page } = await openTaskPage(browser, origin, '/steps/741');
    assert.deepEqual(await page.locator('[data-task-choice]').evaluateAll(n => n.map(a => [a.dataset.taskChoice, a.getAttribute('href')])),
      [['pod#741', '/steps/pod.741'], ['os#741', '/steps/os.741']]);
    await page.locator('[data-task-choice="pod#741"]').click();
    await page.locator('[data-task="pod.741"]').waitFor();
    assert.equal(await page.locator('[data-task="pod.741"]').getAttribute('data-task-row'), 'pod#741');
    await ctx.close();
    for (const path of ['/steps/763', '/steps/764', '/steps/765', '/steps/other.765']) {
      ({ ctx, page } = await openTaskPage(browser, origin, path));
      assert.equal(await page.locator('[data-task-missing]').count(), 1, path);
      await ctx.close();
    }
    // An owner step whose id is a bare number keeps its step page; the task stays reachable as repo.number.
    ({ ctx, page } = await openTaskPage(browser, origin, '/steps/762'));
    assert.equal(await page.locator('[data-step-id="762"]').count(), 1);
    assert.equal(await page.locator('[data-task]').count(), 0);
    await ctx.close();
    ({ ctx, page } = await openTaskPage(browser, origin, '/steps/os.762'));
    assert.equal(await page.locator('[data-task-row="os#762"]').count(), 1);
    await ctx.close();
    // The step brief matches only a unique bare number: #741 is ambiguous, so the 750 step shows no brief.
    ({ ctx, page } = await openTaskPage(browser, origin, '/steps/750-orca-update'));
    assert.equal(await page.locator('[data-step-id="750-orca-update"]').count(), 1);
    assert.equal(await page.locator('[data-task-brief]').count(), 0);
    await ctx.close();
  });
}

async function runArrivalScroll() {
  // Regression a6.3: overflowing capped waiting list preserves nonzero inner scroll through separate Answers redraw.
  const extraCards = Array.from({ length: 6 }, (_, i) => ({
    kind: 'question',
    title: `#854 overflow card ${i + 1}: confirm item below inner viewport`,
    from: 'Analyst',
    opened_at: Date.parse('2026-12-03T15:05:00+08:00') / 1000 + i * 60,
    expires_at: Date.parse('2026-12-03T22:00:00+08:00') / 1000,
    options: ['Approve', 'Hold'],
    card_id: String(i + 2).repeat(64),
    card_proof: 'e' + String(i + 2).repeat(63),
  }));
  const targetSlug = `card-${'7'.repeat(64)}`;
  const board = makeFixtureBoard({ includeStuck: false, extraCards });
  const answers = makeFixtureAnswers();
  let releaseAnswers;
  let answersCalls = 0;
  const heldAnswers = new Promise(resolve => { releaseAnswers = resolve; });

  await withWorkBrowser(startHarnessServer({
    boardResponder: () => ({ status: 200, body: board }),
    answersResponder: async () => {
      answersCalls += 1;
      if (answersCalls === 1) await heldAnswers;
      return { status: 200, body: answers };
    },
  }), async (browser, origin) => {
    const { ctx, page, diag } = await openWorkPage(browser, origin, {
      installClockIso: FIXED_NOW_ISO,
      initScripts: [() => {
        window.__scrollIntoViewCalls = [];
        const orig = Element.prototype.scrollIntoView;
        Element.prototype.scrollIntoView = function (...args) {
          window.__scrollIntoViewCalls.push(this.id || this.tagName);
          return orig.apply(this, args);
        };
      }],
    });

    await page.goto(`${origin}/steps/${targetSlug}`, { waitUntil: 'load' });
    await page.locator(`#step-${targetSlug}[data-arrived]`).waitFor();

    const before = await page.evaluate(slug => {
      const scroller = document.querySelector('[data-land-scroll]');
      const card = document.querySelector(`#step-${slug}`);
      const sr = scroller.getBoundingClientRect();
      const cr = card.getBoundingClientRect();
      return {
        scrollHeight: scroller.scrollHeight,
        clientHeight: scroller.clientHeight,
        scrollTop: scroller.scrollTop,
        visible: cr.top >= sr.top - 1 && cr.bottom <= sr.bottom + 1,
        arrived: card.getAttribute('data-arrived'),
        scrollCalls: window.__scrollIntoViewCalls.length,
      };
    }, targetSlug);
    assert.ok(before.scrollHeight > before.clientHeight, `fixture must overflow inner scroller: ${JSON.stringify(before)}`);
    assert.ok(before.scrollTop > 0, `Board draw must scroll inner list to landed card: ${JSON.stringify(before)}`);
    assert.equal(before.visible, true, `landed card must be visible after Board draw: ${JSON.stringify(before)}`);
    assert.equal(before.arrived, '', 'Board draw starts active arrival pulse');
    assert.equal(before.scrollCalls, 1, 'Board draw calls scrollIntoView once');

    const prevScroller = await page.locator('[data-land-scroll]').elementHandle();
    await page.clock.fastForward(40);
    releaseAnswers();
    await page.waitForFunction(el => !el.isConnected, prevScroller);
    await prevScroller.dispose();

    const after = await page.evaluate(slug => {
      const scroller = document.querySelector('[data-land-scroll]');
      const card = document.querySelector(`#step-${slug}`);
      const sr = scroller.getBoundingClientRect();
      const cr = card.getBoundingClientRect();
      return {
        scrollTop: scroller.scrollTop,
        visible: cr.top >= sr.top - 1 && cr.bottom <= sr.bottom + 1,
        arrived: card.getAttribute('data-arrived'),
        delay: card.style.getPropertyValue('animation-delay'),
        scrollCalls: window.__scrollIntoViewCalls.length,
      };
    }, targetSlug);
    assert.equal(after.scrollTop, before.scrollTop, `Answers redraw must preserve nonzero inner scrollTop (${before.scrollTop}), got ${after.scrollTop}`);
    assert.equal(after.visible, true, `landed card must remain visible after Answers redraw: ${JSON.stringify(after)}`);
    assert.equal(after.arrived, '', 'Answers redraw must keep original arrival pulse active');
    const delayMatch = /^-(\d+)ms$/.exec(after.delay);
    assert.ok(delayMatch && Number(delayMatch[1]) >= 40 && Number(delayMatch[1]) < 2000, `Answers redraw must preserve pulse progress, got ${after.delay}`);
    assert.equal(after.scrollCalls, 1, 'Answers redraw must not re-scroll');

    assert.deepEqual(diag.pageErrors, []);
    assert.deepEqual(diag.consoleErrors, []);
    await ctx.close();
  });
}

const cmd = process.argv[2] || '';
if (cmd === 'behavior') await runBehavior();
else if (cmd === 'arrival-scroll') await runArrivalScroll();
else if (cmd === 'writer-flows') await runWriterBackedFlows();
else if (cmd === 'typed-parts') await runTypedParts();
else if (cmd === 'refusal') await runRefusal();
else if (cmd === 'wrap-and-touch') await runWrapAndTouch();
else if (cmd === 'slow-paint') await runSlowPaint();
else if (cmd === 'screens') await runScreens(process.argv[3] || '');
else if (cmd === 'task') await runTask();
else if (cmd === 'task-passed') await runTaskPassed();
else if (cmd === 'task-coverage') await runTaskCoverage();
else if (cmd === 'task-audit-gap') await runTaskAuditGap(process.argv[3]);
else if (cmd === 'task-identity') await runTaskIdentity();
else {
  console.error('usage: behavior|writer-flows|typed-parts|refusal|wrap-and-touch|slow-paint|screens [desk|touch]|task|task-passed|task-coverage|task-identity');
  process.exit(2);
}
"""


def _run_steps_driver(*args):
    run_node_driver(STEPS_DRIVER, 'steps', *args)


@unittest.skipUnless(chromium_reason()[0] is not None, chromium_reason()[1] or '')
class StepsChromiumTests(unittest.TestCase):
    def test_steps_behavior_cards_answers_and_detail(self):
        _run_steps_driver('behavior')

    def test_steps_arrival_preserves_capped_list_inner_scroll(self):
        _run_steps_driver('arrival-scroll')

    def test_steps_writer_backed_identity_readiness_and_focus(self):
        _run_steps_driver('writer-flows')

    def test_steps_typed_parts_copy_and_typed_word(self):
        _run_steps_driver('typed-parts')

    def test_steps_refusal_latch_and_expiry(self):
        _run_steps_driver('refusal')

    def test_steps_wrap_and_touch_hit_ownership(self):
        _run_steps_driver('wrap-and-touch')

    def test_steps_slow_first_paint(self):
        _run_steps_driver('slow-paint')

    def test_steps_screens_desk(self):
        _run_steps_driver('screens', 'desk')

    def test_steps_screens_touch(self):
        _run_steps_driver('screens', 'touch')


    # #855 Task page on fixtures from the real Pod chronology and Workboard timeline producers.
    def test_task_page_from_producer_timeline(self):
        _run_steps_driver('task')

    def test_task_passed_state(self):
        _run_steps_driver('task-passed')

    def test_task_unavailable_partial_and_stale_coverage(self):
        _run_steps_driver('task-coverage')

    def test_task_cost_audit_gap(self):
        _run_steps_driver('task-audit-gap', 'cost')

    def test_task_review_rounds_audit_gap(self):
        _run_steps_driver('task-audit-gap', 'rounds')

    def test_task_review_reason_is_fully_visible(self):
        _run_steps_driver('task-audit-gap', 'long-reason')

    def test_steps_recent_answers_audit_gap(self):
        _run_steps_driver('task-audit-gap', 'answers')

    def test_task_exact_identity_and_owner_step_precedence(self):
        _run_steps_driver('task-identity')


if __name__ == '__main__':
    unittest.main()
