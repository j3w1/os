"""R3 D1-D5: production viewer/presence JS talks to the production controller/facade.

Only the DOM, clocks, desktop and authenticated wire are fixtures. activeElement and
focus/blur/focusin/focusout follow actual focus changes; capture precedes translation.
This is modeled integration proof, never native desktop/Android acceptance.
"""
import asyncio
import json
import shutil
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import support  # noqa: F401
from support import ROOT
from ce_browser_ctl.control import Refused
from ce_browser_ui.server import App
from test_browser_controller import Clock, payload
from test_browser_facade import Base
import test_browser_ui as U


BRIDGE = r"""
import assert from 'node:assert/strict';
import readline from 'node:readline';
const origin = location.protocol + '//' + location.host;
function setAddress(_state, _title, path) {
  const url = new URL(path, origin);
  Object.assign(location, { pathname: url.pathname, search: url.search, hash: url.hash });
}
setAddress(null, '', '/');
window.location = location;
globalThis.history = window.history = { pushState: setAddress, replaceState: setAddress };
let navigation = null;
location.assign = path => {
  navigation = path;
  listeners.get('window:pagehide')?.({ persisted: false });
};
const write = doc => process.stdout.write(JSON.stringify(doc) + '\n');
const replies = new Map(), work = new Set(); let next = 0;
globalThis.__rpc = (op, args = {}) => {
  const id = ++next;
  const promise = new Promise((resolve, reject) => replies.set(id, { resolve, reject }));
  work.add(promise); promise.finally(() => work.delete(promise));
  write({ rpc: id, op, ...args }); return promise;
};
globalThis.__timers = new Map(); globalThis.__intervals = new Map(); let timer = 0;
globalThis.setTimeout = (fn, ms) => { __timers.set(++timer, { fn, ms }); return timer; };
globalThis.clearTimeout = id => __timers.delete(id);
globalThis.setInterval = (fn, ms) => { __intervals.set(++timer, { fn, ms }); return timer; };
globalThis.clearInterval = id => __intervals.delete(id);
let now = 0, pageFocused = true;
globalThis.performance = { now: () => now };
document.hasFocus = () => pageFocused;
function focusPage() {
  if (!pageFocused) { pageFocused = true; listeners.get('window:focus')?.({}); }
}
const phases = new Map();
function register(name, type, fn, opts) {
  const key = name + ':' + type;
  if (!phases.has(key)) phases.set(key, []);
  phases.get(key).push({ fn, capture: opts === true || Boolean(opts?.capture) });
}
const element = __element;
globalThis.__element = name => {
  const node = element(name), add = node.addEventListener;
  node.addEventListener = (type, fn, opts) => { register(name, type, fn, opts); add.call(node, type, fn); };
  const marked = new Set(['takeover', 'stop', 'resume', 'hold', 'idle-cancel', 'bar-handle', 'bar-pin',
    'more-toggle', 'reconnect', 'scale-toggle', 'full-toggle', 'kbd-toggle', 'takeover-confirm', 'takeover-watch', 'takeover-cancel']);
  node.closest = selector => selector === '[data-screen-focus]' && marked.has(name) ? node : null;
  return node;
};
const addDoc = document.addEventListener;
document.addEventListener = (type, fn, opts) => { register('document', type, fn, opts); addDoc(type, fn); };
mod.parentNode = byId('kbd-bar');
elements.set('mod:Control_L', mod);
const addMod = mod.addEventListener;
mod.addEventListener = (type, fn, opts) => { register(mod.name, type, fn, opts); addMod.call(mod, type, fn); };
const barKey = Object.assign(__element('bar:Return'), { dataset: { key: 'Return' }, parentNode: byId('kbd-bar') });
document.querySelectorAll = q => q === '[data-screen-focus]'
  ? ['takeover', 'stop', 'resume', 'hold', 'idle-cancel', 'bar-handle', 'bar-pin', 'more-toggle', 'reconnect', 'scale-toggle', 'full-toggle', 'kbd-toggle',
    'takeover-confirm', 'takeover-watch', 'takeover-cancel'].map(byId) : q.includes('[data-key]') && q.includes('[data-mod]') ? [mod, barKey]
  : q.includes('[data-mod]') ? [mod] : q.includes('[data-key]') ? [barKey] : [];
{
  const waitsLink = byId('pw-needs-waits');
  let waitsClass = waitsLink.className || '';
  waitsLink.querySelector = () => null;
  Object.defineProperty(waitsLink, 'className', {
    get() { return waitsClass; },
    set(v) { waitsClass = v; __note(['waits-rendered']); },
  });
}
globalThis.__sockets = [];
let holdInputReply = false;
const inputReplies = [];
globalThis.WebSocket = class {
  constructor() {
    this.readyState = 0; this.listeners = {}; this.chain = Promise.resolve(); __sockets.push(this);
    this.chain = __rpc('open').then(handle => {
      this.handle = handle; this.readyState = 1; this.listeners.open();
    });
  }
  addEventListener(type, fn) { this.listeners[type] = fn; }
  send(raw) {
    const doc = JSON.parse(raw); __note(['report', doc]);
    this.chain = this.chain.then(() => __rpc('presence', { handle: this.handle, doc })).then(answer => {
      const deliver = () => this.listeners.message({ data: JSON.stringify({ seq: doc.seq, ok: true, ...answer }) });
      if (holdInputReply && (doc.event === 'input' || doc.event === 'input_confirmed')) inputReplies.push(deliver);
      else deliver();
    });
  }
  close() {
    this.readyState = 3;
    this.chain = this.chain.then(() => __rpc('close', { handle: this.handle }));
    this.listeners.close();
  }
};
const turn = () => new Promise(resolve => setImmediate(resolve));
async function settle() {
  for (let i = 0; i < 6 || work.size; i++) { await turn(); }
}
function dispatch(type, target, extra = {}) {
  const e = { type, target, isTrusted: true, stopped: false, prevented: false,
    pointerType: 'mouse', pointerId: 1, button: 0, buttons: 0,
    preventDefault() { this.prevented = true; }, stopImmediatePropagation() { this.stopped = true; }, ...extra };
  const run = (name, capture) => {
    for (const listener of phases.get(name + ':' + type) || []) {
      if (!e.stopped && listener.capture === capture) listener.fn(e);
    }
  };
  listeners.get('window:' + type)?.(e);
  run('document', true);
  if (byId('screen').contains(target) && !e.stopped) run('screen', true);
  if (byId('kbd-bar').contains(target) && !e.stopped) run('kbd-bar', true);
  if (!e.stopped) run(target.name, true);
  if (!e.stopped && type === 'pointerdown' && !e.prevented) target.focus();
  if (!e.stopped) run(target.name, false);
  run('document', false);
  return e;
}
await import('./static/viewer.js');
let r = __rfb; r._listeners.connect();
let chain = Promise.resolve();
const input = readline.createInterface({ input: process.stdin });
input.on('line', line => {
  const doc = JSON.parse(line);
  if (doc.reply) {
    const item = replies.get(doc.reply); replies.delete(doc.reply);
    item.resolve(doc.value); return;
  }
  chain = chain.then(async () => {
    const a = doc.action;
    if (a === 'hold-input-reply') holdInputReply = true;
    if (a === 'release-input-reply') {
      holdInputReply = false;
      inputReplies.splice(0).forEach(deliver => deliver());
    }
    if (a === 'focus' || a === 'screen') {
      focusPage();
      if (a === 'focus') byId(doc.target).focus();
      else r.focus();
    }
    if (a === 'outside') {
      const target = byId(doc.target);
      if (doc.nonfocusable) target.focus = () => {};
      dispatch('pointerdown', target);
      // Leave the document after using this control. The control itself stays inside the viewer.
      pageFocused = false;
      listeners.get('window:blur')?.({});
    }
    if (a === 'button') {
      focusPage();
      dispatch('pointerdown', byId(doc.target)); dispatch('click', byId(doc.target));
    }
    if (a === 'press') dispatch(doc.type || 'pointerdown', byId(doc.target));
    if (a === 'click-only') dispatch('click', byId(doc.target));
    if (a === 'bar-mod' || a === 'bar-key') {
      const b = a === 'bar-mod' ? mod : barKey;
      if (doc.nofocus) b.focus = () => {};
      dispatch(doc.type || 'pointerdown', b); dispatch('click', b);
    }
    if (a === 'proxy-type') {
      byId('kbd-input').value = '________' + (doc.ch || 'c');
      dispatch('input', byId('kbd-input'), { isComposing: false });
    }
    if (a === 'proxy-append') {
      byId('kbd-input').focus(); byId('kbd-input').value += doc.ch;
      dispatch(doc.composing ? 'compositionend' : 'input', byId('kbd-input'), { isComposing: false });
    }
    if (a === 'remember') byId('takeover-remember').checked = true;
    if (a === 'return-proxy-input') {
      globalThis.__deferStatus = Boolean(doc.deferStatus);
      pageFocused = true; listeners.get('window:focus')?.({});
      byId('kbd-input').value = '________' + (doc.ch || 'c');
      dispatch('input', byId('kbd-input'), { isComposing: false });
    }
    if (a === 'release-refresh') {
      globalThis.__deferStatus = false;
      for (const resolve of globalThis.__statusReplies || []) resolve();
      globalThis.__statusReplies = [];
    }
    if (a === 'return-hardware-key') {
      pageFocused = true; listeners.get('window:focus')?.({});
      dispatch('keydown', r._canvas, { key: 'h', code: 'KeyH' });
      r._keyboard.press('KeyH', 104);
    }
    if (a === 'release-hardware-key') r._keyboard._allKeysUp();
    if (a === 'return-touch-start') {
      globalThis.__deferStatus = Boolean(doc.deferStatus);
      pageFocused = true; listeners.get('window:focus')?.({});
      dispatch('touchstart', r._canvas, { pointerType: 'touch', touches: [{ identifier: 1, clientX: 0, clientY: 0 }],
        changedTouches: [{ identifier: 1, clientX: 0, clientY: 0 }] });
    }
    if (a === 'drag-return-touch') {
      dispatch('touchmove', r._canvas, { pointerType: 'touch', touches: [{ identifier: 1, clientX: 80, clientY: 0 }],
        changedTouches: [{ identifier: 1, clientX: 80, clientY: 0 }] });
    }
    if (a === 'wire-start-drag') {
      r._mouseButtonMask = 1;
      r._sendMouse(12, 20, 1);
      r._mouseMoveTimer = setTimeout(() => {
        r._mouseMoveTimer = null;
        r._sendMouse(14, 20, r._mouseButtonMask);
      }, 76);
    }
    if (a === 'wire-finish-drag') {
      const move = __timers.get(r._mouseMoveTimer);
      if (move) { __timers.delete(r._mouseMoveTimer); move.fn(); }
      r._mouseButtonMask = 0;
      r._sendMouse(14, 20, 0);
    }
    if (a === 'return-mouse-press') {
      pageFocused = true; listeners.get('window:focus')?.({});
      dispatch('pointerdown', r._canvas, { timeStamp: 1 });
      dispatch('mousedown', r._canvas, { timeStamp: 1 });
      r._sendMouse(5, 5, 1);
    }
    if (a === 'return-mouse-release') {
      r._sendMouse(5, 5, 0);
      dispatch('pointerup', r._canvas, { buttons: 0, timeStamp: 2 });
      dispatch('mouseup', r._canvas, { button: 0, timeStamp: 2 });
      dispatch('click', r._canvas);
    }
    if (a === 'stop-confirm') {
      if (doc.keyboard) dispatch('keydown', r._canvas, { key: 'Tab', code: 'Tab' });
      else dispatch('pointerdown', byId('stop'));
      byId('stop').focus(); // native focus, even if pointerdown was prevented
      if (doc.keyboard) dispatch('keydown', byId('stop'), { key: 'Enter', code: 'Enter' });
      window.confirm = () => {
        globalThis.__confirmation = { focused: document.activeElement.name, seconds: 4 };
        return true;
      };
      dispatch('click', byId('stop'));
    }
    if (a === 'held-key') r._keyboard.press('KeyH', 104);
    if (a === 'panel-look' || a === 'panel-fill') {
      await __rpc('api', { method: 'POST', path: a === 'panel-look' ? '/api/fill/accounts' : '/api/fill', body: doc.body });
    }
    if (a === 'hidden' || a === 'visible') {
      document.visibilityState = a; listeners.get('document:visibilitychange')?.({});
    }
    if (a === 'blur' || a === 'focus-window') {
      pageFocused = a === 'focus-window'; listeners.get('window:' + (pageFocused ? 'focus' : 'blur'))?.({});
    }
    if (a === 'pagehide' || a === 'pageshow') listeners.get('window:' + a)?.({});
    if (a === 'heartbeat') for (const t of __intervals.values()) if (t.ms === 5000) t.fn();
    if (a === 'tick') { now += doc.seconds * 1000; for (const t of __intervals.values()) if (t.ms === 1000) t.fn(); }
    if (a === 'status') __events(doc.value);
    if (a === 'passive') for (const type of ['pointermove', 'wheel', 'mouseenter']) dispatch(type, r._canvas);
    if (a === 'edge-hover') {
      byId('viewer-bar').hidden = true;
      dispatch('pointermove', byId('screen'), { clientX: 1, clientY: 2 });
      dispatch('pointerenter', byId('bar-handle'), { clientY: 2 });
    }
    if (a === 'key') {
      focusPage();
      dispatch('keydown', r._canvas, { key: 'a', code: 'KeyA' });
      r._keyboard.press('KeyA', 65); r._keyboard._allKeysUp();
    }
    if (a === 'guarded-key') {
      // noVNC translates only a key event the page did not stop (it listens on its canvas, after capture).
      const [key, code, keysym] = { Enter: ['Enter', 'Enter', 65293], Escape: ['Escape', 'Escape', 65307] }[doc.key] || ['a', 'KeyA', 97];
      const down = dispatch('keydown', r._canvas, { key, code });
      if (!down.stopped) r._keyboard.press(code, keysym);
      await settle();
      const up = dispatch('keyup', r._canvas, { key, code });
      if (!up.stopped && code in r._keyboard._keyDownList) r._keyboard._allKeysUp();
    }
    if (a === 'android') {
      byId('kbd-input').focus(); byId('kbd-input').value = '________a';
      dispatch('input', byId('kbd-input'), { isComposing: false });
    }
    if (a === 'android-composition') {
      byId('kbd-input').focus(); byId('kbd-input').value = '________\u00f1';
      const before = __log.filter(e => e[0] === 'report' && e[1].event === 'input').length;
      dispatch('input', byId('kbd-input'), { isComposing: true });
      assert.equal(__log.filter(e => e[0] === 'report' && e[1].event === 'input').length, before);
      dispatch('compositionend', byId('kbd-input'), { isComposing: false });
      dispatch('input', byId('kbd-input'), { isComposing: false });
    }
    if (a === 'reconnect') { dispatch('click', byId('reconnect')); r = __rfb; r._listeners.connect(); }
    if (a === 'exit') { process.exit(0); }
    await settle();
    write({ done: doc.id, navigation, focused: document.activeElement.name, reports: __log.filter(e => e[0] === 'report').map(e => e[1]),
      pill: byId('control-state-label').textContent, pillClass: byId('control-state').className,
      release: byId('release-countdown').textContent, releaseHidden: byId('release-notice').hidden,
      idleHidden: byId('idle-notice').hidden, viewOnly: r.viewOnly, barHidden: byId('viewer-bar').hidden,
      overlayHidden: byId('takeover-overlay').hidden, overlayText: byId('takeover-message').textContent,
      proxyValue: byId('kbd-input').value,
      queuedPointerMove: __timers.has(r._mouseMoveTimer),
      sent: globalThis.__sent || [], log: __log });
  }).catch(error => { process.stderr.write(error.stack + '\n'); process.exit(1); });
});
"""


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class ScreenFocusIntegration(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.clock = Clock()
        self.ctl.control.clock = self.clock
        self.ui = App(self.f, None, assets=object())
        self.handles = {}
        self.request = 0
        self.h.set_conf(loaders=self.loaders, typed={'T1': False})
        root = self.h.d / 'focus-js'
        prefix = U.VIEWER_STUBS['run.mjs'].split("await import('./static/viewer.js');")[0]
        modules = dict(U.VIEWER_STUBS)
        modules['run.mjs'] = prefix + BRIDGE
        modules['static/panel.js'] = ("export function startPanel() { return { control() {}, "
                                      "event(t) { globalThis.__note(['panel-event', t]); } }; }\n")
        modules['static/common.js'] = modules['static/common.js'].split('export async function api')[0] + """
export async function api(method, path, body) {
  globalThis.__note(['api', method, path]);
  if (path === '/api/status' && globalThis.__deferStatus) {
    await new Promise(resolve => (globalThis.__statusReplies ||= []).push(resolve));
  }
  if (path === '/api/control/stop' && globalThis.__confirmation) {
    // Flush focus reports as the browser's network stack does during a synchronous dialog.
    // The server clock then runs four seconds before the POST, without another DOM action.
    await Promise.all(globalThis.__sockets.map(socket => socket.chain));
    await globalThis.__rpc('confirm', globalThis.__confirmation);
    globalThis.__confirmation = null;
  }
  const value = await globalThis.__rpc('api', { method, path, body: body ?? null, focused: document.activeElement.name });
  if (value && value.__refused) { throw Object.assign(new Error(value.__refused), { code: value.__refused }); }
  return value;
}
"""
        for name in ('viewer.js', 'presence.js'):
            modules['static/' + name] = (ROOT / 'kit/browser/ui/static' / name).read_text()
        for rel, content in modules.items():
            dest = root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content)
        self.node = await asyncio.create_subprocess_exec('node', str(root / 'run.mjs'),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        self.addAsyncCleanup(self.end_node)
        await self.step('ready')

    async def end_node(self):
        if self.node.returncode is None:
            self.node.terminate()
        await self.node.wait()

    async def rpc(self, doc):
        op = doc['op']
        if op == 'open':
            handle = str(len(self.handles) + 1)
            self.handles[handle] = await self.f.viewer_open()
            return handle
        if op == 'close':
            await self.f.viewer_close(self.handles[doc['handle']])
        elif op == 'confirm':
            absent = self.ctl.control.absence is not None
            if absent:
                await self.observe_password()
            self.clock.now += doc['seconds']
            self.ctl.check_presence()
            if absent:
                await self.h.until(lambda: self.ctl.control.mode == 'agents')
            self.confirmation = (doc['focused'], self.ctl.control.mode, self.ctl.control.epoch)
        elif op == 'presence':
            report = doc['doc']
            try:
                return await self.f.viewer_report(self.handles[doc['handle']], report['event'],
                                                   report['visible'], report['focused'])
            except Refused as e:       # ws_presence answers a facade refusal as {ok: false, code}
                return {'ok': False, 'code': e.code}
        elif op == 'api':
            if doc['path'] in ('/api/fill/accounts', '/api/fill'):
                async def body(**kwargs):
                    return doc['body']
                async def answer(writer, settings, value, status=200):
                    return value
                # Only the response writer is modeled: real request-shape checks, handlers and facade run.
                with patch.object(self.ui, 'answer', answer):
                    handler = self.ui.api_fill_accounts if doc['path'].endswith('/accounts') else self.ui.api_fill
                    return await handler(SimpleNamespace(json=body), None, None)
            if doc['method'] == 'POST':
                action = doc['path'].rsplit('/', 1)[-1]
                if action == 'takeover':
                    self.assertEqual(doc['focused'], 'canvas', 'Take control must focus BEFORE action')
                try:
                    if action in ('hold', 'unhold'):
                        await self.f.hold_control(action == 'hold')
                    elif action == 'takeover':
                        await self.f.takeover(confirm=bool((doc.get('body') or {}).get('confirm')))
                        # Retain this authoritative response to prove that the UI accepts the decision
                        # while input is fenced on the engine exit, rather than testing only an idle lease.
                        self.takeover_reply = await self.ui.status_doc()
                    else:
                        await getattr(self.f, {'stop': 'stop_agents'}.get(action, action))()
                except Refused as e:   # the API answers a semantic refusal as {ok: false, code}
                    return {'__refused': e.code}
            if doc['path'] == '/api/auth/waits':
                return {'waits': []}
            return await self.ui.status_doc()
        return {}

    async def step(self, action, **args):
        self.request += 1
        self.node.stdin.write((json.dumps({'id': self.request, 'action': action, **args}) + '\n').encode())
        await self.node.stdin.drain()
        while True:
            raw = await asyncio.wait_for(self.node.stdout.readline(), 10)
            if not raw:
                self.fail((await self.node.stderr.read()).decode())
            doc = json.loads(raw)
            if 'rpc' not in doc:
                self.assertEqual(doc['done'], self.request)
                return doc
            value = await self.rpc(doc)
            self.node.stdin.write((json.dumps({'reply': doc['rpc'], 'value': value}) + '\n').encode())
            await self.node.stdin.drain()

    async def publish(self):
        return await self.step('status', value=await self.ui.status_doc())

    async def take(self):
        got = await self.step('button', target='takeover')
        self.assertEqual(got['focused'], 'canvas')
        self.assertTrue(self.ctl.control.owner_input())
        self.assertTrue(got['pillClass'].endswith('warning'))
        return got

    async def observe_password(self):
        await self.ctl._password_in_progress(self.ctl.control.absence)

    async def advance(self, seconds):
        while seconds:
            chunk = min(5, seconds)
            self.clock.now += chunk
            await self.step('tick', seconds=chunk)
            await self.step('heartbeat')
            self.ctl.check_presence()
            await asyncio.sleep(0.01)
            seconds -= chunk

    async def test_viewer_controls_keep_presence_when_picture_loses_focus(self):
        await self.take()
        for target in ('viewer-bar', 'more-menu', 'details-drawer'):
            with self.subTest(target=target):
                await self.step('press', target=target)
                self.assertTrue(self.ctl.control.presence_state()['present'])
        await self.advance(4)
        self.assertEqual(self.ctl.control.mode, 'owner')

    async def test_switching_to_phone_marks_the_browser_viewer_absent(self):
        await self.take()
        got = await self.step('button', target='phone-open')
        self.assertEqual(got['navigation'], '/phone')
        self.assertEqual(got['reports'][-1]['event'], 'pagehide')
        self.assertFalse(self.ctl.control.presence_state()['present'])

    async def test_opening_a_drawer_cancels_the_waiting_desktop_key_and_keeps_viewer_control(self):
        await self.take()
        await self.step('blur')
        await self.observe_password()
        await self.advance(3)
        await self.h.until(lambda: self.ctl.control.mode == 'agents')
        await self.step('hold-input-reply')
        held = await self.step('key')
        self.assertTrue(any(report['event'] in ('input', 'input_confirmed') for report in held['reports']))
        self.assertFalse(any(entry[0] == 'key' for entry in held['log']))
        await self.step('button', target='details-open')
        finished = await self.step('release-input-reply')
        self.assertFalse(any(entry[0] == 'key' for entry in finished['log']))
        self.assertTrue(self.ctl.control.presence_state()['present'])
        self.assertEqual(self.ctl.control.mode, 'owner')

    async def assert_drag_released_at_boundary(self, action, **fields):
        vendored_rfb = (ROOT / 'kit/browser/ui/vendor/novnc/core/rfb.js').read_text()
        self.assertRegex(vendored_rfb, r'\bthis\._mouseMoveTimer\s*=\s*null;',
                         'Recheck the pending-move cleanup when updating noVNC.')
        self.assertRegex(vendored_rfb, r'\bthis\._mouseButtonMask\s*=\s*0;',
                         'Recheck the button release when updating noVNC.')
        await self.take()
        started = await self.step('wire-start-drag')
        self.assertTrue(started['queuedPointerMove'])
        self.assertEqual([entry for entry in started['log'] if entry[0] == 'pointer'],
                         [['pointer', 12, 20, 1]])
        left = await self.step(action, **fields)
        finished = await self.step('wire-finish-drag')
        self.assertEqual([entry for entry in finished['log'] if entry[0] == 'pointer'],
                         [['pointer', 12, 20, 1], ['pointer', 12, 20, 0]])
        self.assertFalse(left['queuedPointerMove'])

    async def test_blur_cancels_confirmed_drag_without_forwarding_a_queued_move(self):
        await self.assert_drag_released_at_boundary('blur')
        self.assertFalse(self.ctl.control.presence_state()['present'])

    async def test_open_drawer_releases_a_confirmed_drag_before_disabling_desktop_input(self):
        await self.assert_drag_released_at_boundary('button', target='details-open')
        self.assertTrue(self.ctl.control.presence_state()['present'])
        self.assertEqual(self.ctl.control.mode, 'owner')

    async def test_screen_to_each_drawer_runs_three_second_safe_resume(self):
        for target in ('details-drawer', 'help-drawer', 'passwords-drawer', 'files-drawer'):
            with self.subTest(target=target):
                await self.take()
                self.h.set_conf(loaders=self.loaders, typed={'T1': False}, clear={'T1': True})
                epoch = self.ctl.control.epoch
                before = len(self.h.calls('page.clear_passwords'))
                got = await self.step('outside', target=target)
                self.assertFalse(got['reports'][-1]['focused'])
                self.assertFalse(self.ctl.control.presence_state()['present'])
                await self.observe_password()
                got = await self.publish()
                self.assertFalse(got['releaseHidden'])
                self.assertEqual(got['release'], 'Releasing in 3 s')
                await self.advance(2)
                self.assertEqual(self.ctl.control.mode, 'owner')
                got = await self.step('tick', seconds=0)
                self.assertEqual(got['release'], 'Releasing in 1 s')
                # A late page value after the absence observation remains in place after Resume.
                self.h.set_conf(loaders=self.loaders, typed={'T1': True})
                await self.advance(1)
                await self.h.until(lambda: self.ctl.control.mode == 'agents')
                self.assertEqual(self.ctl.control.epoch, epoch + 1)
                self.assertEqual(len(self.h.calls('page.clear_passwords')), before)
                self.assertTrue(any('xclip' in call[0][0] for call in self.h.desktop.calls))
                got = await self.step('screen')  # authoritative refresh without a takeover
                self.assertIn('Agents have control', got['pill'])
                self.assertTrue(got['releaseHidden'])
                self.assertEqual(self.ctl.control.mode, 'agents')

    async def test_an_agents_lease_blocks_the_first_gesture_and_enter_end_to_end(self):
        """PES 192 R1 end to end: the production viewer and presence code against the real facade and controller, with
        an agent actually holding the lease. A click, a key and the overlay's Enter never reach the desktop; only the
        explicit Take over takes control, and it replays nothing. Only DOM, clock, desktop and wire are fixtures."""
        def desktop_input(got):
            return [e for e in got['log'] if e[0] in ('key', 'pointer')]
        agent = await self.h.agent('orca_agent')
        lease = payload(await agent.tool('browser_lease', {'action': 'acquire', 'purpose': 'opening the order list'}))
        self.assertEqual(lease['lease']['purpose'], 'opening the order list')
        activity = self.ctl.control.activity()
        self.assertIsNotNone(activity)
        epoch, holder = self.ctl.control.epoch, self.ctl.control.lease.session
        # The page last read status before the lease existed: its click goes the PES 162 way, the controller refuses it
        # (agent_active), and the reserved translation is discarded.
        await self.step('return-mouse-press')
        got = await self.step('return-mouse-release')
        # The click went to the controller as the first gesture and was refused there (not decided by stale status).
        self.assertIn('input', [r['event'] for r in got['reports']])
        self.assertFalse(got['overlayHidden'])
        self.assertIn(activity['who'], got['overlayText'])
        self.assertIn('opening the order list', got['overlayText'])
        self.assertEqual(desktop_input(got), [])
        self.assertEqual(self.ctl.control.mode, 'agents')
        self.assertEqual(self.ctl.control.epoch, epoch)
        self.assertIs(self.ctl.control.lease.session, holder)
        # Cancel (Esc), then a key: the page now knows an agent works, so the key opens the overlay without asking.
        got = await self.step('guarded-key', key='Escape')
        self.assertTrue(got['overlayHidden'])
        got = await self.step('guarded-key', key='a')
        self.assertFalse(got['overlayHidden'])
        self.assertEqual(desktop_input(got), [])
        self.assertEqual((self.ctl.control.mode, self.ctl.control.epoch), ('agents', epoch))
        # Enter on the overlay is Take over: the owner gets control, and neither the key nor Enter is replayed.
        got = await self.step('guarded-key', key='Enter')
        await self.h.until(lambda: self.ctl.control.mode == 'owner')
        got = await self.publish()
        self.assertTrue(got['overlayHidden'])
        self.assertEqual(desktop_input(got), [])
        self.assertEqual(got['sent'], [])
        self.assertEqual(self.ctl.control.epoch, epoch + 1)
        self.assertIsNone(self.ctl.control.lease)
        self.assertTrue(got['pillClass'].endswith('warning'))

    async def test_bar_handle_menu_and_view_actions_keep_screen_presence(self):
        await self.take()
        for target in ('bar-handle', 'bar-pin', 'more-toggle', 'scale-toggle', 'full-toggle', 'reconnect', 'kbd-toggle'):
            with self.subTest(target=target):
                got = await self.step('press', target=target)
                self.assertEqual(got['focused'], 'canvas')
                self.assertTrue(self.ctl.control.presence_state()['present'])
                self.assertIsNone(self.ctl.control.absence)

    async def test_pointer_at_the_top_edge_does_not_reveal_the_collapsed_bar(self):
        await self.step('button', target='bar-pin')
        got = await self.step('edge-hover')
        self.assertTrue(got['barHidden'])

    async def confirmed_takeover_during_input(self, watching):
        agent = await self.h.agent('orca_agent')
        call = await agent.start_tool('browser_click', {'target': 'e1', 'delay_ms': 3000})
        await self.h.until(lambda: self.ctl.control.lock.locked())
        self.assertEqual(self.ctl.control.activity()['kind'], 'input')
        await self.publish()
        got = await self.step('guarded-key', key='a')
        self.assertFalse(got['overlayHidden'])
        await self.step('remember')
        if watching:
            got = await self.step('button', target='takeover-watch')
            self.assertEqual(got['pill'], 'Watching')
        # Hold the engine-exit fence until we have asserted the UI response and tried an owner key.
        # The real agent call is in flight; only its asynchronous exit notification is delayed here.
        original_fence = self.ctl.control.before_owner_input
        ready = asyncio.Event()
        def delay_exit(task):
            async def finished():
                await task
                await ready.wait()
            original_fence(asyncio.create_task(finished()))
        self.ctl.control.before_owner_input = delay_exit
        try:
            got = await self.step('button', target='takeover' if watching else 'takeover-confirm')
            self.assertFalse(self.takeover_reply['owner_has_control'])
            self.assertEqual(self.takeover_reply['status']['control']['mode'], 'owner')
            self.assertTrue(self.takeover_reply['status']['control']['takeover_waiting'])
            self.assertTrue(got['overlayHidden'])
            self.assertNotEqual(got['pill'], 'Watching')
            self.assertTrue(got['viewOnly'], 'noVNC stays read-only until input_ready')
            self.assertEqual(got['sent'], [], 'owner input is fenced until input_ready')
            self.assertEqual([e for e in got['log'] if e[0] in ('key', 'pointer')], [])
            self.assertEqual(payload((await agent.response(call))['result'])['outcome'], 'unknown')
        finally:
            self.ctl.control.before_owner_input = original_fence
            ready.set()
        await self.h.until(lambda: not self.ctl.control.owner_pending)
        got = await self.publish()  # input_ready status
        self.assertTrue(got['overlayHidden'])
        self.assertNotEqual(got['pill'], 'Watching')
        got = await self.step('guarded-key', key='a')
        self.assertEqual([e[1:] for e in got['log'] if e[0] == 'key'], [[97, True], [97, False]])
        # The preference was armed by that decision even though its reply was takeover_waiting.
        await self.f.resume()
        self.clock.now += 11
        await self.publish()
        await agent.tool('browser_lease', {'action': 'acquire', 'purpose': 'checking the remembered takeover'})
        await self.publish()
        got = await self.step('guarded-key', key='a')
        self.assertTrue(got['overlayHidden'])
        self.assertIn('input_confirmed', [r['event'] for r in got['reports']])

    async def test_overlay_confirmed_takeover_during_inflight_input_waits_for_input_ready(self):
        await self.confirmed_takeover_during_input(watching=False)

    async def test_watching_confirmed_takeover_during_inflight_input_waits_for_input_ready(self):
        await self.confirmed_takeover_during_input(watching=True)

    async def proxy_overlay_reset(self, cancel):
        agent = await self.h.agent('orca_agent')
        await agent.tool('browser_lease', {'action': 'acquire', 'purpose': 'opening the order list'})
        await self.publish()
        got = await self.step('android')
        self.assertFalse(got['overlayHidden'])
        self.assertEqual(got['proxyValue'], '________')
        self.assertEqual([e for e in got['log'] if e[0] == 'key'], [])
        # Non-cancellable composition edits are dropped and reset while the prompt is open, too.
        got = await self.step('proxy-append', ch='\n', composing=True)
        self.assertEqual(got['proxyValue'], '________')
        await self.step('button', target='takeover-cancel' if cancel else 'takeover-confirm')
        if cancel:
            await agent.tool('browser_lease', {'action': 'release'})
            self.clock.now += 11
            await self.publish()
            await self.take()
        got = await self.step('proxy-append', ch='b')
        self.assertEqual([e[1:] for e in got['log'] if e[0] == 'key'], [[98, True], [98, False]])
        self.assertEqual(got['proxyValue'], '________')

    async def test_android_dropped_overlay_character_is_erased_before_confirmed_takeover(self):
        await self.proxy_overlay_reset(cancel=False)

    async def test_android_dropped_overlay_character_is_erased_after_cancel(self):
        await self.proxy_overlay_reset(cancel=True)

    async def test_tab_app_blur_return_cancel_then_passive_return_after_handback(self):
        for away, back in (('hidden', 'visible'), ('blur', 'focus-window')):
            with self.subTest(away=away):
                await self.take()
                await self.step(away)
                await self.observe_password()
                await self.advance(2)
                await self.step(back)
                self.assertIsNone(self.ctl.control.absence)
                got = await self.publish()
                self.assertTrue(got['releaseHidden'])
                await self.step(away)
                await self.observe_password()
                epoch = self.ctl.control.epoch
                await self.advance(3)
                await self.h.until(lambda: self.ctl.control.mode == 'agents')
                got = await self.step(back)
                self.assertEqual(self.ctl.control.epoch, epoch + 1)
                self.assertIn('Agents have control', got['pill'])
                self.assertNotIn('warning', got['pillClass'])

    async def test_focus_navigation_and_input_on_nonfocusable_drawer_leave(self):
        await self.take()
        await self.step('focus', target='details-drawer')
        await self.step('blur')
        self.assertFalse(self.ctl.control.presence_state()['present'])
        await self.observe_password()
        await self.advance(2)
        await self.step('screen')
        self.assertIsNone(self.ctl.control.absence)
        got = await self.step('outside', target='help-drawer', nonfocusable=True)
        self.assertEqual(got['focused'], 'canvas', 'deliberate input leaves even without a native focus transfer')
        self.assertFalse(got['reports'][-1]['focused'])
        await self.observe_password()
        await self.advance(3)
        await self.h.until(lambda: self.ctl.control.mode == 'agents')

    async def test_hold_stop_and_passive_lifecycle_never_take_over(self):
        epoch = self.ctl.control.epoch
        for action in ('screen', 'passive', 'heartbeat', 'blur', 'focus-window', 'hidden', 'visible',
                       'pagehide', 'pageshow', 'reconnect'):
            await self.step(action)
            self.assertEqual((self.ctl.control.mode, self.ctl.control.epoch), ('agents', epoch), action)
        await self.take()
        await self.step('button', target='hold')
        await self.advance(1000)
        self.assertTrue(self.ctl.control.owner_held)
        self.assertEqual(self.ctl.control.mode, 'owner')
        await self.step('button', target='stop')
        await self.advance(1000)
        self.assertEqual(self.ctl.control.mode, 'stopped')

    async def test_password_work_and_unknown_are_bounded_but_navigation_alone_is_short(self):
        for kind in ('typed', 'filled', 'flow', 'unknown', 'ordinary'):
            with self.subTest(kind=kind):
                await self.take()
                self.h.set_conf(loaders=self.loaders, typed={'T1': 'fail' if kind == 'unknown' else kind in ('typed', 'filled')})
                if kind == 'flow':
                    await self.ctl.owner_fill.lock.acquire()
                await self.step('outside', target='passwords-drawer' if kind != 'ordinary' else 'files-drawer')
                await self.observe_password()
                if kind == 'flow':
                    self.ctl.owner_fill.lock.release()
                state = self.ctl.control.presence_state()
                seconds = 3 if kind == 'ordinary' else 120
                self.assertEqual(state['release_in_s'], seconds)
                self.assertEqual(state['password_grace'], kind != 'ordinary')
                await self.advance(seconds - 1)
                self.assertEqual(self.ctl.control.mode, 'owner')
                await self.advance(1)
                await self.h.until(lambda: self.ctl.control.mode == 'agents')

    async def test_pagehide_is_ten_seconds_and_never_extends_existing_blur(self):
        for blurred, seconds in ((False, 10), (True, 3)):
            with self.subTest(blurred=blurred):
                await self.take()
                if blurred:
                    await self.step('outside', target='details-drawer')
                await self.step('pagehide')
                await self.observe_password()
                self.assertEqual(self.ctl.control.presence_state()['release_in_s'], seconds)
                await self.advance(seconds)
                await self.h.until(lambda: self.ctl.control.mode == 'agents')
                await self.step('pageshow')

    async def test_android_proxy_and_genuine_key_request_confirmation_once(self):
        for kind in ('key', 'android', 'android-composition'):
            with self.subTest(kind=kind):
                await self.step('screen')
                got = await self.step(kind)
                self.assertEqual(self.ctl.control.mode, 'owner')
                self.assertEqual(got['focused'], 'canvas' if kind == 'key' else 'kbd-input')
                keysym = {'key': 65, 'android': 97, 'android-composition': 241}[kind]
                self.assertEqual([e[1:] for e in got['log'] if e[0] == 'key'][-2:], [[keysym, True], [keysym, False]])
                await self.f.resume()
                await self.publish()

    async def test_first_key_after_unseen_handback_is_confirmed_and_replayed(self):
        await self.take()
        await self.step('outside', target='details-drawer')
        await self.observe_password()
        await self.advance(3)
        await self.h.until(lambda: self.ctl.control.mode == 'agents')
        epoch = self.ctl.control.epoch
        # No events/status update was delivered during absence: the DOM still held old owner state.
        got = await self.step('key')
        self.assertEqual(self.ctl.control.mode, 'owner')
        self.assertEqual(self.ctl.control.epoch, epoch + 1)
        self.assertEqual([e[1:] for e in got['log'] if e[0] == 'key'], [[65, True], [65, False]])
        self.assertEqual(len([r for r in got['reports'] if r['event'] == 'input']), 1)

    async def test_fresh_agents_status_rejects_delayed_owner_responses(self):
        await self.take()
        old = await self.ui.status_doc()
        await self.step('outside', target='details-drawer')
        await self.observe_password()
        await self.advance(3)
        await self.h.until(lambda: self.ctl.control.mode == 'agents')
        got = await self.step('screen')
        self.assertIn('Agents have control', got['pill'])
        got = await self.step('status', value=old)
        self.assertIn('Agents have control', got['pill'])
        self.assertNotIn('warning', got['pillClass'])
        got = await self.step('reconnect')
        self.assertIn('Agents have control', got['pill'])
        self.assertEqual(self.ctl.control.mode, 'agents')
        # Same-epoch older samples also cannot restore a readiness state that has ended.
        await self.take()
        old = await self.ui.status_doc()
        held = asyncio.get_running_loop().create_future()
        self.ctl.control.before_owner_input(held)
        got = await self.publish()
        self.assertNotIn('warning', got['pillClass'])
        got = await self.step('status', value=old)
        self.assertNotIn('warning', got['pillClass'])
        held.set_result(0)
        await asyncio.sleep(0)
        await self.f.resume()
        restarted = await self.ui.status_doc()
        restarted['status_sample'] = 1  # A newer persisted epoch survives a reboot's monotonic-clock reset.
        got = await self.step('status', value=restarted)
        self.assertIn('Agents have control', got['pill'])
        got = await self.step('status', value=old)
        self.assertIn('Agents have control', got['pill'])


    async def test_bar_latch_and_typing_keep_screen_presence_with_or_without_button_focus(self):
        for nofocus in (False, True):
            for event in ('pointerdown', 'mousedown'):
                with self.subTest(nofocus=nofocus, event=event):
                    await self.take()
                    got = await self.step('button', target='kbd-toggle')
                    n, reports = len(got['log']), len(got['reports'])
                    got = await self.step('bar-mod', nofocus=nofocus, type=event)
                    self.assertEqual(got['focused'], 'kbd-input')
                    self.assertTrue(self.ctl.control.presence_state()['present'])
                    got = await self.step('proxy-type')
                    self.assertEqual([e[1:] for e in got['log'][n:] if e[0] == 'key'],
                                     [[65507, True], [99, True], [99, False], [65507, False]])
                    for ch in 'abc':
                        got = await self.step('proxy-type', ch=ch)
                        await self.advance(1)
                    self.assertTrue(all(r['focused'] for r in got['reports'][reports:]))
                    self.assertFalse(any(r['event'] == 'blur' for r in got['reports'][reports:]))
                    self.assertIsNone(self.ctl.control.absence)
                    self.assertEqual(self.ctl.control.mode, 'owner')
                    got = await self.step('bar-key', nofocus=nofocus, type=event)
                    self.assertEqual(got['focused'], 'kbd-input')
                    self.assertIsNone(self.ctl.control.absence)
                    await self.f.resume()
                    got = await self.publish()
                    epoch, n = self.ctl.control.epoch, len(got['log'])
                    got = await self.step('bar-mod')
                    got = await self.step('bar-key')
                    self.assertFalse(any(e[0] in ('key', 'dropped') for e in got['log'][n:]))
                    self.assertEqual((self.ctl.control.mode, self.ctl.control.epoch), ('agents', epoch))
                    self.assertFalse(any(r['event'] == 'input' for r in got['reports'][reports:]))

    async def test_focus_return_with_same_control_preserves_latched_and_held_keys(self):
        await self.take()
        await self.step('button', target='kbd-toggle')
        await self.step('bar-mod')
        got = await self.step('held-key')
        n = len(got['log'])
        await self.step('outside', target='details-drawer')
        got = await self.step('focus', target='kbd-input')
        self.assertFalse(any(e[0] == 'key' for e in got['log'][n:]), got['log'][n:])
        self.assertFalse(got['viewOnly'])
        got = await self.step('proxy-type')
        self.assertEqual([e[1:] for e in got['log'][n:] if e[0] == 'key'], [[99, True], [99, False], [65507, False]])

    async def latched_then_unseen_handback(self, hardware=False):
        await self.take()
        await self.step('button', target='kbd-toggle')
        got = await self.step('bar-mod')
        self.assertEqual([e[1:] for e in got['log'] if e[0] == 'key'], [[65507, True]])
        if hardware:
            got = await self.step('held-key')
        n = len(got['log'])
        await self.step('blur')
        await self.observe_password()
        await self.advance(4)
        await self.h.until(lambda: self.ctl.control.mode == 'agents')
        # No events/status reaches the frozen page. Its return refresh or ACK must retire the old keys.
        return n

    async def test_canceled_return_touch_releases_prior_latch_and_hardware_key_once(self):
        n = await self.latched_then_unseen_handback(hardware=True)
        epoch = self.ctl.control.epoch
        await self.step('return-touch-start')
        got = await self.step('drag-return-touch')
        self.assertEqual([e[1:] for e in got['log'][n:] if e[0] == 'key'], [[65507, False], [104, False]])
        self.assertFalse(any(e[0] == 'pointer' for e in got['log'][n:]))
        self.assertEqual((self.ctl.control.mode, self.ctl.control.epoch), ('agents', epoch))
        self.assertFalse(any(r['event'] == 'input' for r in got['reports']))
        got = await self.publish()
        self.assertEqual([e[1:] for e in got['log'][n:] if e[0] == 'key'], [[65507, False], [104, False]])

    async def test_canceled_return_touch_releases_old_keys_even_before_status_arrives(self):
        n = await self.latched_then_unseen_handback(hardware=True)
        epoch = self.ctl.control.epoch
        got = await self.step('return-touch-start', deferStatus=True)
        self.assertFalse(any(e[0] == 'key' for e in got['log'][n:]))
        got = await self.step('drag-return-touch')
        expected = [[65507, False], [104, False]]
        self.assertEqual([e[1:] for e in got['log'][n:] if e[0] == 'key'], expected)
        self.assertEqual((self.ctl.control.mode, self.ctl.control.epoch), ('agents', epoch))
        self.assertFalse(any(r['event'] == 'input' for r in got['reports']))
        got = await self.step('release-refresh')
        self.assertEqual([e[1:] for e in got['log'][n:] if e[0] == 'key'], expected)

    async def test_return_proxy_key_retires_old_keys_before_new_epoch_replay(self):
        n = await self.latched_then_unseen_handback(hardware=True)
        epoch = self.ctl.control.epoch
        got = await self.step('return-proxy-input', ch='w')
        self.assertEqual((self.ctl.control.mode, self.ctl.control.epoch), ('owner', epoch + 1))
        self.assertEqual([e[1:] for e in got['log'][n:] if e[0] == 'key'],
                         [[65507, False], [104, False], [119, True], [119, False]])
        self.assertEqual(len([r for r in got['reports'] if r['event'] == 'input']), 1)

    async def test_return_ack_retires_old_keys_before_replay_while_refresh_is_delayed(self):
        n = await self.latched_then_unseen_handback(hardware=True)
        epoch = self.ctl.control.epoch
        got = await self.step('return-proxy-input', ch='w', deferStatus=True)
        self.assertEqual((self.ctl.control.mode, self.ctl.control.epoch), ('owner', epoch + 1))
        expected = [[65507, False], [104, False], [119, True], [119, False]]
        self.assertEqual([e[1:] for e in got['log'][n:] if e[0] == 'key'], expected)
        got = await self.step('release-refresh')
        self.assertEqual([e[1:] for e in got['log'][n:] if e[0] == 'key'], expected)

    async def test_new_epoch_preserves_new_hardware_press_until_its_own_release(self):
        n = await self.latched_then_unseen_handback(hardware=True)
        epoch = self.ctl.control.epoch
        got = await self.step('return-hardware-key')
        self.assertEqual((self.ctl.control.mode, self.ctl.control.epoch), ('owner', epoch + 1))
        self.assertEqual([e[1:] for e in got['log'][n:] if e[0] == 'key'],
                         [[65507, False], [104, False], [104, True]])
        got = await self.step('release-hardware-key')
        self.assertEqual([e[1:] for e in got['log'][n:] if e[0] == 'key'],
                         [[65507, False], [104, False], [104, True], [104, False]])

    async def test_new_owner_status_retires_old_keys_even_without_losing_control(self):
        await self.take()
        await self.step('button', target='kbd-toggle')
        await self.step('bar-mod')
        got = await self.step('held-key')
        n = len(got['log'])
        epoch = self.ctl.control.epoch
        await self.f.stop_agents()
        got = await self.publish()
        self.assertEqual((self.ctl.control.mode, self.ctl.control.epoch), ('stopped', epoch + 1))
        self.assertFalse(got['viewOnly'])
        self.assertEqual([e[1:] for e in got['log'][n:] if e[0] == 'key'], [[65507, False], [104, False]])
        got = await self.step('proxy-type', ch='w')
        self.assertEqual([e[1:] for e in got['log'][n:] if e[0] == 'key'],
                         [[65507, False], [104, False], [119, True], [119, False]])

    async def test_same_epoch_return_confirmation_keeps_latch_until_proxy_key_replay(self):
        await self.take()
        epoch = self.ctl.control.epoch
        await self.step('button', target='kbd-toggle')
        got = await self.step('bar-mod')
        n = len(got['log'])
        await self.step('blur')
        got = await self.step('return-proxy-input')
        self.assertEqual((self.ctl.control.mode, self.ctl.control.epoch), ('owner', epoch))
        self.assertEqual([e[1:] for e in got['log'][n:] if e[0] == 'key'],
                         [[99, True], [99, False], [65507, False]])

    async def test_return_click_survives_same_epoch_events_push_before_pointerup(self):
        await self.take()
        epoch = self.ctl.control.epoch
        await self.step('outside', target='details-drawer')
        await self.observe_password()
        await self.advance(1)
        seq = self.ctl.control.events.seq
        got = await self.step('return-mouse-press')
        self.assertTrue(any(e.get('change') == 'presence' for e in self.ctl.control.events.items if e['seq'] > seq))
        self.assertFalse(any(e[0] == 'pointer' for e in got['log']))
        await self.publish()
        got = await self.step('return-mouse-release')
        self.assertEqual([e for e in got['log'] if e[0] == 'pointer'], [['pointer', 5, 5, 1], ['pointer', 5, 5, 0]])
        self.assertEqual(len([r for r in got['reports'] if r['event'] == 'input']), 1)
        self.assertEqual((self.ctl.control.mode, self.ctl.control.epoch), ('owner', epoch))
        self.assertIsNone(self.ctl.control.absence)

    async def stop_without_confirmation(self, keyboard):
        await self.take()
        epoch = self.ctl.control.epoch
        got = await self.step('stop-confirm', keyboard=keyboard)
        self.assertFalse(hasattr(self, 'confirmation'), 'Stop never calls window.confirm')
        self.assertEqual(got['focused'], 'canvas')
        self.assertEqual((self.ctl.control.mode, self.ctl.control.epoch), ('stopped', epoch + 1))
        self.assertFalse(any(e.get('change') == 'released' for e in self.ctl.control.events.items))
        self.assertFalse(any(e == ['api', 'POST', '/api/control/resume'] for e in got['log']))

    async def test_stop_click_refocuses_without_confirmation_with_native_button_focus(self):
        await self.stop_without_confirmation(keyboard=False)

    async def test_stop_click_refocuses_without_confirmation_with_tab_and_enter(self):
        await self.stop_without_confirmation(keyboard=True)

    async def test_hold_and_resume_click_handlers_refocus_before_post(self):
        await self.take()
        for target, mode in (('hold', 'owner'), ('hold', 'owner'), ('resume', 'agents')):
            await self.step('focus', target=target)
            got = await self.step('click-only', target=target)
            self.assertEqual(got['focused'], 'canvas')
            self.assertEqual(self.ctl.control.mode, mode)
            self.assertIsNone(self.ctl.control.absence)

    async def test_control_button_press_never_leaves_during_four_second_pause(self):
        await self.take()
        epoch = self.ctl.control.epoch
        for target in ('hold', 'resume', 'idle-cancel', 'stop'):
            got = await self.step('press', target=target)
            self.assertEqual(got['focused'], 'canvas')
            self.assertTrue(self.ctl.control.presence_state()['present'])
            self.assertIsNone(self.ctl.control.absence)
        await self.advance(4)  # an idle control press must preserve presence during the pause
        self.assertEqual((self.ctl.control.mode, self.ctl.control.epoch), ('owner', epoch))
        self.assertFalse(any(e.get('change') == 'released' for e in self.ctl.control.events.items))
        await self.step('click-only', target='stop')
        self.assertEqual((self.ctl.control.mode, self.ctl.control.epoch), ('stopped', epoch + 1))

    async def test_superseded_samples_still_forward_panel_events_and_waits(self):
        await self.take()
        old = await self.ui.status_doc()
        await self.publish()
        for kind in ('offer', 'engine', 'certificate', 'auth'):
            got = await self.step('status', value={**old, 'type': kind, 'waits': []})
            self.assertIn(['panel-event', kind], got['log'])
            self.assertEqual(got['log'][-2:], [['waits-rendered'], ['panel-event', kind]])
            self.assertIn('You have control', got['pill'])

    async def test_visible_return_refreshes_status_even_with_drawer_focus(self):
        await self.take()
        await self.step('outside', target='details-drawer')
        got = await self.step('hidden')
        n = len(got['log'])
        await self.observe_password()
        await self.advance(3)
        await self.h.until(lambda: self.ctl.control.mode == 'agents')
        got = await self.step('visible')
        self.assertEqual(got['focused'], 'details-drawer')
        self.assertIn(['api', 'GET', '/api/status'], got['log'][n:])
        self.assertIn('Agents have control', got['pill'])
        self.assertNotIn('warning', got['pillClass'])

    async def test_first_absence_notice_is_ordinary_while_immediate_check_waits(self):
        await self.take()
        gate, started = asyncio.Event(), asyncio.Event()
        original = self.ctl.engine.call
        async def call(method, *args, **kwargs):
            if method == 'page.typed_password':
                started.set()
                await gate.wait()
            return await original(method, *args, **kwargs)
        with patch.object(self.ctl.engine, 'call', call):
            await self.step('outside', target='details-drawer')
            await asyncio.wait_for(started.wait(), 1)  # no check_presence/ticker call needed
            got = await self.publish()
            self.assertEqual(got['release'], 'Releasing in 3 s (checking password)')
            self.assertFalse(self.ctl.control.presence_state()['password_grace'])
            await self.advance(4)
            self.assertEqual(self.ctl.control.mode, 'owner', 'unknown check keeps the conservative deadline')
            gate.set()
            await self.h.until(lambda: self.ctl.control.absence['password'] is False)
        await self.advance(0)
        self.ctl.check_presence()
        await self.h.until(lambda: self.ctl.control.mode == 'agents')

    def credential_fixture(self):
        from ce_browser_ctl.broker import Broker
        from test_browser_login import A, FakeVault, PAGES, Site
        self.site = Site(PAGES, {'T1': 'login', 'T2': 'home'})
        self.vault = FakeVault()
        self.account = self.vault.add('/web/example/demo/', [A], label='Demo')
        self.ctl.broker = Broker(self.vault.call)
        self.ctl.targets['T1']['url_origin'] = A
        original = self.ctl.engine.call
        async def call(method, params=None, **kwargs):
            if method in ('page.login_fields', 'page.fill_secret', 'page.typed_password'):
                return await self.site.handle(method, params or {})
            return await original(method, params, **kwargs)
        self.stack.enter_context(patch.object(self.ctl.engine, 'call', call))

    async def test_panel_look_then_fill_after_first_empty_check_has_bounded_grace_and_safe_resume(self):
        self.credential_fixture()
        await self.take()
        epoch = self.ctl.control.epoch
        await self.step('outside', target='fill-tab')
        await self.observe_password()
        episode = self.ctl.control.absence
        self.assertFalse(episode['password'])
        await self.step('panel-look', body={'tab': 'T1'})
        self.assertTrue(self.ctl.control.presence_state()['password_grace'])
        await self.advance(4)
        self.assertEqual(self.ctl.control.mode, 'owner')
        await self.step('panel-fill', body={'tab': 'T1', 'account_id': self.account['id'], 'epoch': epoch,
                                          'document': self.site.tabs['T1'].loader})
        self.assertEqual(self.ctl.control.presence_state()['release_in_s'], 116)
        await self.advance(115)
        self.assertEqual((self.ctl.control.mode, self.ctl.control.epoch), ('owner', epoch))
        self.assertTrue(self.site.tabs['T1'].values)
        self.assertFalse(self.site.cleared)
        await self.advance(1)
        await self.h.until(lambda: self.ctl.control.mode == 'agents')
        self.assertEqual(self.ctl.control.epoch, epoch + 1)
        self.assertFalse(self.site.cleared)
        self.assertTrue(self.site.tabs['T1'].values, 'the filled fields keep their values')
        self.assertTrue(any('xclip' in call[0][0] for call in self.h.desktop.calls))

    async def test_stale_empty_check_cannot_replace_panel_work_in_same_absence(self):
        self.credential_fixture()
        await self.take()
        gate, started, ended = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original = self.ctl.engine.call
        async def call(method, params=None, **kwargs):
            if method == 'page.typed_password' and not started.is_set():
                started.set()
                await gate.wait()
                ended.set()
                return {'typed': False}
            return await original(method, params, **kwargs)
        with patch.object(self.ctl.engine, 'call', call):
            await self.step('outside', target='fill-tab')
            await asyncio.wait_for(started.wait(), 1)
            episode = self.ctl.control.absence
            since = episode['since']
            old_check = episode.get('check')
            await self.step('panel-look', body={'tab': 'T1'})
            await self.h.until(lambda: episode['password'] is True)
            self.assertIsNot(episode.get('check'), old_check)
            gate.set()
            await asyncio.wait_for(ended.wait(), 1)
            await asyncio.sleep(0.01)
            self.assertTrue(episode['password'])
            self.assertEqual(episode['since'], since)
        await self.advance(4)
        self.assertEqual(self.ctl.control.mode, 'owner')

    async def test_fill_completing_mid_absence_rearms_first_empty_observation(self):
        self.credential_fixture()
        await self.take()
        epoch = self.ctl.control.epoch
        look = await self.f.fill_accounts('T1')
        await self.step('outside', target='fill-tab')
        await self.observe_password()
        episode = self.ctl.control.absence
        self.assertFalse(episode['password'])
        gate, started = asyncio.Event(), asyncio.Event()
        async def fill(params):
            if params['backend_node_id'] == 11:
                started.set()
                await gate.wait()
        self.site.hooks['page.fill_secret'] = fill
        task = asyncio.create_task(self.f.fill_login('T1', self.account['id'], epoch, look['document']))
        await asyncio.wait_for(started.wait(), 1)
        # A check already in flight before the fill became visible returns empty.
        episode['password'] = False
        old_check = episode.get('check')
        gate.set()
        await task
        self.assertIsNot(episode.get('check'), old_check)
        await self.observe_password()
        await self.advance(119)
        self.assertEqual(self.ctl.control.mode, 'owner')
        self.assertTrue(self.site.tabs['T1'].values)
        self.assertEqual(self.ctl.control.presence_state()['release_in_s'], 1)
        await self.advance(1)
        await self.h.until(lambda: self.ctl.control.mode == 'agents')
        self.assertFalse(self.site.cleared)
        self.assertTrue(self.site.tabs['T1'].values, 'the filled fields keep their values')


if __name__ == '__main__':
    unittest.main()
