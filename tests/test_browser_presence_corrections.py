"""PES #162 C1 regressions. Mocked clocks, engine and private transports only; no live browser/device."""
import asyncio
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

import support  # noqa: F401
from support import ROOT
from om_browser_ctl import tools
from om_browser_ctl.control import Control, Refused, VIEWER_SILENT
from test_browser_controller import Clock, payload
from test_browser_facade import Base
import test_browser_presence as BP
import test_browser_ui as U


COUNTS = {'viewers', 'visible', 'focused', 'present'}
SUMMARY = {'state', 'held', 'last_reason', 'release_reason', 'release_in_s', 'password_grace', 'idle_countdown'}


class ActivityCorrections(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.clock = Clock()
        self.ctl.control.clock = self.clock
        self.v = await self.f.viewer_open()
        await self.f.viewer_report(self.v, 'hello', True, True)

    async def test_activity_during_manual_resume_cannot_cancel_it(self):
        await self.f.takeover()
        filling = asyncio.get_running_loop().create_future()
        self.ctl.owner_fill.inflight.add(filling)
        filling.add_done_callback(self.ctl.owner_fill.inflight.discard)
        resume = asyncio.create_task(self.f.resume())
        await self.h.until(lambda: self.ctl.control.resuming is not None)
        token = self.ctl.control.resuming
        for event in ('activity', 'heartbeat', 'focus'):
            await self.f.viewer_report(self.v, event, True, True)
            self.assertIs(self.ctl.control.resuming, token)
        # Even a delayed first-input request must not silently override the explicit button.
        with self.assertRaises(Refused) as caught:
            await self.f.viewer_report(self.v, 'input', True, True)
        self.assertEqual(caught.exception.code, 'control_changed')
        filling.set_result({})
        self.assertEqual((await resume)['mode'], 'agents')

    async def test_stale_local_activity_after_manual_resume_never_retakes(self):
        await self.f.takeover()
        await self.f.resume()
        epoch = self.ctl.control.epoch
        mark = self.ctl.control.events.seq
        for _ in range(3):
            got = await self.f.viewer_report(self.v, 'activity', True, True)
            self.assertFalse(got['owner_has_control'])
        self.assertEqual((self.ctl.control.mode, self.ctl.control.epoch), ('agents', epoch))
        self.assertEqual(self.ctl.control.events.since(mark, ['control']), [])

    async def test_activity_refreshes_only_confirmed_owner_idle(self):
        c = self.ctl.control
        clock = self.clock
        await self.f.takeover()
        epoch = c.epoch
        clock.now += 12
        await self.f.viewer_report(self.v, 'activity', True, True)
        self.assertEqual(c.presence_state()['release_in_s'], 300)
        self.assertEqual(c.epoch, epoch)
        await self.f.resume()
        last = c.last_owner_input
        clock.now += 12
        await self.f.viewer_report(self.v, 'activity', True, True)
        self.assertEqual(c.last_owner_input, last)

    async def test_agent_status_and_events_never_expose_viewer_counts(self):
        c = self.ctl.control
        mark = c.events.seq
        for visible, focused in ((True, False), (False, False), (True, True)):
            await self.f.viewer_report(self.v, 'activity', visible, focused)
            owner = (await self.f.status())['control']['presence']
            self.assertEqual(owner['viewers'], 1)
            self.assertEqual(owner['focused'], int(visible and focused))
            for kind in ('orca_agent', 'coding_worker', 'hermes'):
                client = await self.h.client(kind)
                status = (await client.call({'v': 1, 'op': 'status'}))['status']
                self.assertEqual(set(status['control']['presence']), SUMMARY)
                agent = await self.h.agent(kind, tab=False, look=False)
                status = payload(await agent.tool('browser_status'))
                self.assertEqual(set(status['control']['presence']), SUMMARY)
        self.assertEqual(c.events.since(mark, ['control']), [], 'watching must be invisible to control waiters')
        await self.f.takeover()
        await self.f.viewer_report(self.v, 'blur', True, False)
        events = c.events.since(mark, ['control'])
        self.assertTrue(any(e.get('change') == 'presence' for e in events))
        self.assertTrue(all(not COUNTS.intersection(e) for e in events))
        # browser_wait passes the shared event contents straight through: its real consumer must be safe too.
        got = await tools.wait(self.ctl, {'events': ['control'], 'since': mark, 'timeout_s': 0})
        self.assertTrue(all(not COUNTS.intersection(e) for e in got['events']))
        self.assertEqual(set(self.ctl.status()['control']['presence']), SUMMARY)


class CountdownCorrections(unittest.IsolatedAsyncioTestCase):
    async def test_whole_graces_are_bounded_and_control_wait_sleeps_until_transition(self):
        for reason, seconds, password in (('closed', 10, False), ('hidden', 3, False),
                                          ('blurred', 3, False), ('closed', 120, True), ('idle', 300, False)):
            with self.subTest(reason=reason, password=password), tempfile.TemporaryDirectory() as d:
                clock = Clock()
                c = Control(pathlib.Path(d) / 'epoch.json', clock=clock)
                v = c.viewer_open()
                c.viewer_report(v, 'hello', True, True)
                c.takeover('owner_ui')
                if reason == 'closed':
                    c.viewer_close(v)
                elif reason != 'idle':
                    c.viewer_report(v, 'blur', reason != 'hidden', False)
                if c.absence:
                    c.absence['password'] = password
                c.tick()
                mark = c.events.seq
                ctl = type('Ctl', (), {'control': c})()
                waiter = asyncio.create_task(tools.wait(ctl, {'events': ['control'], 'since': mark, 'timeout_s': 60}))
                await asyncio.sleep(0)
                for second in range(1, seconds + 1):
                    clock.now += 1
                    if reason != 'closed':
                        c.viewer_report(v, 'heartbeat', reason != 'hidden', reason == 'idle')
                    c.tick()
                    await asyncio.sleep(0)
                    if reason == 'idle' and second == 270:
                        self.assertEqual(c.presence_state()['idle_countdown'], 30)
                        # One warning transition is useful. No one-second countdown may wake the next wait.
                        got = await asyncio.wait_for(waiter, 1)
                        self.assertEqual(len(got['events']), 1)
                        waiter = asyncio.create_task(tools.wait(ctl, {'events': ['control'], 'since': c.events.seq, 'timeout_s': 60}))
                        await asyncio.sleep(0)
                    else:
                        self.assertFalse(waiter.done(), 'a countdown tick woke browser_wait')
                self.assertEqual(c.release_due(), reason)
                changes = c.events.since(mark, ['control'])
                self.assertEqual(len(changes), int(reason == 'idle'))
                token = c.begin_resume(reason)
                c.resume('owner_presence', reason)
                c.end_resume(token)
                got = await asyncio.wait_for(waiter, 1)
                self.assertEqual(got['mode'], 'agents')
                self.assertTrue(any(e.get('reason') == reason for e in got['events']))
                self.assertLessEqual(len(c.events.since(mark, ['control'])), 4)
                print('C1 countdown:', reason, 'password=' + str(password), 'seconds=' + str(seconds),
                      'control_events_during=' + str(len(changes)),
                      'control_events_through_release=' + str(len(c.events.since(mark, ['control']))))

    def test_terminal_takeover_uses_presence_grace_and_stop_is_sticky(self):
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            c = Control(pathlib.Path(d) / 'epoch.json', clock=clock)
            c.takeover('owner pid 1234')
            c.absence['password'] = False
            clock.now += 10
            self.assertEqual(c.release_due(), 'closed')
            c.stop_agents('owner pid 1234')
            clock.now += 1000
            self.assertIsNone(c.release_due())
            self.assertEqual(c.mode, 'stopped')
        doc = (ROOT / 'docs/browser/BROWSER.md').read_text()
        owner_row = next(line for line in doc.splitlines() if line.startswith('| owner |'))
        self.assertIn('without a viewer', owner_row)
        self.assertIn('sticky pause', owner_row)
        self.assertNotIn("input until `control.resume`", doc)


class ExpiredTransportCorrections(BP.PresenceSocketCase):
    async def test_tick_expiry_policy_closes_transport_and_new_authenticated_handle_recovers(self):
        cookie, _ = await self.session()
        _, ws = await self.websocket('/ws/presence', cookie=cookie)
        await ws.send(json.dumps({'seq': 1, 'event': 'hello', 'visible': True, 'focused': True}))
        self.assertTrue(json.loads(await ws.recv())['ok'])
        old = next(iter(self.control.viewers))
        self.control.viewers[old]['seen'] -= VIEWER_SILENT
        self.control.tick()  # The real race: Control expired it before ws_presence's recv timeout fired.
        self.assertEqual(self.control.viewers, {})
        await ws.send(json.dumps({'seq': 2, 'event': 'heartbeat', 'visible': True, 'focused': True}))
        self.assertEqual(json.loads(await ws.recv()), {'seq': 2, 'ok': False, 'code': 'viewer_expired'})
        self.assertIsNone(await asyncio.wait_for(ws.recv(), 1))
        self.assertEqual(ws.state.close_code, 1008)
        self.assertEqual((await self.websocket('/ws/presence', cookie=''))[0], 403)
        self.assertEqual((await self.websocket('/ws/presence', cookie=cookie, origin='https://elsewhere.test'))[0], 403)
        _, fresh = await self.websocket('/ws/presence', cookie=cookie)
        await fresh.send(json.dumps({'seq': 1, 'event': 'hello', 'visible': True, 'focused': True}))
        self.assertTrue(json.loads(await fresh.recv())['ok'])
        self.assertNotIn(old, self.control.viewers)
        self.assertEqual(self.control.presence_state()['focused'], 1)


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class ViewerCorrections(unittest.TestCase):
    def run_viewer(self, script, *args, source=None, real_gestures=False):
        prefix = U.VIEWER_STUBS['run.mjs'].split("await import('./static/viewer.js');")[0]
        # Import the production viewer AND both production presence classes. Only DOM/noVNC/the wire are
        # fixtures, and the timeout below fires startPresence's actual 10-second rejection callback.
        transport = r"""
globalThis.__timers = new Map(); let timer = 0;
globalThis.setTimeout = (fn, ms) => { __timers.set(++timer, { fn, ms }); return timer; };
globalThis.clearTimeout = id => __timers.delete(id);
globalThis.__intervals = new Map();
globalThis.setInterval = (fn, ms) => { __intervals.set(++timer, { fn, ms }); return timer; };
globalThis.clearInterval = id => __intervals.delete(id);
globalThis.__sockets = [];
globalThis.WebSocket = class {
  constructor() { this.readyState = 0; this.listeners = {}; __sockets.push(this);
    queueMicrotask(() => { this.readyState = 1; this.listeners.open(); }); }
  addEventListener(kind, fn) { this.listeners[kind] = fn; }
  send(raw) { const doc = JSON.parse(raw); __note(['report', doc]);
    if (doc.event === 'activity') __note(['activity', doc.event]);
    if (doc.event === 'input' || doc.event === 'input_confirmed') {
      __note(['take-request']);
      const [timerId, timeout] = [...__timers].find(([, t]) => t.ms === 10000);
      globalThis.__resolve = answer => this.listeners.message({ data: JSON.stringify({ seq: doc.seq, ok: true, ...answer }) });
      globalThis.__reject = error => {
        if (error.message === 'takeover timed out') {
          __timers.delete(timerId); timeout.fn();
        } else this.listeners.message({ data: JSON.stringify({ seq: doc.seq, ok: false, code: error.message }) });
      };
    }
  }
  close() { this.readyState = 3; this.listeners.close(); }
};
"""
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            modules = dict(U.VIEWER_STUBS, **{'run.mjs': prefix + transport + script,
                    'static/presence.js': "export * from './presence-real.js';"})
            modules['static/common.js'] = modules['static/common.js'].replace('api(method, path)', 'api(method, path, body)')\
                .replace('__api(method, path)', '__api(method, path, body)')
            for rel, content in modules.items():
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text(content)
            (root / 'static/viewer.js').write_text((ROOT / 'kit/browser/ui/static/viewer.js').read_text())
            if source is not None:
                for name in ('viewer.js', 'presence.js'):
                    dest = 'presence-real.js' if name == 'presence.js' else name
                    (root / 'static' / dest).write_text((source / 'static' / name).read_text())
            if real_gestures:
                shutil.copytree(ROOT / 'kit/browser/ui/vendor/novnc', root / 'production-novnc')
                (root / 'novnc/core/util/events.js').write_text(
                    "export { releaseCapture } from '../../../production-novnc/core/util/events.js';\n"
                )
                for name in ('core/rfb.js', 'core/input/gesturehandler.js'):
                    shutil.copyfile(source / 'vendor/novnc' / name, root / 'production-novnc' / name)
            result = subprocess.run(['node', str(root / 'run.mjs'), *args], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr[-3500:])
        return result.stdout

    def test_wheel_watches_and_owned_hover_reports_activity_only(self):
        self.run_viewer(r"""
import assert from 'node:assert/strict';
document.visibilityState = 'visible'; document.hasFocus = () => true;
await import('./static/viewer.js');
const r = __rfb; r._listeners.connect();
__events({ owner_has_control: false, status: { control: { mode: 'agents', epoch: 1 } } });
listeners.get('screen:wheel')({ isTrusted: true });
listeners.get('screen:pointermove')({ isTrusted: true });
await new Promise(r => setImmediate(r));
assert.equal(__log.filter(e => e[0] === 'take-request').length, 0);
assert.equal(r.viewOnly, true);
__events({ owner_has_control: true, status: { control: { mode: 'owner', epoch: 2 } } });
listeners.get('screen:pointermove')({ isTrusted: true });
assert.deepEqual(__log.filter(e => e[0] === 'activity'), [['activity', 'activity']]);
process.exit(0);
""")

    def test_local_countdown_tracks_full_graces_without_reports_or_events(self):
        self.run_viewer(r"""
import assert from 'node:assert/strict';
let now = 0;
globalThis.performance = { now: () => now };
document.visibilityState = 'visible'; document.hasFocus = () => true;
const created = [], element = __element;
globalThis.__element = name => { const node = element(name); created.push(node); return node; };
await import('./static/viewer.js');
__rfb._listeners.connect();
const tick = [...__intervals.values()].find(t => t.ms === 1000).fn;
for (const [reason, duration, password] of [['closed', 10, false], ['hidden', 3, false],
    ['blurred', 3, false], ['closed', 120, true], ['idle', 30, false]]) {
  const start = now;
  __events({ owner_has_control: true, status: { control: { mode: 'owner', epoch: 2,
    presence: { state: 'owner_presence', release_reason: reason, release_in_s: duration,
      password_grace: password, idle_countdown: reason === 'idle' ? duration : null } } } });
  const detail = created.findLast(n => n.textContent.startsWith(reason + ' in '));
  assert.ok(detail);
  const reports = __log.filter(e => e[0] === 'report').length;
  for (let second = 0; second <= duration; second++) {
    now = start + second * 1000; tick();
    assert.equal(detail.textContent, reason + ' in ' + (duration-second) + 's' + (password ? ' (password grace)' : ''));
    assert.equal(byId('idle-notice').hidden, reason !== 'idle');
    if (reason === 'idle') assert.equal(byId('idle-countdown').textContent, 'No viewport input: agents resume in ' + (duration-second) + 's.');
  }
  assert.equal(__log.filter(e => e[0] === 'report').length, reports, 'UI countdown never reports to the controller');
}
// A fresh transition cancels the warning instead of letting the old local timer keep displaying it.
__events({ owner_has_control: true, status: { control: { mode: 'owner', epoch: 2,
  presence: { state: 'owner_presence', release_reason: 'idle', release_in_s: 300, idle_countdown: null } } } });
tick(); assert.equal(byId('idle-notice').hidden, true);
process.exit(0);
""")

    def test_policy_close_rejects_pending_gesture_and_reconnects_presence(self):
        self.run_viewer(r"""
import assert from 'node:assert/strict';
document.visibilityState = 'visible'; document.hasFocus = () => true;
await import('./static/viewer.js');
const turn = () => new Promise(r => setImmediate(r));
__rfb._listeners.connect();
__events({ owner_has_control: false, status: { control: { mode: 'agents', epoch: 1 } } });
listeners.get('screen:keydown')({ isTrusted: true });
__rfb.sendKey(65, 'KeyA', true); await turn();
const old = __sockets.at(-1);
// ws_presence sends this refusal and policy close after Control.tick removed the handle.
__reject(new Error('viewer_expired')); old.close(); await turn();
assert.equal(byId('kbd-toggle').disabled, true);
assert.equal(__rfb.viewOnly, true);
const [id, retry] = [...__timers].find(([, t]) => t.ms === 1000); __timers.delete(id); retry.fn(); await turn();
assert.notEqual(__sockets.at(-1), old);
assert.equal(__log.filter(e => e[0] === 'report').at(-1)[1].event, 'hello');
listeners.get('screen:keydown')({ isTrusted: true });
__rfb.sendKey(66, 'KeyB', true); __rfb.sendKey(66, 'KeyB', false); await turn();
assert.equal(__log.filter(e => e[0] === 'key').length, 0);
__resolve({ owner_has_control: true, epoch: 2 }); await turn();
assert.deepEqual(__log.filter(e => e[0] === 'key').map(e => e.slice(1)), [[66, true], [66, false]]);
process.exit(0);
""")

    def test_stale_ack_siblings_reconcile_ui_and_real_first_input_mode(self):
        script = r"""
import assert from 'node:assert/strict';
let focused = true;
document.visibilityState = 'visible'; document.hasFocus = () => focused;
const listen = (key, fn) => { const old = listeners.get(key); listeners.set(key, old ? e => { old(e); fn(e); } : fn); };
document.addEventListener = (kind, fn) => listen('document:' + kind, fn);
window.addEventListener = (kind, fn) => listen('window:' + kind, fn);
await import('./static/viewer.js');
const turn = () => new Promise(r => setImmediate(r));
const [mode, answer, lifecycle] = process.argv.slice(2), has = mode !== 'agents';
let r = __rfb; r._listeners.connect();
__events({ owner_has_control: false, status: { control: { mode: 'agents', epoch: 1 } } });
listeners.get('screen:keydown')({ isTrusted: true });
r._keyboard.press('KeyA', 65);
await turn();
assert.equal(__log.filter(e => e[0] === 'key').length, 0, 'no unconfirmed input');
const finish = __resolve, fail = __reject;
__events({ owner_has_control: has, status: { control: { mode: mode === 'held' ? 'owner' : mode, epoch: 3,
  presence: { held: mode === 'held' } } } });
if (lifecycle === 'focus') { focused = false; listeners.get('window:blur')(); }
if (lifecycle === 'visibility') { document.visibilityState = 'hidden'; listeners.get('document:visibilitychange')(); }
if (lifecycle === 'pagehide') listeners.get('window:pagehide')();
if (lifecycle === 'presence') __sockets.at(-1).close();
if (lifecycle === 'rfb') r._listeners.disconnect({ detail: { clean: true } });
if (lifecycle === 'overflow') for (let i = 0; i < 520; i++) r.sendKey(65, 'KeyA', true);
if (answer === 'success') finish({ owner_has_control: true, epoch: 2 });
else fail(new Error(answer === 'timeout' ? 'takeover timed out' : 'control_changed'));
await turn();
const lost = ['presence', 'rfb', 'pagehide'].includes(lifecycle);
// One predicate for every sibling: confirmed authority and active viewer agree with controls and noVNC.
function consistent(expected, connected = true) {
  assert.equal(byId('kbd-toggle').disabled, !expected, 'owner UI');
  if (connected) assert.equal(r.viewOnly, !expected, 'noVNC mode');
}
// Blur/hidden discard the old gesture while retaining confirmed authority. Lost connections enter a
// visible retry state; the next real gesture must be confirmed again, including under sticky Stop/Hold.
consistent(has && !lost, lifecycle !== 'rfb');
assert.equal(__log.filter(e => e[0] === 'key').length, 0, 'stale queue and its releases were discarded');
if (lifecycle === 'focus') { focused = true; listeners.get('window:focus')(); }
if (lifecycle === 'visibility') { document.visibilityState = 'visible'; listeners.get('document:visibilitychange')(); }
if (lifecycle === 'pagehide') listeners.get('window:pageshow')();
if (lifecycle === 'presence') {
  const [id, retry] = [...__timers].find(([, t]) => t.ms === 1000); __timers.delete(id); retry.fn();
}
if (lifecycle === 'rfb') { listeners.get('reconnect:click')(); r = __rfb; r._listeners.connect(); }
await turn();
consistent(has && !lost);
listeners.get('screen:keydown')({ isTrusted: true });
r.sendKey(66, 'KeyB', true); r.sendKey(66, 'KeyB', false);
await turn();
if (!has || lost) {
  assert.equal(__log.filter(e => e[0] === 'key').length, 0);
  __resolve({ owner_has_control: true, epoch: has ? 3 : 4 }); await turn();
}
assert.deepEqual(__log.filter(e => e[0] === 'key').map(e => e.slice(1)), [[66, true], [66, false]], 'next confirmed input works');
assert.equal(__log.filter(e => e[0] === 'take-request').length, has && !lost ? 1 : 2);
assert.equal(__log.filter(e => e[0] === 'api' && !(e[1] === 'GET' && ['/api/status', '/api/auth/waits'].includes(e[2]))).length, 0, 'no automatic Resume or Unpin');
process.exit(0);
"""
        for mode in ('owner', 'stopped', 'agents', 'held'):
            for answer in ('success', 'refusal', 'timeout'):
                for lifecycle in ('none', 'focus', 'visibility', 'pagehide', 'presence', 'rfb', 'overflow'):
                    with self.subTest(mode=mode, answer=answer, lifecycle=lifecycle):
                        self.run_viewer(script, mode, answer, lifecycle)


# The real noVNC module graph is imported with DOM stubs; only construction and the wire use the
# existing RFB fixture. Gesture recognition, tap/drag/cancel translation and canvas focus are production.
TOUCH_SETUP = r"""
import assert from 'node:assert/strict';
const listen = (key, fn) => { const old = listeners.get(key);
  listeners.set(key, old ? e => { old(e); if (!e?.stopped) fn(e); } : fn); };
// Capture and bubble are distinct: events.js installs its real proxy in the bubble phase.
const windowBubble = new Map();
window.addEventListener = (kind, fn, options) => {
  if (['mousemove', 'mouseup'].includes(kind) && !options?.capture && options !== true) {
    if (!windowBubble.has(kind)) windowBubble.set(kind, new Set());
    windowBubble.get(kind).add(fn);
  } else listen('window:' + kind, fn);
};
window.removeEventListener = (kind, fn) => windowBubble.get(kind)?.delete(fn);
window.getComputedStyle = () => ({ cursor: 'default' });
document.addEventListener = (kind, fn) => listen('document:' + kind, fn);
document.documentElement = {};
document.body = { id: 'BODY', appendChild(node) { elements.set(node.id, node); } };
const getElement = document.getElementById;
document.getElementById = id => id === 'noVNC_mouse_capture_elem' ? elements.get(id) || null : getElement(id);
document.createElement = () => ({ style: {}, handlers: new Map(), appendChild() {},
  addEventListener(type, fn) { this.handlers.set(type, fn); } });
globalThis.MutationObserver = class { observe() {} disconnect() {} };
Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { maxTouchPoints: 5, platform: 'Linux' } });
let focused = process.argv[3] !== 'focus_after_capture';
let focusWorks = true, now = 2000;
Date.now = () => now;
document.visibilityState = 'visible'; document.hasFocus = () => focused;
const { default: ProductionRFB } = await import('./production-novnc/core/rfb.js');
const { default: GestureHandler } = await import('./production-novnc/core/input/gesturehandler.js');
const { default: StubRFB } = await import('./novnc/core/rfb.js');
await import('./static/viewer.js');
Object.setPrototypeOf(StubRFB.prototype, ProductionRFB.prototype);
const turn = () => new Promise(r => setImmediate(r));
let r = __rfb;
r._listeners.connect();
__events({ owner_has_control: false, status: { control: { mode: 'agents', epoch: 1 } } });
const targetHandlers = new Map();
const canvas = { parentNode: byId('screen'), focus() { if (focusWorks) { focused = true; __focus(canvas); listeners.get('window:focus')?.({}); } },
  getBoundingClientRect: () => ({ left: 0, top: 0, right: 500, bottom: 500, width: 500, height: 500 }),
  addEventListener: (type, fn) => targetHandlers.set(type, fn), removeEventListener() {},
  dispatchEvent(e) {
    if (e.type.startsWith('gesture')) r._handleGesture(e);
    else dispatch(e, canvas); // events.js creates and dispatches the actual untrusted clone
    return !e.defaultPrevented;
  } };
r._canvas = canvas; r._cursor = { move() {} };
r._mouseMoveTimer = null; r._mouseLastMoveTime = -Infinity; r._mouseButtonMask = 0;
r._mousePos = { x: 10, y: 20 }; r._gestureLastTapTime = null;
const gestures = new GestureHandler(); gestures.attach(canvas);
class MouseEvent {
  constructor(type, init = {}) { Object.assign(this, init, { type, isTrusted: false, stopped: false,
    propagationStopped: false, defaultPrevented: false }); }
  stopPropagation() { this.propagationStopped = true; }
  stopImmediatePropagation() { this.stopped = this.propagationStopped = true; }
  preventDefault() { this.defaultPrevented = true; }
}
const ev = (type, extra = {}) => Object.assign(new MouseEvent(type, { button: 0,
  buttons: type === 'mousedown' ? 1 : 0, clientX: 10, clientY: 20, timeStamp: now,
  touches: [], changedTouches: [], ...extra }), { isTrusted: extra.isTrusted !== false });
const finger = (id = 1, x = 10, y = 20) => ({ identifier: id, clientX: x, clientY: y });
const captureTrace = [];
function dispatch(e, target) {
  e.target = target;
  captureTrace.push([e.type, e.isTrusted, target.id || 'canvas']);
  listeners.get('window:' + e.type)?.(e);
  if (e.stopped) return;
  listeners.get('document:' + e.type)?.(e);
  if (e.stopped) return;
  if (target === canvas) {
    listeners.get('screen:' + e.type)?.(e);
    if (e.stopped) return;
    targetHandlers.get(e.type)?.(e);
    if (e.type === 'touchstart' || e.type === 'mousedown') r.focus({ preventScroll: true });
    if (['mousedown', 'mouseup', 'mousemove', 'click', 'contextmenu'].includes(e.type)) r._handleMouse(e);
  } else target.handlers?.get(e.type)?.(e);
  if (!e.propagationStopped) for (const fn of windowBubble.get(e.type) || []) fn(e);
}
function fire(type, extra = {}) {
  const overlay = document.getElementById('noVNC_mouse_capture_elem');
  // Hit testing after real RFB._handleMouse -> real setCapture(): original release on the
  // overlay, untrusted proxy clone on canvas, subsequent click on BODY (Chromium trace).
  const captured = overlay && overlay.style.display !== 'none' &&
    (['mousedown', 'mouseup', 'mousemove'].includes(type) ||
      (['pointerdown', 'pointerup', 'pointercancel'].includes(type) && extra.pointerType !== 'touch'));
  const target = extra.target || (captured ? overlay : type === 'click' ? document.body : canvas);
  dispatch(ev(type, extra), target);
}
const touch = (type, touches, changed = [finger()]) => fire(type, { touches, changedTouches: changed });
const requests = () => __log.filter(e => e[0] === 'take-request').length;
const output = () => __log.filter(e => ['pointer', 'key'].includes(e[0]));
const presses = () => { let mask = 0; return output().filter(e => {
  if (e[0] !== 'pointer') return false;
  const before = mask; mask = e.at(-1); return mask !== 0 && before === 0;
}); };
const releases = () => output().filter(e => e[0] === 'pointer' && e.at(-1) === 0);
const ack = async () => { __resolve({ owner_has_control: true, epoch: 2 }); await turn(); };
await turn();
"""


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class TouchCorrections(unittest.TestCase):
    def run_case(self, script, *args):
        # Also runs unchanged against retained/copied source to prove the regression's red side.
        source = pathlib.Path(os.environ.get('OM_BROWSER_TOUCH_SOURCE', ROOT / 'kit/browser/ui'))
        return ViewerCorrections.run_viewer(self, TOUCH_SETUP + script, *args, source=source, real_gestures=True)

    def test_active_agent_overlay_drops_click_tap_key_enter_and_escape_at_the_desktop(self):
        """PoD#1: production capture/gesture/presence; only the controller status/API answers are stubbed."""
        script = r"""
const which = process.argv[2];
const who = 'Coordinator · Browser viewer (os #192)';
const active = { control: { mode: 'agents', epoch: 1,
  activity: { who, what: 'opening the order list', since: '2026-10-19T17:00:00Z' } } };
byId('takeover-overlay').hidden = true;
__events({ owner_has_control: false, status: active });
// Translation is a desktop sink, just like noVNC's key handler; capture must stop it from running.
targetHandlers.set('keydown', e => r._keyboard.press(e.code || 'KeyA', e.key === 'Enter' ? 65293 : 65));
targetHandlers.set('keyup', () => r._keyboard._allKeysUp());
const calls = [];
globalThis.__api = async (method, path, body) => {
  if (path === '/api/control/takeover') {
    calls.push(body);
    return { owner_has_control: true, status: { control: { mode: 'owner', epoch: 2 } } };
  }
  return path === '/api/auth/waits' ? { waits: [] } : { owner_has_control: false, status: active };
};
if (which === 'click') {
  fire('pointerdown', { pointerType: 'mouse' }); fire('mousedown');
  fire('pointerup', { pointerType: 'mouse' }); fire('mouseup'); fire('click', { target: canvas });
} else if (which === 'tap') {
  fire('pointerdown', { pointerType: 'touch' }); touch('touchstart', [finger()]);
  fire('pointerup', { pointerType: 'touch' }); touch('touchend', []);
} else { fire('keydown', { key: 'a', code: 'KeyA' }); fire('keyup', { key: 'a', code: 'KeyA' }); }
await turn();
assert.equal(byId('takeover-overlay').hidden, false);
assert.equal(requests(), 0, 'no FirstInput attempt while the page knows an agent is active');
assert.ok(byId('takeover-message').textContent.includes(who + ' is using the browser: opening the order list'));
assert.deepEqual(output(), [], 'opening gesture sends zero desktop events');
if (which === 'enter') {
  fire('keydown', { key: 'Enter', code: 'Enter' }); await turn();
  assert.equal(byId('takeover-overlay').hidden, true);
  const up = ev('keyup', { key: 'Enter', code: 'Enter' });
  dispatch(up, canvas);
  // Pin M8 directly: noVNC ignores unmatched key-up, so zero desktop bytes alone
  // cannot prove that capture swallowed Enter's release after the prompt closed.
  assert.equal(up.stopped, true, 'overlay Enter key-up stops before any desktop listener');
  assert.equal(up.defaultPrevented, true);
  assert.deepEqual(calls, [{ confirm: true }]);
} else if (which === 'escape') {
  fire('keydown', { key: 'Escape', code: 'Escape' }); fire('keyup', { key: 'Escape', code: 'Escape' });
  assert.equal(byId('takeover-overlay').hidden, true); assert.deepEqual(calls, []);
} else {
  // While it stays open, unrelated typing, touch movement, wheel and pointers are all swallowed too.
  fire('keydown', { key: 'x', code: 'KeyX' }); fire('keyup', { key: 'x', code: 'KeyX' });
  fire('wheel'); fire('pointermove');
  listeners.get('takeover-cancel:click')();
  assert.equal(byId('takeover-overlay').hidden, true);
}
assert.deepEqual(output(), [], which + ': fake desktop receives zero input, including both Enter edges');
console.log('PASS overlay zero input ' + which); process.exit(0);
"""
        for which in ('click', 'tap', 'key', 'enter', 'escape'):
            with self.subTest(gesture=which):
                self.run_case(script, which)

    def test_watch_only_cancel_and_confirmed_ten_minute_first_input(self):
        """PoD#1: takeover API and input_confirmed ACK are stubbed for controller integration."""
        script = r"""
const active = epoch => ({ owner_has_control: false, status: { control: { mode: 'agents', epoch,
  activity: { who: 'Analyst · Login review (os #192)', what: 'checking a sign-in', since: '2026-10-19T17:00:00Z' } } } });
let state = active(1), epoch = 1;
globalThis.__api = async (method, path, body) => {
  if (path === '/api/control/takeover') { assert.deepEqual(body, { confirm: true });
    state = { owner_has_control: true, status: { control: { mode: 'owner', epoch: ++epoch } } }; }
  return path === '/api/auth/waits' ? { waits: [] } : state;
};
__events(state);
targetHandlers.set('keydown', e => r._keyboard.press(e.code, 65));
targetHandlers.set('keyup', () => r._keyboard._allKeysUp());
const key = () => { fire('keydown', { key: 'a', code: 'KeyA' }); fire('keyup', { key: 'a', code: 'KeyA' }); };
key(); listeners.get('takeover-cancel:click')();
assert.deepEqual(output(), []); key(); assert.equal(byId('takeover-overlay').hidden, false, 'Cancel asks again');
listeners.get('takeover-watch:click')();
assert.equal(byId('control-state-label').textContent, 'Watching');
key(); touch('touchstart', [finger()]); touch('touchend', []); fire('mousedown'); fire('mouseup'); fire('click', { target: canvas });
await turn(); assert.equal(requests(), 0); assert.deepEqual(output(), []);
listeners.get('takeover:click')(); await turn();
assert.equal(byId('takeover-overlay').hidden, true); assert.equal(r.viewOnly, false);
assert.deepEqual(output(), [], 'Watch only Take over never replays the blocked gestures');
state = active(++epoch); __events(state); now += 1000; key();
byId('takeover-remember').checked = true;
listeners.get('takeover-confirm:click')(); await turn(); assert.deepEqual(output(), []);
state = active(++epoch); __events(state); now += 1000; key(); await turn();
assert.equal(byId('takeover-overlay').hidden, true);
assert.equal(__log.filter(e => e[0] === 'report').at(-1)[1].event, 'input_confirmed');
assert.deepEqual(output(), [], 'confirmed preference still waits for its ACK');
__resolve({ owner_has_control: true, epoch: ++epoch }); await turn();
assert.deepEqual(output().map(e => e.slice(1)), [[65, true], [65, false]], 'lossless first-input replay');
state = active(++epoch); __events(state); now += 10 * 60 * 1000 + 1;
const before = output().length; key(); await turn();
assert.equal(byId('takeover-overlay').hidden, false);
assert.equal(output().length, before, 'expired preference drops the new gesture');
console.log('PASS Watch only / Cancel / ten minute confirmed input'); process.exit(0);
"""
        self.run_case(script)

    def test_stale_free_status_agent_active_refusal_discards_the_reserved_translation(self):
        """PoD#1: stub only the new controller agent_active refusal; coordinator wires the real gate."""
        self.run_case(r"""
targetHandlers.set('keydown', e => r._keyboard.press(e.code, 65));
targetHandlers.set('keyup', () => r._keyboard._allKeysUp());
fire('keydown', { key: 'a', code: 'KeyA' }); fire('keyup', { key: 'a', code: 'KeyA' }); await turn();
assert.equal(requests(), 1); assert.deepEqual(output(), []);
__reject(new Error('agent_active')); await turn();
assert.equal(byId('takeover-overlay').hidden, false); assert.deepEqual(output(), []);
fire('keydown', { key: 'Enter', code: 'Enter' }); fire('keyup', { key: 'Enter', code: 'Enter' }); await turn();
assert.deepEqual(output(), [], 'the refused reservation and Enter never reach the desktop');
console.log('PASS authoritative refusal / zero input'); process.exit(0);
""")

    def test_real_capture_overlay_completion_and_repeated_click_key(self):
        script = r"""
const kind = process.argv[2];
const click = () => {
  if (kind === 'pointer') fire('pointerdown', { pointerType: 'mouse', pointerId: 7 });
  fire('mousedown');
  assert.equal(document.captureElement, canvas, 'actual setCapture owns canvas');
  assert.equal(document.getElementById('noVNC_mouse_capture_elem').style.zIndex, 10000);
  if (kind === 'pointer') fire('pointerup', { pointerType: 'mouse', pointerId: 7 });
  fire('mouseup'); fire('click');
  assert.equal(document.captureElement, null, 'actual capture proxy releases');
};
click(); await turn();
assert.equal(requests(), 1); assert.equal(output().length, 0);
assert.ok(captureTrace.some(([type, trusted, target]) => type === 'mouseup' && trusted && target === 'noVNC_mouse_capture_elem'));
assert.ok(captureTrace.some(([type, trusted, target]) => type === 'mouseup' && !trusted && target === 'canvas'));
assert.ok(captureTrace.some(([type, trusted, target]) => type === 'click' && trusted && target === 'BODY'));
await ack();
assert.equal(presses().length, 1); assert.equal(releases().length, 1, 'one replayed click after ACK');
for (let i = 0; i < 2; i++) {
  now += 100; click(); fire('keydown'); r._keyboard.press('KeyA', 65); r._keyboard._allKeysUp();
}
await turn(); assert.equal(requests(), 1); assert.equal(presses().length, 3);
assert.deepEqual(output().filter(e => e[0] === 'key').map(e => e.at(-1)), [true, false, true, false]);
console.log('PASS real capture / trusted overlay / untrusted clone / repeated input'); process.exit(0);
"""
        for kind in ('pointer', 'fallback_mouse'):
            with self.subTest(kind=kind):
                self.run_case(script, kind)

    def test_sidebar_first_gesture_survives_authoritative_refresh_before_ack(self):
        script = r"""
const kind = process.argv[2], currentOwner = process.argv[4] === 'owner';
byId('sidebar').focus();
assert.equal(document.activeElement, byId('sidebar'));
assert.equal(document.hasFocus(), true, 'the document is already focused; its screen is not');
const inputMode = Object.getOwnPropertyDescriptor(StubRFB.prototype, 'viewOnly');
Object.defineProperty(r, 'viewOnly', { get() { return inputMode.get.call(this); }, set(value) {
  if (!value) assert.equal(document.activeElement, canvas, 'focus must precede noVNC translation admission');
  inputMode.set.call(this, value);
} });
let refreshed;
globalThis.__api = (method, path) => {
  assert.equal(method, 'GET', 'passive return never posts Take control or Resume');
  if (path === '/api/status') return new Promise(resolve => { refreshed = resolve; });
  return Promise.resolve({ waits: [] });
};
if (kind === 'key') { fire('keydown'); r._keyboard.press('KeyA', 65); r._keyboard._allKeysUp(); }
else if (kind === 'touch') touch('touchstart', [finger()]);
else { fire('pointerdown', { pointerType: 'mouse', pointerId: 7 }); fire('mousedown'); }
assert.equal(document.activeElement, canvas, 'screen focus precedes valid/translation/request');
await turn(); assert.equal(typeof refreshed, 'function');
refreshed({ owner_has_control: currentOwner, status_sample: 10,
  status: { control: { mode: currentOwner ? 'owner' : 'agents', epoch: currentOwner ? 1 : 2 } } });
await turn(); assert.equal(output().length, 0, 'refresh cannot replay the pending first gesture');
if (kind === 'touch') touch('touchend', []);
else if (kind === 'mouse') {
  fire('pointerup', { pointerType: 'mouse', pointerId: 7 }); fire('mouseup');
  assert.ok(captureTrace.some(([type, trusted, target]) => type === 'mouseup' && trusted && target === 'noVNC_mouse_capture_elem'));
}
await turn(); assert.equal(requests(), 1); assert.equal(output().length, 0);
__resolve({ owner_has_control: true, epoch: currentOwner ? 2 : 3 }); await turn();
if (kind === 'key') assert.deepEqual(output().map(e => e.at(-1)), [true, false]);
else assert.equal(presses().length, 1);
assert.equal(r.viewOnly, false); assert.equal(requests(), 1);
console.log('PASS sidebar focus / authoritative refresh / same gesture ACK replay'); process.exit(0);
"""
        for kind in ('mouse', 'touch', 'key'):
            for current in ('agents', 'owner'):
                with self.subTest(kind=kind, current=current):
                    self.run_case(script, kind, 'already_focused', current)

    def test_take_control_requires_actual_screen_focus_and_readiness(self):
        script = r"""
const change = process.argv[2];
byId('sidebar').focus();
if (change === 'refused_focus') focusWorks = false;
if (change === 'desktop') r._listeners.disconnect({ detail: { clean: true } });
if (change === 'presence') __sockets.at(-1).close();
listeners.get('takeover:click')(); await turn();
assert.equal(__log.filter(e => e[0] === 'api' && e[1] === 'POST').length, 0, 'no unfocused/unready Take control');
assert.equal(requests(), 0); assert.equal(output().length, 0);
console.log('PASS Take control focus/readiness guards'); process.exit(0);
"""
        for change in ('refused_focus', 'desktop', 'presence'):
            with self.subTest(change=change):
                self.run_case(script, change)

    def test_capture_touch_compatibility_release_cannot_complete_mouse_reservation(self):
        script = r"""
const kind = process.argv[2];
if (kind === 'pointer') fire('pointerdown', { pointerType: 'mouse', pointerId: 7 });
fire('mousedown');
// A touch canceled outside the viewport (e.g. on the capture overlay) creates no viewport attempt.
dispatch(ev('touchcancel', { touches: [], changedTouches: [finger()] }), document.body);
if (kind === 'pointer') fire('pointerup', { pointerType: 'mouse', pointerId: 7,
  sourceCapabilities: { firesTouchEvents: true } });
fire('mouseup', { sourceCapabilities: { firesTouchEvents: true } });
await turn(); assert.equal(requests(), 0, 'compatibility release is not the original eligible completion');
if (kind === 'pointer') fire('pointerup', { pointerType: 'mouse', pointerId: 7 });
fire('mouseup');
await turn(); assert.equal(requests(), 1); await ack(); assert.equal(presses().length, 1);
console.log('PASS touch compatibility release sibling'); process.exit(0);
"""
        for kind in ('pointer', 'fallback_mouse'):
            with self.subTest(kind=kind):
                self.run_case(script, kind)

    def test_global_release_requires_original_trusted_eligible_attempt(self):
        script = r"""
const change = process.argv[2];
const fallback = change === 'fallback_other_button';
const outside = document.body;
for (const type of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'pointercancel']) {
  dispatch(ev(type, { pointerType: 'mouse', pointerId: 7 }), outside);
}
await turn(); assert.equal(requests(), 0); assert.equal(r.viewOnly, true, 'outside/unmatched events cannot reserve');
fire('pointerdown', { pointerType: 'mouse', pointerId: 7, isTrusted: false });
dispatch(ev('pointerup', { pointerType: 'mouse', pointerId: 7 }), outside);
await turn(); assert.equal(requests(), 0);
now += 100;
if (!fallback) fire('pointerdown', { pointerType: 'mouse', pointerId: 7 });
fire('mousedown');
const release = { pointerType: 'mouse', pointerId: 7 };
if (change === 'untrusted') release.isTrusted = false;
if (change === 'other_pointer') release.pointerId = 8;
if (change === 'buttons_still_down') release.buttons = 1;
if (fallback) release.button = 2;
if (change === 'stale_time') release.timeStamp = now - 100;
if (change === 'touch') release.pointerType = 'touch';
dispatch(ev(fallback || change === 'mouse_only' ? 'mouseup' : 'pointerup', release), outside);
await turn(); assert.equal(requests(), 0, 'unmatched global completion is not authority');
// An untrusted cancel cannot cancel the eligible gesture either.
dispatch(ev('pointercancel', { pointerType: 'mouse', pointerId: 7, isTrusted: false }), outside);
if (!fallback) fire('pointerup', { pointerType: 'mouse', pointerId: 7 });
fire('mouseup');
await turn(); assert.equal(requests(), 1); await ack(); assert.equal(presses().length, 1);
console.log('PASS correlated global release'); process.exit(0);
"""
        for change in ('untrusted', 'other_pointer', 'buttons_still_down', 'fallback_other_button',
                       'stale_time', 'touch', 'mouse_only'):
            with self.subTest(change=change):
                self.run_case(script, change)

    def test_chord_final_pointer_release_replays_once_without_a_stale_batch(self):
        script = r"""
const [first, releasedFirst] = process.argv.slice(2).map(Number);
const second = first === 0 ? 2 : 0;
const releasedLast = releasedFirst === first ? second : first;
const mouseBit = button => button === 0 ? 1 : 2;
fire('pointerdown', { pointerType: 'mouse', pointerId: 7, button: first, buttons: mouseBit(first) });
fire('mousedown', { button: first, buttons: mouseBit(first) });
const overlay = document.getElementById('noVNC_mouse_capture_elem');
fire('mousedown', { button: second, buttons: 3 });
assert.deepEqual(captureTrace.at(-1), ['mousedown', true, 'noVNC_mouse_capture_elem'],
  'second press hits the real capture overlay and is not proxied');
assert.equal(document.captureElement, canvas);
// A mouseup is per button. The first release clears capture, with the other button still held.
fire('mouseup', { button: releasedFirst, buttons: mouseBit(releasedLast) });
assert.equal(document.captureElement, null);
await turn(); assert.equal(requests(), 0); assert.equal(output().length, 0);
// Pointer Events emit their one pointerup only at the final release. Its button may differ from down.
fire('pointerup', { pointerType: 'mouse', pointerId: 7, button: releasedLast, buttons: 0 });
fire('mouseup', { button: releasedLast, buttons: 0 });
await turn(); assert.equal(requests(), 1); assert.equal(output().length, 0, 'ACK still gates every operation');
await ack(); assert.equal(r._mouseButtonMask, 0); assert.ok(presses().length >= 1);
const sent = output().length;
__resolve({ owner_has_control: true, epoch: 2 }); await turn();
assert.equal(output().length, sent, 'the completed gesture replays only once');
now += 100;
fire('pointerdown', { pointerType: 'mouse', pointerId: 7, buttons: 1 }); fire('mousedown');
fire('pointerup', { pointerType: 'mouse', pointerId: 7, buttons: 0 }); fire('mouseup');
fire('keydown'); r._keyboard.press('KeyA', 65); r._keyboard._allKeysUp();
await turn(); assert.equal(requests(), 1, 'no unrequested reservation absorbs the next click');
assert.equal(output().length, sent + 4, 'only the new click and key pair are delivered');
assert.deepEqual(output().slice(-2).map(e => e.at(-1)), [true, false]);
console.log('PASS chord pointer completion / captured button stream / exactly-once replay / next input');
process.exit(0);
"""
        for first in (0, 2):
            for released_first in (0, 2):
                with self.subTest(first=first, released_first=released_first):
                    self.run_case(script, str(first), str(released_first))

    def test_capture_cancellation_lifecycle_and_stale_release_against_new_attempt(self):
        script = r"""
const change = process.argv[2];
fire('pointerdown', { pointerType: 'mouse', pointerId: 7 }); fire('mousedown');
if (change === 'cancel') fire('pointercancel', { pointerType: 'mouse', pointerId: 7 });
if (change === 'blur') { focused = false; listeners.get('window:blur')(); focused = true; }
if (change === 'hidden') { document.visibilityState = 'hidden'; listeners.get('document:visibilitychange')(); document.visibilityState = 'visible'; }
if (change === 'pagehide') { listeners.get('window:pagehide')(); listeners.get('window:pageshow')(); }
if (change === 'presence') {
  __sockets.at(-1).close();
  const [id, retry] = [...__timers].find(([, t]) => t.ms === 1000); __timers.delete(id); retry.fn();
}
if (change === 'desktop') {
  r._listeners.disconnect({ detail: { clean: true } });
  // Construction remains the fixture; production methods are restored before any input.
  Object.setPrototypeOf(StubRFB.prototype, Object.prototype); listeners.get('reconnect:click')();
  Object.setPrototypeOf(StubRFB.prototype, ProductionRFB.prototype);
  const old = r; r = __rfb;
  for (const key of ['_canvas', '_cursor', '_mousePos']) r[key] = old[key];
  r._mouseMoveTimer = null; r._mouseButtonMask = 0; r._mouseLastMoveTime = -Infinity;
  r._listeners.connect();
}
await turn();
fire('pointerup', { pointerType: 'mouse', pointerId: 7 }); fire('mouseup');
await turn(); assert.equal(requests(), 0); assert.equal(output().length, 0);
now += 1000;
fire('pointerdown', { pointerType: 'mouse', pointerId: 8 }); fire('mousedown');
// The old identity and old time cannot complete or cancel the new reservation, even globally.
for (const type of ['pointerup', 'pointercancel']) {
  fire(type, { pointerType: 'mouse', pointerId: 7 });
  fire(type, { pointerType: 'mouse', pointerId: 8, timeStamp: now - 1000 });
  dispatch(ev(type, { pointerType: 'mouse', pointerId: 7 }), canvas);
  dispatch(ev(type, { pointerType: 'mouse', pointerId: 8, timeStamp: now - 1000 }), canvas);
}
dispatch(ev('mouseup', { isTrusted: false }), canvas);
await turn(); assert.equal(requests(), 0);
fire('pointerup', { pointerType: 'mouse', pointerId: 8 }); fire('mouseup');
await turn(); assert.equal(requests(), 1); await ack(); assert.equal(presses().length, 1);
console.log('PASS capture cancel / lifecycle / stale release'); process.exit(0);
"""
        for change in ('cancel', 'blur', 'hidden', 'pagehide', 'presence', 'desktop'):
            with self.subTest(change=change):
                self.run_case(script, change)

    def test_unrequested_reservation_dropped_on_confirmed_owner_stop_hold(self):
        script = r"""
const [kind, mode, epoch] = process.argv.slice(2);
if (kind === 'mouse') { fire('pointerdown', { pointerType: 'mouse', pointerId: 7 }); fire('mousedown'); }
else touch('touchstart', [finger()]);
await turn(); assert.equal(requests(), 0); assert.equal(output().length, 0);
__events({ owner_has_control: true, status: { control: { mode: mode === 'held' ? 'owner' : mode,
  epoch: Number(epoch), presence: { held: mode === 'held' } } } });
assert.equal(r.viewOnly, false); assert.equal(r._mouseButtonMask, 0, 'old unrequested translation discarded');
// A key arriving before the old pointer has released must already be usable.
fire('keydown'); r._keyboard.press('KeyB', 66); r._keyboard._allKeysUp();
assert.deepEqual(output().filter(e => e[0] === 'key').map(e => e.at(-1)), [true, false]);
if (kind === 'mouse') { fire('pointerup', { pointerType: 'mouse', pointerId: 7 }); fire('mouseup'); }
else touch('touchcancel', []);
now += 1000;
fire('pointerdown', { pointerType: 'mouse', pointerId: 8 }); fire('mousedown');
fire('pointerup', { pointerType: 'mouse', pointerId: 8 }); fire('mouseup');
await turn(); assert.equal(requests(), 0); assert.equal(presses().length, 1, 'only new owner click sent');
assert.equal(__log.filter(e => e[0] === 'api' && !(e[1] === 'GET' && ['/api/status', '/api/auth/waits'].includes(e[2]))).length, 0, 'no Resume/Unpin');
console.log('PASS confirmed control retires unrequested reservation'); process.exit(0);
"""
        for kind in ('mouse', 'touch'):
            for mode in ('owner', 'stopped', 'held'):
                for epoch in ('1', '3'):
                    with self.subTest(kind=kind, mode=mode, epoch=epoch):
                        self.run_case(script, kind, mode, epoch)

    def test_completed_gesture_focus_order_and_exactly_once_confirmed_replay(self):
        script = r"""
const kind = process.argv[2];
if (kind === 'touch') {
  fire('pointerdown', { pointerType: 'touch' });
  touch('touchstart', [finger()]);
} else if (kind === 'mouse' || kind === 'fallback_mouse') {
  if (kind === 'mouse') fire('pointerdown', { pointerType: 'mouse' });
  fire('mousedown');
} else { fire('keydown'); r._keyboard.press('KeyA', 65); r._keyboard._allKeysUp(); }
await turn();
assert.equal(focused, true, 'capture must focus and revalidate the same trusted gesture');
assert.equal(requests(), kind === 'key' ? 1 : 0, 'no takeover before pointer completion');
assert.equal(output().length, 0);
if (kind === 'touch') {
  touch('touchmove', [finger(1, 12, 21)], [finger(1, 12, 21)]); // ordinary tap jitter
  fire('pointerup', { pointerType: 'touch' }); touch('touchend', []);
}
if (kind === 'mouse' || kind === 'fallback_mouse') {
  if (kind === 'mouse') fire('pointerup', { pointerType: 'mouse' });
  fire('mouseup');
}
await turn();
assert.equal(requests(), 1); assert.equal(output().length, 0, 'quick release held before ACK');
__events({ owner_has_control: false, status: { control: { mode: 'owner', epoch: 2 } } });
await ack();
if (kind === 'key') assert.deepEqual(output().map(e => e.at(-1)), [true, false]);
else { assert.equal(presses().length, 1); assert.ok(releases().length >= 1); }
const sent = output().length;
if (kind === 'touch') {
  fire('pointerdown', { pointerType: 'mouse' }); fire('pointerup', { pointerType: 'mouse' });
  fire('mousedown', { sourceCapabilities: { firesTouchEvents: true } }); fire('mouseup'); fire('click');
  assert.equal(output().length, sent, 'touch compatibility mouse events must not duplicate the tap');
}
assert.equal(requests(), 1); assert.equal(r.viewOnly, false);
console.log('PASS completed gesture / focus / confirmed replay'); process.exit(0);
"""
        for kind in ('mouse', 'fallback_mouse', 'touch', 'key'):
            for focus in ('already_focused', 'focus_after_capture'):
                with self.subTest(kind=kind, focus=focus):
                    self.run_case(script, kind, focus)

    def test_canceled_or_ineligible_touch_never_requests_or_clicks_and_next_tap_works(self):
        script = r"""
const change = process.argv[2];
fire('pointerdown', { pointerType: 'touch' }); touch('touchstart', [finger()]);
await turn(); assert.equal(requests(), 0, 'touchstart is not takeover eligibility');
if (change === 'cancel') touch('touchcancel', []);
if (change === 'pointercancel') { fire('pointercancel', { pointerType: 'touch' }); touch('touchcancel', []); }
if (change === 'move') { touch('touchmove', [finger(1, 80)], [finger(1, 80)]); touch('touchend', [], [finger(1, 80)]); }
if (change === 'multitouch') { touch('touchstart', [finger(), finger(2)], [finger(2)]); touch('touchend', [], [finger(), finger(2)]); }
if (change === 'longpress') {
  now += 1000;
  for (const [id, timer] of [...__timers]) if (timer.ms === 1000) { __timers.delete(id); timer.fn(); }
  touch('touchend', []);
}
if (change === 'pointercancel_mouse') {
  touch('touchcancel', []); now += 900;
  fire('pointerdown', { pointerType: 'mouse' }); fire('mousedown'); await turn();
  assert.equal(requests(), 0); fire('pointercancel', { pointerType: 'mouse' });
}
await turn(); assert.equal(requests(), 0); assert.equal(output().length, 0); assert.equal(r.viewOnly, true);
// A compatibility mouse pair after cancellation must not turn into a fresh takeover.
mouseCompatibility: {
  fire('mousedown', { sourceCapabilities: { firesTouchEvents: true } });
  fire('mouseup', { sourceCapabilities: { firesTouchEvents: true } });
}
await turn(); assert.equal(requests(), 0); assert.equal(output().length, 0);
now += 1000; touch('touchstart', [finger()]); touch('touchend', []); await turn();
assert.equal(requests(), 1); await ack(); assert.equal(presses().length, 1);
console.log('PASS canceled/ineligible touch / no request / recovery'); process.exit(0);
"""
        for change in ('cancel', 'pointercancel', 'move', 'multitouch', 'longpress', 'pointercancel_mouse'):
            with self.subTest(change=change):
                self.run_case(script, change)

    def test_readiness_focus_and_lifecycle_still_guard_completion(self):
        script = r"""
const kind = process.argv[2], change = process.argv[3];
if (change === 'presence_before') __sockets.at(-1).close();
if (change === 'desktop_before') r._listeners.disconnect({ detail: { clean: true } });
if (change === 'focus_refused') { focused = false; focusWorks = false; }
if (kind === 'touch') touch('touchstart', [finger()]);
else if (kind === 'mouse') { fire('pointerdown', { pointerType: 'mouse' }); fire('mousedown'); }
else { fire('keydown'); r._keyboard.press('KeyA', 65); r._keyboard._allKeysUp(); }
await turn();
if (change === 'blur') { focused = false; listeners.get('window:blur')(); }
if (change === 'hidden') { document.visibilityState = 'hidden'; listeners.get('document:visibilitychange')(); }
if (change === 'pagehide') listeners.get('window:pagehide')();
if (change === 'presence') __sockets.at(-1).close();
if (change === 'desktop') r._listeners.disconnect({ detail: { clean: true } });
if (change === 'epoch') __events({ owner_has_control: false, status: { control: { mode: 'agents', epoch: 3 } } });
if (change === 'overflow') for (let i = 0; i < 520; i++) r.sendKey(65, 'KeyA', true);
if (kind === 'touch') touch('touchend', []);
else if (kind === 'mouse') { fire('pointerup', { pointerType: 'mouse' }); fire('mouseup'); }
await turn();
if (['refusal', 'timeout'].includes(change)) {
  __reject(new Error(change === 'timeout' ? 'takeover timed out' : 'control_changed'));
} else if (requests()) __resolve({ owner_has_control: true, epoch: 2 });
await turn();
assert.equal(output().length, 0, 'guarded translation never reaches wire');
assert.equal(r.viewOnly, true);
if (kind !== 'key') assert.equal(requests(), ['refusal', 'timeout'].includes(change) ? 1 : 0);
console.log('PASS completion guards'); process.exit(0);
"""
        for kind in ('mouse', 'touch', 'key'):
            for change in ('presence_before', 'desktop_before', 'focus_refused', 'blur', 'hidden', 'pagehide',
                           'presence', 'desktop', 'epoch', 'overflow', 'refusal', 'timeout'):
                with self.subTest(kind=kind, change=change):
                    self.run_case(script, kind, change)

    def test_real_owned_gesture_cancel_is_release_only_including_stop_hold(self):
        script = r"""
const mode = process.argv[2], kind = process.argv[3];
__events({ owner_has_control: true, status: { control: { mode: mode === 'held' ? 'owner' : mode, epoch: 2,
 presence: { held: mode === 'held' } } } });
r.focus();
// Cancellation by the recognizer alone must never recognize a tap, even without viewer capture.
const raw = (type, touches, changed = [finger()]) => targetHandlers.get(type)(ev(type, { touches, changedTouches: changed }));
raw('touchstart', [finger()]); raw('touchcancel', []);
assert.equal(presses().length, 0, 'real GestureHandler must not turn cancel into onetap');
// An already recognized drag or longpress must release its real button, without another press.
raw('touchstart', [finger()]);
if (kind === 'drag') raw('touchmove', [finger(1, 80)], [finger(1, 80)]);
else { now += 1000; for (const [id, timer] of [...__timers]) if (timer.ms === 1000) { __timers.delete(id); timer.fn(); } }
assert.equal(presses().length, 1); const count = output().length;
raw('touchcancel', []); assert.equal(presses().length, 1); assert.equal(r._mouseButtonMask, 0);
assert.equal(output().length, count + 1, 'only the held button release');
// The real RFB cancellation branch must not manufacture the deferred viewport longpress click either.
r.dragViewport = true; r._viewportHasMoved = false;
r._handleGesture({ type: 'gesturecancel', detail: { type: 'longpress', clientX: 10, clientY: 20 } });
assert.equal(presses().length, 1);
r._keyboard.press('KeyA', 65);
r._handleMouseButton(10, 20, 1); fire('pointercancel', { pointerType: 'mouse' });
assert.deepEqual(r._keyboard._keyDownList, {}); assert.equal(r._mouseButtonMask, 0);
assert.equal(requests(), 0); assert.equal(r.viewOnly, false);
assert.equal(__log.filter(e => e[0] === 'api' && !(e[1] === 'GET' && ['/api/status', '/api/auth/waits'].includes(e[2]))).length, 0, 'no Resume/Unpin');
console.log('PASS owned cancellation / release / Stop-Hold'); process.exit(0);
"""
        for mode in ('owner', 'stopped', 'held'):
            for kind in ('drag', 'longpress'):
                with self.subTest(mode=mode, kind=kind):
                    self.run_case(script, mode, kind)

    def test_completed_pointer_stale_ack_status_races_keep_next_input_usable(self):
        script = r"""
const [kind, mode, answer] = process.argv.slice(2), has = mode !== 'agents';
const gesture = () => {
  if (kind === 'touch') { touch('touchstart', [finger()]); touch('touchend', []); }
  else { fire('pointerdown', { pointerType: 'mouse' }); fire('mousedown'); fire('pointerup', { pointerType: 'mouse' }); fire('mouseup'); }
};
gesture(); await turn(); assert.equal(requests(), 1); assert.equal(output().length, 0);
const finish = __resolve, fail = __reject;
__events({ owner_has_control: has, status: { control: { mode: mode === 'held' ? 'owner' : mode, epoch: 3,
 presence: { held: mode === 'held' } } } });
if (answer === 'success') finish({ owner_has_control: true, epoch: 2 });
else fail(new Error(answer === 'timeout' ? 'takeover timed out' : 'control_changed'));
await turn(); assert.equal(output().length, 0, 'stale translated gesture is dropped');
assert.equal(r.viewOnly, !has); assert.equal(byId('kbd-toggle').disabled, !has);
now += 1000; gesture(); await turn();
if (!has) { assert.equal(output().length, 0); __resolve({ owner_has_control: true, epoch: 4 }); await turn(); }
assert.equal(presses().length, 1, 'next genuine gesture works exactly once');
assert.equal(requests(), has ? 1 : 2); assert.equal(r.viewOnly, false);
assert.equal(__log.filter(e => e[0] === 'api' && !(e[1] === 'GET' && ['/api/status', '/api/auth/waits'].includes(e[2]))).length, 0);
console.log('PASS completed pointer / stale ACK / status / next input'); process.exit(0);
"""
        for kind in ('mouse', 'touch'):
            for mode in ('owner', 'stopped', 'held', 'agents'):
                for answer in ('success', 'refusal', 'timeout'):
                    with self.subTest(kind=kind, mode=mode, answer=answer):
                        self.run_case(script, kind, mode, answer)

    def test_lifecycle_untrusted_hover_wheel_do_not_focus_or_take(self):
        self.run_case(r"""
focused = false;
for (const type of ['focus', 'pageshow']) listeners.get('window:' + type)?.({});
listeners.get('document:visibilitychange')();
for (const timer of __intervals.values()) if (timer.ms === 5000) timer.fn();
fire('pointermove'); fire('wheel');
assert.equal(focused, false, 'lifecycle/hover/wheel never focus a takeover');
for (const type of ['pointerdown', 'mousedown', 'touchstart', 'touchend', 'keydown']) fire(type, { isTrusted: false });
await turn(); assert.equal(requests(), 0); assert.equal(output().length, 0);
assert.equal(r.viewOnly, true);
console.log('PASS lifecycle and noninput do not authorize'); process.exit(0);
""")


if __name__ == '__main__':
    unittest.main()
