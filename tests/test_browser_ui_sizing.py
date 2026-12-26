"""The OM Browser viewer's desktop size (#526 slice 3, #850), mocked, in the system Chromium.

What must hold: taking control (or connecting/reconnecting) with the same host window never resizes the desktop or
changes the visible frame. While the owner holds control on Browser, an intentional host window resize or rotation asks
the desktop for its screen's own size (SetDesktopSize, after the server announced ExtendedDesktopSize), clamped to
500..2560 x 300..1440 as the RFB proxy clamps (so a clamped answer is never asked again), and only once the screen held
still for half a second. Watching, Stop agents and the hand-back to the agents send none. While a Passwords or
Files drawer is open no request is sent; closing it sends one only if the host window changed meanwhile. Fit then shows
the resized desktop at 1:1. The tab title names the desktop only when its name differs from the title. Before viewer.js
runs, a phone's top row has no activity line; on a desktop with a mouse More does not repeat the bar's Fit and Full
screen.

The controller and the desktop are mocked: a fake RFB server behind production noVNC. A mocked page is not evidence that
the live desktop resizes, nor that Chromium on it relayouts (the RFB proxy, Xvnc and openbox side has its own tests).
"""
import json
import os
import pathlib
import re
import subprocess
import tempfile
import unittest

import support  # noqa: F401  (kit/lib on the path)
from support import ROOT
from ce_browser_ui import rfb

UI = ROOT / 'kit' / 'browser' / 'ui'

SIZING_DRIVER = r"""
(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM, headless: true });
  const report = {};
  const status = (mode, epoch) => ({ control: { mode, epoch, requests: [], waiting: [], activity: null, presence: {} },
    engine: { state: 'connected' }, browser: { version: '154', pages: 1, open_dialogs: [] }, auth_waits: [],
    downloads: { tracked: 0, in_progress: 0 } });
  const docFor = (mode, has, epoch) => ({ ok: true, status: status(mode, epoch), owner_has_control: has, waits: [] });

  // One viewer: its page, a fake desktop behind noVNC, and the SetDesktopSize messages it received.
  async function open(viewport, { mobile = false, mode = 'owner', has = true, name = null, blockViewer = false } = {}) {
    const state = { doc: docFor(mode, has, 9), epoch: 9, events: null, requests: [], width: FRAME_WIDTH,
      height: FRAME_HEIGHT, announced: false, presenceInputs: 0 };
    const context = await browser.newContext({ viewport, deviceScaleFactor: 1, isMobile: mobile, hasTouch: mobile, colorScheme: 'dark' });
    overrideAnswer = (p, body) => (p === '/api/status' ? state.doc : answer(p, body));
    await context.route('**/*', (route) => (blockViewer && route.request().url().endsWith('/viewer.js')
      ? route.fulfill({ status: 404, body: '' }) : serve(route)));
    await context.routeWebSocket(/.*/, (ws) => {
      if (ws.url().endsWith('/ws/events')) { state.events = ws; ws.send(JSON.stringify({ type: 'status', ...state.doc })); return; }
      if (ws.url().endsWith('/ws/presence')) {
        ws.onMessage((raw) => {
          const report = JSON.parse(String(raw));
          if (report.event === 'input' || report.event === 'input_confirmed') {
            state.presenceInputs += 1;
            state.epoch += 1;
            state.doc = docFor('owner', true, state.epoch);
            ws.send(JSON.stringify({ seq: report.seq, ok: true, epoch: state.epoch }));
            state.events?.send(JSON.stringify({ type: 'status', ...state.doc }));
            return;
          }
          ws.send(JSON.stringify({ seq: report.seq, ok: true }));
        });
        return;
      }
      if (!ws.url().endsWith('/ws/vnc')) return;
      let phase = 0, pending = Buffer.alloc(0), painted = false, outstanding = false, reply = null;
      // An update carrying the ExtendedDesktopSize rectangle (reason, status) with Xvnc's own screen id.
      const sizeRect = (reason, code) => {
        const rect = Buffer.alloc(12 + 4 + 16);
        rect.writeUInt16BE(reason, 0); rect.writeUInt16BE(code, 2); rect.writeUInt16BE(state.width, 4);
        rect.writeUInt16BE(state.height, 6); rect.writeInt32BE(-308, 8); rect[12] = 1;
        rect.writeUInt32BE(0x6b8b4567, 16); rect.writeUInt16BE(state.width, 24); rect.writeUInt16BE(state.height, 26);
        return rect;
      };
      const send = (rects) => { const head = Buffer.alloc(4); head.writeUInt16BE(rects.length, 2); ws.send(Buffer.concat([head, ...rects])); };
      ws.send(Buffer.from('RFB 003.008\n'));
      ws.onMessage((raw) => {
        const bytes = Buffer.from(raw);
        if (phase === 0) { phase++; ws.send(Buffer.from([1, 1])); return; }
        if (phase === 1) { phase++; ws.send(Buffer.alloc(4)); return; }
        if (phase === 2) {
          phase++;
          const title = Buffer.from(name || process.env.INSTANCE_TITLE);
          const init = Buffer.alloc(24); init.writeUInt16BE(state.width, 0); init.writeUInt16BE(state.height, 2);
          init.set([32, 24, 0, 1, 0, 255, 0, 255, 0, 255, 16, 8, 0], 4); init.writeUInt32BE(title.length, 20);
          ws.send(Buffer.concat([init, title])); return;
        }
        pending = Buffer.concat([pending, bytes]);
        while (pending.length) {
          const type = pending[0];
          let size = { 0: 20, 3: 10, 4: 8, 5: 6, 150: 10, 255: 12 }[type];
          if (type === 2) { if (pending.length < 4) return; size = 4 + pending.readUInt16BE(2) * 4; }
          if (type === 6) { if (pending.length < 8) return; size = 8 + Math.abs(pending.readInt32BE(4)); }
          if (type === 248) { if (pending.length < 9) return; size = 9 + pending[8]; }
          if (type === 251) { if (pending.length < 8) return; size = 8 + 16 * pending[6]; }
          if (!size || pending.length < size) return;
          const message = pending.subarray(0, size);
          if (type === 2) {
            for (let i = 0; i < message.readUInt16BE(2); i++) if (message.readInt32BE(4 + 4 * i) === -308) state.announced = true;
          }
          if (type === 251) {
            const asked = { w: message.readUInt16BE(2), h: message.readUInt16BE(4), screen: message.readUInt32BE(8), at: Date.now() };
            state.requests.push(asked);
            // As the RFB proxy and Xvnc do: clamp, then apply.
            state.width = Math.min(Math.max(asked.w, 500), 2560); state.height = Math.min(Math.max(asked.h, 300), 1440);
            reply = sizeRect(1, 0);
            if (outstanding) { outstanding = false; send([reply]); reply = null; }
          }
          if (type === 3) {
            if (!painted) {
              painted = true;
              const pixels = Buffer.alloc(12 + 16 * 16 * 4); pixels.writeUInt16BE(16, 4); pixels.writeUInt16BE(16, 6);
              send(state.announced ? [pixels, sizeRect(0, 0)] : [pixels]);
            } else if (reply) { send([reply]); reply = null; } else { outstanding = true; }
          }
          pending = pending.subarray(size);
        }
      });
    });
    await context.addInitScript(() => {
      for (const name of ['send', 'close', 'binaryType', 'onerror', 'onmessage', 'onopen', 'protocol', 'readyState']) {
        let prototype = WebSocket.prototype;
        while (prototype && !Object.getOwnPropertyDescriptor(prototype, name)) prototype = Object.getPrototypeOf(prototype);
        if (prototype && prototype !== WebSocket.prototype) Object.defineProperty(WebSocket.prototype, name,
          Object.getOwnPropertyDescriptor(prototype, name));
      }
    });
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', (e) => errors.push('pageerror: ' + e.message));
    page.on('console', (m) => { if (m.type() === 'error') errors.push('console: ' + m.text()); });
    await page.goto(ORIGIN + '/browser');
    if (!blockViewer) await page.waitForFunction(() => document.querySelector('#screen canvas')?.width > 0);
    const setDoc = (doc) => { state.doc = doc; state.events?.send(JSON.stringify({ type: 'status', ...doc })); };
    const screen = () => page.evaluate(() => { const r = document.querySelector('#screen').getBoundingClientRect(); return { w: Math.floor(r.width), h: Math.floor(r.height) }; });
    const frame = () => page.evaluate(() => {
      const node = document.querySelector('#viewer-frame');
      const r = node.getBoundingClientRect();
      return { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) };
    });
    const canvas = () => page.evaluate(() => { const c = document.querySelector('#screen canvas'); const r = c.getBoundingClientRect(); return { w: Math.round(r.width), h: Math.round(r.height), fbw: c.width, fbh: c.height }; });
    const hasControl = () => page.evaluate(() => {
      const frame = document.querySelector('#viewer-frame');
      return frame?.dataset?.tone === 'you' || Boolean(frame?.className.includes('warning'));
    });
    const control = () => page.waitForFunction(() => {
      const frame = document.querySelector('#viewer-frame');
      return frame?.dataset?.tone === 'you' || Boolean(frame?.className.includes('warning'));
    }, null, { timeout: 5000 }).then(() => true, () => false);
    return { context, page, errors, state, setDoc, screen, frame, canvas, hasControl, control };
  }
  const quiet = (ms) => new Promise((r) => setTimeout(r, ms));
  const clamp = (s) => ({ w: Math.min(Math.max(s.w, 500), 2560), h: Math.min(Math.max(s.h, 300), 1440) });
  const asked = (v) => v.state.requests.map(({ w, h }) => ({ w, h }));

  // Taking control (#850) through a real viewer click + /ws/presence with the same host window:
  // no SetDesktopSize request, framebuffer and visible frame/canvas stay unchanged, and reconnect keeps them.
  {
    const v = await open({ width: 1366, height: 700 }, { mode: 'agents', has: false });
    await quiet(600);
    const before = { control: await v.hasControl(), screen: await v.screen(), frame: await v.frame(),
      canvas: await v.canvas(), asked: asked(v) };
    await v.page.locator('#screen canvas').click();
    const took = await v.control();
    await quiet(1200);
    const after = { control: took, screen: await v.screen(), frame: await v.frame(),
      canvas: await v.canvas(), asked: asked(v), presenceInputs: v.state.presenceInputs };
    await v.page.locator('#more-toggle').click();
    await v.page.locator('#reconnect').click();
    await v.page.waitForFunction(() => document.querySelector('#conn-state')?.textContent === 'connected');
    await quiet(1200);
    report.takeover = { before, after, afterReconnect: asked(v), canvasAfterReconnect: await v.canvas(),
      errors: v.errors.slice() };
    await v.context.close();
  }
  // Owner on a desktop: connecting in control sends no resize; dragging the window sends one request at the
  // last screen's size, half a second after the screen held still, and Fit shows it 1:1.
  {
    const v = await open({ width: 1366, height: 700 });
    const r = { control: await v.control() };
    await quiet(1200);
    r.initialAsked = asked(v);
    // Dragging the window: three sizes 100 ms apart, then one request with the last size, at least 0.5 s after it.
    const before = v.state.requests.length;
    for (const width of [1300, 1200, 1100]) { await v.page.setViewportSize({ width, height: 700 }); await quiet(100); }
    const last = Date.now() - 100;
    await quiet(1500);
    r.screen = await v.screen();
    r.screenId = v.state.requests.slice(before).map((q) => q.screen);
    r.canvas = await v.canvas();
    r.drag = { asked: asked(v).slice(before), screen: r.screen,
      after: v.state.requests.slice(before).map((q) => q.at - last) };
    // Hand-back to the agents: no request after it, whatever the window does.
    v.setDoc(docFor('agents', false, 10));
    await v.page.waitForFunction(() => {
      const frame = document.querySelector('#viewer-frame');
      return frame?.dataset?.tone !== 'you' && !frame?.className.includes('warning');
    });
    const handBack = v.state.requests.length;
    await v.page.setViewportSize({ width: 1366, height: 760 });
    await quiet(1500);
    r.afterHandBack = v.state.requests.length - handBack;
    r.errors = v.errors.slice();
    report.desktop = r;
    await v.context.close();
  }
  // Owner on a phone: no resize on connect; an intentional resize/rotation narrower than 500 px asks for 500 once,
  // and the clamped answer is not asked again.
  {
    const v = await open({ width: 390, height: 844 }, { mobile: true });
    const r = { control: await v.control() };
    await quiet(1200);
    r.initialAsked = asked(v);
    await v.page.setViewportSize({ width: 360, height: 800 });
    await quiet(2000);
    r.screen = await v.screen();
    r.asked = asked(v);
    r.errors = v.errors.slice();
    report.phone = r;
    await v.context.close();
  }
  // Watching, and Stop agents: no request.
  for (const [key, mode, has] of [['watching', 'agents', false], ['stopped', 'stopped', true]]) {
    const v = await open({ width: 1366, height: 700 }, { mode, has });
    await quiet(1200);
    await v.page.setViewportSize({ width: 1200, height: 700 });
    await quiet(1200);
    report[key] = { announced: v.state.announced, asked: asked(v), errors: v.errors.slice() };
    await v.context.close();
  }
  // A drawer: no request while it is open; closing it asks only if the screen changed meanwhile.
  {
    const v = await open({ width: 1366, height: 700 });
    const r = { control: await v.control() };
    await quiet(1200);
    const start = v.state.requests.length;
    const openDrawer = async () => {
      await v.page.locator('#passwords-open').click();
      await v.page.waitForFunction(() => !document.querySelector('#drawer-layer').hidden);
    };
    const closeDrawer = async () => {
      await v.page.locator('#passwords-drawer' + ' [data-drawer-close]').click();
      await v.page.waitForFunction(() => document.querySelector('#drawer-layer').hidden);
    };
    await openDrawer();
    r.screenWithDrawer = await v.screen();
    await quiet(1200);
    r.whileOpen = v.state.requests.length - start;
    await closeDrawer();
    await quiet(1200);
    r.closedUnchanged = v.state.requests.length - start;
    await openDrawer();
    await v.page.setViewportSize({ width: 1200, height: 760 });
    await quiet(1200);
    r.resizedWhileOpen = v.state.requests.length - start;
    await closeDrawer();
    await quiet(1200);
    r.closedChanged = asked(v).slice(start);
    r.screen = await v.screen();
    r.errors = v.errors.slice();
    report.drawer = r;
    await v.context.close();
  }
  // The tab title: the desktop's name only when it differs from the title.
  {
    const same = await open({ width: 1366, height: 700 });
    await quiet(500);
    const other = await open({ width: 1366, height: 700 }, { name: 'Another desktop' });
    await quiet(500);
    report.title = { same: await same.page.title(), other: await other.page.title() };
    await same.context.close();
    await other.context.close();
  }
  // Browser falls back cleanly when viewer.js fails.
  report.beforeScript = {};
  for (const [key, viewport, mobile] of [['phone', { width: 390, height: 844 }, true], ['desktop', { width: 1366, height: 700 }, false]]) {
    const v = await open(viewport, { mobile, blockViewer: true });
    await v.page.waitForFunction(() => document.querySelector('#viewer-bar')?.inert === true);
    report.beforeScript[key] = await v.page.evaluate(() => ({
      inBar: Boolean(document.querySelector('#viewer-bar .activity-line')),
      inPop: Boolean(document.querySelector('#control-pop .activity-line')),
      popHidden: document.querySelector('#control-pop').hidden,
      barInert: document.querySelector('#viewer-bar').inert,
      msg: document.querySelector('#screen-msg').textContent.trim(),
    }));
    await v.context.close();
  }
  // More carries Fit and Full screen on every renovation Browser viewport (no duplicate bar buttons).
  report.more = {};
  for (const [key, viewport, mobile] of [['desktop', { width: 1366, height: 700 }, false], ['phone', { width: 390, height: 844 }, true],
                                         ['touchWide', { width: 1280, height: 800 }, true]]) {
    const v = await open(viewport, { mobile });
    report.more[key] = await v.page.evaluate(() => ({
      items: ['scale-toggle', 'full-toggle', 'reconnect'].map((id) => getComputedStyle(document.getElementById(id)).display),
      barButtons: ['scale-button', 'full-button'].filter((id) => document.getElementById(id)),
    }));
    await v.context.close();
  }
  await browser.close();
  console.log(JSON.stringify(report));
})().catch((e) => { console.error(e); process.exit(1); });
"""


def chromium_reason():
    from test_browser_ui_layout import chromium_reason as reason
    return reason()


@unittest.skipUnless(chromium_reason()[0] is not None, chromium_reason()[1] or '')
class SizingChromiumTests(unittest.TestCase):
    instance = 'main'

    @classmethod
    def setUpClass(cls):
        from test_browser_ui_layout import LAYOUT_FIXTURES, CHROMIUM, stage_chromium_pages
        import ce_browser_instances as instances
        with tempfile.TemporaryDirectory(prefix='ce-ui-sizing-') as d:
            instance = instances.get(cls.instance)
            framebuffer = tuple(map(int, instance.geometry.split('x')))
            pages = pathlib.Path(d) / 'pages'
            stage_chromium_pages(pages, instance)
            (pathlib.Path(d) / 'driver.js').write_text(LAYOUT_FIXTURES + SIZING_DRIVER)
            env = {'PATH': os.environ.get('PATH', '/usr/bin'), 'HOME': d, 'MODULES': str(chromium_reason()[0]),
                   'UI': str(UI), 'CHROMIUM': str(CHROMIUM), 'PAGES_DIR': str(pages), 'INSTANCE_TITLE': instance.title,
                   'UI_ORIGIN': 'https://' + instance.private_name,
                   'FRAME_WIDTH': str(framebuffer[0]), 'FRAME_HEIGHT': str(framebuffer[1])}
            p = subprocess.run(['node', str(pathlib.Path(d) / 'driver.js')], capture_output=True, text=True, timeout=300,
                               cwd=d, env=env)
        if p.returncode != 0:
            raise AssertionError(p.stderr[-3000:])
        cls.report = json.loads(p.stdout)
        cls.title = instance.title

    def test_no_script_fails(self):
        for key in ('takeover', 'desktop', 'phone', 'watching', 'stopped', 'drawer'):
            with self.subTest(key):
                self.assertEqual(self.report[key]['errors'], [])

    def test_taking_control_with_same_window_keeps_desktop_and_frame_size(self):
        r = self.report['takeover']
        self.assertFalse(r['before']['control'])
        self.assertTrue(r['after']['control'])
        self.assertGreaterEqual(r['after']['presenceInputs'], 1, 'real viewer click went through /ws/presence')
        self.assertEqual(r['before']['asked'], [])
        self.assertEqual(r['after']['asked'], [], 'taking control with the same window sends no SetDesktopSize')
        self.assertEqual(r['after']['canvas'], r['before']['canvas'], 'canvas and framebuffer stay identical')
        self.assertEqual(r['after']['frame'], r['before']['frame'], 'visible frame geometry stays identical')
        self.assertEqual(r['afterReconnect'], [], 'reconnecting with the same window sends no SetDesktopSize')
        self.assertEqual(r['canvasAfterReconnect'], r['before']['canvas'])

    def test_the_owner_on_a_desktop_resizes_only_after_window_change_and_fit_shows_it_1_to_1(self):
        r = self.report['desktop']
        self.assertTrue(r['control'])
        self.assertEqual(r['initialAsked'], [], 'connecting in control without a window change sends no resize')
        self.assertEqual(r['drag']['asked'], [r['screen']], 'one request, at the screen\'s own size')
        self.assertEqual(r['screenId'], [0x6b8b4567], 'with the screen id the server gave')
        self.assertEqual((r['canvas']['fbw'], r['canvas']['fbh']), (r['screen']['w'], r['screen']['h']))
        self.assertEqual((r['canvas']['w'], r['canvas']['h']), (r['screen']['w'], r['screen']['h']), 'Fit at 1:1')

    def test_a_window_drag_asks_once_half_a_second_after_it_stops(self):
        drag = self.report['desktop']['drag']
        self.assertEqual(drag['asked'], [drag['screen']], 'one request, with the last size')
        self.assertGreaterEqual(drag['after'][0], 450, 'half a second after the window stopped changing')

    def test_the_hand_back_to_the_agents_sends_no_request(self):
        self.assertEqual(self.report['desktop']['afterHandBack'], 0)

    def test_a_phone_narrower_than_500_px_asks_for_500_once(self):
        r = self.report['phone']
        self.assertTrue(r['control'])
        self.assertEqual(r['initialAsked'], [], 'connecting in control without a window change sends no resize')
        self.assertLess(r['screen']['w'], 500)
        self.assertEqual(r['asked'], [{'w': 500, 'h': r['screen']['h']}], 'clamped as the proxy clamps, never asked again')

    def test_watching_and_stop_agents_send_none(self):
        for key in ('watching', 'stopped'):
            with self.subTest(key):
                self.assertTrue(self.report[key]['announced'], 'noVNC announced ExtendedDesktopSize')
                self.assertEqual(self.report[key]['asked'], [])

    def test_no_request_while_a_drawer_is_open_and_one_after_it_only_if_the_screen_changed(self):
        r = self.report['drawer']
        self.assertTrue(r['control'])
        self.assertEqual(r['whileOpen'], 0, 'the drawer shrinks the screen; the desktop keeps its size')
        self.assertEqual(r['closedUnchanged'], 0, 'closed with the same screen: no request')
        self.assertEqual(r['resizedWhileOpen'], 0, 'the window changed while the drawer was open: still none')
        self.assertEqual(r['closedChanged'], [r['screen']], 'closed after the change: exactly one, at the new size')

    def test_the_title_names_the_desktop_only_when_it_differs(self):
        self.assertEqual(self.report['title'], {'same': self.title, 'other': self.title + ' · Another desktop'})

    def test_before_the_script_runs_a_phones_top_row_has_no_activity_line(self):
        for key in ('phone', 'desktop'):
            with self.subTest(key):
                self.assertEqual(self.report['beforeScript'][key], {
                    'inBar': False,
                    'inPop': True,
                    'popHidden': True,
                    'barInert': True,
                    'msg': 'The viewer did not startReload the page to try again.',
                })

    def test_more_repeats_fit_and_full_screen_only_where_the_bar_has_none(self):
        more = self.report['more']
        for key in ('desktop', 'phone', 'touchWide'):
            with self.subTest(key):
                self.assertEqual(more[key]['barButtons'], [])
                self.assertNotIn('none', more[key]['items'])


class ClampPinTests(unittest.TestCase):
    """The viewer clamps as the proxy clamps (rfb.DESKTOP_WIDTH and DESKTOP_HEIGHT): if they drifted apart, a clamped
    answer would be asked again after every reply, or the viewer would ask for a size the proxy changes."""

    def test_viewer_and_proxy_clamp_to_the_same_limits(self):
        source = (UI / 'static' / 'viewer.js').read_text()
        found = re.search(r'const DESKTOP_WIDTH = \[(\d+), (\d+)\], DESKTOP_HEIGHT = \[(\d+), (\d+)\];', source)
        self.assertIsNotNone(found, 'viewer.js declares DESKTOP_WIDTH and DESKTOP_HEIGHT on one line')
        numbers = tuple(map(int, found.groups()))
        self.assertEqual(numbers, (*rfb.DESKTOP_WIDTH, *rfb.DESKTOP_HEIGHT))


if __name__ == '__main__':
    unittest.main()
