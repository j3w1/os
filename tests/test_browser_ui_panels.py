"""The OM Browser viewer's Passwords and Files panels (#530), mocked.

What must hold: the Passwords panel prefills its search with the main name of the site its own browser's tab shows
(ap.www.namecheap.com is "namecheap", shop.example.co.uk is "example", tienda.example.com.pe is "example"), from a
small built-in table of multi-label suffixes, never the Public Suffix List; it ranks accounts exact origin, then the
same site, then the word anywhere in origin, site, label, service or username, then the rest ("Other accounts"), most
recently used first within each. The Files panel lists downloads newest first, with a short China time and a size, and
long names cut in the middle. Pure logic runs in node against the real modules; the layouts run in the system Chromium
with the production CSP and a mocked controller, on Browser: the desktop's panel is a side panel and the
screen ends where it starts; the phone's panel is a sheet between the screen and the dock. Nothing of this machine is
read. A mocked layout is not evidence that a real phone or the live controller behaves the same.
"""
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

import support  # noqa: F401  (kit/lib on the path)
from support import ROOT
from test_browser_engine_suite import node_major

UI = ROOT / 'kit' / 'browser' / 'ui'
NODE = shutil.which('node')

# ---------- pure logic, in node, against the real modules ----------

LOGIC = r"""
const path = require('path');
const { pathToFileURL } = require('url');
// The modules read a CSRF meta tag and look for their page when imported: a page that is neither.
globalThis.document = { querySelector: (s) => (s.startsWith('meta') ? { content: 'X' } : null),
  getElementById: () => null, addEventListener() {}, documentElement: {} };
globalThis.window = globalThis; globalThis.location = { pathname: '/', search: '', hash: '' };
globalThis.addEventListener = () => {}; globalThis.navigator = {};
(async () => {
  const pw = await import(pathToFileURL(path.join(process.env.UI, 'static', 'om-passwords.js')));
  const files = await import(pathToFileURL(path.join(process.env.UI, 'static', 'om-files.js')));
  const input = JSON.parse(process.env.CASES);
  const out = {};
  out.siteName = input.hosts.map((h) => pw.siteName(h));
  out.pickTab = input.tabs.map((t) => (pw.pickTab(t) || {}).tab || null);
  out.rank = input.ranks.map(([query, origin]) => {
    const r = pw.rankAccounts(input.accounts, query, origin);
    return { groups: r.groups.map((g) => [g.title, g.accounts.map((a) => a.id)]), others: r.others.map((a) => a.id) };
  });
  out.split = input.names.map((n) => files.splitName(n));
  out.time = input.times.map((t) => files.shortTime(t, input.now));
  out.size = input.sizes.map((n) => files.fileSize(n));
  out.order = files.newestFirst(input.downloads).map((d) => d.name);
  console.log(JSON.stringify(out));
})().catch((e) => { console.error(e); process.exit(1); });
"""


def account(n, label, origins=(), used=None, **extra):
    return {'id': 'a%d' % n, 'label': label, 'origins': list(origins), 'site': '', 'service': '', 'username': 'user%d' % n,
            'path': '/web/x/user%d/' % n, 'last_use': {'at': used} if used else None, **extra}


ACCOUNTS = [
    account(1, 'namecheap.com', ['https://namecheap.com'], '2026-11-20T10:00:00Z', username='j3w1'),
    account(2, 'ap.namecheap.com', ['https://ap.namecheap.com'], '2026-11-20T09:00:00Z', username='example-ap'),
    account(3, 'Namecheap API key', [], '2026-11-20T11:00:00Z', service='namecheap-api', username='api-user'),
    account(4, 'Old login', ['https://www.namecheap.com'], None),
    account(5, 'GitHub', ['https://github.com'], '2026-11-20T12:00:00Z', username='namecheap-bot'),
    account(6, 'Bank', ['https://bank.example'], '2026-11-01T00:00:00Z'),
    account(7, 'Shop', ['https://shop.example.co.uk'], '2026-11-19T00:00:00Z'),
    # Only its folder names the word: the folder is not one of the matched fields.
    account(8, 'Folder only', ['https://other.test'], None, path='/web/namecheap/x/'),
    # No origin, but its site field names the same site.
    account(9, 'Billing', [], '2026-11-18T00:00:00Z', site='namecheap.com'),
]


@unittest.skipUnless(NODE and node_major() >= 24, 'needs node 24 or newer')
class PanelLogicTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cases = {
            'hosts': ['ap.www.namecheap.com', 'shop.example.co.uk', 'tienda.example.com.pe', 'namecheap.com',
                      'NameCheap.COM.', 'a.b.example.com.cn', 'x.example.com.au', 'y.example.co.jp', 'z.example.com.br',
                      'w.example.com.mx', 'v.example.co.nz', 'u.example.org.uk', 'localhost', '192.168.99.2', '[::1]',
                      'nas.lan', 'co.uk', ''],
            'tabs': [[], [{'tab': 'A'}], [{'tab': 'A'}, {'tab': 'B'}], [{'tab': 'A', 'active': True}, {'tab': 'B'}]],
            'accounts': ACCOUNTS,
            'ranks': [['namecheap', 'https://ap.namecheap.com'], ['NameCheap', 'https://ap.namecheap.com'],
                      ['', 'https://ap.namecheap.com'], ['github', 'https://ap.namecheap.com'], ['namecheap', None]],
            'names': ['invoice-NC-2026-11-19-final.pdf', 'b.zip', 'exactly-sixteen.', 'a' * 17],
            'now': '2026-11-25T12:00:00Z',
            'times': ['2026-11-25T11:02:00Z', '2026-11-25T10:40:00Z', '2026-11-19T08:05:00Z', '2026-11-17T02:00:00Z',
                      '2025-11-17T02:00:00Z', '2026-11-24T17:30:00Z', '2026-11-24T15:30:00Z', None, 'not a time'],
            'sizes': [500, 84000, 220000, 1200000, 5000000, 3100000000, None],
            'downloads': [{'name': 'old', 'completed_at': '2026-11-17T02:00:00Z'}, {'name': 'new', 'completed_at': '2026-11-25T11:02:00Z'},
                          {'name': 'running', 'state': 'in_progress'}, {'name': 'mid', 'completed_at': '2026-11-19T08:05:00Z'},
                          {'name': 'unknown'}],
        }
        with tempfile.TemporaryDirectory(prefix='om-ui-panels-') as d:
            script = pathlib.Path(d) / 'logic.js'
            script.write_text(LOGIC)
            p = subprocess.run([NODE, str(script)], capture_output=True, text=True, timeout=60, cwd=d,
                               env={'PATH': os.environ.get('PATH', '/usr/bin'), 'HOME': d, 'UI': str(UI),
                                    'CASES': json.dumps(cases)})
        if p.returncode != 0:
            raise AssertionError(p.stderr[-3000:])
        cls.out = json.loads(p.stdout)

    def test_the_site_name_is_the_label_before_the_suffix(self):
        names = [[n['word'], n['site']] for n in self.out['siteName']]
        self.assertEqual(names, [
            ['namecheap', 'namecheap.com'], ['example', 'example.co.uk'], ['example', 'example.com.pe'],
            ['namecheap', 'namecheap.com'], ['namecheap', 'namecheap.com'], ['example', 'example.com.cn'],
            ['example', 'example.com.au'], ['example', 'example.co.jp'], ['example', 'example.com.br'],
            ['example', 'example.com.mx'], ['example', 'example.co.nz'], ['example', 'example.org.uk'],
            ['localhost', 'localhost'], ['192.168.99.2', '192.168.99.2'], ['[::1]', '[::1]'], ['nas', 'nas.lan'],
            ['co', 'co.uk'], ['', '']])

    def test_the_suffix_table_is_small_and_built_in(self):
        text = (UI / 'static' / 'om-passwords.js').read_text()
        for suffix in ('co.uk', 'com.pe', 'com.cn', 'com.au', 'co.jp', 'com.br', 'com.mx', 'co.nz', 'org.uk'):
            self.assertIn("'" + suffix + "'", text)
        self.assertNotRegex(text, r'publicsuffix|public_suffix_list', 'the Public Suffix List is not vendored')

    def test_the_tab_is_the_active_one_else_the_only_else_the_newest(self):
        self.assertEqual(self.out['pickTab'], [None, 'A', 'B', 'A'])

    def test_ranking_exact_origin_then_site_then_word_then_others_most_recent_first(self):
        site = ['This site · namecheap.com', ['a2', 'a1', 'a9', 'a4']]
        mentions = ['Mentions namecheap', ['a5', 'a3']]
        others = ['a7', 'a6', 'a8']
        self.assertEqual(self.out['rank'][0], {'groups': [site, mentions], 'others': others})

    def test_the_word_matches_whatever_its_case(self):
        self.assertEqual(self.out['rank'][1]['groups'][0][1], ['a2', 'a1', 'a9', 'a4'])
        self.assertEqual(self.out['rank'][1]['groups'][1], ['Mentions NameCheap', ['a5', 'a3']])

    def test_an_empty_search_shows_every_account_most_recent_first(self):
        self.assertEqual(self.out['rank'][2], {'groups': [['All accounts', ['a5', 'a3', 'a1', 'a2', 'a7', 'a9', 'a6', 'a8', 'a4']]],
                                               'others': []})

    def test_a_typed_word_ranks_this_site_only_where_it_matches(self):
        self.assertEqual(self.out['rank'][3], {'groups': [['Mentions github', ['a5']]],
                                               'others': ['a3', 'a1', 'a2', 'a7', 'a9', 'a6', 'a8', 'a4']})

    def test_without_a_tab_every_match_is_a_mention(self):
        self.assertEqual(self.out['rank'][4]['groups'], [['Mentions namecheap', ['a5', 'a3', 'a1', 'a2', 'a9', 'a4']]])

    def test_long_names_are_cut_in_the_middle_keeping_the_end(self):
        self.assertEqual(self.out['split'], [['invoice-NC-2026-11-', '19-final.pdf'], ['b.zip', ''],
                                             ['exactly-sixteen.', ''], ['a' * 5, 'a' * 12]])

    def test_times_are_short_china_times(self):
        self.assertEqual(self.out['time'], ['19:02', '18:40', 'Thu 16:05', 'Nov 17', 'Nov 17, 2025', '01:30',
                                            'Tue 23:30', '—', '—'])

    def test_sizes_read_like_the_design(self):
        self.assertEqual(self.out['size'], ['500 B', '84 KB', '220 KB', '1.2 MB', '5.0 MB', '3.1 GB', '—'])

    def test_downloads_newest_first_running_ones_on_top(self):
        self.assertEqual(self.out['order'], ['running', 'new', 'mid', 'old', 'unknown'])


# ---------- the stylesheet and markup rules of the panels ----------

class PanelSheetTests(unittest.TestCase):
    def test_new_rules_sit_in_the_marked_block_and_hold_no_colour(self):
        from test_browser_ui_layout import colour_problems
        css = (UI / 'static' / 'ui.css').read_text()
        self.assertEqual(css.count('/* #530 panels */'), 1)
        block = css.split('/* #530 panels */', 1)[1]
        self.assertEqual(colour_problems(block), [])
        for rule in ('.quick-panel', '.panel-row', '.panel-totp', '.panel-file'):
            self.assertIn(rule, block)

    def test_the_drawers_open_as_panels_with_their_controls(self):
        browser_js = (UI / 'static' / 'om-browser.js').read_text()
        self.assertFalse((UI / 'pages' / 'index.html').exists(), 'legacy index.html is retired')
        for needle in ('id="pw-q"', 'id="pw-context"', 'id="pw-quick"', 'id="pw-needs"',
                       '/passwords/sign-ins', '/passwords/to-save', '/passwords/certificates',
                       '/passwords/vault', 'id="files-root"', 'data-drawer-close'):
            self.assertIn(needle, browser_js, f'om-browser.js: {needle}')
        for removed in ('id="pw-legacy"', 'id="pw-legacy-open"', 'id="pm-panel"', 'id="passwords-root"'):
            self.assertNotIn(removed, browser_js, 'cramped embedded legacy mode is removed from the drawer')
        fragment = (UI / 'pages' / 'renovation' / 'files.html').read_text()
        self.assertIn('data-om-mount="files"', fragment)
        script = (UI / 'static' / 'om-files.js').read_text()
        self.assertNotIn("id: 'send'", script, 'files upload as soon as they are picked')
        self.assertIn("id: 'pick', type: 'file'", script)
        self.assertIn("id: 'downloads'", script)

    def test_the_upload_button_opens_the_file_picker_and_marks_a_drop_target(self):
        script = (UI / 'static' / 'om-files.js').read_text()
        self.assertIn("el('button', { id: 'files-drop', type: 'button'", script)
        self.assertIn('onclick: () => choose.click()', script)
        self.assertIn("picker.setAttribute('data-drop-target', '')", script)
        self.assertIn('.files-view [data-drop-target]', (UI / 'static' / 'om-secondary.css').read_text())

    def test_no_table_element_loses_its_role(self):
        script = (UI / 'static' / 'om-files.js').read_text()
        for role in ('table', 'rowgroup', 'row', 'cell'):
            self.assertIn("role: '" + role + "'", script)


# ---------- the panels in Chromium, production CSP, mocked controller ----------

PANELS_DRIVER = r"""
(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM, headless: true });
  const report = {};
  const NOW = Date.parse('2026-11-25T12:00:00Z');
  const t = (iso) => iso;
  const many = Array.from({ length: 41 }, (_, i) => acct(10 + i, { label: 'Account ' + (i + 1), username: 'person' + (i + 1),
    origins: ['https://site' + (i + 1) + '.example'], service: 'svc', totp: { has_seed: false }, last_use: null }));
  const quick = [
    acct(1, { label: 'namecheap.com', username: 'j3w1', origins: ['https://namecheap.com'], service: 'namecheap', totp: { has_seed: false }, last_use: { at: '2026-11-25T11:30:00Z' } }),
    acct(2, { label: 'ap.namecheap.com', username: 'example-ap', origins: ['https://ap.namecheap.com'], service: 'namecheap', totp: { has_seed: true }, last_use: { at: '2026-11-25T11:00:00Z' } }),
    acct(3, { label: 'Namecheap API key', username: 'api-user', origins: [], service: 'namecheap-api', default_confirmed: false, totp: { has_seed: false }, last_use: { at: '2026-11-25T09:00:00Z' } }),
    ...many];
  const filled = [], values = [], codes = [];
  const quickTree = { source: { store: 'local', generation: 1 }, fetched_at: '2026-11-25T12:00:00Z', complete: true, accounts: quick, proposals: [] };
  const downloads = [
    { name: 'contract-example-v3.docx', size: 96000, state: 'complete', completed_at: '2026-11-17T02:00:00Z' },
    { name: 'invoice-NC-2026-11-19-final.pdf', size: 84000, state: 'complete', completed_at: '2026-11-25T11:02:00Z' },
    { name: 'shipping-label-SF1442.png', size: 220000, state: 'complete', completed_at: '2026-11-19T08:05:00Z' },
    { name: 'vendor-catalogue-winter.xlsx', size: 1200000, state: 'complete', completed_at: '2026-11-25T10:40:00Z' }];
  const owner = { control: { mode: 'owner', epoch: 9, requests: [], waiting: [], activity: null, presence: {} }, engine: { state: 'connected' }, browser: { version: '154', pages: 1, open_dialogs: [] }, auth_waits: [], downloads: { tracked: 4, in_progress: 0 } };
  const ownerDoc = { ok: true, status: owner, owner_has_control: true, waits: [] };
  overrideAnswer = (p, body) => {
    if (p === '/api/status') return ownerDoc;
    if (p === '/api/pm/tree') return { ok: true, tree: quickTree };
    if (p === '/api/pm/pending') return { ok: true, proposals: 0 };
    if (p === '/api/auth/waits') return { ok: true, waits: [] };
    if (p === '/api/fill/tabs') return { ok: true, tabs: [{ tab: 'T0', origin: 'https://old.example', title: 'Old' }, { tab: 'T1', origin: 'https://ap.www.namecheap.com', title: 'Namecheap' }] };
    if (p === '/api/fill/accounts') return { ok: true, tab: body.tab, epoch: 9, document: 'D1', login_origins: ['https://namecheap.com', 'https://ap.namecheap.com'],
      accounts: quick.slice(0, 3).map((a) => ({ account_id: a.id, label: a.label, username: a.username, origins: a.origins })) };
    if (p === '/api/fill') { filled.push(body); return { ok: true, result: { filled: ['username', 'password'] } }; }
    if (p === '/api/pm/value') { values.push(body); return { ok: true, field: body.field, value: 'fixture-secret', entry: null, default: true }; }
    if (p === '/api/pm/code') { codes.push(body); const left = 30 - Math.floor(pageNow() / 1000) % 30; return { ok: true, code: codes.length > 1 && left > 20 ? '105277' : '482913', remaining: left, period: 30 }; }
    if (p === '/api/files') return { ok: true, downloads, free_bytes: 1e10, folder: '/home/j3w1/Downloads/om-browser' };
    if (p === '/api/pm/offers') return { ok: true, offers: [] };
    if (p === '/api/pm/cert/tabs') return { ok: true, tabs: [] };
    return answer(p, body);
  };
  // The page's own clock (installed at NOW, then running, plus every runFor): the controller mock counts its TOTP periods
  // on it, so a code is never read near a real-time boundary the page does not see.
  let pageClock = { real: Date.now(), advanced: 0 };
  const pageNow = () => NOW + (Date.now() - pageClock.real) + pageClock.advanced;
  const runFor = async (context, ms) => { pageClock.advanced += ms; await context.clock.runFor(ms); };
  async function open(viewport, mobile, { where = '/browser', init = null } = {}) {
    const context = await browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile, colorScheme: 'dark' });
    await context.clock.install({ time: NOW });
    pageClock = { real: Date.now(), advanced: 0 };
    await context.grantPermissions(['clipboard-read', 'clipboard-write'], { origin: ORIGIN });
    await context.route('**/*', serve);
    await sockets(context, () => ownerDoc);
    await context.clearCookies();                 // the layout fixtures' remembered Actual size: these start at Fit
    if (init) await context.addInitScript(init);
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', (e) => errors.push('pageerror: ' + e.message));
    page.on('console', (m) => { if (m.type() === 'error') errors.push('console: ' + m.text()); });
    await page.goto(ORIGIN + where);
    if (where === '/' || where === '/browser') {
      await page.waitForFunction(() => {
        const state = document.querySelector('#control-state');
        return Boolean(state && (state.className.includes('warning') || state.className.includes('p-ok')));
      });
      await page.waitForFunction(width => document.querySelector('#screen canvas')?.width === width, FRAME_WIDTH);
    }
    return { context, page, errors };
  }
  // Waits for a condition, and says whether it came instead of failing the whole run.
  const came = (page, fn, arg, timeout = 3000) => page.waitForFunction(fn, arg, { timeout }).then(() => true, () => false);
  // The label's focus ring while the hidden file input has keyboard focus.
  const ringOnPick = (page) => page.evaluate(() => {
    const pick = document.getElementById('files-drop');
    const style = pick && getComputedStyle(pick);
    return { focused: document.activeElement === pick, visible: Boolean(pick && pick.matches(':focus-visible')),
      ring: style ? style.outlineStyle !== 'none' && parseFloat(style.outlineWidth) > 0 : false };
  });
  const box = (page, sel) => page.evaluate((s) => { const r = document.querySelector(s)?.getBoundingClientRect(); return r ? { x: r.x, y: r.y, right: r.right, bottom: r.bottom, width: r.width, height: r.height } : null; }, sel);
  const settle = (page) => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  for (const [name, viewport, mobile] of [['360', { width: 360, height: 740 }, true], ['412', { width: 412, height: 915 }, true],
    ['720', { width: 720, height: 840 }, true], ['740', { width: 740, height: 360 }, true], ['915', { width: 915, height: 412 }, true],
    ['1366', { width: 1366, height: 700 }, false]]) {
    filled.length = 0; values.length = 0; codes.length = 0;
    const { context, page, errors } = await open(viewport, mobile);
    const before = await box(page, '#screen-wrap');
    if (mobile) await page.locator('#passwords-open').tap(); else await page.locator('#passwords-open').click();
    await page.locator('#pw-quick .panel-row').first().waitFor();
    await page.waitForFunction(() => document.querySelector('#pw-q').value === 'namecheap');
    await page.waitForTimeout(300); await settle(page);
    const panel = await box(page, '#passwords-drawer'), screen = await box(page, '#screen-wrap'), canvas = await box(page, '#screen canvas');
    const bar = await box(page, '#viewer-bar'), dock = await box(page, '.bar-dock');
    const rows = await page.locator('#pw-quick .panel-row').evaluateAll((nodes) => nodes.map((n) => n.querySelector('strong').textContent));
    const groups = await page.locator('#pw-quick .panel-group').allTextContents();
    const controls = await page.locator('#pw-quick .panel-row button, #pw-quick .panel-row a, #passwords-drawer [data-drawer-close], #pw-q').evaluateAll((nodes) => nodes.map((n) => {
      const box = (n.closest('.search-field') || n).getBoundingClientRect();
      const after = getComputedStyle(n, '::after');
      const hitWidth = after && after.content !== 'none' ? Math.max(box.width, parseFloat(after.width) || 0) : box.width;
      const hitHeight = after && after.content !== 'none' ? Math.max(box.height, parseFloat(after.height) || 0) : box.height;
      return {width: box.width, height: box.height, hitWidth, hitHeight, copy: n.classList.contains('copy-button'), row: Boolean(n.closest('.panel-row'))};
    }));
    const focused = await page.evaluate(() => document.activeElement && document.activeElement.id);
    const hint = await page.locator('#pw-hint').evaluate((n) => getComputedStyle(n).display !== 'none' ? n.textContent : null);
    const more = await page.locator('#pw-quick .panel-more').textContent();
    const needsLinks = await page.locator('#pw-needs a').evaluateAll((nodes) => nodes.map((n) => n.getAttribute('href')));
    const legacyCount = await page.locator('#pw-legacy').count();
    const layout = await overflow(page);
    await fixtureScreenshot(page, 'passwords-' + name);
    report['passwords-' + name] = { errors, before, panel, screen, canvas, bar, dock, rows, groups, controls, mobile, focused, hint, more, needsLinks, legacyCount, layout, viewport };
    if (name === '1366' || name === '412') {
      // Fill: the existing two-step path, top match on Enter (desktop) or one tap (phone).
      if (name === '1366') await page.keyboard.press('Enter');
      else await page.locator('#pw-quick .panel-row').first().getByRole('button', { name: /^Fill/ }).tap();
      await page.waitForFunction((n) => document.querySelector('#pw-status').textContent.includes('Filled'), null);
      report['passwords-' + name].filled = filled.slice();
      report['passwords-' + name].status = await page.locator('#pw-status').textContent();
      // TOTP: the live code at rest, from the controller (never a seed); one tap copies it; it refreshes at its boundary.
      const totp = page.locator('#pw-quick .panel-totp').first();
      await page.waitForFunction(() => /^\d{3} \d{3}$/.test(document.querySelector('#pw-quick .panel-totp .panel-code').textContent));
      const atRest = await totp.locator('.panel-code').textContent(), askedAtRest = codes.length;
      const fillLeft = await totp.locator('.panel-fill').getAttribute('data-fill');
      if (mobile) await totp.tap(); else await totp.click();
      await page.waitForFunction(async () => (await navigator.clipboard.readText()) === '482913');
      const copiedCode = await page.evaluate(async () => await navigator.clipboard.readText());
      await runFor(context, 31000);
      await page.waitForFunction(() => document.querySelector('#pw-quick .panel-totp .panel-code').textContent === '105 277');
      report['passwords-' + name].totp = { atRest, askedAtRest, fillLeft, copiedCode, asked: codes.map((c) => c.account),
        seedReads: values.filter((v) => v.field === 'TOTP_SEED').length, afterPeriod: await totp.locator('.panel-code').textContent() };
      await page.evaluate(() => Object.defineProperty(navigator, 'clipboard', {configurable: true, value: {
        async writeText() { throw new Error('Clipboard denied'); },
      }}));
      try {
        await totp.press('Enter');
        const guidance = page.locator('#passwords-drawer').getByText(
          'The browser refused the clipboard. The code is shown on the button.', {exact: true});
        await guidance.waitFor();
        const liveSelector = '[aria-live="polite"], [aria-live="assertive"], :is([role="status"], [role="alert"]):not([aria-live="off"])';
        report['passwords-' + name].totpRefusal = {
          announcement: await page.locator('#passwords-drawer #copy-status[aria-live="polite"]').allTextContents(),
          guidanceAnnounced: await guidance.evaluate((node, selector) => !!node.closest(selector), liveSelector),
          failureCue: await totp.evaluate(node => node.hasAttribute('data-copy-failed')),
        };
      } finally {
        await page.evaluate(() => { delete navigator.clipboard; });
      }
      await page.locator('#passwords-drawer [data-drawer-close]').click();
      const askedBeforeClose = codes.length;
      await runFor(context, 61000);
      report['passwords-' + name].totp.askedAfterClose = codes.length - askedBeforeClose;
      if (mobile) await page.locator('#passwords-open').tap(); else await page.locator('#passwords-open').click();
      await page.waitForFunction(() => document.querySelector('#pw-q').value === 'namecheap');
      await page.locator('#pw-quick .panel-row').first().waitFor();
      // Copy username, then clearing the search shows everything and typing a word ranks again.
      await page.locator('#pw-quick .panel-row').first().getByRole('button', { name: /^Copy the username/ }).click();
      await page.waitForFunction(async () => (await navigator.clipboard.readText()) !== '482913');
      report['passwords-' + name].copiedUser = await page.evaluate(async () => await navigator.clipboard.readText());
      await page.locator('#pw-q').fill('');
      await page.waitForFunction(() => document.querySelectorAll('#pw-quick .panel-row').length >= 44);
      report['passwords-' + name].cleared = await page.locator('#pw-quick .panel-group').allTextContents();
      await page.locator('#passwords-drawer [data-drawer-close]').click();
      await page.waitForFunction(() => document.querySelector('#drawer-layer').hidden);
      report['passwords-' + name].restored = await box(page, '#screen-wrap');
      if (name === '1366') {
        await page.locator('#passwords-open').click();
        await page.waitForFunction(() => document.querySelector('#pw-q').value === 'namecheap');
        await page.keyboard.press('Escape');
        report['passwords-' + name].escCloses = await page.locator('#drawer-layer').isHidden();
      }
    }
    // Files from More.
    if (mobile) { await page.locator('#more-toggle').tap(); await page.locator('#files-open').tap(); }
    else { await page.locator('#more-toggle').click(); await page.locator('#files-open').click(); }
    await page.locator('#files-root #downloads [role="row"]').first().waitFor();
    await page.waitForTimeout(200); await settle(page);
    const fpanel = await box(page, '#files-drawer'), fscreen = await box(page, '#screen-wrap');
    const names = await page.locator('#files-root #downloads [role="row"]').evaluateAll((nodes) => nodes.map((n) => [n.querySelector('.panel-name, .file-name').textContent, n.querySelector('.panel-meta, .wt-when').textContent]));
    const send = await page.locator('#files-root #send').count();
    await fixtureScreenshot(page, 'files-' + name);
    report['files-' + name] = { errors: errors.slice(), panel: fpanel, screen: fscreen, names, send, layout: await overflow(page), viewport };
    if (name === '360') {
      // A long name is cut in the middle: its head ends in an ellipsis and its end (the extension) stays in view.
      downloads.push({ name: 'a-report-with-a-very-long-file-name-from-the-vendor-2026-11-25.pdf', size: 5, state: 'complete', completed_at: '2026-11-25T11:50:00Z' });
      await page.locator('#files-drawer [data-drawer-close]').tap();
      await page.locator('#more-toggle').tap(); await page.locator('#files-open').tap();
      await page.waitForFunction(() => document.querySelector('#files-root #downloads [role="row"] .panel-name, #files-root #downloads [role="row"] .file-name').textContent.startsWith('a-report'));
      report['files-' + name].longName = await page.locator('#files-root #downloads [role="row"]').first().evaluate((row) => {
        const head = row.querySelector('.panel-name-head, .file-name-start'), tail = row.querySelector('.panel-name-tail, .file-name-end'), cell = row.querySelector('.panel-who, .wt-left');
        return { cut: head.scrollWidth > head.clientWidth, tail: tail.textContent, tailInside: tail.getBoundingClientRect().right <= cell.getBoundingClientRect().right + 0.5 };
      });
      report['files-' + name].longLayout = await overflow(page);
      downloads.pop();
    }
    if (name === '412' || name === '1366') {
      // Upload on pick: no Upload button, the progress line shows and the list is read again.
      let uploads = 0;
      await page.route('**/api/files/upload', (route) => { uploads++; return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ ok: true, complete: true, name: 'order-photos.zip' }) }); });
      await Promise.all([
        page.waitForResponse((res) =>
          new URL(res.url()).pathname === '/api/files/upload'
          && res.request().method() === 'POST'
          && res.request().headers()['x-om-filename'] === 'order-photos.zip'
        ),
        page.locator('#files-root #pick').setInputFiles({ name: 'order-photos.zip', mimeType: 'application/zip', buffer: Buffer.alloc(2048) }),
      ]);
      await page.waitForFunction(() => document.querySelector('#files-root #uploads').textContent.includes('order-photos.zip'));
      report['files-' + name].uploads = uploads;
      report['files-' + name].uploadLine = await page.locator('#files-root #uploads').textContent();
      await page.locator('#files-root #downloads [role="row"]').first().getByRole('button', { name: /^Copy the path/ }).click();
      await page.waitForFunction(async () => (await navigator.clipboard.readText()).startsWith('/home/'));
      report['files-' + name].copiedPath = await page.evaluate(async () => await navigator.clipboard.readText());
      report['files-' + name].save = await page.locator('#files-root #downloads [role="row"]').first().locator('a').getAttribute('href');
    }
    await context.close();
  }
  {
    codes.length = 0;
    const { context, page, errors } = await open({ width: 412, height: 915 }, true, { where: '/browser' });
    try {
      await page.locator('#passwords-open').tap();
      const drawer = page.locator('#passwords-drawer');
      const totp = drawer.getByRole('button', { name: 'Copy code 482 913' });
      await totp.waitFor();
      const copy = async (button, expected) => {
        await button.tap();
        await page.waitForFunction(async value => (await navigator.clipboard.readText()) === value, expected);
        return { cue: await button.evaluate(node => node.hasAttribute('data-copied')),
          announced: await drawer.locator('#copy-status').textContent() };
      };
      const user = await copy(drawer.getByRole('button', { name: 'Copy the username of ap.namecheap.com', exact: true }), 'example-ap');
      const password = await copy(drawer.getByRole('button', { name: 'Copy the Default password of ap.namecheap.com', exact: true }), 'fixture-secret');
      const code = await copy(totp, '482913');
      const countdown = totp.locator('.panel-fill');
      const start = Number(await countdown.getAttribute('data-fill'));
      await runFor(context, 3000);
      const later = Number(await countdown.getAttribute('data-fill'));
      report.touchCopy = { user, password, code, start, later, path: new URL(page.url()).pathname, errors };
    } finally {
      await context.close();
    }
  }
  // ---------- the standalone /files page: its Refresh, its folder and free-space line, and the upload control's focus ring ----------
  for (const [name, viewport, mobile] of [['360', { width: 360, height: 740 }, true], ['1366', { width: 1366, height: 700 }, false]]) {
    let reads = 0;
    const before = overrideAnswer;
    overrideAnswer = (p, body) => { if (p === '/api/files') reads++; return before(p, body); };
    const { context, page, errors } = await open(viewport, mobile, { where: '/files' });
    await page.locator('#downloads [role="row"]').first().waitFor();
    await page.waitForTimeout(200); await settle(page);
    await fixtureScreenshot(page, 'standalone-files-' + name);
    const more = page.locator('.utb-more');
    if (await more.count()) {
      if (mobile) await more.tap(); else await more.click();
    }
    const view = { viewport, layout: await overflow(page),
      folder: await page.evaluate(() => document.getElementById('folder')?.textContent ?? null),
      free: await page.evaluate(() => document.getElementById('free')?.textContent ?? null),
      refresh: await page.locator('#refresh').isVisible().catch(() => false),
      rows: await page.locator('#downloads [role="row"]').count() };
    const readsBefore = reads;
    if (view.refresh) { await page.locator('#refresh').click(); await came(page, () => true); await page.waitForTimeout(200); }
    view.reread = reads > readsBefore;
    if (await more.count()) await page.keyboard.press('Escape');
    if (!mobile) {
      for (let i = 0; i < 30 && !(await page.evaluate(() => document.activeElement && document.activeElement.id === 'files-drop')); i++) await page.keyboard.press('Tab');
      view.focusRing = await ringOnPick(page);
    }
    view.errors = errors.slice();
    report['standalone-files-' + name] = view;
    overrideAnswer = before;
    await context.close();
  }
  if (process.env.BEHAVIOUR === '1') report.behaviour = await behaviour();
  await browser.close();
  console.log(JSON.stringify(report, null, 1));

  // ---------- behaviour on a desktop, from the review of the first cut (a5) ----------
  async function behaviour() {
    const out = {};
    const base = overrideAnswer;
    const calls = [];
    const held = {};                              // path -> { promise, release }: every request to it waits until released
    const hold = (p) => { let release; const promise = new Promise((r) => { release = r; }); held[p] = { promise, release: () => { delete held[p]; release(); } }; };
    let tabs = [{ tab: 'T1', origin: 'https://ap.www.namecheap.com', title: 'Namecheap' }];
    let code = { ok: true, code: '482913' };
    let uploads = 0;
    let treeFails = true;                         // R0: the first read of the accounts fails, after a wait
    overrideAnswer = async (p, body) => {
      calls.push({ p, body });
      if (held[p]) await held[p].promise;
      if (p === '/api/pm/tree' && treeFails) return { ok: false, code: 'pm_unavailable' };
      if (p === '/api/fill/tabs') return { ok: true, tabs };
      if (p === '/api/fill/accounts' && body.tab === 'T2') {
        const account = many[4];
        return { ok: true, tab: body.tab, epoch: 9, document: 'D2', login_origins: account.origins,
          accounts: [{ account_id: account.id, label: account.label, username: account.username, origins: account.origins }] };
      }
      if (p === '/api/pm/code') return code.ok ? { ok: true, code: code.code, remaining: 30 - Math.floor(pageNow() / 1000) % 30, period: 30 } : { ok: false, code: code.problem };
      return base(p, body);
    };
    const init = () => {
      // The intervals om-passwords.js keeps running, by the stack that started them.
      const running = new Set(), start = window.setInterval, stop = window.clearInterval;
      window.__pwIntervals = () => running.size;
      window.setInterval = function (fn, ms, ...rest) {
        const id = start.call(window, fn, ms, ...rest);
        if (String(new Error().stack).includes('om-passwords.js')) running.add(id);
        return id;
      };
      window.clearInterval = function (id) { running.delete(id); return stop.call(window, id); };
      let hidden = false;
      Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => (hidden ? 'hidden' : 'visible') });
      Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden });
      window.__setHidden = (value) => { hidden = value; document.dispatchEvent(new Event('visibilitychange')); };
    };
    hold('/api/pm/tree');                         // R0: the first read of the accounts is slow (3-29 s live)
    const { context, page, errors } = await open({ width: 1366, height: 700 }, false, { init });
    await context.route('**/api/files/upload', (route) => { uploads++; return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ ok: true, complete: true, name: 'dropped.txt' }) }); });
    const fills = () => calls.filter((c) => c.p === '/api/fill/accounts').map((c) => c.body.tab);
    const openPasswords = async () => { await page.locator('#passwords-open').click(); };
    const closePasswords = async () => { await page.locator('#passwords-drawer [data-drawer-close]').click(); await page.waitForFunction(() => document.querySelector('#drawer-layer').hidden); };

    // R0 (installed review of 4.6.258): while the first read is out, the list says so; then the accounts replace it.
    await openPasswords();
    await page.waitForFunction(() => document.querySelector('#pw-q').value === 'namecheap');
    out.slowTree = { reading: await came(page, () => document.querySelector('#pw-quick [role="status"][aria-busy="true"]')),
      text: await page.locator('#pw-quick').textContent(), rowsBefore: await page.locator('#pw-quick .panel-row').count() };
    out.slowTree.treeReads = calls.filter((c) => c.p === '/api/pm/tree').length;   // one read for the first open
    out.slowTree.busy = await page.locator('#pw-quick [role="status"][aria-busy="true"]').getAttribute('aria-busy');
    held['/api/pm/tree'].release();
    // That read fails: the reading line goes and the status line says why.
    out.slowTree.failedGone = await came(page, () => !document.querySelector('#pw-quick [role="status"][aria-busy="true"]'));
    out.slowTree.failedStatus = await page.locator('#pw-status').textContent();
    await closePasswords();
    // The next open reads again, slowly, and this time the accounts replace the line.
    treeFails = false;
    hold('/api/pm/tree');
    await openPasswords();
    out.slowTree.readingAgain = await came(page, () => document.querySelector('#pw-quick [role="status"][aria-busy="true"]'));
    held['/api/pm/tree'].release();
    out.slowTree.rows = await came(page, () => document.querySelectorAll('#pw-quick .panel-row').length > 0);
    out.slowTree.readingAfter = await page.locator('#pw-quick [role="status"][aria-busy="true"]').count();
    await closePasswords();
    // A failed read, then a later successful one while the drawer stays open (Retry):
    // the success takes the failure's status line away.
    treeFails = true;
    await openPasswords();
    out.slowTree.failedAgain = await came(page, () => /could not be read/.test(document.querySelector('#pw-status').textContent));
    treeFails = false;
    await page.locator('#pw-retry').click();
    out.slowTree.rowsAfterRefresh = await came(page, () => document.querySelectorAll('#pw-quick .panel-row').length > 0);
    out.slowTree.statusAfterRefresh = (await page.locator('#pw-status').textContent()).trim();
    await closePasswords();
    const treeReads = () => calls.filter((c) => c.p === '/api/pm/tree').length;
    const aborted = [];
    page.on('requestfailed', (r) => { if (r.url().endsWith('/api/pm/tree')) aborted.push(r.failure() && r.failure().errorText); });
    // A suspend (closing the drawer) while a read is out, then a resume: exactly one fresh read, and the dropped read's
    // follow-up starts none.
    hold('/api/pm/tree');
    const suspendStart = treeReads();
    await openPasswords();
    await came(page, () => document.querySelector('#pw-quick [role="status"][aria-busy="true"]'));
    await closePasswords();
    await openPasswords();
    await page.waitForTimeout(300);
    out.suspend = { whileOut: treeReads() - suspendStart };
    held['/api/pm/tree'].release();
    out.suspend.rows = await came(page, () => document.querySelectorAll('#pw-quick .panel-row').length > 0);
    await page.waitForTimeout(500);
    out.suspend.total = treeReads() - suspendStart;
    await closePasswords();
    // A read that never answers is aborted at the time limit (90 s): it fails like any failed read, the browser drops
    // its connection, and reopening starts a fresh read.
    hold('/api/pm/tree');
    const abortedBefore = aborted.length;
    await openPasswords();
    await came(page, () => document.querySelector('#pw-quick [role="status"][aria-busy="true"]'));
    await runFor(context, 91000);
    out.limit = { failed: await came(page, () => /could not be read/.test(document.querySelector('#pw-status').textContent)) };
    out.limit.status = (await page.locator('#pw-status').textContent()).trim();
    out.limit.aborted = aborted.slice(abortedBefore);
    held['/api/pm/tree'].release();
    await came(page, () => document.querySelectorAll('#pw-quick .panel-row').length > 0 || !document.querySelector('#pw-quick [role="status"][aria-busy="true"]'));
    await page.waitForTimeout(500);
    await closePasswords();
    const beforeRefresh = treeReads();
    await openPasswords();
    out.limit.rows = await came(page, () => document.querySelectorAll('#pw-quick .panel-row').length > 0);
    await page.waitForTimeout(300);
    out.limit.refreshReads = treeReads() - beforeRefresh;
    await closePasswords();

    // R1: reopen on a newer tab, and press Enter (and Fill) before the tab read answers.
    await openPasswords();
    await page.waitForFunction(() => document.querySelector('#pw-q').value === 'namecheap');
    await page.locator('#pw-quick .panel-row').first().waitFor();
    await closePasswords();
    tabs = [{ tab: 'T2', origin: 'https://site5.example', title: 'Site 5', active: true }];
    hold('/api/fill/tabs');
    const tabReads = calls.filter((c) => c.p === '/api/fill/tabs').length;
    await openPasswords();
    await page.waitForFunction(() => document.activeElement && document.activeElement.id === 'pw-q');
    await page.waitForTimeout(100);
    out.reopen = { tabReadAsked: calls.filter((c) => c.p === '/api/fill/tabs').length > tabReads,
      searchAtReopen: await page.locator('#pw-q').inputValue() };
    await page.keyboard.press('Enter');
    const early = page.locator('#pw-quick .panel-fill-button').first();
    if (await early.count()) await early.click();
    await page.waitForTimeout(200);
    out.reopen.fillsBeforeTabs = fills();
    held['/api/fill/tabs'].release();
    out.reopen.prefilled = await came(page, () => document.querySelector('#pw-q').value === 'site5');
    out.reopen.hint = await page.locator('#pw-hint').textContent();
    await page.locator('#pw-q').focus();
    await page.keyboard.press('Enter');
    await page.waitForFunction(() => document.querySelector('#pw-status').textContent.startsWith('Filled '));
    out.reopen.fills = fills();
    await closePasswords();
    tabs = [{ tab: 'T1', origin: 'https://ap.www.namecheap.com', title: 'Namecheap' }];

    // A3: a code read that fails says so in words, and is asked again at the next period.
    code = { ok: false, problem: 'clock_unsynchronized' };
    await openPasswords();
    await page.waitForFunction(() => document.querySelector('#pw-q').value === 'namecheap');
    const totp = page.locator('#pw-quick .panel-totp').first();
    out.failed = { shown: await came(page, () => /unavailable/i.test(document.querySelector('#pw-quick .panel-totp').textContent)) };
    out.failed.text = await totp.textContent();
    out.failed.label = await totp.getAttribute('aria-label');
    out.failed.copyTitle = await totp.getAttribute('title');
    out.failed.title = await totp.locator('.panel-code').getAttribute('title');
    out.failed.tip = await totp.getAttribute('data-tip');
    code = { ok: true, code: '482913' };
    const asked = calls.filter((c) => c.p === '/api/pm/code').length;
    const left = await page.evaluate(() => 30 - Math.floor(Date.now() / 1000) % 30);
    await runFor(context, left * 1000 + 1500);
    out.failed.recovered = await came(page, () => document.querySelector('#pw-quick .panel-totp .panel-code').textContent === '482 913');
    // The browser clock drives the retry, but the route handler runs in Node.
    out.failed.askedAgain = calls.filter((c) => c.p === '/api/pm/code').length > asked;
    out.failed.recoveredTip = await totp.getAttribute('data-tip');
    out.failed.recoveredTitle = await totp.getAttribute('title');
    out.failed.recoveredCodeTitle = await totp.locator('.panel-code').getAttribute('title');
    // A6: the shown code is part of its button's name.
    out.names = await page.locator('#pw-quick .panel-totp').evaluateAll((nodes) => nodes.map((n) => n.getAttribute('aria-label')));
    out.namedByRole = await page.getByRole('button', { name: /^Copy code 482 913/ }).count();

    // A4: the 1 s ticker runs only while a TOTP row is drawn and the page is visible.
    out.ticker = { withTotp: await page.evaluate(() => window.__pwIntervals()) };
    await page.locator('#pw-q').fill('Account 1');
    await settle(page);
    out.ticker.withoutTotp = await page.evaluate(() => window.__pwIntervals());
    await page.locator('#pw-q').fill('namecheap');
    await settle(page);
    out.ticker.again = await page.evaluate(() => window.__pwIntervals());
    await page.evaluate(() => window.__setHidden(true));
    out.ticker.hidden = await page.evaluate(() => window.__pwIntervals());
    await page.evaluate(() => window.__setHidden(false));
    out.ticker.visible = await page.evaluate(() => window.__pwIntervals());

    // A8: rows are updated in place, so focus and a pressed button's busy state survive a redraw.
    await page.locator('#pw-quick .panel-row').nth(1).locator('.panel-fill-button').evaluate((n) => { n.dataset.probe = 'focus'; n.focus(); });
    await page.locator('#pw-q').dispatchEvent('input');
    await settle(page);
    out.inPlace = { focusKept: await page.evaluate(() => document.activeElement && document.activeElement.dataset.probe === 'focus') };
    hold('/api/pm/value');
    const pass = page.locator('#pw-quick .panel-row').first().getByRole('button', { name: /^Copy the Default password/ });
    await pass.evaluate((n) => { n.dataset.probe = 'busy'; });
    await pass.click();
    await page.locator('#pw-q').fill('namecheap.');
    await settle(page);
    out.inPlace.busyKept = await page.evaluate(() => { const n = document.querySelector('[data-probe="busy"]'); return Boolean(n && n.isConnected && n.getAttribute('aria-busy') === 'true'); });
    held['/api/pm/value'].release();
    await page.waitForTimeout(100);
    await page.locator('#pw-q').fill('namecheap');
    await closePasswords();

    // A5: a code fetched by a tap that answers after the panel closed is not kept for the next open.
    hold('/api/pm/code');
    await openPasswords();
    await page.waitForFunction(() => document.querySelector('#pw-q').value === 'namecheap');
    await page.locator('#pw-quick .panel-totp').first().click();
    await closePasswords();
    code = { ok: true, code: '777111' };
    held['/api/pm/code'].release();
    await page.waitForTimeout(200);
    hold('/api/pm/code');
    code = { ok: true, code: '482913' };
    await openPasswords();
    await page.waitForFunction(() => document.querySelector('#pw-q').value === 'namecheap');
    await page.locator('#pw-quick .panel-totp').first().waitFor();
    out.afterClose = { shown: await page.locator('#pw-quick .panel-totp .panel-code').first().textContent() };
    held['/api/pm/code'].release();
    out.afterClose.later = await came(page, () => document.querySelector('#pw-quick .panel-totp .panel-code').textContent === '482 913');

    // Drawer needs count links cleanly point to /passwords sections; no #pw-legacy exists.
    out.needs = {
      legacyCount: await page.locator('#pw-legacy').count(),
      links: await page.locator('#pw-needs a').evaluateAll((nodes) => nodes.map((n) => n.getAttribute('href'))),
      allAccounts: await page.locator('#passwords-drawer .pm-all-link, #passwords-drawer .browser-drawer-foot a').first().getAttribute('href'),
    };
    await closePasswords();

    // Files: R2 the focus ring, A1 a drop anywhere in the panel, A2 the zone while dragging, A12 the table's roles.
    await page.locator('#more-toggle').click(); await page.locator('#files-open').click();
    await page.locator('#files-root #downloads [role="row"]').first().waitFor();
    await page.locator('#files-drawer [data-drawer-close]').focus();
    await page.keyboard.press('Tab');
    const rootTabFocused = await page.evaluate(() => document.activeElement && document.activeElement.id === 'root-downloads');
    await page.keyboard.press('Tab');
    out.files = { rootTabFocused, focusRing: await ringOnPick(page) };
    const drag = (sel, type) => page.evaluate(([s, t]) => {
      const dt = new DataTransfer();
      dt.items.add(new File(['dropped'], 'dropped.txt', { type: 'text/plain' }));
      const ev = new DragEvent(t, { bubbles: true, cancelable: true, dataTransfer: dt });
      document.querySelector(s).dispatchEvent(ev);
      return ev.defaultPrevented;
    }, [sel, type]);
    const zone = () => page.evaluate(() => { const z = document.getElementById('files-drop'); return { target: z.hasAttribute('data-drop-target'), background: getComputedStyle(z).backgroundColor, border: getComputedStyle(z).borderTopStyle }; });
    const picker = page.locator('#files-drop');
    const settleZone = () => picker.evaluate(node => Promise.all(node.getAnimations().map(animation => animation.finished)));
    // A real drag can cross the already-hovered picker. Its hover tint must yield to the drop target.
    await picker.hover();
    await settleZone();
    const rest = await zone();
    const filesHead = '#files-drawer .panel-head, #files-drawer .drw-hd';
    await drag(filesHead, 'dragenter');
    await drag('#files-root #downloads', 'dragenter');
    await drag(filesHead, 'dragleave');
    out.files.dragOver = await drag(filesHead, 'dragover');
    await settleZone();
    const over = await zone();
    out.files.dropBackgrounds = { rest: rest.background, over: over.background };
    out.files.zone = { restTarget: rest.target, overTarget: over.target, backgroundChanged: over.background !== rest.background, overBorder: over.border };
    out.files.dropPrevented = await drag(filesHead, 'drop');
    out.files.uploaded = await came(page, () => document.querySelector('#files-root #uploads').textContent.includes('dropped.txt · saved'));
    out.files.uploads = uploads;
    out.files.zone.afterDrop = (await zone()).target;
    const cdp = await context.newCDPSession(page);
    const { nodes } = await cdp.send('Accessibility.getFullAXTree');
    const roles = nodes.filter((n) => !n.ignored).map((n) => n.role && n.role.value);
    out.files.roles = { table: roles.filter((r) => r === 'table').length, row: roles.filter((r) => r === 'row').length,
      cell: roles.filter((r) => r === 'cell' || r === 'gridcell').length };
    out.files.actionsDisplay = await page.locator('#files-root #downloads [role="row"] [role="cell"]').last().evaluate((n) => getComputedStyle(n).display);
    out.errors = errors.slice();
    await context.close();

    // R9 (live on 4.6.264): a refresh while the account read is out never restarts it. The standalone page's Refresh
    // calls the same load() as the viewer's 30 s pending poll. The first read's rows are drawn, and exactly one more
    // read follows it.
    treeFails = false;
    hold('/api/pm/tree');
    const treeCalls = () => calls.filter((c) => c.p === '/api/pm/tree').length;
    const startReads = treeCalls();                 // before the page opens: its first read counts
    const standalone = await open({ width: 1366, height: 700 }, false, { where: '/passwords/vault' });
    await standalone.page.waitForFunction(() => document.querySelector('#refresh'));
    for (let i = 0; i < 40 && treeCalls() === startReads; i++) await standalone.page.waitForTimeout(50);
    out.single = { atStart: treeCalls() - startReads };
    await standalone.page.locator('#refresh').click();
    await standalone.page.locator('#refresh').click();
    await standalone.page.waitForTimeout(300);
    out.single.whileOut = treeCalls() - startReads;
    const first = held['/api/pm/tree'];
    hold('/api/pm/tree');                           // the one more read waits, so the rows on screen are the first read's
    const second = held['/api/pm/tree'];
    first.release();                                // release() clears the path's entry: put the second hold back
    held['/api/pm/tree'] = second;
    out.single.rowsFromFirst = await came(standalone.page, () => document.querySelectorAll('#accounts tbody tr').length > 0);
    await standalone.page.waitForTimeout(300);
    out.single.afterFirst = treeCalls() - startReads;
    held['/api/pm/tree'].release();
    await standalone.page.waitForTimeout(500);
    out.single.total = treeCalls() - startReads;
    // An edit's await load() while a read is out gets the read after it (fresh data), never the one out: Sync now stays
    // busy until that follow-up read answers.
    const sp = standalone.page;
    await sp.locator('#accounts').getByRole('link', { name: 'namecheap.com', exact: true }).click();
    const syncNow = sp.locator('#detail').getByRole('button', { name: 'Sync now', exact: true });
    out.edit = { shown: await came(sp, () => [...document.querySelectorAll('#detail button')].some((b) => b.textContent.trim() === 'Sync now')) };
    hold('/api/pm/tree');
    const editStart = treeCalls();
    await sp.locator('#refresh').click();                // a read is out
    await syncNow.click();                               // the sync's await load() waits for the read after it
    await sp.waitForTimeout(300);
    out.edit.whileOut = treeCalls() - editStart;
    const outRead = held['/api/pm/tree'];
    hold('/api/pm/tree');
    const followUp = held['/api/pm/tree'];
    outRead.release();
    held['/api/pm/tree'] = followUp;
    for (let i = 0; i < 40 && treeCalls() - editStart < 2; i++) await sp.waitForTimeout(50);
    await sp.waitForTimeout(200);
    out.edit.busyAfterOut = await syncNow.getAttribute('aria-busy');
    held['/api/pm/tree'].release();
    out.edit.doneAfterFollowUp = await came(sp, () => { const b = [...document.querySelectorAll('#detail button')].find((n) => n.textContent.trim() === 'Sync now'); return b && !b.hasAttribute('aria-busy'); });
    out.edit.total = treeCalls() - editStart;
    // A read out for longer than the limit whose timer could not fire (the clock jumped): an explicit Refresh replaces it,
    // aborting it, and the replacing read's answer draws the list.
    const spAborted = [];
    sp.on('requestfailed', (r) => { if (r.url().endsWith('/api/pm/tree')) spAborted.push(r.failure() && r.failure().errorText); });
    hold('/api/pm/tree');
    const replaceStart = treeCalls();
    await sp.locator('#refresh').click();
    await sp.waitForTimeout(200);
    const fakeNow = await sp.evaluate(() => Date.now());
    await standalone.context.clock.setSystemTime(fakeNow + 91000);
    pageClock.advanced += 91000;
    await sp.locator('#refresh').click();
    await sp.waitForTimeout(300);
    out.replace = { reads: treeCalls() - replaceStart, aborted: spAborted.slice() };
    held['/api/pm/tree'].release();
    out.replace.rows = await came(sp, () => document.querySelectorAll('#accounts tbody tr').length > 0);
    await sp.waitForTimeout(300);
    out.replace.total = treeCalls() - replaceStart;
    out.single.errors = standalone.errors.slice();
    overrideAnswer = base;
    await standalone.context.close();
    return out;
  }
})().catch((e) => { console.error(e); process.exit(1); });
"""


def chromium_reason():
    from test_browser_ui_layout import chromium_reason as reason
    return reason()


@unittest.skipUnless(chromium_reason()[0] is not None, chromium_reason()[1] or '')
class PanelChromiumTests(unittest.TestCase):
    """The panels in the system Chromium at 360, 412 and 720 portrait, 740 and 915 landscape and 1366 desktop, on Browser,
    with the controller mocked: the owner holds control and the browser's newest tab shows https://ap.www.namecheap.com.
    The behaviour checks cover reopen, codes, drops and focus."""
    instance = 'main'
    behaviour = True

    @classmethod
    def setUpClass(cls):
        from test_browser_ui_layout import LAYOUT_FIXTURES, CHROMIUM, stage_chromium_pages
        import om_browser_instances as instances
        with tempfile.TemporaryDirectory(prefix='om-ui-panels-') as d:
            instance = instances.get(cls.instance)
            cls.framebuffer = (1600, 1000)
            pages = pathlib.Path(d) / 'pages'
            stage_chromium_pages(pages, instance)
            (pathlib.Path(d) / 'driver.js').write_text(LAYOUT_FIXTURES + PANELS_DRIVER)
            env = {'PATH': os.environ.get('PATH', '/usr/bin'), 'HOME': d, 'MODULES': str(chromium_reason()[0]),
                   'UI': str(UI), 'CHROMIUM': str(CHROMIUM), 'PAGES_DIR': str(pages), 'INSTANCE_TITLE': instance.title,
                   'UI_ORIGIN': 'https://' + instance.private_name,
                   'FRAME_WIDTH': str(cls.framebuffer[0]), 'FRAME_HEIGHT': str(cls.framebuffer[1]),
                   'BEHAVIOUR': '1' if cls.behaviour else '0'}
            if os.environ.get('OM_BROWSER_UI_SCREENSHOTS'):
                env['OM_BROWSER_UI_SCREENSHOTS'] = os.path.join(os.environ['OM_BROWSER_UI_SCREENSHOTS'], cls.instance)
            p = subprocess.run(['node', str(pathlib.Path(d) / 'driver.js')], capture_output=True, text=True, timeout=300,
                               cwd=d, env=env)
        if p.returncode != 0:
            raise AssertionError(p.stderr[-3000:])
        cls.report = json.loads(p.stdout)

    def views(self, kind):
        return [(name, self.report[kind + '-' + name]) for name in ('360', '412', '720', '740', '915', '1366')]

    def test_no_script_fails_and_nothing_runs_past_the_screen(self):
        for kind in ('passwords', 'files'):
            for name, view in self.views(kind):
                with self.subTest(kind=kind, width=name):
                    self.assertEqual(view['errors'], [])
                    self.assertEqual(view['layout']['wide'], [])
                    self.assertLessEqual(view['layout']['scrollWidth'], view['layout']['clientWidth'])

    def test_desktop_and_landscape_panels_sit_beside_the_screen_which_shrinks(self):
        for kind in ('passwords', 'files'):
            for name, view in self.views(kind):
                if name not in ('915', '1366'):
                    continue
                with self.subTest(kind=kind, width=name):
                    self.assertAlmostEqual(view['panel']['width'], 340, delta=0.5)
                    self.assertAlmostEqual(view['panel']['right'], view['viewport']['width'], delta=0.5)
                    self.assertAlmostEqual(view['screen']['right'], view['panel']['x'], delta=0.5, msg='the screen ends where the panel starts')
                    self.assertAlmostEqual(view['panel']['bottom'], view['viewport']['height'], delta=0.5)

    def test_portrait_panels_are_a_sheet_between_the_screen_and_the_dock(self):
        share = {'360': 0.58, '412': 0.58, '720': 0.50, '740': 0.50}
        for kind in ('passwords', 'files'):
            for name, view in self.views(kind):
                if name not in share:
                    continue
                with self.subTest(kind=kind, width=name):
                    self.assertAlmostEqual(view['panel']['x'], 0, delta=0.5)
                    self.assertAlmostEqual(view['panel']['width'], view['viewport']['width'], delta=0.5)
                    self.assertAlmostEqual(view['panel']['bottom'], view['viewport']['height'], delta=0.5)
                    self.assertAlmostEqual(view['screen']['bottom'], view['panel']['y'], delta=0.5, msg='the screen ends at the sheet')
                    self.assertAlmostEqual(view['panel']['height'], view['viewport']['height'] * share[name], delta=1.5)

    def test_the_canvas_keeps_the_framebuffer_aspect_inside_the_smaller_screen(self):
        for name, view in self.views('passwords'):
            with self.subTest(width=name):
                self.assertAlmostEqual(view['canvas']['width'] / view['canvas']['height'],
                                       self.framebuffer[0] / self.framebuffer[1], delta=0.02)
                self.assertLessEqual(view['canvas']['right'], view['screen']['right'] + 0.5)
                self.assertLessEqual(view['canvas']['bottom'], view['screen']['bottom'] + 0.5)

    def test_the_search_is_prefilled_from_the_tab_and_ranks_the_accounts(self):
        expected_links = ['/passwords/sign-ins', '/passwords/to-save', '/passwords/certificates']
        for name, view in self.views('passwords'):
            with self.subTest(width=name):
                self.assertEqual(view['groups'], ['This site · namecheap.com', 'Mentions namecheap'])
                self.assertEqual(view['rows'], ['namecheap.com', 'ap.namecheap.com', 'Namecheap API key'])
                self.assertEqual(view['more'].strip(), 'Other accounts · 41 ▸')
                self.assertEqual(view['legacyCount'], 0, 'embedded legacy mode is removed')
                self.assertEqual(view['needsLinks'], expected_links)

    def test_controls_keep_their_target_heights_and_touch_copies_have_a_44px_target(self):
        for name, view in self.views('passwords'):
            with self.subTest(width=name):
                if view['mobile']:
                    copies = [control for control in view['controls'] if control['copy']]
                    self.assertTrue(copies)
                    for control in copies:
                        self.assertGreaterEqual(control['hitWidth'], 44, control)
                        self.assertGreaterEqual(control['hitHeight'], 44, control)
                else:
                    row_btns = [control for control in view['controls'] if control['row']]
                    self.assertTrue(row_btns)
                    self.assertTrue(all(control['height'] >= 24 for control in row_btns), row_btns)

    def test_desktop_focuses_the_search_and_names_the_tab_phones_do_not(self):
        for name, view in self.views('passwords'):
            with self.subTest(width=name):
                if name == '1366':
                    self.assertEqual(view['focused'], 'pw-q')
                    self.assertEqual(view['hint'], 'Enter fills the top match · Esc closes · filtered from ap.www.namecheap.com')
                else:
                    self.assertNotEqual(view['focused'], 'pw-q')
                    self.assertIsNone(view['hint'])

    def test_fill_uses_the_existing_path_on_the_newest_tab(self):
        for name in ('412', '1366'):
            view = self.report['passwords-' + name]
            with self.subTest(width=name):
                self.assertEqual(view['filled'][-1], {'tab': 'T1', 'account_id': '6c1e1c1e-0000-4000-8000-000000000001',
                                                       'epoch': 9, 'document': 'D1'})
                self.assertIn('Filled the username and password of namecheap.com', view['status'])

    def test_totp_codes_come_from_the_controller_for_drawn_rows_only_and_stop_on_close(self):
        for name in ('412', '1366'):
            totp = self.report['passwords-' + name]['totp']
            with self.subTest(width=name):
                self.assertEqual(totp['atRest'], '482 913', 'the live code shows at rest')
                self.assertTrue(1 <= int(totp['fillLeft']) <= 30)
                self.assertEqual(totp['copiedCode'], '482913')
                self.assertEqual(totp['seedReads'], 0, 'the page never reads a seed')
                self.assertEqual(set(totp['asked']), {'6c1e1c1e-0000-4000-8000-000000000002'}, 'only rows with TOTP ask')
                self.assertEqual(totp['afterPeriod'], '105 277', 'a new code at the period boundary')
                self.assertEqual(totp['askedAfterClose'], 0, 'nothing is asked while the panel is closed')

    def test_totp_clipboard_refusal_has_one_polite_announcement(self):
        for name in ('412', '1366'):
            with self.subTest(width=name):
                self.assertEqual(self.report['passwords-' + name]['totpRefusal'], {
                    'announcement': ['Copy failed'], 'guidanceAnnounced': False, 'failureCue': True,
                })

    def test_browser_touch_drawer_keeps_copy_feedback_and_totp_countdown(self):
        if self.instance != 'main':
            self.skipTest('the Browser document is on main')
        touch = self.report['touchCopy']
        self.assertEqual((touch['path'], touch['errors']), ('/browser', []))
        for kind in ('user', 'password', 'code'):
            self.assertEqual(touch[kind], {'cue': True, 'announced': 'Copied'})
        self.assertTrue(0 < touch['later'] < touch['start'] <= 30, touch)

    def test_copies_clearing_and_closing(self):
        for name in ('412', '1366'):
            view = self.report['passwords-' + name]
            with self.subTest(width=name):
                self.assertEqual(view['copiedUser'], 'j3w1')
                self.assertEqual(view['cleared'], ['All accounts'])
                self.assertEqual(view['restored'], view['before'], 'closing gives the screen its space back')
        self.assertTrue(self.report['passwords-1366']['escCloses'])

    def test_long_file_names_are_cut_in_the_middle_on_a_phone(self):
        view = self.report['files-360']
        self.assertEqual(view['longName'], {'cut': True, 'tail': '26-11-25.pdf', 'tailInside': True})
        self.assertEqual(view['longLayout']['wide'], [])

    def test_files_lists_newest_first_with_short_times_and_uploads_on_pick(self):
        expected_names = (
            [['invoice-NC-2026-11-19-final.pdf', '19:02 · 84 KB'],
             ['vendor-catalogue-winter.xlsx', '18:40 · 1.2 MB'],
             ['shipping-label-SF1442.png', 'Thu 16:05 · 220 KB'],
             ['contract-example-v3.docx', 'Nov 17 · 96 KB']]
        )
        for name, view in self.views('files'):
            with self.subTest(width=name):
                self.assertEqual(view['send'], 0)
                self.assertEqual(view['names'], expected_names)
        for name in ('412', '1366'):
            view = self.report['files-' + name]
            with self.subTest(width=name):
                self.assertEqual(view['uploads'], 1)
                self.assertIn('order-photos.zip', view['uploadLine'])
                self.assertEqual(view['copiedPath'], '/home/j3w1/Downloads/om-browser/invoice-NC-2026-11-19-final.pdf')
                self.assertEqual(view['save'], '/files/download/invoice-NC-2026-11-19-final.pdf')


    def test_the_standalone_files_page_keeps_its_refresh_and_its_folder_line(self):
        for name in ('360', '1366'):
            view = self.report['standalone-files-' + name]
            with self.subTest(width=name):
                self.assertEqual(view['errors'], [])
                self.assertEqual(view['layout']['wide'], [])
                self.assertEqual(view['rows'], 4)
                self.assertEqual(view['folder'], '/home/j3w1/Downloads/om-browser')
                self.assertEqual(view['free'].strip(), '· 9.3 GiB free')
                self.assertTrue(view['refresh'], 'the page keeps its Refresh button')
                self.assertTrue(view['reread'], 'Refresh reads the list again')

    def test_keyboard_focus_on_the_upload_control_is_visible(self):
        ring = self.report['standalone-files-1366']['focusRing']
        self.assertEqual(ring, {'focused': True, 'visible': True, 'ring': True}, 'on the standalone /files page')
        if self.behaviour:
            self.assertTrue(self.report['behaviour']['files']['rootTabFocused'],
                            'Downloads root tab is the first tab stop in the Files panel')
            self.assertEqual(self.report['behaviour']['files']['focusRing'], {'focused': True, 'visible': True, 'ring': True},
                             'in the Files panel')

    def behaviour_report(self):
        if not self.behaviour:
            self.skipTest('the behaviour checks run on Browser only')
        return self.report['behaviour']

    def test_behaviour_runs_without_script_errors(self):
        self.assertEqual(self.behaviour_report()['errors'], [])

    def test_a_slow_first_read_says_it_is_reading_then_shows_the_accounts(self):
        slow = self.behaviour_report()['slowTree']
        self.assertEqual((slow['reading'], slow['rowsBefore']), (True, 0))
        self.assertIn('Reading the accounts…', slow['text'])
        self.assertEqual((slow['rows'], slow['readingAfter']), (True, 0))
        self.assertEqual(slow['treeReads'], 1)                              # the first open reads the accounts once
        self.assertEqual(slow['busy'], 'true')                             # the theme's loading indicator: role=status with aria-busy
        self.assertTrue(slow['failedGone'])                                # a failed read takes the line away
        self.assertIn('could not be read', slow['failedStatus'])
        self.assertTrue(slow['readingAgain'])
        self.assertTrue(slow['failedAgain'])
        self.assertTrue(slow['rowsAfterRefresh'])
        self.assertEqual(slow['statusAfterRefresh'], '', 'a later successful read clears the failure\'s status line')

    def test_a_refresh_while_the_account_read_is_out_never_restarts_it(self):
        # Live on 4.6.264: the 30 s pending poll threw a slow first read away and the list never filled. Two refreshes
        # during a held read start nothing; its rows are drawn; exactly one more read follows it.
        single = self.behaviour_report()['single']
        self.assertEqual(single['atStart'], 1)
        self.assertEqual(single['whileOut'], 1)
        self.assertTrue(single['rowsFromFirst'])
        self.assertEqual(single['afterFirst'], 2)
        self.assertEqual(single['total'], 2)
        self.assertEqual(single['errors'], [])

    def test_a_suspend_during_a_read_starts_exactly_one_fresh_read_at_resume(self):
        suspend = self.behaviour_report()['suspend']
        self.assertEqual(suspend['whileOut'], 2, 'the open\'s read, then one fresh read at resume')
        self.assertTrue(suspend['rows'])
        self.assertEqual(suspend['total'], 2, 'the dropped read\'s follow-up starts no read')

    def test_a_read_past_the_time_limit_is_aborted_and_fails_then_refresh_reads_afresh(self):
        limit = self.behaviour_report()['limit']
        self.assertTrue(limit['failed'], limit)
        self.assertIn('The Password Manager could not be read. The Password Manager did not answer within 90 seconds.', limit['status'])
        self.assertEqual(limit['aborted'], ['net::ERR_ABORTED'], 'the browser drops the read\'s connection')
        self.assertTrue(limit['rows'])
        self.assertEqual(limit['refreshReads'], 1, 'a later Refresh starts one fresh read')

    def test_an_edit_during_a_read_gets_the_read_after_it(self):
        edit = self.behaviour_report()['edit']
        self.assertTrue(edit['shown'])
        self.assertEqual(edit['whileOut'], 1, 'the edit starts no second read while one is out')
        self.assertEqual(edit['busyAfterOut'], 'true', 'the edit still waits after the read that was out answered')
        self.assertTrue(edit['doneAfterFollowUp'], 'it ends with the follow-up read')
        self.assertEqual(edit['total'], 2)

    def test_refresh_replaces_a_read_out_past_the_time_limit(self):
        replace = self.behaviour_report()['replace']
        self.assertEqual(replace['reads'], 2, 'the Refresh after the limit starts a replacing read')
        self.assertEqual(replace['aborted'], ['net::ERR_ABORTED'], 'and aborts the old one')
        self.assertTrue(replace['rows'])
        self.assertEqual(replace['total'], 2, 'no follow-up read is left over')

    def test_a_reopen_on_a_newer_tab_never_fills_the_old_one(self):
        reopen = self.behaviour_report()['reopen']
        self.assertTrue(reopen['tabReadAsked'])
        self.assertEqual(reopen['searchAtReopen'], '', 'the last open\'s search is not kept')
        self.assertEqual(reopen['fillsBeforeTabs'], [], 'Enter and Fill wait for this open\'s tab read')
        self.assertTrue(reopen['prefilled'], 'the new tab read is taken')
        self.assertEqual(reopen['hint'], 'Enter fills the top match · Esc closes · filtered from site5.example')
        self.assertEqual(reopen['fills'], ['T2'], 'the fill goes into the new tab only')

    def test_a_failed_code_says_so_and_is_asked_again_at_the_next_period(self):
        failed = self.behaviour_report()['failed']
        self.assertTrue(failed['shown'])
        self.assertIn('Code unavailable', failed['text'])
        self.assertIn('Code unavailable', failed['label'])
        self.assertIsNone(failed['copyTitle'])
        self.assertIsNone(failed['title'])
        self.assertIn('The system clock is not synchronized', failed['tip'])
        self.assertTrue(failed['askedAgain'])
        self.assertTrue(failed['recovered'])
        self.assertEqual(failed['recoveredTip'], 'Copy code')
        self.assertIsNone(failed['recoveredTitle'])
        self.assertIsNone(failed['recoveredCodeTitle'])

    def test_the_shown_code_is_part_of_its_buttons_name(self):
        out = self.behaviour_report()
        self.assertEqual(out['names'], ['Copy code 482 913'])
        self.assertEqual(out['namedByRole'], 1)

    def test_the_ticker_runs_only_while_a_code_is_drawn_and_the_page_is_visible(self):
        self.assertEqual(self.behaviour_report()['ticker'],
                         {'withTotp': 1, 'withoutTotp': 0, 'again': 1, 'hidden': 0, 'visible': 1})

    def test_rows_are_updated_in_place(self):
        self.assertEqual(self.behaviour_report()['inPlace'], {'focusKept': True, 'busyKept': True})

    def test_a_code_fetched_by_a_tap_is_not_kept_after_close(self):
        after = self.behaviour_report()['afterClose']
        self.assertEqual(after['shown'], '··· ···')
        self.assertTrue(after['later'])

    def test_drawer_needs_links_point_to_passwords_sections_without_legacy_mode(self):
        expected = {
            'legacyCount': 0,
            'links': ['/passwords/sign-ins', '/passwords/to-save', '/passwords/certificates'],
            'allAccounts': '/passwords/vault',
        }
        self.assertEqual(self.behaviour_report()['needs'], expected)

    def test_a_drop_anywhere_in_the_files_panel_uploads_and_the_zone_shows_it(self):
        files = self.behaviour_report()['files']
        self.assertTrue(files['dragOver'], 'dragover is taken, so the browser does not open the file')
        self.assertTrue(files['dropPrevented'], 'the browser does not navigate to the file')
        self.assertTrue(files['uploaded'])
        self.assertEqual(files['uploads'], 1)
        self.assertEqual(files['zone'], {'restTarget': False, 'overTarget': True, 'backgroundChanged': True, 'overBorder': 'dashed',
                                         'afterDrop': False}, files['dropBackgrounds'])

    def test_the_downloads_table_keeps_its_table_semantics(self):
        files = self.behaviour_report()['files']
        self.assertEqual(files['roles']['table'], 1)
        self.assertGreaterEqual(files['roles']['row'], 4)
        self.assertGreaterEqual(files['roles']['cell'], 8)
        self.assertNotEqual(files['actionsDisplay'], 'contents')



if __name__ == '__main__':
    unittest.main()
