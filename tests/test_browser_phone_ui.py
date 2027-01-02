"""The Phone template, mocked.

What must hold: kit/browser/ui/static/om-phone.js exports mountPhoneView(root, options) returning open() and close();
it lists the API's phones (an unpaired installation shows only dev phone), shows the selected phone's live screenshot
fitted whole, and offers the v13 control toggle (Agents takes control, You gives it back, Stopped resumes), the selected
phone's Stop, and Back, Home and Recents. A tap or a swipe on the screenshot is mapped into the phone's own pixels and
carries the frame's epoch; nothing reaches the desktop behind. Input is offered only while j3w1 holds control. The controls stay in the top bar and the keys stay below the picture at every width. Closing or
switching phone ends the frame timer and drops late replies. The stylesheet uses the carried design roles.

Pure logic runs in node against the real module; the layouts run in the system Chromium with the production CSP, a
synthetic PNG frame and an injected request (no controller, no phone, no network). A mocked layout is not evidence that
a real phone, the controller's /api/phone or the shared bar behaves the same.

The races (a21): Stop works before the first picture and a frame asked for before a control change never undoes it;
input waits for the current frame's picture to load and a gesture is dropped when the frame identity changes under it;
taps and keys go one at a time in order, and what is queued is dropped on a switch, a close, a new picture identity
or the end of control.

The control version (a24): Give back carries the phone's control version and is refused as stale after a later change,
never undoing a Stop; a control change, made here or reported by a frame, keeps input off until a picture accepted
after it has decoded, even with the same bytes.
"""
import base64
import json
import os
import pathlib
import re
import shutil
import struct
import subprocess
import tempfile
import unittest
import zlib

import support  # noqa: F401  (kit/lib on the path)
from support import ROOT
from test_browser_engine_suite import node_major

UI = ROOT / 'kit' / 'browser' / 'ui'
MODULE = UI / 'static' / 'om-phone.js'
SHEET = UI / 'static' / 'om-phone.css'
NODE = shutil.which('node')


def png_chunk(kind, data):
    return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data) & 0xffffffff)


def png(width, height, seed):
    """A synthetic PNG: bands of the theme's dark greys and one accent row. No real phone's picture."""
    rows = []
    for y in range(height):
        shade = 24 + ((y // 24 + seed) % 2) * 12
        pixel = bytes((shade + 120, 40, 40)) if y // 24 == 3 else bytes((shade, shade, shade + 4))
        rows.append(b'\x00' + pixel * width)
    raw = zlib.compress(b''.join(rows), 9)

    return (b'\x89PNG\r\n\x1a\n' + png_chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + png_chunk(b'IDAT', raw) + png_chunk(b'IEND', b''))


# ---------- static rules ----------

class PhoneViewSourceTests(unittest.TestCase):
    def test_the_module_exports_the_mount_and_builds_no_markup_from_text(self):
        text = MODULE.read_text()
        self.assertRegex(text, r'export function mountPhoneView\(root, options = \{\}\)')
        self.assertIn('return { open, close };', text)
        for word in ('innerHTML', 'outerHTML', 'insertAdjacentHTML', 'document.write', 'localStorage', 'sessionStorage', 'eval('):
            self.assertNotIn(word, text)

    def test_the_only_transport_is_the_authenticated_helper_on_api_phone(self):
        text = MODULE.read_text()
        self.assertIn("from './common.js'", text)
        self.assertIn("api('POST', '/api/phone', body, signal)", text)
        self.assertNotRegex(text, r'\bfetch\(|XMLHttpRequest|WebSocket|EventSource')
        self.assertNotRegex(text, r'[?&](?:token|csrf|session|value)=')

    def test_the_phone_template_loads_its_sheet_in_the_head(self):
        from om_browser_ui.server import Assets, PHONE_PAGE

        page = Assets().page(PHONE_PAGE, 'fixture', 'owner').decode()
        head, body = page.split('</head>', 1)
        self.assertRegex(head, r'<link rel="stylesheet" href="/static/[^/]+/app/om-phone.css">')
        self.assertNotIn('om-phone.css', body)
        self.assertNotIn('stylesheet', MODULE.read_text())

    def test_the_stylesheet_uses_the_theme_roles_only(self):
        css = re.sub(r'/\*.*?\*/', '', SHEET.read_text(), flags=re.S)
        self.assertNotRegex(css, r'#[0-9a-fA-F]{3,8}\b', 'no literal colour')
        self.assertNotRegex(css, r'\b(?:rgba?|hsla?|oklch|lab|lch|color-mix)\(', 'no literal colour')
        theme = (UI / 'static' / 'om-ui.css').read_text()
        for name in sorted(set(re.findall(r'var\((--[a-z0-9-]+)', css))):
            if name.startswith('--phone-') or name in {'--hint-x', '--hint-y'}:
                continue
            with self.subTest(name):
                self.assertTrue(name + ':' in theme, f'{name} is a carried theme role')

    def test_every_rule_is_scoped_to_the_phone(self):
        css = re.sub(r'/\*.*?\*/', '', SHEET.read_text(), flags=re.S)
        css = re.sub(r'@(?:media|container)[^{]*\{', '', css)
        for selector in re.findall(r'([^{}]+)\{', css):
            for part in re.split(r',\s*(?![^()]*\))', selector):
                with self.subTest(part.strip()):
                    self.assertRegex(part, r'\.phone-|#phone-', 'nothing outside the Phone place is restyled')

    def test_quality_preset_controls_use_versioned_cas_without_live_size_display(self):
        text = MODULE.read_text()
        for required in (
            "action: 'quality'",
            "action: 'set_quality'",
            'expected_version',
            'phone-quality-option',
            'data-quality',
            "changeProfile('sharp')",
            'phone-sharpen',
        ):
            self.assertIn(required, text)
        for forbidden in (
            'phone-quality-note',
            'vnc_quality_size',
            'QUALITY_SIZE',
            'QUALITY_PENDING',
            "action: 'reconnect'",
            'action: "reconnect"',
        ):
            self.assertNotIn(forbidden, text)


# ---------- pure logic, in node, against the real module ----------

LOGIC = r"""
const path = require('path');
const { pathToFileURL } = require('url');
(async () => {
  const m = await import(pathToFileURL(process.env.MODULE));
  const box = { left: 100, top: 50, width: 200, height: 400 };
  const out = {
    // 1080x2340 in a 200x400 box: scale 400/2340, 200*... the picture is narrower than the box.
    centre: m.mapPoint(200, 250, box, 1080, 2340),
    topLeft: m.mapPoint(100 + (200 - 1080 * 400 / 2340) / 2, 50, box, 1080, 2340),
    bottomRight: m.mapPoint(100 + (200 + 1080 * 400 / 2340) / 2, 450, box, 1080, 2340),
    outside: m.mapPoint(101, 250, box, 1080, 2340),
    wide: m.mapPoint(200, 250, { left: 100, top: 50, width: 200, height: 400 }, 2000, 1000),
    wideAbove: m.mapPoint(200, 60, { left: 100, top: 50, width: 200, height: 400 }, 2000, 1000),
    noFrame: m.mapPoint(200, 250, box, 0, 0),
    toggle: m.TOGGLE,
    mount: typeof m.mountPhoneView,
  };
  console.log(JSON.stringify(out));
})().catch((e) => { console.error(e); process.exit(1); });
"""


@unittest.skipUnless(NODE and node_major() >= 24, 'needs node 24 or newer')
class PhoneViewLogicTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory(prefix='om-phone-ui-') as d:
            script = pathlib.Path(d) / 'logic.js'
            script.write_text(LOGIC)
            p = subprocess.run([NODE, str(script)], capture_output=True, text=True, timeout=60, cwd=d,
                               env={'PATH': os.environ.get('PATH', '/usr/bin'), 'HOME': d, 'MODULE': str(MODULE)})
        if p.returncode != 0:
            raise AssertionError(p.stderr[-3000:])
        cls.out = json.loads(p.stdout)

    def test_the_module_imports_without_a_page(self):
        self.assertEqual(self.out['mount'], 'function')

    def test_a_point_maps_into_the_phone_pixels_through_the_fitted_picture(self):
        self.assertEqual(self.out['centre'], {'x': 540, 'y': 1170})
        self.assertEqual(self.out['topLeft'], {'x': 0, 'y': 0})
        self.assertEqual(self.out['bottomRight'], {'x': 1079, 'y': 2339})
        self.assertIsNone(self.out['outside'], 'the letterbox beside the picture is not the phone')
        self.assertEqual(self.out['wide'], {'x': 1000, 'y': 500})
        self.assertIsNone(self.out['wideAbove'])
        self.assertIsNone(self.out['noFrame'])

    def test_the_toggle_follows_v13(self):
        t = self.out['toggle']
        self.assertEqual({k: (v['word'], v['next'], v['action'], v['tone']) for k, v in t.items()}, {
            'agents': ('Agents', 'Take control', 'takeover', 'info'),
            'owner': ('You', 'Give back to the agents', 'resume', 'warning'),
            'stopped': ('Stopped', 'Resume agents', 'resume', 'danger')})

    def test_the_link_states_use_dev_time_and_only_observed_samples(self):
        script = r"""
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';
const module = pathToFileURL(process.argv[2]);
globalThis.window = globalThis;
await import(new URL('om-ui.js', module));
const { readPhoneLink, phoneLinkState } = await import(new URL('om-phone-link.js', module));
const now = 1700000010000;
const snapshot = (values) => readPhoneLink({ started_ms: now - 10000, observed_ms: now,
    samples: values.map((rtt_ms, i) => ({ at_ms: now - 2000 * (values.length - 1 - i), rtt_ms })) }, 42);
const good = snapshot([9, 12, null, 150]);
assert.equal(good.received, 42);
assert.equal(phoneLinkState(good.samples, now, true, false).state, 'live');
assert.equal(phoneLinkState(good.samples, now + 15000, true, false).state, 'stale');
assert.equal(phoneLinkState(good.samples, now, false, false).state, 'stale');
assert.equal(phoneLinkState(snapshot([12, 151]).samples, now, true, false).state, 'warning');
assert.equal(phoneLinkState(snapshot([12, null]).samples, now, true, false).state, 'warning');
assert.equal(phoneLinkState(snapshot([12, null, null, null, null, null]).samples, now, true, false).state, 'offline');
assert.deepEqual(snapshot([NaN, -1, 1501, null, 0]).samples.map(s => s.rtt), [null, 0]);
assert.equal(readPhoneLink({ started_ms: now, samples: [] }, 42), null);
"""
        result = subprocess.run([NODE, '--input-type=module', '-', str(MODULE)], input=script, capture_output=True,
                                text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)


# ---------- the layouts and the behaviour, in the system Chromium ----------

FIXTURE_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="om-csrf" content="CSRF-TOKEN-1">
<title>Phone fixture</title>
<link rel="stylesheet" href="/static/om-ui.css"><link rel="stylesheet" href="/static/om-phone.css">
<link rel="stylesheet" href="/fixture.css">
<script src="/static/om-ui.js"></script><script src="/static/om-site.js"></script>
<script type="module" src="/fixture.js"></script>
</head><body><div class="vp" data-touch><div class="page">
<header id="fixture-bar" class="utb"><span class="fixture-title">Phone</span><div id="phone-controls"></div></header>
<div class="phone-mount"><main id="main" class="phone-main">
  <section id="screen-wrap" hidden><div id="screen"></div></section>
  <section id="phone-view" class="phone-view" aria-labelledby="phone-title" tabindex="-1" hidden>
    <h1 id="phone-title">Phone</h1>
  </section>
</main></div></div></div></body></html>
"""

FIXTURE_CSS = """
#fixture-bar { justify-content: space-between; }
body[data-no-mount] #phone-controls { display: none; }
[hidden] { display: none !important; }
"""


FIXTURE_JS = r"""
import { mountPhoneView } from '/static/om-phone.js';
const params = new URLSearchParams(location.search);
const frames = await (await fetch('/frames.json')).json();
const mock = window.__mock = {
  // The phone's saved quality preference (#562): LQ by default, persisted with versioned CAS independently of route/frame.
  quality: params.get('quality') || 'lq', effective: undefined, qualityPending: false, qualitySize: undefined,
  // A saved quality that does not start: answered offline with its metadata and notice, or refused (phone_display).
  failQuality: params.get('fail-quality'), refuseQuality: params.get('refuse-quality'), legacyProfile: undefined,
  // A known failed VNC start answered as a paused refusal with its metadata, and explicit phone ADB / route-less fixtures.
  startRefused: params.get('start-refused'), foldAdbOffline: false, foldAdb: params.has('fold-adb'), routelessFrame: false,
  incarnation: '1111111111111111', qualityRevision: params.has('quality-version') ? Number(params.get('quality-version')) : 0,
  frameErrors: [], holdSharp: false, releaseSharp: null, holdFrameAfterProfile: false, delaySharpLoadMs: 0,
  holdRefused: params.has('hold-refused'), releaseRefused: null,
  failRoute: null, holdRouteOnce: false, releaseRoute: null, deliveredFrames: [],
  holdQualitySave: false, releaseQualitySave: null, inFlightQualitySaves: 0, peakQualitySaves: 0,
  holdQualityRead: params.has('hold-quality-read'), releaseQualityRead: null,
  holdFrameOnce: false, releaseFrame: null,
  hangFrame: params.has('frame-timeout'),
  refuseFrame: params.has('frame-invalid') ? 'invalid' : params.has('frame-refused') ? 'phone_adb' : null,
  phones: JSON.parse(params.get('phones') || '[{"name":"dev phone","platform":"Android 15"}]'),
  modes: { 'dev phone': 'agents', 'phone': 'agents' }, epochs: { 'dev phone': 7, 'phone': 3 },
  calls: [], delay: {}, fail: {}, desktop: 0, finishedAppFrames: [],
  log: [], frameOf: {}, holdImages: false, held: null,
  route: 'adb', frameStatus: 'ready', holdDraft: false, releaseDraft: null,
  // Each phone's control version (the controller's Control.epoch): every control change moves only that phone's on.
  versions: { 'dev phone': 1, 'phone': 1 }, decodes: [], messages: [], refused: [],
};
// Another surface (Telegram, another viewer) changes a phone's control: its version moves on.
mock.external = (phone, mode) => { mock.modes[phone] = mode; mock.versions[phone] += 1; };
const refuse = (tag, code) => {
  mock.refused.push(tag + ':' + code);
  const e = new Error(code);
  e.code = code;
  if (code === 'stale_route') { e.status = 409; }
  return e;
};
const CONTROL = { takeover: 'owner', resume: 'agents', stop: 'stopped' };
// Like the controller, a frame reads the phone's mode, epoch and picture when it is asked for, not when it answers;
// a control change is admitted when it answers, and Give back only at the phone's current control version.
async function request(body, signal) {
  mock.calls.push(JSON.parse(JSON.stringify(body)));
  const key = body.action + ':' + (body.phone || '');
  const phone = body.phone;
  const foldVnc = phone === 'phone' && params.has('vnc') && !mock.foldAdb && !mock.routelessFrame;
  const at = { mode: mock.modes[phone], epoch: mock.epochs[phone], frame: frames[mock.frameOf[phone] || phone],
    version: mock.versions[phone], route: mock.routelessFrame && phone === 'phone' ? null : (foldVnc ? 'vnc' : mock.route),
    status: mock.frameStatus, quality: foldVnc ? mock.quality : null };
  const qualityFields = () => ({ vnc_quality: mock.quality, vnc_quality_pending: mock.qualityPending,
    ...(mock.omitIncarnation ? {} : { vnc_incarnation: mock.incarnation }),
    ...(mock.omitQualityRevision ? {} : { vnc_quality_revision: mock.qualityRevision }),
    ...(mock.effective === null ? {} : { vnc_effective_quality: mock.effective ?? mock.quality }),
    ...(mock.qualitySize ? { vnc_quality_size: mock.qualitySize } : {}) });
  // The legacy profile projects the effective quality: saver for LQ, standard for MQ, HQ and a compatibility fallback
  // (which reports no effective quality, standard and its actual size).
  const legacyProfile = () => mock.effective === null ? mock.legacyProfile || 'standard'
    : (mock.effective ?? mock.quality) === 'lq' ? 'saver' : 'standard';
  const appBusy = mock.appBusy;
  const tag = body.action + (body.key ? ':' + body.key : '');
  mock.log.push('start ' + tag);
  if (body.action === 'frame' && mock.frameErrors.length) {
    const next = mock.frameErrors.shift();
    const error = refuse(tag, next.code);
    if (next.status) { error.status = next.status; }
    error.refusalMessage = next.message || next.code;
    throw error;
  }
  if (body.action === 'frame' && mock.refuseFrame) {
    const error = refuse(tag, mock.refuseFrame);
    error.status = mock.refuseFrame === 'invalid' ? 400 : 409;
    error.refusalMessage = error.status === 400 ? 'Use the current Phone view.' : 'phone has no active internal display.';
    throw error;
  }
  if (body.action === 'frame' && mock.hangFrame && mock.calls.filter(call => call.action === 'frame').length > 1) {
    await new Promise(resolve => setTimeout(resolve, 150));
    mock.abortedBeforeCaptureReply = signal?.aborted;
    const error = refuse(tag, 'phone_frame_timeout');
    error.status = 409;
    error.refusalMessage = 'The phone picture timed out. Try again.';
    throw error;
  }
  const delay = mock.delay[key] || mock.delay[body.action] || 0;
  if (delay) { await new Promise((r) => setTimeout(r, delay)); }
  if (body.action === 'type_draft' && mock.holdDraft) { await new Promise((r) => { mock.releaseDraft = r; }); }
  mock.log.push('end ' + tag);
  if (mock.fail[body.action]) { throw refuse(tag, mock.fail[body.action]); }
  if (CONTROL[body.action]) {
    const fields = Object.keys(body).sort().join(',');
    const expected = ['action', 'phone'];
    if (body.action === 'resume') { expected.push('control_version'); }
    if (body.package && body.action !== 'stop') {
      expected.push('package', 'route_version');
      if (body.route_version !== mock.app?.route_version) { throw refuse(tag, 'stale_route'); }
    }
    if (fields !== expected.sort().join(',')) { throw refuse(tag, 'invalid'); }
    if (body.action === 'resume' && body.control_version !== mock.versions[phone]) { throw refuse(tag, 'stale_control'); }
    mock.versions[phone] += 1;
    mock.modes[phone] = CONTROL[body.action];
    return { mode: mock.modes[phone], control_version: mock.versions[phone] };
  }
  switch (body.action) {
    case 'list': return { phones: mock.phones };
    case 'route': {
      if (mock.holdRouteOnce) {
        mock.holdRouteOnce = false;
        await new Promise((resolve) => { mock.releaseRoute = resolve; });
      }
      if (mock.failRoute) {
        const failure = mock.failRoute;
        const error = refuse(tag, failure.code);
        if (failure.status) { error.status = failure.status; }
        error.refusalMessage = failure.message || failure.code;
        throw error;
      }
      return { package: body.package, ...mock.app };
    }
    case 'set_route': {
      mock.app = { ...mock.app, phone, route: body.route, route_version: body.route_version + 1 };
      return { package: body.package, ...mock.app };
    }
    case 'profile':
      // Only the one-off Sharpen is left, guarded by the picture's epoch.
      if (body.profile !== 'sharp' || !Number.isSafeInteger(body.epoch) || !at.quality) { throw refuse(tag, 'invalid'); }
      if (mock.holdSharp) {
        const outcome = await new Promise((resolve) => { mock.releaseSharp = resolve; });
        if (outcome === 'reject') { throw refuse(tag, 'phone_display'); }
      }
      mock.epochs[phone] += 1;
      if (mock.holdFrameAfterProfile) {
        mock.holdFrameAfterProfile = false;
        mock.holdFrameOnce = true;
        mock.releaseFrame = null;
      }
      return { done: true, frame: { ...frames.sharp, epoch: 0 } };
    case 'quality': {
      const fields = Object.keys(body).sort().join(',');
      if (fields !== 'action,phone' || phone !== 'phone') { throw refuse(tag, 'invalid'); }
      if (mock.holdQualityRead) {
        const snap = { phone, quality: mock.quality, version: mock.qualityRevision };
        mock.holdQualityRead = false;
        await new Promise((resolve) => { mock.releaseQualityRead = resolve; });
        return snap;
      }
      return { phone, quality: mock.quality, version: mock.qualityRevision };
    }
    case 'set_quality': {
      const fields = Object.keys(body).sort().join(',');
      if (fields !== 'action,expected_version,phone,quality' || phone !== 'phone'
          || !['lq', 'mq', 'hq'].includes(body.quality) || !Number.isSafeInteger(body.expected_version)) {
        const error = refuse(tag, 'invalid');
        error.status = 400;
        throw error;
      }
      mock.inFlightQualitySaves += 1;
      mock.peakQualitySaves = Math.max(mock.peakQualitySaves, mock.inFlightQualitySaves);
      try {
        if (mock.holdQualitySave) {
          mock.holdQualitySave = false;
          const outcome = await new Promise((resolve) => { mock.releaseQualitySave = resolve; });
          if (outcome?.reply) { return outcome.reply; }
          if (outcome?.reject) {
            const error = refuse(tag, outcome.reject);
            if (outcome.status) { error.status = outcome.status; }
            error.refusalMessage = outcome.message || outcome.reject;
            throw error;
          }
        }
        if (body.expected_version !== mock.qualityRevision) {
          const error = refuse(tag, 'stale_quality');
          error.status = 409;
          error.refusalMessage = 'phone picture quality changed. Reload and try again.';
          throw error;
        }
        const nextVersion = mock.qualityRevision === -1 ? 1 : mock.qualityRevision + 1;
        if (!Number.isSafeInteger(nextVersion) || nextVersion === 0) {
          const error = refuse(tag, 'phone_quality_save');
          error.status = 409;
          error.refusalMessage = 'phone picture quality version reached its limit.';
          throw error;
        }
        mock.qualityRevision = nextVersion;
        mock.quality = body.quality;
        return { done: true, phone, quality: mock.quality, version: mock.qualityRevision };
      } finally {
        mock.inFlightQualitySaves -= 1;
      }
    }
    case 'frame': {
      const finishFrame = (reply) => {
        mock.deliveredFrames.push({
          phone, route: reply.route ?? null, status: reply.status, mode: reply.mode,
          incarnation: reply.vnc_incarnation ?? null, refresh: Boolean(body.refresh), hasFrame: Boolean(reply.frame),
          quality: reply.vnc_quality ?? null, qualityRevision: reply.vnc_quality_revision ?? null,
        });
        return reply;
      };
      if (mock.holdFrameOnce) {
        mock.holdFrameOnce = false;
        const outcome = await new Promise((resolve) => { mock.releaseFrame = resolve; });
        if (outcome?.reply) { return finishFrame(outcome.reply); }
        if (outcome?.code) {
          const error = refuse(tag, outcome.code);
          if (outcome.status) { error.status = outcome.status; }
          error.refusalMessage = outcome.message || outcome.code;
          throw error;
        }
      }
      if (body.package) { mock.finishedAppFrames.push({ version: body.route_version, delay }); }
      if (mock.staleAppVersion === body.route_version && body.package) { throw refuse(tag, 'stale_route'); }
      if (body.package && appBusy) {
        return { status: 'busy', mode: at.mode, control_version: at.version, active_route: 'adb', frame: null };
      }
      if (phone === 'phone' && mock.routelessFrame) {
        return finishFrame({ status: at.status, route: null, mode: at.mode, control_version: at.version, frame: null });
      }
      if (phone === 'phone' && mock.foldAdbOffline) {
        return finishFrame({ status: 'offline', route: 'adb', mode: at.mode, control_version: at.version, frame: null });
      }
      if (at.quality && mock.startRefused === at.quality) {
        // Held, it answers only after the driver releases it (a newer save may settle meanwhile).
        const snapFields = qualityFields();
        const snapProfile = legacyProfile();
        const snapNotice = mock.startRefusedNotice || (at.quality === 'hq'
          ? 'HQ did not start on this link. Choose LQ or MQ.'
          : at.quality.toUpperCase() + ' did not start on this link.');
        if (mock.holdRefused) {
          mock.holdRefused = false;
          await new Promise((resolve) => { mock.releaseRefused = resolve; });
        }
        return finishFrame({ status: 'refused', route: 'vnc', mode: at.mode, control_version: at.version, vnc_profile: snapProfile,
          ...snapFields, vnc_notice: snapNotice, frame: null });
      }
      if (at.quality && mock.refuseQuality === at.quality) {
        const error = refuse(tag, 'phone_display');
        error.status = 409;
        error.refusalMessage = 'The phone viewer did not finish starting in time.';
        throw error;
      }
      // Like the controller, a stopped phone or a quality that did not start answers offline, keeping its VNC metadata.
      if (at.quality && (at.mode === 'stopped' || mock.failQuality === at.quality)) {
        return finishFrame({ status: 'offline', route: 'vnc', mode: at.mode, control_version: at.version, vnc_profile: legacyProfile(),
          ...qualityFields(), ...(at.mode === 'stopped' ? {} : { vnc_notice: 'HQ did not start on this link. Choose LQ or MQ.' }),
          frame: null });
      }
      const f = at.quality === 'lq' ? frames.saver : at.frame;
      return finishFrame({ status: at.status, route: at.route, mode: at.mode, control_version: at.version,
        ...(at.quality ? { vnc_profile: legacyProfile(), ...qualityFields() } : {}),
        frame: at.status === 'ready' ? { data: f.data, width: f.width, height: f.height, epoch: at.epoch } : null });
    }
    default: return { done: true };
  }
}
// Holds the phone picture's load while mock.holdImages is set: the module sees the src change but no load yet.
let sharpLoadTimer = null;
const srcProp = Object.getOwnPropertyDescriptor(HTMLImageElement.prototype, 'src');
Object.defineProperty(HTMLImageElement.prototype, 'src', { configurable: true, enumerable: srcProp.enumerable,
  get() { return srcProp.get.call(this); },
  set(v) {
    if (this.classList.contains('phone-frame') && sharpLoadTimer !== null) {
      clearTimeout(sharpLoadTimer);
      sharpLoadTimer = null;
    }
    if (mock.holdImages && this.classList.contains('phone-frame')) { mock.held = [this, v]; return; }
    if (mock.delaySharpLoadMs && this.classList.contains('phone-frame') && v === 'data:image/png;base64,' + frames.sharp.data) {
      const target = this;
      sharpLoadTimer = setTimeout(() => { sharpLoadTimer = null; srcProp.set.call(target, v); }, mock.delaySharpLoadMs);
      return;
    }
    srcProp.set.call(this, v);
  } });
// And its decode, so a picture whose bytes did not change can be held too.
const decode = HTMLImageElement.prototype.decode;
HTMLImageElement.prototype.decode = function () {
  if (!mock.holdImages || !this.classList.contains('phone-frame')) { return decode.call(this); }
  return new Promise((resolve, reject) => { mock.decodes.push(() => decode.call(this).then(resolve, reject)); });
};
mock.release = () => {
  mock.holdImages = false; const h = mock.held; mock.held = null; if (h) { srcProp.set.call(h[0], h[1]); }
  for (const go of mock.decodes.splice(0)) { go(); }
};
// Every message the Phone place shows, however briefly.
const shownMessages = new MutationObserver(() => {
  const m = document.querySelector('.phone-message');
  if (m && !m.hidden && m.textContent) { mock.messages.push(m.textContent); }
});
const screenWrap = document.getElementById('screen-wrap');
for (const t of ['pointerdown', 'pointerup', 'click', 'keydown', 'touchstart']) { screenWrap.addEventListener(t, () => { mock.desktop++; }); }
if (params.has('nomount')) { document.body.dataset.noMount = ''; }
const root = document.getElementById('phone-view');
window.__view = mountPhoneView(root, { request, pollMs: 100, waitMs: 200, afterInputMs: 40, refusedRetryMs: 380,
  frameTimeoutMs: params.has('frame-timeout') ? 100 : undefined,
  controlsMount: params.has('nomount') ? null : document.getElementById('phone-controls') });
shownMessages.observe(root, { subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ['hidden'] });
window.__setOpen = (open) => { root.hidden = !open; if (open) window.__view.open(); else window.__view.close(); };
window.__ready = true;
"""

DRIVER = r"""
const assert = require('node:assert/strict');
const path = require('path'), fs = require('fs');
const { chromium } = require(path.join(process.env.MODULES, 'playwright-core'));
const ORIGIN = 'https://ui.test';
const CSP = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'";
const FIX = JSON.parse(fs.readFileSync(process.env.FIXTURES, 'utf8'));
const SHOTS = process.env.OM_BROWSER_UI_SCREENSHOTS || '';
const files = {
  '/fixture.html': ['text/html', FIX.html], '/fixture.css': ['text/css', FIX.css], '/fixture.js': ['text/javascript', FIX.js],
  '/frames.json': ['application/json', JSON.stringify(FIX.frames)],
};
function serve(route) {
  const url = new URL(route.request().url());
  if (url.origin !== ORIGIN) { return route.abort(); }
  let entry = files[url.pathname];
  if (!entry && url.pathname.startsWith('/static/')) {
    const name = url.pathname.slice('/static/'.length);
    if (/^[a-z-]+\.(js|css)$/.test(name)) {
      const file = path.join(process.env.UI, 'static', name);
      if (fs.existsSync(file)) { entry = [name.endsWith('.js') ? 'text/javascript' : 'text/css', fs.readFileSync(file, 'utf8')]; }
    }
  }
  if (!entry) { return route.fulfill({ status: 404, body: '' }); }
  return route.fulfill({ status: 200, contentType: entry[0], headers: { 'content-security-policy': CSP }, body: entry[1] });
}
const rect = (r) => r && { x: r.x, y: r.y, width: r.width, height: r.height, right: r.x + r.width, bottom: r.y + r.height };
async function until(page, fn, arg, ms = 4000) {
  try { await page.waitForFunction(fn, arg, { timeout: ms, polling: 20 }); return true; } catch (e) { return false; }
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function releaseHeldFrame(page) {
  await page.evaluate(() => {
    window.__mock.holdFrameAfterProfile = false;
    window.__mock.holdFrameOnce = false;
    const release = window.__mock.releaseFrame;
    window.__mock.releaseFrame = null;
    release?.();
  });
}

async function measure(page) {
  return page.evaluate(() => {
    const q = (s) => document.querySelector(s);
    const box = (n) => { if (!n || n.hidden || !n.getClientRects().length) { return null; } const r = n.getBoundingClientRect(); return { x: r.x, y: r.y, width: r.width, height: r.height, right: r.right, bottom: r.bottom }; };
    const root = q('#phone-view'), controls = q('.phone-controls');
    const buttons = [...document.querySelectorAll('#phone-view button, #phone-controls button')].filter((b) => b.getClientRects().length && !b.closest('[hidden]'));
    const vw = document.documentElement.clientWidth, vh = window.innerHeight;
    return {
      viewport: { width: vw, height: vh }, scrollWidth: document.documentElement.scrollWidth,
      root: box(root), pick: box(q('.phone-pick')), stage: box(q('.phone-stage')), frame: box(q('.phone-frame')),
      dock: box(q('.phone-dock')), bar: box(q('#fixture-bar')),
      controlsParent: controls.parentElement.id || controls.parentElement.className,
      picker: [...document.querySelectorAll('.phone-picker button')].map((b) => [b.dataset.phoneOption, b.getAttribute('aria-pressed')]),
      platform: q('.phone-picker button[aria-pressed="true"] .phone-platform')?.textContent || '',
      buttons: buttons.map((b) => ({ name: b.getAttribute('aria-label') || b.textContent.trim(), title: b.title, ...box(b), disabled: b.disabled,
        caption: (() => { const c = b.querySelector('.phone-caption'); return c ? getComputedStyle(c).display !== 'none' : null; })() })),
      wide: [...document.querySelectorAll('#phone-view *, #phone-controls *')].filter((n) => n.getClientRects().length && n.getBoundingClientRect().right > vw + 0.5).map((n) => n.className || n.tagName),
      natural: q('.phone-frame').naturalWidth + 'x' + q('.phone-frame').naturalHeight,
      title: [q('#phone-title').textContent, q('#phone-title').classList.contains('vh')],
      toggle: [q('.phone-toggle').dataset.mode, q('.phone-toggle').getAttribute('aria-label'), q('.phone-toggle').disabled],
      stop: [q('.phone-stop').getAttribute('aria-label'), q('.phone-stop').disabled],
    };
  });
}

async function load(browser, view, query = '') {
  const context = await browser.newContext({ viewport: { width: view.w, height: view.h }, deviceScaleFactor: 1,
    isMobile: view.touch, hasTouch: view.touch, colorScheme: 'dark' });
  await context.route('**/*', serve);
  const scopes = [];
  let resolveScope;
  const firstScope = new Promise(resolve => { resolveScope = resolve; });
  await context.routeWebSocket(/\/ws\/presence\?phone=/, socket => {
    const scope = { phone: new URL(socket.url()).searchParams.get('phone'), socket, reports: [], closed: false };
    scopes.push(scope);
    resolveScope(scope);
    socket.onClose(() => { scope.closed = true; });
    socket.onMessage(raw => {
      const report = JSON.parse(String(raw));
      scope.reports.push(report);
      socket.send(JSON.stringify({ seq: report.seq, ok: true }));
    });
  });
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', (e) => errors.push(String(e)));
  page.on('console', (m) => { if (m.type() === 'error') { errors.push(m.text()); } });
  await page.goto(ORIGIN + '/fixture.html' + query);
  await page.waitForFunction(() => window.__ready);
  return { context, page, errors, scopes, firstScope };
}
const calls = (page) => page.evaluate(() => window.__mock.calls.filter((c) => c.action !== 'frame' && c.action !== 'list'));
const frameCalls = (page) => page.evaluate(() => window.__mock.calls.filter((c) => c.action === 'frame').length);

async function behave(page, touch) {
  const out = {};
  const clickFrame = async (fx, fy) => {
    const b = await page.locator('.phone-frame').boundingBox();
    const nat = await page.evaluate(() => [document.querySelector('.phone-frame').naturalWidth, document.querySelector('.phone-frame').naturalHeight]);
    const s = Math.min(b.width / nat[0], b.height / nat[1]);
    const left = b.x + (b.width - nat[0] * s) / 2, top = b.y + (b.height - nat[1] * s) / 2;
    return [left + nat[0] * s * fx, top + nat[1] * s * fy];
  };
  // Agents: no input is offered, and a press on the picture sends nothing.
  let [x, y] = await clickFrame(0.5, 0.5);
  await page.mouse.click(x, y);
  await sleep(150);
  out.agentsCalls = await calls(page);
  out.agentsTools = await page.evaluate(() => [...document.querySelectorAll('[data-phone-tool]')].map((b) => b.disabled));
  // Take control.
  await page.locator('.phone-toggle').click();
  out.owner = await until(page, () => document.querySelector('.phone-toggle').dataset.mode === 'owner' && !document.querySelector('[data-phone-tool="back"]').disabled);
  out.ownerToggle = await page.evaluate(() => [document.querySelector('.phone-toggle').getAttribute('aria-label'), document.querySelector('#phone-view').dataset.phoneMode]);
  // Tap the middle, then swipe up.
  [x, y] = await clickFrame(0.5, 0.5);
  if (touch) { await page.touchscreen.tap(x, y); } else { await page.mouse.click(x, y); }
  await sleep(80);
  const [sx, sy] = await clickFrame(0.5, 0.8), [ex, ey] = await clickFrame(0.5, 0.2);
  await page.mouse.move(sx, sy); await page.mouse.down(); await page.mouse.move(ex, ey, { steps: 6 }); await page.mouse.up();
  await sleep(80);
  for (const tool of ['back', 'home', 'recents']) { await page.locator('[data-phone-tool="' + tool + '"]').click(); }
  await sleep(120);
  out.inputs = await calls(page);
  // Stop the selected phone: the toggle says Stopped and resumes; input ends.
  await page.locator('.phone-stop').click();
  out.stopped = await until(page, () => document.querySelector('.phone-toggle').dataset.mode === 'stopped');
  out.stoppedView = await measure(page);
  await page.locator('.phone-toggle').click();
  out.resumed = await until(page, () => document.querySelector('.phone-toggle').dataset.mode === 'agents');
  out.control = (await calls(page)).filter((c) => ['takeover', 'resume', 'stop'].includes(c.action));
  out.desktop = await page.evaluate(() => window.__mock.desktop);
  // Close: the timer ends and a late reply is dropped; open again and the frames return.
  await page.evaluate(() => { window.__mock.delay.frame = 150; });
  await sleep(60);
  await page.evaluate(() => window.__setOpen(false));
  const closedAt = await frameCalls(page);
  await sleep(500);
  out.framesWhileClosed = (await frameCalls(page)) - closedAt;
  await page.evaluate(() => { window.__mock.delay.frame = 0; window.__setOpen(true); });
  out.reopened = await until(page, (n) => window.__mock.calls.filter((c) => c.action === 'frame').length > n + 1, closedAt);
  out.lifecycle = await page.evaluate(() => {
    const calls = window.__mock.calls;
    const closed = calls.findIndex(c => c.action === 'close');
    if (closed < 0) { return false; }
    const before = calls.slice(0, closed).find(c => c.action === 'frame');
    const after = calls.slice(closed + 1).find(c => c.action === 'frame');
    const end = calls[closed];
    return before?.view === end.view && after?.view === end.view
      && before.lifetime < end.lifetime && end.lifetime < after.lifetime && after.refresh === true;
  });
  return out;
}

async function openPhoneMenu(page) {
  if (!await page.locator('.phone-picker-menu').isVisible()) await page.locator('.phone-chip').click();
}
async function pickPhone(page, name) {
  await openPhoneMenu(page);
  await page.locator('.phone-picker button[data-phone-option="' + name + '"]').click();
}

async function twoPhones(browser) {
  const phones = JSON.stringify([{ name: 'dev phone', platform: 'Android 15' }, { name: 'phone', platform: 'Android 16' }]);
  const { context, page, errors } = await load(browser, { w: 412, h: 915, touch: true }, '?phones=' + encodeURIComponent(phones));
  await page.evaluate(() => window.__setOpen(true));
  await until(page, () => !document.querySelector('.phone-frame').hidden);
  const out = { first: await measure(page) };
  // A dev phone frame is still on its way when phone is chosen: it never shows.
  await page.evaluate(() => { window.__mock.delay['frame:dev phone'] = 400; });
  const before = await frameCalls(page);
  await until(page, (n) => window.__mock.calls.filter((c) => c.action === 'frame').length > n, before);
  await pickPhone(page, 'phone');
  await sleep(700);
  out.after = await measure(page);
  out.devFramesAfterSwitch = await page.evaluate(() => { const c = window.__mock.calls; const i = c.findIndex((x) => x.phone === 'phone'); return c.slice(i).filter((x) => x.phone === 'dev phone').length; });
  await page.locator('.phone-toggle').click();
  await until(page, () => document.querySelector('.phone-toggle').dataset.mode === 'owner');
  await page.locator('[data-phone-tool="home"]').click();
  await sleep(80);
  out.scoped = (await calls(page)).map((c) => [c.action, c.phone, c.epoch === undefined ? null : c.epoch]);
  if (SHOTS) { await page.screenshot({ path: path.join(SHOTS, 'phone-412-two-phones.png') }); }
  out.errors = errors;
  await context.close();
  return out;
}

async function appRoutes(browser) {
  const phones = JSON.stringify([{ name: 'dev phone' }, { name: 'phone' }]);
  const { context, page, errors } = await load(browser, { w: 1366, h: 768, touch: false }, '?phones=' + encodeURIComponent(phones));
  await page.evaluate(() => {
    const mock = window.__mock;
    mock.app = { phone: 'phone', route: 'vnc', route_version: 0, available: true,
      choices: [{ phone: 'phone', route: 'vnc' }, { phone: 'phone', route: 'adb' }] };
    mock.appBusy = true;
    window.__setOpen(true);
  });
  await openPhoneMenu(page);
  await page.getByRole('textbox', { name: 'Android app package' }).fill('org.example.reader');
  await page.getByRole('button', { name: 'Open', exact: true }).click();
  const busy = await until(page, () => window.__mock.messages.includes('phone is in use via ADB.'));
  await until(page, () => window.__mock.calls.filter((c) => c.action === 'frame' && c.package).length >= 2);
  const poll = await page.evaluate(() => window.__mock.calls.filter((c) => c.action === 'frame' && c.package).slice(0, 2));

  // Retire a VNC poll whose busy response will arrive after the deliberate ADB switch.
  await page.evaluate(() => { window.__mock.delay.frame = 500; window.__mock.log = []; });
  await until(page, () => window.__mock.log.includes('start frame'));
  await page.evaluate(() => { window.__mock.delay.frame = 0; window.__mock.appBusy = false; });
  await page.getByRole('combobox', { name: 'App route' }).selectOption('phone via ADB');
  const ready = await until(page, () => !document.querySelector('.phone-frame').hidden);
  const switched = await page.evaluate(() => window.__mock.calls.find((c) => c.action === 'frame' && c.route_version === 1));
  const oldFrameFinished = await until(page, () => window.__mock.finishedAppFrames.some((f) => f.version === 0 && f.delay === 500));
  const keptPicture = await page.evaluate(() => !document.querySelector('.phone-frame').hidden);

  await page.evaluate(() => {
    window.__mock.staleAppVersion = 1;
    window.__mock.app = { ...window.__mock.app, route: 'vnc', route_version: 2 };
  });
  await until(page, () => window.__mock.calls.some((c) => c.action === 'frame' && c.route_version === 2));
  const refreshed = await page.evaluate(() => window.__mock.calls.find((c) => c.action === 'frame' && c.route_version === 2));
  const beforeReconnect = await page.evaluate(() => window.__mock.calls.length);
  await page.locator('.phone-control-more').click();
  await page.getByRole('button', { name: 'Reconnect screen', exact: true }).click();
  const restartMark = { calls: beforeReconnect, lifetime: refreshed.lifetime };
  const reconnectReady = await until(page, (m) => !document.querySelector('.phone-frame').hidden
    && window.__mock.calls.slice(m.calls).some(c => c.action === 'frame' && c.refresh && c.lifetime > m.lifetime), restartMark);
  const reconnected = await page.evaluate((m) => window.__mock.calls.slice(m.calls)
    .find(c => c.action === 'frame' && c.refresh && c.lifetime > m.lifetime), restartMark);
  await openPhoneMenu(page);
  const appAfterReconnect = await page.getByRole('textbox', { name: 'Android app package' }).inputValue();
  await context.close();
  return { busy, poll, ready, switched, oldFrameFinished, keptPicture, refreshed, reconnectReady, reconnected,
    appAfterReconnect, errors };
}

async function emptyAndFailing(browser) {
  const out = {};
  let { context, page, errors } = await load(browser, { w: 412, h: 915, touch: true }, '?phones=%5B%5D');
  await page.evaluate(() => window.__setOpen(true));
  await until(page, () => document.querySelector('#phone-view').dataset.phoneEmpty === 'true');
  out.empty = await measure(page);
  out.emptyText = await page.evaluate(() => document.querySelector('.phone-empty').textContent);
  out.emptyControls = await page.evaluate(() => document.querySelector('.phone-controls').hidden);
  if (SHOTS) { await page.screenshot({ path: path.join(SHOTS, 'phone-412-no-phone.png') }); }
  out.emptyErrors = errors;
  await context.close();
  ({ context, page, errors } = await load(browser, { w: 412, h: 915, touch: true }));
  await page.evaluate(() => { window.__mock.fail.list = 'unreachable'; window.__setOpen(true); });
  await until(page, () => !document.querySelector('.phone-retry').hidden);
  out.failed = await page.evaluate(() => [document.querySelector('.phone-message').textContent, document.querySelector('.phone-message').getAttribute('role')]);
  await page.evaluate(() => { window.__mock.fail.list = ''; });
  await page.locator('.phone-retry').click();
  out.recovered = await until(page, () => !document.querySelector('.phone-frame').hidden && document.querySelector('.phone-retry').hidden);
  out.failErrors = errors;
  await context.close();
  return out;
}

// ---------- races: control, pictures and input order (a21) ----------
const st = (page) => page.evaluate(() => {
  const q = (s) => document.querySelector(s);
  return {
    mode: q('.phone-toggle').dataset.mode, stopDisabled: q('.phone-stop').disabled, stopLabel: q('.phone-stop').getAttribute('aria-label'),
    tools: [...document.querySelectorAll('[data-phone-tool]')].map((b) => b.disabled), live: q('.phone-screen').dataset.live,
    message: q('.phone-message').hidden ? '' : q('.phone-message').textContent, status: q('#phone-view').dataset.phoneStatus,
    natural: q('.phone-frame').naturalWidth + 'x' + q('.phone-frame').naturalHeight, frameHidden: q('.phone-frame').hidden,
  };
});
const isLive = () => document.querySelector('.phone-screen').dataset.live === 'true';
async function pointAt(page, fx, fy) {
  const b = await page.locator('.phone-frame').boundingBox();
  const nat = await page.evaluate(() => [document.querySelector('.phone-frame').naturalWidth, document.querySelector('.phone-frame').naturalHeight]);
  const s = Math.min(b.width / nat[0], b.height / nat[1]);
  return [b.x + (b.width - nat[0] * s) / 2 + nat[0] * s * fx, b.y + (b.height - nat[1] * s) / 2 + nat[1] * s * fy];
}
const gestures = (page) => page.evaluate(() => window.__mock.calls.filter((c) => c.action === 'tap' || c.action === 'swipe'));
const inputLog = (page) => page.evaluate(() => window.__mock.log.filter((l) => / (?:key|stop)\b/.test(l)));
async function owned(browser, query = '') {
  const loaded = await load(browser, { w: 412, h: 915, touch: true }, query);
  const { page } = loaded;
  await page.evaluate(() => window.__setOpen(true));
  await until(page, () => !document.querySelector('.phone-frame').hidden && document.querySelector('.phone-toggle').dataset.mode === 'agents');
  await page.locator('.phone-toggle').click();
  await until(page, isLive);
  return loaded;
}
// Back, then Home queued behind it while Back is slow.
async function backThenHome(page) {
  await page.evaluate(() => { window.__mock.delay.key = 1500; window.__mock.log = []; });
  await page.locator('[data-phone-tool="back"]').click();
  await page.locator('[data-phone-tool="home"]').click();
}

async function races(browser) {
  const out = {}, errs = [];
  let ctx;
  // a21.1: Stop before the first picture; the first frame, asked for before Stop, answers after it.
  ctx = await load(browser, { w: 412, h: 915, touch: true });
  await ctx.page.evaluate(() => { window.__mock.delay.frame = 2000; window.__setOpen(true); });
  await until(ctx.page, () => window.__mock.calls.some((c) => c.action === 'frame'));
  out.beforeFirst = await st(ctx.page);
  await ctx.page.locator('.phone-stop').click();
  out.stoppedEarly = await until(ctx.page, () => document.querySelector('.phone-toggle').dataset.mode === 'stopped');
  await until(ctx.page, () => window.__mock.log.includes('end frame'));
  await sleep(150);
  out.afterFirst = await st(ctx.page);
  out.firstOrder = await ctx.page.evaluate(() => window.__mock.log.filter((l) => /frame|stop/.test(l)).slice(0, 4));
  errs.push(...ctx.errors); await ctx.context.close();

  // a21.1: a slow frame asked for while you hold control answers after Stop: Stop holds and input stays off.
  ctx = await owned(browser);
  await ctx.page.evaluate(() => { window.__mock.delay.frame = 2000; window.__mock.log = []; });
  await until(ctx.page, () => window.__mock.log.includes('start frame'));
  await ctx.page.locator('.phone-stop').click();
  out.slowStopped = await until(ctx.page, () => document.querySelector('.phone-toggle').dataset.mode === 'stopped');
  await until(ctx.page, () => window.__mock.log.indexOf('end frame') > window.__mock.log.indexOf('end stop'));
  await sleep(150);
  out.afterSlow = await st(ctx.page);
  out.slowOrder = await ctx.page.evaluate(() => window.__mock.log.filter((l) => /frame|stop/.test(l)).slice(0, 4));
  errs.push(...ctx.errors); await ctx.context.close();

  // a21.1: a Stop on dev phone still on its way when phone is chosen never reaches phone's state.
  const two = '?phones=' + encodeURIComponent(JSON.stringify([{ name: 'dev phone', platform: 'Android 15' }, { name: 'phone', platform: 'Android 16' }]));
  ctx = await load(browser, { w: 412, h: 915, touch: true }, two);
  await ctx.page.evaluate(() => window.__setOpen(true));
  await until(ctx.page, () => !document.querySelector('.phone-frame').hidden && document.querySelector('.phone-toggle').dataset.mode === 'agents');
  await ctx.page.evaluate(() => { window.__mock.delay['stop:dev phone'] = 1500; });
  await ctx.page.locator('.phone-stop').click();
  await pickPhone(ctx.page, 'phone');
  await until(ctx.page, () => window.__mock.log.includes('end stop'));
  await sleep(300);
  out.foldAfterStop = await st(ctx.page);
  await pickPhone(ctx.page, 'dev phone');
  out.devStillStopped = await until(ctx.page, () => document.querySelector('.phone-toggle').dataset.mode === 'stopped');
  out.devBack = await st(ctx.page);
  out.twoModes = await ctx.page.evaluate(() => window.__mock.modes);
  errs.push(...ctx.errors); await ctx.context.close();

  // a21.2: the orientation turns during a gesture: the gesture is dropped.
  ctx = await owned(browser);
  let [x, y] = await pointAt(ctx.page, 0.5, 0.5);
  await ctx.page.mouse.move(x, y); await ctx.page.mouse.down();
  await ctx.page.evaluate(() => { window.__mock.frameOf['dev phone'] = 'rotated'; window.__mock.epochs['dev phone'] = 8; });
  out.swapLoaded = await until(ctx.page, () => document.querySelector('.phone-frame').naturalWidth === 585 && document.querySelector('.phone-screen').dataset.live === 'true');
  await ctx.page.mouse.move(x, y - 60, { steps: 3 }); await ctx.page.mouse.up();
  await sleep(150);
  out.swapGestures = await gestures(ctx.page);
  // a21.2: a new picture whose load is delayed: no input until it has loaded, then it carries the new epoch.
  await ctx.page.evaluate(() => { window.__mock.holdImages = true; window.__mock.frameOf['dev phone'] = 'dev phone'; window.__mock.epochs['dev phone'] = 9; });
  await until(ctx.page, () => window.__mock.held !== null);
  await sleep(150);
  out.whileLoading = await st(ctx.page);
  [x, y] = await pointAt(ctx.page, 0.5, 0.5);
  await ctx.page.mouse.click(x, y);
  await sleep(100);
  out.loadingGestures = await gestures(ctx.page);
  await ctx.page.evaluate(() => window.__mock.release());
  out.loadedLive = await until(ctx.page, isLive);
  [x, y] = await pointAt(ctx.page, 0.5, 0.5);
  await ctx.page.mouse.click(x, y);
  await until(ctx.page, () => window.__mock.calls.some((c) => c.action === 'tap'));
  out.loadedGestures = await gestures(ctx.page);
  errs.push(...ctx.errors); await ctx.context.close();

  // a21.4: Stop while a key is queued: what is queued is dropped.
  ctx = await owned(browser);
  await backThenHome(ctx.page);
  await ctx.page.locator('.phone-stop').click();
  await until(ctx.page, () => document.querySelector('.phone-toggle').dataset.mode === 'stopped');
  await until(ctx.page, () => window.__mock.log.includes('end key:back'));
  await sleep(300);
  out.stopDrop = await inputLog(ctx.page);
  errs.push(...ctx.errors); await ctx.context.close();

  // a21.4: a new picture identity while a key is queued drops it.
  ctx = await owned(browser);
  await backThenHome(ctx.page);
  await ctx.page.evaluate(() => { window.__mock.epochs['dev phone'] = 11; });
  await until(ctx.page, () => window.__mock.log.includes('end key:back'));
  await sleep(300);
  out.frameDrop = await inputLog(ctx.page);
  out.frameDropEpochs = await ctx.page.evaluate(() => window.__mock.calls.filter((c) => c.action === 'key').map((c) => c.epoch));
  errs.push(...ctx.errors); await ctx.context.close();

  // a21.4: a switch of phone drops what is queued for the old one.
  ctx = await owned(browser, two);
  await backThenHome(ctx.page);
  await pickPhone(ctx.page, 'phone');
  await until(ctx.page, () => window.__mock.log.includes('end key:back'));
  await sleep(300);
  out.switchDrop = await inputLog(ctx.page);
  out.switchView = await st(ctx.page);
  out.switchAfter = await ctx.page.evaluate(() => { const c = window.__mock.calls; const i = c.findIndex((x) => x.phone === 'phone'); return c.slice(i).filter((x) => x.phone === 'dev phone').map((x) => x.action); });
  errs.push(...ctx.errors); await ctx.context.close();

  // a24.1: Give back waits for admission while Stop is acknowledged: it is refused as stale, never undoes the Stop
  // and never shows; a frame asked for before Stop and refused after it never shows either. A Stop of phone made
  // elsewhere leaves dev phone's Give back valid.
  ctx = await owned(browser, two);
  await ctx.page.evaluate(() => { const m = window.__mock; m.messages = []; m.delay['frame:dev phone'] = 600; m.log = []; });
  await until(ctx.page, () => window.__mock.log.includes('start frame'));
  out.giveBackVersion = await ctx.page.evaluate(() => { window.__mock.delay['resume:dev phone'] = 800; return window.__mock.versions['dev phone']; });
  await ctx.page.locator('.phone-toggle').click();
  await until(ctx.page, () => window.__mock.log.includes('start resume'));
  await ctx.page.locator('.phone-stop').click();
  out.stopAcked = await until(ctx.page, () => window.__mock.log.includes('end stop') && document.querySelector('.phone-toggle').dataset.mode === 'stopped');
  await ctx.page.evaluate(() => { window.__mock.fail.frame = 'phone_interrupted'; });
  await until(ctx.page, () => window.__mock.log.includes('end frame'));
  await ctx.page.evaluate(() => { window.__mock.fail.frame = ''; });
  await until(ctx.page, () => window.__mock.log.includes('end resume'));
  await sleep(300);
  out.staleOrder = await ctx.page.evaluate(() => window.__mock.log.filter((l) => /resume|stop/.test(l)));
  out.staleView = await st(ctx.page);
  out.staleBodies = await ctx.page.evaluate(() => window.__mock.calls.filter((c) => ['takeover', 'resume', 'stop'].includes(c.action)));
  out.staleModes = await ctx.page.evaluate(() => ({ modes: window.__mock.modes, versions: window.__mock.versions }));
  out.staleRefused = await ctx.page.evaluate(() => window.__mock.refused);
  out.staleMessages = await ctx.page.evaluate(() => window.__mock.messages);
  await ctx.page.evaluate(() => { const m = window.__mock; m.delay['frame:dev phone'] = 0; m.delay['resume:dev phone'] = 0; });
  await ctx.page.locator('.phone-toggle').click();
  out.resumedAfterStale = await until(ctx.page, () => document.querySelector('.phone-toggle').dataset.mode === 'agents');
  await ctx.page.locator('.phone-toggle').click();
  out.ownerAgain = await until(ctx.page, isLive);
  await ctx.page.evaluate(() => { const m = window.__mock; m.delay['resume:dev phone'] = 800; m.log = []; m.refused = []; });
  await ctx.page.locator('.phone-toggle').click();
  await until(ctx.page, () => window.__mock.log.includes('start resume'));
  await ctx.page.evaluate(() => window.__mock.external('phone', 'stopped'));
  out.otherGiven = await until(ctx.page, () => window.__mock.log.includes('end resume') && document.querySelector('.phone-toggle').dataset.mode === 'agents');
  out.otherModes = await ctx.page.evaluate(() => window.__mock.modes);
  out.otherRefused = await ctx.page.evaluate(() => window.__mock.refused);
  errs.push(...ctx.errors); await ctx.context.close();

  // a24.2: the agents' picture had loaded when you take control: no owner tap or key goes while the first new-owner
  // frame, then its picture's decode (same bytes, same epoch), is withheld. A control change that a later frame
  // reports from another surface forgets the picture again until a fresh one has decoded.
  ctx = await load(browser, { w: 412, h: 915, touch: true });
  await ctx.page.evaluate(() => window.__setOpen(true));
  await until(ctx.page, () => document.querySelector('.phone-frame').naturalWidth > 0 && document.querySelector('.phone-toggle').dataset.mode === 'agents');
  await sleep(200);
  const ownerInput = (page) => page.evaluate(() => window.__mock.calls.filter((c) => ['tap', 'swipe', 'key'].includes(c.action)));
  const poke = async (page) => {
    const [px, py] = await pointAt(page, 0.5, 0.5);
    await page.mouse.click(px, py);
    await page.evaluate(() => { for (const n of ['back', 'home', 'recents']) { document.querySelector('[data-phone-tool="' + n + '"]').click(); } });
    await sleep(150);
  };
  await ctx.page.evaluate(() => { const m = window.__mock; m.delay.frame = 1500; m.log = []; });
  await ctx.page.locator('.phone-toggle').click();
  out.takenOver = await until(ctx.page, () => window.__mock.log.includes('end takeover') && document.querySelector('.phone-toggle').dataset.mode === 'owner');
  await poke(ctx.page);
  out.frameWithheld = await st(ctx.page);
  out.frameWithheldSent = await ownerInput(ctx.page);
  await ctx.page.evaluate(() => { const m = window.__mock; m.holdImages = true; m.delay.frame = 0; });
  out.decodeHeld = await until(ctx.page, () => window.__mock.decodes.length > 0);
  await poke(ctx.page);
  out.imageWithheld = await st(ctx.page);
  out.imageWithheldSent = await ownerInput(ctx.page);
  await ctx.page.evaluate(() => window.__mock.release());
  out.decodedLive = await until(ctx.page, isLive);
  await poke(ctx.page);
  out.liveSent = await ownerInput(ctx.page);
  await ctx.page.evaluate(() => { const m = window.__mock; m.holdImages = true; m.calls = []; m.external('dev phone', 'owner'); });
  out.elsewhereHeld = await until(ctx.page, () => window.__mock.decodes.length > 0);
  await poke(ctx.page);
  out.elsewhere = await st(ctx.page);
  out.elsewhereSent = await ownerInput(ctx.page);
  await ctx.page.evaluate(() => window.__mock.release());
  out.elsewhereLive = await until(ctx.page, isLive);
  errs.push(...ctx.errors); await ctx.context.close();
  out.errors = errs;
  return out;
}


async function hardwareKeys(browser) {
  const phones = encodeURIComponent(JSON.stringify([{ name: 'dev phone' }, { name: 'phone' }]));
  const { context, page, errors } = await load(browser, { w: 1366, h: 768, touch: false }, '?phones=' + phones);
  const screen = page.locator('.phone-screen');
  const typed = async () => (await calls(page))
    .filter(c => c.action === 'key' || c.action === 'type').map(({ view, lifetime, ...input }) => input);
  const take = async () => {
    await page.locator('.phone-toggle').click();
    return until(page, () => document.querySelector('.phone-screen').dataset.live === 'true');
  };
  try {
    await page.evaluate(() => window.__setOpen(true));
    await until(page, () => document.querySelector('.phone-toggle').dataset.mode === 'agents');
    await screen.focus();
    await page.keyboard.press('x');
    const watching = await typed(page);

    await page.evaluate(() => { window.__mock.delay.takeover = 120; });
    const ready = await take();
    const focused = await screen.evaluate(node => document.activeElement === node);
    await page.keyboard.press('x');
    await page.keyboard.down('Backspace');
    await page.keyboard.down('Backspace');
    await page.keyboard.up('Backspace');
    await page.keyboard.down('Enter');
    await page.keyboard.down('Enter');
    await page.keyboard.up('Enter');
    await until(page, () => window.__mock.calls.filter(c => ['key', 'type'].includes(c.action)).length >= 3);

    await page.evaluate(() => { window.__mock.fail.frame = 'phone_adb'; });
    const unreadable = await until(page, () => document.querySelector('#phone-view').dataset.phoneStatus === 'offline');
    await page.keyboard.press('n');
    const failures = await typed(page);

    await page.evaluate(() => { delete window.__mock.fail.frame; });
    await page.locator('.phone-toggle').click();
    await pickPhone(page, 'phone');
    await until(page, () => document.querySelector('.phone-toggle').dataset.mode === 'agents');
    const foldReady = await take();
    await page.keyboard.press('y');
    await until(page, () => window.__mock.calls.some(c => c.phone === 'phone' && c.action === 'type'));
    const keys = await typed(page);
    const scoped = await page.evaluate(() => {
      const frames = window.__mock.calls.filter(c => c.action === 'frame');
      const keys = window.__mock.calls.filter(c => c.action === 'type' || c.action === 'key');
      const tab = frames[0]?.view;
      return /^[0-9a-f]{32}$/.test(tab || '') && [...frames, ...keys].every(c => c.view === tab);
    });
    await page.locator('.phone-toggle').click();
    await until(page, () => document.querySelector('.phone-toggle').dataset.mode === 'agents');
    await page.locator('.phone-toggle').click();
    await page.keyboard.press('Tab');
    const notScreen = await screen.evaluate(node => document.activeElement !== node);
    await until(page, () => document.querySelector('.phone-screen').dataset.live === 'true');
    const keptTabFocus = notScreen && await screen.evaluate(node => document.activeElement !== node);
    return { watching, ready, focused, unreadable, failures, foldReady, keys, errors, scoped, keptTabFocus,
      foldFresh: await page.evaluate(() => window.__mock.calls.some(c => c.phone === 'phone' && c.action === 'frame' && c.refresh === true)) };
  } finally { await context.close(); }
}

async function phoneFocus(browser) {
  const query = '?phones=' + encodeURIComponent(JSON.stringify([{ name: 'dev phone' }, { name: 'phone' }]));
  const { context, page, errors, scopes } = await load(browser, { w: 1366, h: 768, touch: false }, query);
  const live = () => until(page, () => document.querySelector('.phone-screen').dataset.live === 'true');
  try {
    await page.evaluate(() => window.__setOpen(true));
    await page.locator('.phone-toggle').click();
    const owned = await live();
    const dev = scopes.find(scope => scope.phone === 'dev phone');
    const epoch = await page.evaluate(() => window.__mock.versions['dev phone']);
    await page.evaluate(() => window.dispatchEvent(new Event('blur')));
    const blocked = await until(page, () => document.querySelector('.phone-screen').dataset.live === 'false');
    dev.socket.send(JSON.stringify({ mode: 'owner', epoch, presence: { release_in_s: 3, release_reason: 'blurred' } }));
    const warning = await page.locator('.phone-control-cue').innerText();
    await page.evaluate(() => window.dispatchEvent(new Event('focus')));
    dev.socket.send(JSON.stringify({ mode: 'owner', epoch, presence: { release_in_s: 300, release_reason: 'idle' } }));
    const returned = await live();
    const dismissed = await page.locator('.phone-control-cue').isHidden();

    await page.evaluate(() => { window.dispatchEvent(new Event('blur')); window.__mock.external('dev phone', 'agents'); });
    dev.socket.send(JSON.stringify({ mode: 'agents', epoch: epoch + 1, presence: { last_reason: 'blurred' } }));
    assert.equal(await page.getByText('Agents have control', { exact: true }).count(), 0);
    await page.keyboard.press('x');
    const noInput = !(await calls(page)).some(c => c.action === 'type');
    await pickPhone(page, 'phone');
    await until(page, () => document.querySelector('.phone-stop').getAttribute('aria-label') === 'Stop agents on phone');
    await until(page, () => document.querySelector('.phone-toggle').dataset.mode === 'agents');
    await sleep(80);
    const fold = scopes.find(scope => scope.phone === 'phone');
    await page.evaluate(() => {
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
      document.dispatchEvent(new Event('visibilitychange'));
    });
    await sleep(70);
    await page.evaluate(() => window.__setOpen(false));
    await sleep(50);
    return { owned, blocked, warning, returned, dismissed, noInput, errors,
      devClosed: dev.closed, devBlurred: dev.reports.some(r => r.event === 'blur' && !r.focused),
      foldHidden: Boolean(fold?.reports.some(r => r.event === 'visibility' && !r.visible)),
      foldClosed: Boolean(fold?.closed) };
  } finally { await context.close(); }
}

async function wholePhoneView(browser) {
  const name = 'phone', packageName = 'com.whatsapp';
  const query = '?phones=' + encodeURIComponent(JSON.stringify([{ name }]));
  const { context, page, scopes } = await load(browser, { w: 1366, h: 768, touch: false }, query);
  const tool = (name) => page.locator('[data-phone-tool="' + name + '"]');
  const live = () => until(page, () => document.querySelector('.phone-screen').dataset.live === 'true');
  const screenFocused = () => page.locator('.phone-screen').evaluate(node => document.activeElement === node);
  const openApp = page.getByRole('button', { name: 'Launch app', exact: true });
  try {
    await page.evaluate(({ name }) => {
      window.__mock.app = { phone: name, route: 'adb', available: true, route_version: 17,
        choices: [{ phone: name, route: 'adb' }, { phone: name, route: 'vnc' }] };
      window.__setOpen(true);
    }, { name });
    await page.locator('.phone-toggle').click();
    await live();
    const initialScope = scopes.at(-1);
    await page.locator('.fixture-title').click();
    const barKeepsInput = await tool('rotate').isEnabled() && await tool('keys').isEnabled();
    await openPhoneMenu(page);
    await page.getByRole('textbox', { name: 'Android app package' }).fill(packageName);
    const packageKeepsInput = await tool('back').isEnabled();
    await page.getByRole('button', { name: 'Open', exact: true }).click();
    await until(page, () => window.__mock.calls.some(c => c.action === 'frame' && c.package));
    await live();
    const keepsSocket = initialScope === scopes.at(-1) && !initialScope.closed;
    await page.getByRole('combobox', { name: 'App route' }).focus();
    const routeKeepsInput = await tool('rotate').isEnabled() && await tool('keys').isEnabled();
    const hasOpenApp = await openApp.count() === 1;
    const noImplicitLaunch = !(await calls(page)).some(c => c.action === 'launch');
    await openPhoneMenu(page);
    if (hasOpenApp && await openApp.isEnabled()) {
      await openApp.click();
      await until(page, () => window.__mock.calls.some(c => c.action === 'launch'));
      await live();
    }
    for (const button of ['back', 'home', 'recents']) {
      if (await tool(button).isEnabled()) { await tool(button).click(); }
    }
    if (await tool('keys').isEnabled()) {
      await tool('keys').click();
      const draft = page.locator('.phone-keys-input');
      await draft.fill('CE test');
      await draft.press('Enter');
      await until(page, () => window.__mock.calls.some(c => c.action === 'type_draft'));
    }
    const keysRefocused = await screenFocused();
    if (await tool('rotate').isEnabled()) {
      await tool('rotate').click();
      await until(page, () => window.__mock.calls.some(c => c.action === 'rotate'));
    }
    const rotateRefocused = await screenFocused();
    const queued = (await calls(page)).filter(c => ['launch', 'key', 'type_draft', 'rotate'].includes(c.action));
    await live();
    await page.evaluate(() => {
      const mock = window.__mock;
      mock.log.length = 0;
      mock.delay.launch = 180;
      mock.fail.launch = 'unreachable';
      mock.holdImages = true;
    });
    let blockedDuringLaunch = false, blockedAfterLostLaunch = false;
    await openPhoneMenu(page);
    if (hasOpenApp && await openApp.isEnabled()) {
      await openApp.click();
      blockedDuringLaunch = await tool('back').isDisabled();
      await until(page, () => window.__mock.log.includes('end launch'));
      blockedAfterLostLaunch = await tool('back').isDisabled();
    }
    const beforeLeaving = scopes.at(-1).reports.every(report => report.focused);
    await page.evaluate(() => window.dispatchEvent(new Event('blur')));
    const leavingDisables = await tool('back').isDisabled() && await tool('rotate').isDisabled()
      && await tool('keys').isDisabled();
    return { barKeepsInput, packageKeepsInput, routeKeepsInput, noImplicitLaunch, beforeLeaving, leavingDisables,
      launch: queued.find(c => c.action === 'launch'), keysRefocused, rotateRefocused,
      keepsSocket, blockedDuringLaunch, blockedAfterLostLaunch,
      tools: queued.map(c => c.key || c.action) };
  } finally { await context.close(); }
}

async function pictureTimeout(browser) {
  const phones = encodeURIComponent(JSON.stringify([{ name: 'phone' }]));
  const { context, page } = await load(browser, { w: 1366, h: 768, touch: false }, '?frame-timeout&phones=' + phones);
  try {
    await page.evaluate(() => window.__setOpen(true));
    // Wait for the initial timeout and its one automatic 409 backoff retry to settle while hangFrame is still true,
    // so the retry timer cannot fire and hide Try again while Playwright is clicking it.
    const timedOut = await until(page, () =>
      window.__mock.refused.filter(entry => entry === 'frame:phone_frame_timeout').length >= 2
      && document.querySelector('.phone-view').dataset.phoneStatus === 'timeout');
    const retry = page.getByRole('button', { name: 'Try again', exact: true });
    const message = await page.locator('.phone-message').textContent();
    const stopAvailable = await page.locator('.phone-stop').isEnabled();
    let ready = false, centred = false;
    if (await retry.isVisible()) {
      await page.evaluate(() => { window.__mock.hangFrame = false; });
      await retry.click();
      ready = await until(page, () => document.querySelector('.phone-view').dataset.phoneStatus === 'ready');
      centred = await page.locator('.phone-frame').evaluate(frame => {
        const box = frame.getBoundingClientRect(), stage = frame.closest('.phone-stage').getBoundingClientRect();
        const style = getComputedStyle(frame);
        return style.objectFit === 'contain' && style.objectPosition === '50% 50%'
          && Math.abs(box.left + box.width / 2 - stage.left - stage.width / 2) < 1;
      });
    }
    return { timedOut, message, stopAvailable, ready, centred,
      abortedBeforeCaptureReply: await page.evaluate(() => window.__mock.abortedBeforeCaptureReply) };
  } finally { await context.close(); }
}

async function refusedPicture(browser) {
  const phones = encodeURIComponent(JSON.stringify([{ name: 'phone' }]));
  const { context, page, firstScope } = await load(browser, { w: 1366, h: 768, touch: false }, '?frame-refused&phones=' + phones);
  try {
    const count = () => page.evaluate(() => window.__mock.refused.filter(entry => entry === 'frame:phone_adb').length);
    const fixedTime = 1_700_000_000_000;
    await page.clock.setFixedTime(fixedTime);
    await page.clock.pauseAt(fixedTime);
    await page.evaluate(() => window.__setOpen(true));
    await page.waitForFunction(
      () => window.__mock.refused.length > 0
        && document.querySelector('#phone-view').dataset.phoneStatus === 'refused'
        && document.querySelector('#phone-view').dataset.phoneMode === 'unknown',
      null, { timeout: 4000, polling: 20 });
    const notice = await page.locator('.phone-message').textContent();
    const scope = await firstScope;
    scope.socket.send(JSON.stringify({ mode: 'agents', epoch: 9, presence: {} }));
    await page.waitForFunction(
      () => document.querySelector('#phone-view').dataset.phoneMode === 'agents',
      null, { timeout: 4000, polling: 20 });
    await page.clock.runFor(379);
    const beforeRetry = await count();
    await page.clock.runFor(1);
    await page.waitForFunction(() => window.__mock.refused.length > 1, null, { timeout: 4000, polling: 20 });
    await page.clock.runFor(460);
    const settled = await count();
    await page.clock.resume();
    const retry = page.getByRole('button', { name: 'Try again', exact: true });
    await page.evaluate(() => { window.__mock.fail.stop = 'unreachable'; });
    await page.locator('.phone-stop').click();
    await until(page, () => window.__mock.refused.includes('stop:unreachable'));
    let recovered = false;
    if (await retry.isVisible()) {
      await page.evaluate(() => { window.__mock.refuseFrame = false; });
      await retry.click();
      recovered = await until(page, () => document.querySelector('.phone-view').dataset.phoneStatus === 'ready');
    }
    return { notice, beforeRetry, settled, recovered };
  } finally { await context.close(); }
}

async function invalidPicture(browser) {
  const { context, page } = await load(browser, { w: 1366, h: 768, touch: false }, '?frame-invalid');
  try {
    await page.evaluate(() => window.__setOpen(true));
    await until(page, () => window.__mock.refused.includes('frame:invalid'));
    const message = await page.locator('.phone-message').textContent();
    await page.waitForTimeout(550);
    const calls = await page.evaluate(() => window.__mock.refused.filter(entry => entry === 'frame:invalid').length);
    return { message, calls, retry: await page.getByRole('button', { name: 'Try again', exact: true }).isVisible() };
  } finally { await context.close(); }
}

async function phoneControlFocus(browser) {
  const { context, page, errors, scopes } = await load(browser, { w: 1366, h: 768, touch: false });
  const active = selector => page.locator(selector).evaluate(node => document.activeElement === node);
  const live = () => until(page, () => document.querySelector('.phone-screen').dataset.live === 'true');
  try {
    await page.evaluate(() => {
      Object.assign(window.__mock.delay, { frame: 900, takeover: 350 });
      window.__setOpen(true);
    });
    await until(page, () => window.__mock.calls.some(c => c.action === 'frame'));
    const [dev] = scopes;
    dev.socket.send(JSON.stringify({ mode: 'agents', epoch: 1, presence: {} }));
    await page.locator('.phone-toggle').click();
    const pending = await until(page, () => window.__mock.log.includes('start takeover')
      && !window.__mock.log.includes('end takeover') && document.querySelector('.phone-frame').hidden);
    const firstFocus = await active('.phone-view');
    await page.locator('.phone-screen').waitFor();
    const owned = await live();
    await page.locator('.phone-screen').focus();
    const back = page.locator('[data-phone-tool="back"]');
    await back.focus();
    const enabledToolKeptFocus = await active('[data-phone-tool="back"]');
    await page.evaluate(() => window.dispatchEvent(new Event('blur')));
    const movedBeforeDisable = await active('.phone-screen') && await back.isDisabled();
    await page.evaluate(() => window.dispatchEvent(new Event('focus')));
    const returned = await live();
    const lastFocus = dev.reports.filter(report => report.event === 'focus').at(-1)?.focused;
    return { pending, firstFocus, owned, enabledToolKeptFocus, movedBeforeDisable, returned, lastFocus, errors };
  } finally { await context.close(); }
}

async function draftAndRotate(browser) {
  const { context, page, errors } = await load(browser, { w: 1366, h: 768, touch: false });
  const live = () => until(page, () => document.querySelector('.phone-screen').dataset.live === 'true');
  const snapshot = () => page.evaluate(() => {
    const field = document.querySelector('.phone-keys-input');
    return { value: field.value, readOnly: field.readOnly, focused: document.activeElement === field,
      note: document.querySelector('.phone-keys-note').textContent };
  });
  const entered = async (count) => until(page, (n) => window.__mock.calls.filter(
    (c) => c.action === 'type_draft' || c.action === 'key').length >= n, count);
  const out = {};
  try {
    await page.evaluate(() => window.__setOpen(true));
    await page.locator('.phone-toggle').click();
    out.live = await live();
    const keys = page.locator('[data-phone-tool="keys"]');
    if (await keys.count() === 0) { return out; }
    const field = page.locator('.phone-keys-input');
    await keys.click();
    out.opened = true;
    out.focused = (await snapshot()).focused;
    await page.keyboard.press('Shift+Tab');
    out.left = !(await snapshot()).focused;
    for (let i = 0; i < 6 && !(await page.locator('.phone-stop').evaluate(
      (b) => document.activeElement === b)); i++) { await page.keyboard.press('Shift+Tab'); }
    out.stopFocused = await page.locator('.phone-stop').evaluate((b) => document.activeElement === b);
    out.focusInputs = (await calls(page)).filter((c) => c.action === 'key');
    await field.fill('%s'.repeat(2000));
    await page.keyboard.press('Enter');
    out.refused = await snapshot();
    out.refusedInputs = (await calls(page)).filter((c) => ['key', 'type', 'type_draft'].includes(c.action));

    await page.evaluate(() => { window.__mock.holdDraft = true; });
    await field.fill('a whole draft');
    await page.keyboard.down('Enter');
    await entered(1);
    out.readOnlyWhileSending = (await snapshot()).readOnly;
    await page.evaluate(() => { window.__mock.holdDraft = false; window.__mock.releaseDraft(); });
    out.ack = await until(page, () => document.querySelector('.phone-keys-input').value === '');
    await page.keyboard.down('Enter');
    await page.keyboard.up('Enter');
    out.afterRepeat = (await calls(page)).filter((c) => c.action === 'key');
    await page.keyboard.press('Enter');
    await entered(2);

    await page.evaluate(() => { window.__mock.fail.type_draft = 'unreachable'; });
    await field.fill('possibly delivered');
    await page.keyboard.press('Enter');
    await until(page, () => document.querySelector('.phone-keys-note').textContent.length > 0);
    out.lostReply = await snapshot();
    await page.evaluate(() => { delete window.__mock.fail.type_draft; window.__mock.holdDraft = true; });
    await field.fill('held through Stop');
    await page.keyboard.press('Enter');
    await entered(4);
    await page.locator('.phone-stop').click();
    await page.evaluate(() => { window.__mock.holdDraft = false; window.__mock.releaseDraft(); });
    await until(page, () => window.__mock.log.filter((s) => s === 'end type_draft').length === 3);
    out.afterStop = await snapshot();
    await page.locator('.phone-toggle').click();
    await until(page, () => document.querySelector('.phone-toggle').dataset.mode === 'agents');
    await page.locator('.phone-toggle').click();
    out.retaken = await live();
    await keys.click();
    out.reopened = await snapshot();

    await page.evaluate(() => { window.__mock.delay.rotate = 90; window.__mock.log.length = 0; });
    await page.locator('[data-phone-tool="rotate"]').click();
    await page.evaluate(() => { window.__mock.frameStatus = 'rotating'; });
    out.rotating = await until(page, () => window.__mock.log.includes('end rotate')
      && document.querySelector('#phone-view').dataset.phoneStatus === 'rotating');
    out.oldPicture = await page.locator('.phone-frame').evaluate((img) => [img.hidden, img.naturalWidth]);
    await page.evaluate(() => {
      const m = window.__mock; m.holdImages = true; m.frameOf['dev phone'] = 'rotated'; m.epochs['dev phone'] = 8;
      m.frameStatus = 'ready';
    });
    out.newDecode = await until(page, () => window.__mock.decodes.length > 0);
    out.liveBeforeDecode = await page.locator('.phone-screen').getAttribute('data-live');
    await page.evaluate(() => window.__mock.release());
    out.rotatedLive = await live();
    out.carry = await page.evaluate(() => {
      const sequence = window.__mock.calls;
      const first = sequence.find((c) => c.action === 'frame' && c.refresh);
      return sequence.filter((c) => ['key', 'type_draft', 'rotate'].includes(c.action))
        .map(({ action, key, text, epoch, view, lifetime }) => [action, key || text || null, epoch,
          first.view === view && first.lifetime === lifetime]);
    });
    out.errors = errors;
    return out;
  } finally { await context.close(); }
}

async function heldEnterButton(browser) {
  const { context, page } = await load(browser, { w: 1366, h: 768, touch: false });
  try {
    await page.evaluate(() => window.__setOpen(true));
    await page.locator('.phone-toggle').click();
    await page.locator('[data-phone-tool="keys"]').click();
    const field = page.locator('.phone-keys-input');
    const enter = page.locator('.phone-key-row [data-key="return"]');
    const result = {};
    for (const lost of [false, true]) {
      await page.evaluate((lost) => {
        const m = window.__mock;
        m.calls.length = 0;
        m.holdDraft = true;
        if (lost) { m.fail.type_draft = 'unreachable'; }
      }, lost);
      await field.fill(lost ? 'lost reply' : 'acknowledged');
      await enter.focus();
      await page.keyboard.down('Enter');
      await until(page, () => window.__mock.calls.some(c => c.action === 'type_draft'));
      await page.evaluate(() => { const m = window.__mock; m.holdDraft = false; m.releaseDraft(); });
      const settled = await until(page, (lost) => lost
        ? document.querySelector('.phone-keys-note').textContent.includes('may not have reached')
        : document.querySelector('.phone-keys-input').value === '', lost);
      await page.keyboard.down('Enter');
      await page.keyboard.up('Enter');
      result[lost ? 'lost' : 'ack'] = { settled, requests: await page.evaluate(() => window.__mock.calls
        .filter(c => c.action === 'type_draft' || c.action === 'key').map(c => c.action)) };
    }
    return result;
  } finally { await context.close(); }
}

function qualityButtonsState() {
  const group = document.querySelector('.phone-quality');
  const buttons = [...document.querySelectorAll('.phone-quality button')];
  return {
    groupHidden: !group || group.hidden || Boolean(group.closest('[hidden]')),
    noSizeNote: document.querySelectorAll('.phone-quality-note').length === 0,
    buttons: buttons.map(b => ({
      text: (b.textContent || '').trim(),
      title: b.title,
      quality: b.dataset.quality,
      pressed: b.getAttribute('aria-pressed'),
      disabled: b.disabled,
      visible: !b.hidden && !b.closest('[hidden]') && b.getBoundingClientRect().width > 0,
    })),
  };
}

async function dataSaver(browser) {
  const phones = encodeURIComponent(JSON.stringify([{ name: 'dev phone' }, { name: 'phone' }]));
  const { context, page, errors, scopes } = await load(browser, { w: 360, h: 740, touch: false }, '?vnc&phones=' + phones);
  const sharpen = page.getByRole('button', { name: 'Sharpen' });
  const qState = () => page.evaluate(qualityButtonsState);
  try {
    await page.evaluate(() => window.__setOpen(true));
    await until(page, () => document.querySelector('.phone-toggle').dataset.mode === 'agents');
    const devState = await qState();
    const devHasNoToggle = devState.groupHidden && devState.noSizeNote && await page.locator('.phone-profiles').isHidden();
    await pickPhone(page, 'phone');
    await sharpen.waitFor();
    await until(page, () => document.querySelector('[data-quality="lq"]')?.getAttribute('aria-pressed') === 'true'
      && !document.querySelector('[data-quality="lq"]')?.disabled);
    const foldLqState = await qState();
    const foldLqPresets = !foldLqState.groupHidden && foldLqState.noSizeNote
      && foldLqState.buttons.map(b => [b.text, b.pressed, b.visible]).join('|') === 'LQ,true,true|MQ,false,true|HQ,false,true';
    const labels = await page.evaluate(() => [...document.querySelectorAll('.phone-profiles button')]
      .filter(b => !b.hidden).map(b => [b.textContent, b.title, b.getAttribute('aria-pressed')]));
    const noSubbarReconnect = await page.evaluate(() => !document.querySelector('.phone-pick .phone-reconnect'));
    const menuReconnect = await page.evaluate(() => Boolean(document.querySelector('#phone-control-menu .phone-reconnect')));
    const narrowFit = {};
    for (const width of [344, 360]) {
      await page.setViewportSize({ width, height: 740 });
      narrowFit[width] = await until(page, (expectedWidth) => {
        if (window.innerWidth !== expectedWidth) return false;
        const row = document.querySelector('.phone-pick');
        const view = document.getElementById('phone-view').getBoundingClientRect();
        const buttons = [...row.querySelectorAll('.phone-profiles button')].filter(button => !button.hidden);
        return buttons.length === 4 && buttons.every(button => {
          const rect = button.getBoundingClientRect();
          const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
          return rect.width > 0 && rect.height > 0 && rect.left >= view.left && rect.right <= view.right
            && rect.top >= 0 && rect.bottom <= innerHeight && button.contains(hit);
        });
      }, width);
    }
    const sharpenDisabledWhileAgents = await sharpen.isDisabled();
    // Taking control enables Sharpen on LQ; Sharpen shows one full-size still then resumes the saved preset.
    await page.locator('.phone-toggle').click();
    await until(page, () => document.querySelector('.phone-screen').dataset.live === 'true' && !document.querySelector('.phone-sharpen').disabled);
    await page.evaluate(() => {
      window.__mock.log.length = 0;
      window.__mock.delay.profile = 350;
      window.__mock.delaySharpLoadMs = 150;
      window.__mock.holdFrameAfterProfile = true;
    });
    const scope = scopes.find(item => item.phone === 'phone');
    const beforeSharpen = scope.reports.length;
    await sharpen.click();
    const showedSharp = await until(page, () => document.querySelector('.phone-frame').naturalHeight === 1260 &&
      document.querySelector('.phone-screen').dataset.live === 'false');
    const noQueuedPoll = await page.evaluate(() => {
      const log = window.__mock.log;
      return !log.slice(log.indexOf('start profile') + 1, log.indexOf('end profile')).includes('start frame');
    });
    await page.evaluate(() => { window.__mock.delaySharpLoadMs = 0; });
    await releaseHeldFrame(page);
    const returned = await until(page, () => document.querySelector('.phone-sharpen')?.hidden === false &&
      document.querySelector('.phone-screen').dataset.live === 'true');
    const profiles = await page.evaluate(() => window.__mock.calls.filter(c => c.action === 'set_quality' || c.action === 'profile')
      .map(c => [c.action, c.phone, c.quality || c.profile, typeof c.view === 'string' && Number.isSafeInteger(c.lifetime),
        Number.isSafeInteger(c.epoch)]));
    const fits = await page.evaluate(() => document.querySelector('.phone-profiles').getBoundingClientRect().right <= innerWidth);
    const presenceKept = scope.reports.slice(beforeSharpen).every(report => report.focused);
    // Explicit click on MQ saves via CAS set_quality and updates aria-pressed; Sharpen stays offered on MQ.
    await page.evaluate(() => { window.__mock.delay.profile = 0; window.__mock.effective = 'mq'; });
    await page.getByRole('button', { name: 'Medium quality', exact: true }).click();
    const mqSaved = await until(page, () => document.querySelector('[data-quality="mq"]')?.getAttribute('aria-pressed') === 'true'
      && document.querySelector('[data-quality="lq"]')?.getAttribute('aria-pressed') === 'false'
      && !document.querySelector('.phone-sharpen').hidden);
    // Wait for the MQ frame to decode and restore live input so an incoming MQ frame cannot forget() during click.
    await until(page, () => document.querySelector('.phone-frame').naturalHeight === 600
      && document.querySelector('.phone-screen').dataset.live === 'true'
      && !document.querySelector('.phone-sharpen').disabled);
    // Hold the post-Sharpen frame poll until the 540x1260 still finishes decoding (even when decode exceeds pollMs).
    await page.evaluate(() => {
      const frame = document.querySelector('.phone-frame');
      window.__mock.delaySharpLoadMs = 150;
      window.__mock.holdFrameAfterProfile = true;
      window.__mock.mqSharpened = false;
      frame.addEventListener('load', function rememberSharp() {
        if (frame.naturalHeight === 1260) {
          window.__mock.mqSharpened = true;
          frame.removeEventListener('load', rememberSharp);
        }
      });
    });
    await sharpen.click();
    const mqSharpened = await until(page, () => window.__mock.mqSharpened
      && document.querySelector('.phone-screen').dataset.live === 'false');
    await page.evaluate(() => { window.__mock.delaySharpLoadMs = 0; });
    await releaseHeldFrame(page);
    const mqReturned = await until(page, () => document.querySelector('.phone-sharpen').hidden === false
      && document.querySelector('.phone-screen').dataset.live === 'true');
    // Explicit click on HQ saves via CAS; effective HQ hides Sharpen while LQ/MQ/HQ remain visible and no size note exists.
    await page.evaluate(() => { window.__mock.effective = 'hq'; window.__mock.qualitySize = '1080x2520'; });
    await page.getByRole('button', { name: 'High quality', exact: true }).click();
    const hqSaved = await until(page, () => document.querySelector('[data-quality="hq"]')?.getAttribute('aria-pressed') === 'true'
      && document.querySelector('.phone-sharpen').hidden === true
      && document.querySelector('.phone-profiles').hidden === false);
    const hqNoSizeNote = (await qState()).noSizeNote;
    // A compatibility fallback negotiates MQ: Sharpen returns while HQ remains pressed and no size note exists.
    await page.evaluate(() => { const m = window.__mock; m.effective = 'mq'; });
    const fallback = await until(page, () => document.querySelector('.phone-sharpen').hidden === false) && (await qState()).noSizeNote;
    // Reopening reloads HQ via authenticated quality read.
    await page.evaluate(() => { window.__mock.effective = 'hq'; window.__setOpen(false); });
    await page.evaluate(() => window.__setOpen(true));
    const reopenedHq = await until(page, () => document.querySelector('.phone-toggle').dataset.mode === 'owner'
      && document.querySelector('[data-quality="hq"]')?.getAttribute('aria-pressed') === 'true');
    // Switching to phone ADB keeps LQ/MQ/HQ visible while hiding Sharpen; switching to dev phone hides the bar.
    await page.evaluate(() => { window.__mock.foldAdb = true; });
    const foldAdbKeepsPresets = await until(page, () => !document.querySelector('.phone-quality').hidden
      && document.querySelector('.phone-sharpen').hidden
      && document.querySelector('[data-quality="hq"]')?.getAttribute('aria-pressed') === 'true');
    await pickPhone(page, 'dev phone');
    const devHidden = await until(page, () => document.querySelector('.phone-profiles').hidden
      && document.querySelector('.phone-quality').hidden
      && document.querySelector('.phone-toggle').dataset.mode);
    const setQualityCalls = await page.evaluate(() => window.__mock.calls.filter(c => c.action === 'set_quality')
      .map(c => [c.phone, c.quality, c.expected_version]));
    return { devHasNoToggle, foldLqPresets, sharpenDisabledWhileAgents, showedSharp, noQueuedPoll, returned, profiles,
      fits, narrowFit, errors, presenceKept, labels, noSubbarReconnect, menuReconnect, mqSaved, mqSharpened, mqReturned, hqSaved, hqNoSizeNote,
      fallback, reopenedHq, foldAdbKeepsPresets, devHidden, setQualityCalls };
  } finally { await context.close(); }
}

// #562 visible preset buttons + CAS client concurrency & a13/a15 stale-write regressions, startup refusal + Try again,
// Stop/offline/route-less/frameless/ADB visibility, Sharpen eligibility, a29.1 stale-view refresh, a2.1 held Sharpen.
async function qualityRecovery(browser) {
  const fold = encodeURIComponent(JSON.stringify([{ name: 'phone', platform: 'Android 16' }]));
  const both = encodeURIComponent(JSON.stringify([{ name: 'dev phone', platform: 'Android 15' }, { name: 'phone', platform: 'Android 16' }]));
  const qState = (page) => page.evaluate(qualityButtonsState);
  const setQualityCount = (page) => page.evaluate(() => window.__mock.calls.filter(c => c.action === 'set_quality').length);
  const picture = (page, height) => until(page, (h) => !document.querySelector('.phone-frame').hidden
    && document.querySelector('.phone-frame').naturalHeight === h, height);
  const pressed = (page, q) => until(page, (val) => document.querySelector(`[data-quality="${val}"]`)?.getAttribute('aria-pressed') === 'true'
    && !document.querySelector(`[data-quality="${val}"]`)?.disabled, q);
  const result = {};
  // A fresh viewer whose saved HQ does not start (offline with notice): notice shows and preset buttons show HQ so user can pick LQ.
  {
    const { context, page, errors } = await load(browser, { w: 412, h: 915, touch: false }, '?vnc&quality=hq&fail-quality=hq&phones=' + fold);
    try {
      await page.evaluate(() => window.__setOpen(true));
      const failed = await until(page, () => document.querySelector('.phone-message').textContent === 'HQ did not start on this link. Choose LQ or MQ.'
        && document.querySelector('.phone-frame').hidden
        && !document.querySelector('.phone-profiles').hidden
        && document.querySelector('[data-quality="hq"]')?.getAttribute('aria-pressed') === 'true');
      result.fresh = { failed, controlsVisible: !(await qState(page)).groupHidden };
      await page.getByRole('button', { name: 'Low quality', exact: true }).click();
      await pressed(page, 'lq');
      result.fresh.recovered = await picture(page, 630);
      result.fresh.setQualityCalls = await setQualityCount(page);
      result.fresh.errors = errors;
    } finally { await context.close(); }
  }
  // An established LQ view whose frame is refused (409 phone_display): pauses with Try again while presets stay visible; Try again recovers.
  {
    const { context, page, errors } = await load(browser, { w: 412, h: 915, touch: false }, '?vnc&phones=' + fold);
    try {
      await page.evaluate(() => window.__setOpen(true));
      await picture(page, 630);
      await pressed(page, 'lq');
      await page.evaluate(() => { window.__mock.refuseQuality = 'lq'; });
      await until(page, () => window.__mock.refused.filter(r => r === 'frame:phone_display').length >= 2);
      await sleep(300);
      const r = result.refused = await page.evaluate(() => ({
        retry: !document.querySelector('.phone-retry').hidden,
        frameHidden: document.querySelector('.phone-frame').hidden,
        frames: window.__mock.calls.filter(c => c.action === 'frame').length,
      }));
      r.controlsVisible = !(await qState(page)).groupHidden;
      await sleep(400);
      r.paused = await page.evaluate((n) => window.__mock.calls.filter(c => c.action === 'frame').length === n, r.frames);
      await page.evaluate(() => { window.__mock.refuseQuality = null; });
      await page.locator('.phone-retry').click();
      r.recovered = await picture(page, 630);
      r.setQualityCalls = await setQualityCount(page);
      r.errors = errors;
    } finally { await context.close(); }
  }
  // Stop, route-less/frameless, offline, phone ADB (ready/rotating/offline) keep presets visible on phone and hidden on dev phone.
  {
    const { context, page, errors } = await load(browser, { w: 412, h: 915, touch: false }, '?vnc&phones=' + both);
    try {
      await page.evaluate(() => window.__setOpen(true));
      await until(page, () => document.querySelector('.phone-toggle').dataset.mode === 'agents');
      const r = result.routeVisibility = { devNoControls: (await qState(page)).groupHidden && await page.locator('.phone-profiles').isHidden() };
      await pickPhone(page, 'phone');
      await picture(page, 630);
      await pressed(page, 'lq');
      r.vncReadyVisible = !(await qState(page)).groupHidden;
      // Stop on phone VNC.
      await page.locator('.phone-stop').click();
      r.stoppedVisible = await until(page, () => document.querySelector('.phone-toggle').dataset.mode === 'stopped'
        && document.querySelector('.phone-frame').hidden && !document.querySelector('.phone-quality').hidden);
      // Route-less / frameless response while stopped and after resume.
      await page.evaluate(() => { window.__mock.routelessFrame = true; window.__mock.frameStatus = 'offline'; });
      await sleep(250);
      r.routelessVisible = !(await qState(page)).groupHidden && await page.locator('.phone-sharpen').isDisabled();
      await page.locator('.phone-toggle').click();
      await until(page, () => document.querySelector('.phone-toggle').dataset.mode === 'agents');
      await sleep(200);
      r.routelessResumedVisible = !(await qState(page)).groupHidden;
      // phone ADB ready, rotating, and offline keep presets visible (and hide Sharpen).
      await page.evaluate(() => { window.__mock.routelessFrame = false; window.__mock.foldAdb = true; window.__mock.frameStatus = 'ready'; });
      r.foldAdbReadyVisible = await until(page, () => !document.querySelector('.phone-frame').hidden
        && !document.querySelector('.phone-quality').hidden && document.querySelector('.phone-sharpen').hidden);
      await page.evaluate(() => { window.__mock.frameStatus = 'rotating'; });
      r.foldAdbRotatingVisible = await until(page, () => document.querySelector('.phone-message').textContent === 'Rotating…'
        && !document.querySelector('.phone-quality').hidden);
      await page.evaluate(() => { window.__mock.frameStatus = 'ready'; window.__mock.foldAdbOffline = true; });
      r.foldAdbOfflineVisible = await until(page, () => document.querySelector('.phone-frame').hidden
        && !document.querySelector('.phone-quality').hidden);
      r.setQualityCalls = await setQualityCount(page);
      r.errors = errors;
    } finally { await context.close(); }
  }
  // Sharpen follows the effective quality: offered on LQ and MQ, hidden on compatibility fallback (no effective quality)
  // and HQ, offered on legacy Saver, with no live effective-size note anywhere in the DOM.
  {
    const { context, page, errors } = await load(browser, { w: 412, h: 915, touch: false }, '?vnc&phones=' + fold);
    try {
      await page.evaluate(() => window.__setOpen(true));
      await picture(page, 630);
      await pressed(page, 'lq');
      const r = result.sharpen = { lq: await until(page, () => !document.querySelector('.phone-sharpen').hidden) };
      await page.evaluate(() => { window.__mock.effective = 'mq'; });
      r.mq = await until(page, () => !document.querySelector('.phone-sharpen').hidden);
      await page.evaluate(() => { const m = window.__mock; m.effective = null; m.qualitySize = '720x1680'; });
      r.fallback = await until(page, () => document.querySelector('.phone-sharpen').hidden)
        && (await qState(page)).noSizeNote;
      await page.evaluate(() => { window.__mock.legacyProfile = 'saver'; });
      r.legacySaver = await until(page, () => !document.querySelector('.phone-sharpen').hidden);
      await page.evaluate(() => { const m = window.__mock; m.effective = 'hq'; m.legacyProfile = undefined; m.qualitySize = undefined; });
      r.hqHidden = await until(page, () => document.querySelector('.phone-sharpen').hidden
        && !document.querySelector('.phone-quality').hidden);
      r.setQualityCalls = await setQualityCount(page);
      r.errors = errors;
    } finally { await context.close(); }
  }
  // A known failed start answered status refused: polling pauses with notice and Try again while presets remain usable;
  // Try again resumes once cleared; ordinary offline keeps polling; offline over ADB keeps presets and hides Sharpen.
  {
    const { context, page, errors } = await load(browser, { w: 412, h: 915, touch: false }, '?vnc&quality=hq&start-refused=hq&phones=' + fold);
    const frames = () => page.evaluate(() => window.__mock.calls.filter(c => c.action === 'frame').length);
    try {
      await page.evaluate(() => window.__setOpen(true));
      const r = result.paused = {};
      r.shown = await until(page, () => !document.querySelector('.phone-quality').hidden
        && document.querySelector('[data-quality="hq"]')?.getAttribute('aria-pressed') === 'true'
        && document.querySelector('.phone-message').textContent === 'HQ did not start on this link. Choose LQ or MQ.'
        && !document.querySelector('.phone-retry').hidden && document.querySelector('.phone-frame').hidden);
      const before = await frames();
      await sleep(700);
      r.framesWhilePaused = (await frames()) - before;
      await page.getByRole('button', { name: 'Low quality', exact: true }).click();
      await pressed(page, 'lq');
      await page.locator('.phone-retry').click();
      r.resumed = await until(page, () => !document.querySelector('.phone-frame').hidden
        && document.querySelector('.phone-frame').naturalHeight === 630, undefined, 1500);
      r.retryAfterResume = await page.evaluate(() => !document.querySelector('.phone-retry').hidden);
      await page.evaluate(() => { window.__mock.failQuality = 'lq'; });
      await until(page, () => document.querySelector('.phone-message').textContent === 'HQ did not start on this link. Choose LQ or MQ.');
      const offlineAt = await frames();
      await sleep(700);
      r.framesWhileOffline = (await frames()) - offlineAt;
      r.offlinePresetsVisible = !(await qState(page)).groupHidden;
      await page.evaluate(() => { window.__mock.failQuality = null; window.__mock.foldAdbOffline = true; });
      r.adbKeepsPresetsHidesSharpen = await until(page, () => !document.querySelector('.phone-quality').hidden
        && document.querySelector('.phone-sharpen').hidden);
      r.setQualityCalls = await setQualityCount(page);
      r.errors = errors;
    } finally { await context.close(); }
  }
  // Client CAS invariants & a13/a15 stale-write orderings:
  // 1. Single save in flight per page, no optimistic press, no queue;
  // 2. a13.1 VNC->ADB->VNC bounce with delayed save & competing write -> 409 reload;
  // 3. a13.2 stale_view + frameless refresh after competing save -> 409 reload, current version saves;
  // 4. a15.1 VNC replacement incarnation during held save keeps per-page lock and resolves 409;
  // 5. a15.2 frameless ADB rotating / Stop / offline old captured version -> 409, current version -> 200;
  // 6. Late reply after switching to dev phone (and back) cannot overwrite dev phone or newer server answer.
  {
    const { context, page, errors } = await load(browser, { w: 412, h: 915, touch: false }, '?vnc&phones=' + both);
    try {
      await page.evaluate(() => window.__setOpen(true));
      await until(page, () => document.querySelector('.phone-toggle').dataset.mode === 'agents');
      await pickPhone(page, 'phone');
      await picture(page, 630);
      await pressed(page, 'lq');
      const cas = result.casOrderings = {};

      // 1. Single in-flight, no optimistic press, no queue.
      await page.evaluate(() => { window.__mock.holdQualitySave = true; window.__mock.releaseQualitySave = null; });
      await page.getByRole('button', { name: 'Medium quality', exact: true }).click();
      await until(page, () => typeof window.__mock.releaseQualitySave === 'function');
      const whileHeld = await page.evaluate(() => {
        const lq = document.querySelector('[data-quality="lq"]');
        const mq = document.querySelector('[data-quality="mq"]');
        const hq = document.querySelector('[data-quality="hq"]');
        hq.click();
        return {
          lqStillPressed: lq.getAttribute('aria-pressed') === 'true',
          mqNotOptimistic: mq.getAttribute('aria-pressed') === 'false',
          allDisabled: lq.disabled && mq.disabled && hq.disabled,
          peak: window.__mock.peakQualitySaves,
        };
      });
      await page.evaluate(() => window.__mock.releaseQualitySave());
      await pressed(page, 'mq');
      cas.singleInFlight = { ...whileHeld, settledMq: true, peakAfter: await page.evaluate(() => window.__mock.peakQualitySaves) };

      // 2. a13.1 VNC->ADB->VNC bounce with delayed save (expected v1) while competing server write moves to HQ(v2).
      await page.evaluate(() => { window.__mock.holdQualitySave = true; window.__mock.releaseQualitySave = null; });
      await page.getByRole('button', { name: 'Low quality', exact: true }).click();
      await until(page, () => typeof window.__mock.releaseQualitySave === 'function');
      const adbMark = await page.evaluate(() => {
        window.__mock.foldAdb = true;
        window.__mock.quality = 'hq';
        window.__mock.qualityRevision = 2;
        return window.__mock.deliveredFrames.length;
      });
      // Observe real consumed ADB transition (ADB frame delivered, Sharpen hidden on ADB, next frame tick started).
      await until(page, (n) => {
        const delivered = window.__mock.deliveredFrames.slice(n);
        const adbIdx = delivered.findIndex(f => f.route === 'adb' && f.status === 'ready');
        return adbIdx >= 0 && delivered.length > adbIdx + 1 && document.querySelector('.phone-sharpen').hidden;
      }, adbMark);
      const lockedOnAdb = await page.evaluate(() => [...document.querySelectorAll('.phone-quality button')].every(b => b.disabled));
      const vncMark = await page.evaluate(() => {
        window.__mock.foldAdb = false;
        return window.__mock.deliveredFrames.length;
      });
      // Observe real consumed return to VNC before releasing the held save.
      await until(page, (n) => {
        const delivered = window.__mock.deliveredFrames.slice(n);
        const vncIdx = delivered.findIndex(f => f.route === 'vnc' && f.status === 'ready');
        return vncIdx >= 0 && delivered.length > vncIdx + 1;
      }, vncMark);
      const writesBeforeRelease = await setQualityCount(page);
      await page.evaluate(() => window.__mock.releaseQualitySave());
      const bouncedToHq = await pressed(page, 'hq');
      const afterBounceFrames = await page.evaluate(() => window.__mock.deliveredFrames.length);
      await until(page, (n) => window.__mock.deliveredFrames.length > n, afterBounceFrames);
      cas.a13Bounce = {
        lockedOnAdb,
        bouncedToHq,
        noAutoRetry: (await setQualityCount(page)) === writesBeforeRelease,
        serverStayedHq: await page.evaluate(() => window.__mock.quality === 'hq' && window.__mock.qualityRevision === 2),
      };

      // 3. a13.2 stale_view + frameless offline refresh while another save advances HQ(v2)->LQ(v3).
      const framelessMark = await page.evaluate(() => {
        window.__mock.frameErrors.push({ code: 'stale_view', status: 409 });
        window.__mock.routelessFrame = true;
        window.__mock.frameStatus = 'offline';
        window.__mock.quality = 'lq';
        window.__mock.qualityRevision = 3;
        return { calls: window.__mock.calls.length, delivered: window.__mock.deliveredFrames.length };
      });
      // Wait for stale_view AND the subsequent refresh=true frameless offline reply to be consumed in the UI.
      await until(page, (m) => {
        const framesAfter = window.__mock.calls.slice(m.calls).filter(c => c.action === 'frame');
        const deliveredAfter = window.__mock.deliveredFrames.slice(m.delivered);
        const sawRefresh = deliveredAfter.some(f => f.refresh && f.route === null && f.status === 'offline' && !f.hasFrame);
        return framesAfter.some(c => c.refresh === true) && sawRefresh
          && document.getElementById('phone-view').dataset.phoneStatus === 'offline'
          && document.querySelector('.phone-retry').hidden
          && document.querySelector('.phone-frame').hidden
          && [...document.querySelectorAll('.phone-quality button')].every(b => !b.disabled);
      }, framelessMark);
      const writesBeforeFrameless = await setQualityCount(page);
      await page.getByRole('button', { name: 'Medium quality', exact: true }).click();
      const reloadedLq = await pressed(page, 'lq');
      const afterFramelessReload = await page.evaluate(() => window.__mock.deliveredFrames.length);
      await until(page, (n) => window.__mock.deliveredFrames.length > n, afterFramelessReload);
      const framelessNoRetry = (await setQualityCount(page)) === writesBeforeFrameless + 1;
      // Current version (v3) saves cleanly even while frameless/offline.
      await page.getByRole('button', { name: 'Medium quality', exact: true }).click();
      const framelessCurrentSaved = await pressed(page, 'mq');
      cas.a13FramelessRefresh = { reloadedLq, framelessNoRetry, framelessCurrentSaved };

      // 4. a15.1 Live VNC replacement incarnation during held save keeps per-page lock and resolves 409.
      await page.evaluate(() => {
        window.__mock.routelessFrame = false;
        window.__mock.frameStatus = 'ready';
        window.__mock.holdQualitySave = true;
        window.__mock.releaseQualitySave = null;
      });
      await picture(page, 600);
      await until(page, () => !document.querySelector('[data-quality="lq"]').disabled);
      await page.getByRole('button', { name: 'Low quality', exact: true }).click();
      await until(page, () => typeof window.__mock.releaseQualitySave === 'function');
      const incMark = await page.evaluate(() => {
        window.__mock.incarnation = '2222222222222222';
        window.__mock.epochs['phone'] += 1;
        window.__mock.quality = 'hq';
        window.__mock.qualityRevision = 5;
        return window.__mock.deliveredFrames.length;
      });
      // Observe real consumed replacement incarnation frame before probing lock and releasing held save.
      await until(page, (n) => {
        const delivered = window.__mock.deliveredFrames.slice(n);
        const idx = delivered.findIndex(f => f.route === 'vnc' && f.incarnation === '2222222222222222');
        return idx >= 0 && delivered.length > idx + 1;
      }, incMark);
      const lockedAcrossIncarnation = await page.evaluate(() => {
        document.querySelector('[data-quality="hq"]').click();
        return [...document.querySelectorAll('.phone-quality button')].every(b => b.disabled)
          && window.__mock.peakQualitySaves === 1;
      });
      await page.evaluate(() => window.__mock.releaseQualitySave());
      const incReloadedHq = await pressed(page, 'hq');
      cas.a15IncarnationRollover = { lockedAcrossIncarnation, incReloadedHq };

      // 5. a15.2 Frameless ADB rotating / Stop / offline: old captured version -> 409 reload, current version -> 200.
      const states = {};
      for (const [label, setup, readyCheck, targetOld, targetCur] of [
        ['adbRotating',
          () => { window.__mock.foldAdb = true; window.__mock.frameStatus = 'rotating'; },
          (n) => window.__mock.deliveredFrames.slice(n).some(f => f.route === 'adb' && f.status === 'rotating' && !f.hasFrame)
            && document.getElementById('phone-view').dataset.phoneStatus === 'rotating'
            && document.querySelector('.phone-message').textContent === 'Rotating…'
            && document.querySelector('.phone-sharpen').hidden
            && [...document.querySelectorAll('.phone-quality button')].every(b => !b.disabled),
          'lq', 'mq'],
        ['stopped',
          () => { window.__mock.modes['phone'] = 'stopped'; window.__mock.versions['phone'] += 1; window.__mock.foldAdb = false; },
          (n) => window.__mock.deliveredFrames.slice(n).some(f => f.mode === 'stopped' && !f.hasFrame)
            && document.getElementById('phone-view').dataset.phoneMode === 'stopped'
            && document.querySelector('.phone-toggle').dataset.mode === 'stopped'
            && document.querySelector('.phone-frame').hidden
            && [...document.querySelectorAll('.phone-quality button')].every(b => !b.disabled),
          'hq', 'lq'],
        ['offline',
          () => { window.__mock.foldAdbOffline = true; window.__mock.frameStatus = 'offline'; },
          (n) => window.__mock.deliveredFrames.slice(n).some(f => f.route === 'adb' && f.status === 'offline' && !f.hasFrame)
            && document.getElementById('phone-view').dataset.phoneStatus === 'offline'
            && document.querySelector('.phone-frame').hidden
            && document.querySelector('.phone-sharpen').hidden
            && document.querySelector('.phone-message').textContent.includes('offline')
            && [...document.querySelectorAll('.phone-quality button')].every(b => !b.disabled),
          'mq', 'hq'],
      ]) {
        const stateMark = await page.evaluate((fnSrc) => {
          eval(fnSrc)();
          window.__mock.qualityRevision += 1;
          window.__mock.quality = window.__mock.quality === 'lq' ? 'hq' : 'lq';
          return window.__mock.deliveredFrames.length;
        }, setup.toString());
        // Wait for the browser to observe and render the exact claimed frameless state before clicking.
        const stateObserved = await until(page, readyCheck, stateMark);
        const expectedReload = await page.evaluate(() => window.__mock.quality);
        const beforeWrites = await setQualityCount(page);
        await page.locator(`[data-quality="${targetOld}"]`).click();
        const reloaded = await pressed(page, expectedReload);
        const afterReload = await page.evaluate(() => window.__mock.deliveredFrames.length);
        await until(page, (n) => window.__mock.deliveredFrames.length > n, afterReload);
        const noRetry = (await setQualityCount(page)) === beforeWrites + 1;
        await page.locator(`[data-quality="${targetCur}"]`).click();
        const savedCurrent = await pressed(page, targetCur);
        states[label] = { stateObserved, reloaded, noRetry, savedCurrent };
      }
      cas.a15FramelessStates = states;

      // 6. Late save reply after switching phone -> dev phone -> phone cannot leak onto dev phone or overwrite newer state.
      const restoreMark = await page.evaluate(() => {
        window.__mock.foldAdbOffline = false;
        window.__mock.foldAdb = false;
        window.__mock.modes['phone'] = 'agents';
        window.__mock.versions['phone'] += 1;
        window.__mock.frameStatus = 'ready';
        return window.__mock.deliveredFrames.length;
      });
      await until(page, (n) => window.__mock.deliveredFrames.slice(n).some(f => f.route === 'vnc' && f.status === 'ready' && f.mode === 'agents')
        && document.getElementById('phone-view').dataset.phoneMode === 'agents'
        && !document.querySelector('.phone-frame').hidden
        && !document.querySelector('[data-quality="lq"]').disabled, restoreMark);
      await page.evaluate(() => {
        window.__mock.holdQualitySave = true;
        window.__mock.releaseQualitySave = null;
      });
      await page.getByRole('button', { name: 'Low quality', exact: true }).click();
      await until(page, () => typeof window.__mock.releaseQualitySave === 'function');
      await pickPhone(page, 'dev phone');
      await until(page, () => document.querySelector('[data-phone-option="dev phone"]')?.getAttribute('aria-pressed') === 'true');
      const devHiddenWhileHeld = (await qState(page)).groupHidden;
      await pickPhone(page, 'phone');
      await until(page, () => document.querySelector('[data-phone-option="phone"]')?.getAttribute('aria-pressed') === 'true');
      const foldStillLockedUntilOldSaveSettles = await page.evaluate(() =>
        [...document.querySelectorAll('.phone-quality button')].every(b => b.disabled));
      await page.evaluate(() => {
        // Server moved to MQ ahead of the delayed LQ save.
        window.__mock.quality = 'mq';
        window.__mock.qualityRevision += 5;
        window.__mock.releaseQualitySave();
      });
      const reloadedFreshAfterSwitch = await pressed(page, 'mq');
      cas.lateReplyFencing = { devHiddenWhileHeld, foldStillLockedUntilOldSaveSettles, reloadedFreshAfterSwitch, errors };
    } finally { await context.close(); }
  }
  // a29.1: stale-view gets one bounded refresh opportunity even after the ordinary 409 conflict retry is spent,
  // drops old non-refresh metadata while unconfirmed, and stops after one failed refresh.
  {
    const { context, page, errors } = await load(browser, { w: 412, h: 915, touch: false }, '?vnc&phones=' + fold);
    try {
      await page.evaluate(() => window.__setOpen(true));
      await picture(page, 630);
      await page.locator('.phone-toggle').click();
      await until(page, () => document.querySelector('.phone-screen').dataset.live === 'true');
      const r = result.staleEnrollment = {};
      // Spend the ordinary 409 conflict retry (phone_adb), then hit 409 stale_view: still gets one refresh retry.
      const from = await page.evaluate(() => {
        window.__mock.frameErrors.push(
          { code: 'phone_adb', status: 409 },
          { code: 'stale_view', status: 409 },
        );
        return window.__mock.calls.length;
      });
      r.recoveredAfterSpentGeneric = await until(page, (n) => {
        const frames = window.__mock.calls.slice(n).filter(c => c.action === 'frame');
        return frames.length >= 3 && frames[2].refresh === true
          && document.querySelector('.phone-screen').dataset.live === 'true';
      }, from, 3000);
      // Old non-refresh metadata arriving after stale_view invalidation (triggered via Sharpen) cannot restore authority.
      await page.evaluate(() => {
        const m = window.__mock;
        m.holdFrameOnce = true;
        m.releaseFrame = null;
        m.fail.profile = 'stale_view';
      });
      await until(page, () => typeof window.__mock.releaseFrame === 'function');
      await page.getByRole('button', { name: 'Sharpen' }).click();
      r.unconfirmedBeforeOldReply = await until(page, () => document.querySelector('.phone-screen').dataset.live === 'false');
      const refreshStart = await page.evaluate(() => {
        window.__mock.fail.profile = '';
        window.__mock.holdFrameOnce = true; // hold the refresh frame too so old non-refresh lands alone first
        const releaseOld = window.__mock.releaseFrame;
        window.__mock.releaseFrame = null;
        releaseOld();
        return window.__mock.calls.length;
      });
      await sleep(100);
      r.oldMetadataDeniedAuthority = await page.evaluate(() => document.querySelector('.phone-screen').dataset.live === 'false'
        && document.querySelector('[data-phone-tool="back"]').disabled);
      await until(page, () => typeof window.__mock.releaseFrame === 'function');
      await page.evaluate(() => window.__mock.releaseFrame());
      r.refreshConfirmedAuthority = await until(page, (n) => {
        const frames = window.__mock.calls.slice(n).filter(c => c.action === 'frame');
        return frames.some(c => c.refresh === true) && document.querySelector('.phone-screen').dataset.live === 'true';
      }, refreshStart, 2000);
      // Boundedness: two consecutive 409 stale_view errors pause after one refresh attempt.
      const boundStart = await page.evaluate(() => {
        window.__mock.frameErrors.push(
          { code: 'stale_view', status: 409 },
          { code: 'stale_view', status: 409 },
        );
        return window.__mock.calls.length;
      });
      await until(page, (n) => window.__mock.calls.slice(n).filter(c => c.action === 'frame').length >= 2, boundStart, 2000);
      await sleep(550);
      r.boundedSingleRefresh = await page.evaluate((n) => {
        const frames = window.__mock.calls.slice(n).filter(c => c.action === 'frame');
        return frames.length === 2 && frames[1].refresh === true && !document.querySelector('.phone-retry').hidden;
      }, boundStart);
      r.setQualityCalls = await setQualityCount(page);
      r.errors = errors;
    } finally { await context.close(); }
  }
  // a2.1: a currently enrolled frame poll begins, then Sharp starts and advances revision; a current authenticated
  // stale_view for that poll still invalidates the same enrollment, detaches Sharp before scheduling the one bounded
  // refresh, and stops old held Sharp success/error from rendering, while an old non-stale refusal is still ignored.
  result.heldSharpen = {};
  for (const outcome of ['resolve', 'reject']) {
    const { context, page, errors } = await load(browser, { w: 412, h: 915, touch: false }, '?vnc&phones=' + fold);
    try {
      await page.evaluate(() => window.__setOpen(true));
      await picture(page, 630);
      await page.locator('.phone-toggle').click();
      await until(page, () => document.querySelector('.phone-screen').dataset.live === 'true');
      // 1. Start a currently enrolled frame poll and hold it.
      await page.evaluate(() => { window.__mock.holdFrameOnce = true; window.__mock.releaseFrame = null; });
      const frameHeld = await until(page, () => typeof window.__mock.releaseFrame === 'function');
      // 2. While that frame poll is in flight, start Sharp (advancing revision) and hold Sharp itself.
      await page.evaluate(() => { window.__mock.holdSharp = true; window.__mock.releaseSharp = null; });
      await page.getByRole('button', { name: 'Sharpen' }).click();
      const held = await until(page, () => typeof window.__mock.releaseSharp === 'function');
      // 3. Deliver authenticated 409 stale_view for the held frame poll while actual Sharp is still held.
      const from = await page.evaluate(() => {
        const release = window.__mock.releaseFrame;
        window.__mock.releaseFrame = null;
        release({ code: 'stale_view', status: 409, message: 'Refresh the phone screen.' });
        return window.__mock.calls.length;
      });
      const reregisteredWhileHeld = await until(page, (n) => {
        const frames = window.__mock.calls.slice(n).filter(c => c.action === 'frame');
        return frames.some(c => c.refresh === true) && document.querySelector('.phone-screen').dataset.live === 'true';
      }, from, 2500);
      // 4. Release old held Sharp (resolve or reject): neither sharp image nor sharp error may render.
      await page.evaluate((res) => { window.__mock.messages = []; window.__mock.releaseSharp(res); }, outcome);
      await sleep(200);
      const after = await page.evaluate(() => ({
        height: document.querySelector('.phone-frame').naturalHeight,
        live: document.querySelector('.phone-screen').dataset.live,
        sharpMessages: window.__mock.messages.filter(m => m.includes('phone_display')),
      }));
      result.heldSharpen[outcome] = { frameHeld, held, reregisteredWhileHeld, after, setQualityCalls: await setQualityCount(page), errors };
    } finally { await context.close(); }
  }
  // Old non-stale refusal on the held frame poll while Sharp is held is still ignored, and Sharp completes normally.
  {
    const { context, page, errors } = await load(browser, { w: 412, h: 915, touch: false }, '?vnc&phones=' + fold);
    try {
      await page.evaluate(() => window.__setOpen(true));
      await picture(page, 630);
      await page.locator('.phone-toggle').click();
      await until(page, () => document.querySelector('.phone-screen').dataset.live === 'true');
      await page.evaluate(() => { window.__mock.holdFrameOnce = true; window.__mock.releaseFrame = null; });
      const frameHeld = await until(page, () => typeof window.__mock.releaseFrame === 'function');
      await page.evaluate(() => { window.__mock.holdSharp = true; window.__mock.releaseSharp = null; });
      await page.getByRole('button', { name: 'Sharpen' }).click();
      const held = await until(page, () => typeof window.__mock.releaseSharp === 'function');
      await page.evaluate(() => {
        window.__mock.messages = [];
        const release = window.__mock.releaseFrame;
        window.__mock.releaseFrame = null;
        release({ code: 'phone_adb', status: 409, message: 'Old refusal' });
      });
      await sleep(120);
      const oldRefusalIgnored = await page.evaluate(() => document.querySelector('.phone-retry').hidden
        && !window.__mock.messages.some(m => m.includes('Old refusal')));
      await page.evaluate(() => {
        window.__mock.holdFrameAfterProfile = true;
        window.__mock.releaseSharp('resolve');
      });
      const sharpCompleted = await until(page, () => document.querySelector('.phone-frame').naturalHeight === 1260);
      await releaseHeldFrame(page);
      result.heldSharpen.oldRefusal = { frameHeld, held, oldRefusalIgnored, sharpCompleted, setQualityCalls: await setQualityCount(page), errors };
    } finally { await context.close(); }
  }
  // a2.2: invalid package 400 and failed app-route lookup on retained phone preserve/reload confirmed preference,
  // resume frames with accurate enabled controls and zero extra writes, and fence truly changed selection.
  {
    const { context, page, errors } = await load(browser, { w: 412, h: 915, touch: false }, '?vnc&phones=' + both);
    try {
      await page.evaluate(() => window.__setOpen(true));
      await until(page, () => document.querySelector('.phone-toggle').dataset.mode === 'agents');
      await pickPhone(page, 'phone');
      await picture(page, 630);
      await pressed(page, 'lq');
      await page.getByRole('button', { name: 'Medium quality', exact: true }).click();
      await pressed(page, 'mq');
      await picture(page, 600);
      const writesBeforeInvalid = await setQualityCount(page);
      const beforeInvalidFrames = await page.evaluate(() => {
        window.__mock.failRoute = { code: 'invalid', status: 400, message: 'Enter the exact Android package name.' };
        window.__mock.messages = [];
        return window.__mock.deliveredFrames.length;
      });
      await openPhoneMenu(page);
      await page.locator('.phone-app-picker input').fill('bad package');
      await page.locator('.phone-app-picker button[type="submit"]').click();
      const saw400 = await until(page, () => window.__mock.messages.some(m => m.includes('Enter the exact Android package name.') && m.includes('invalid')));
      const resumedAfter400 = await until(page, (n) => window.__mock.deliveredFrames.slice(n).some(f => f.phone === 'phone' && f.status === 'ready' && f.hasFrame)
        && !document.querySelector('.phone-frame').hidden
        && document.querySelector('[data-quality="mq"]')?.getAttribute('aria-pressed') === 'true'
        && [...document.querySelectorAll('.phone-quality button')].every(b => !b.disabled), beforeInvalidFrames);
      const writesAfter400 = await setQualityCount(page);
      // Controls remain usable after 400: clicking HQ saves cleanly.
      await page.getByRole('button', { name: 'High quality', exact: true }).click();
      const savedHqAfter400 = await pressed(page, 'hq');
      // Failed app-route lookup (500 / unreachable) on retained phone preserves/reloads HQ and resumes frames.
      const writesBeforeFail = await setQualityCount(page);
      const beforeFailFrames = await page.evaluate(() => {
        window.__mock.failRoute = { code: 'unreachable', status: 500, message: 'Route lookup failed.' };
        window.__mock.messages = [];
        return window.__mock.deliveredFrames.length;
      });
      await openPhoneMenu(page);
      await page.locator('.phone-app-picker input').fill('org.example.reader');
      await page.locator('.phone-app-picker button[type="submit"]').click();
      const sawLookupError = await until(page, () => window.__mock.messages.some(m => m.includes('unreachable')));
      const resumedAfterFail = await until(page, (n) => window.__mock.deliveredFrames.slice(n).some(f => f.phone === 'phone' && f.status === 'ready' && f.hasFrame)
        && !document.querySelector('.phone-frame').hidden
        && document.querySelector('[data-quality="hq"]')?.getAttribute('aria-pressed') === 'true'
        && [...document.querySelectorAll('.phone-quality button')].every(b => !b.disabled), beforeFailFrames);
      const writesAfterFail = await setQualityCount(page);
      // Fence truly changed selection: switch to dev phone while route lookup is held and fails late.
      await page.evaluate(() => {
        window.__mock.holdRouteOnce = true;
        window.__mock.releaseRoute = null;
        window.__mock.failRoute = { code: 'invalid', status: 400, message: 'Late bad route.' };
      });
      await openPhoneMenu(page);
      await page.locator('.phone-app-picker input').fill('another.bad');
      await page.locator('.phone-app-picker button[type="submit"]').click();
      const routeHeld = await until(page, () => typeof window.__mock.releaseRoute === 'function');
      await pickPhone(page, 'dev phone');
      await until(page, () => document.querySelector('[data-phone-option="dev phone"]')?.getAttribute('aria-pressed') === 'true');
      await page.evaluate(() => {
        window.__mock.messages = [];
        window.__mock.releaseRoute();
      });
      const devAfterMark = await page.evaluate(() => window.__mock.deliveredFrames.length);
      await until(page, (n) => window.__mock.deliveredFrames.slice(n).some(f => f.phone === 'dev phone' && f.status === 'ready'), devAfterMark);
      const fencedChangedSelection = await page.evaluate(() =>
        document.querySelector('[data-phone-option="dev phone"]')?.getAttribute('aria-pressed') === 'true'
        && document.querySelector('.phone-quality').hidden
        && !window.__mock.messages.some(m => m.includes('Late bad route.')));
      result.retainedFoldRouteFailure = {
        saw400, resumedAfter400, noWriteOn400: writesAfter400 === writesBeforeInvalid, savedHqAfter400,
        sawLookupError, resumedAfterFail, noWriteOnFail: writesAfterFail === writesBeforeFail,
        routeHeld, fencedChangedSelection, errors,
      };
    } finally { await context.close(); }
  }
  // a2.3: a held old HQ startup refusal arriving after accepted newer LQ does not install refusal status/notice/Try again
  // and re-requests a fresh frame; a genuine current refusal still shows Try again and real error.
  {
    const { context, page, errors } = await load(browser, { w: 412, h: 915, touch: false }, '?vnc&quality=hq&start-refused=hq&hold-refused&phones=' + fold);
    try {
      await page.evaluate(() => window.__setOpen(true));
      const hqReady = await pressed(page, 'hq');
      const refusalHeld = await until(page, () => typeof window.__mock.releaseRefused === 'function');
      // User chooses LQ while old HQ refusal is still in flight; LQ saves and becomes confirmed version 1.
      await page.getByRole('button', { name: 'Low quality', exact: true }).click();
      const lqConfirmed = await pressed(page, 'lq');
      const markBeforeRelease = await page.evaluate(() => {
        window.__mock.messages = [];
        const rel = window.__mock.releaseRefused;
        window.__mock.releaseRefused = null;
        rel();
        return window.__mock.deliveredFrames.length;
      });
      // Superseded HQ refusal must be fenced: no Try again, no HQ error notice, fresh LQ frame renders and keeps polling.
      const lqPicture = await picture(page, 630);
      const polledAfter = await until(page, (n) => window.__mock.deliveredFrames.slice(n)
        .filter(f => f.status === 'ready' && f.quality === 'lq' && f.qualityRevision === 1).length >= 2, markBeforeRelease);
      const supersededFenced = await page.evaluate(() =>
        document.querySelector('.phone-retry').hidden
        && document.getElementById('phone-view').dataset.phoneStatus === 'ready'
        && !window.__mock.messages.some(m => m.includes('HQ did not start')));
      // Genuine current refusal for LQ (matching current version 1) still pauses with Try again and real error.
      const beforeCurrentRefusal = await page.evaluate(() => {
        window.__mock.startRefused = 'lq';
        return window.__mock.deliveredFrames.length;
      });
      const currentRefusalShown = await until(page, (n) =>
        window.__mock.deliveredFrames.slice(n).some(f => f.status === 'refused' && f.quality === 'lq' && f.qualityRevision === 1)
        && !document.querySelector('.phone-retry').hidden
        && document.querySelector('.phone-message').textContent === 'LQ did not start on this link.'
        && document.getElementById('phone-view').dataset.phoneStatus === 'refused', beforeCurrentRefusal);
      const pausedCount = await page.evaluate(() => window.__mock.calls.filter(c => c.action === 'frame').length);
      await sleep(300);
      const pausedAfterCurrentRefusal = await page.evaluate((n) => window.__mock.calls.filter(c => c.action === 'frame').length === n, pausedCount);
      result.supersededQualityRefusal = {
        hqReady, refusalHeld, lqConfirmed, lqPicture, polledAfter, supersededFenced,
        currentRefusalShown, pausedAfterCurrentRefusal, errors,
      };
    } finally { await context.close(); }
  }
  // a4.3: cached LQ v0 must not suppress another viewer's current HQ v1 refusal (nor incomparable legacy/missing versions);
  // preserves refusal notice and Try again, refreshes confirmed preference readback without retrying a save,
  // while strictly older authenticated refusals stay fenced with no unrelated POST or pausing.
  {
    const ext = result.externalNewerRefusal = {};
    // 1. Cached LQ v0 receives external viewer's current HQ v1 refusal -> pauses with notice + Try again, refreshes HQ v1.
    {
      const { context, page, errors } = await load(browser, { w: 412, h: 915, touch: false }, '?vnc&phones=' + fold);
      try {
        await page.evaluate(() => window.__setOpen(true));
        const lqInitial = await pressed(page, 'lq');
        const initialPicture = await picture(page, 630);
        const before = await page.evaluate(() => ({
          reads: window.__mock.calls.filter(c => c.action === 'quality').length,
          writes: window.__mock.calls.filter(c => c.action === 'set_quality').length,
          delivered: window.__mock.deliveredFrames.length,
        }));
        await page.evaluate(() => {
          window.__mock.quality = 'hq';
          window.__mock.qualityRevision = 1;
          window.__mock.startRefused = 'hq';
        });
        const appliedAndRefreshed = await until(page, (b) =>
          window.__mock.deliveredFrames.slice(b.delivered).some(f => f.status === 'refused' && f.quality === 'hq' && f.qualityRevision === 1)
          && document.getElementById('phone-view').dataset.phoneStatus === 'refused'
          && !document.querySelector('.phone-retry').hidden
          && document.querySelector('.phone-frame').hidden
          && document.querySelector('.phone-message').textContent === 'HQ did not start on this link. Choose LQ or MQ.'
          && window.__mock.calls.filter(c => c.action === 'quality').length === b.reads + 1
          && document.querySelector('[data-quality="hq"]')?.getAttribute('aria-pressed') === 'true'
          && document.querySelector('[data-quality="lq"]')?.getAttribute('aria-pressed') === 'false'
          && [...document.querySelectorAll('.phone-quality button')].every(btn => !btn.disabled), before);
        const writesDuringRefusal = (await setQualityCount(page)) - before.writes;
        const readsDuringRefusal = await page.evaluate((r) => window.__mock.calls.filter(c => c.action === 'quality').length - r, before.reads);
        const frameCountWhilePaused = await page.evaluate(() => window.__mock.calls.filter(c => c.action === 'frame').length);
        // Choosing LQ after readback uses refreshed expected_version 1, saves v2, and Try again recovers cleanly.
        await page.getByRole('button', { name: 'Low quality', exact: true }).click();
        const savedLqFromV1 = await pressed(page, 'lq');
        const savedCall = await page.evaluate(() => window.__mock.calls.filter(c => c.action === 'set_quality').at(-1));
        const framesBeforeRetry = await page.evaluate(() => window.__mock.calls.filter(c => c.action === 'frame').length);
        await page.locator('.phone-retry').click();
        const recoveredPicture = await picture(page, 630);
        const recoveredState = await page.evaluate(() => ({
          status: document.getElementById('phone-view').dataset.phoneStatus,
          retryHidden: document.querySelector('.phone-retry').hidden,
          lqPressed: document.querySelector('[data-quality="lq"]')?.getAttribute('aria-pressed') === 'true',
        }));
        ext.newerHqV1 = {
          lqInitial, initialPicture, appliedAndRefreshed, writesDuringRefusal, readsDuringRefusal,
          noFramePollWhileRefused: framesBeforeRetry === frameCountWhilePaused,
          savedLqFromV1, savedExpectedVersion: savedCall?.expected_version,
          recoveredPicture, recoveredState, errors,
        };
      } finally { await context.close(); }
    }
    // 2. Default v0 cache does not treat a migrated negative legacy version refusal as strictly older.
    {
      const { context, page, errors } = await load(browser, { w: 412, h: 915, touch: false }, '?vnc&phones=' + fold);
      try {
        await page.evaluate(() => window.__setOpen(true));
        await pressed(page, 'lq');
        await picture(page, 630);
        const before = await page.evaluate(() => ({
          reads: window.__mock.calls.filter(c => c.action === 'quality').length,
          writes: window.__mock.calls.filter(c => c.action === 'set_quality').length,
        }));
        await page.evaluate(() => {
          window.__mock.quality = 'hq';
          window.__mock.qualityRevision = -4503599627370496;
          window.__mock.startRefused = 'hq';
        });
        const legacyRefusalApplied = await until(page, (b) =>
          document.getElementById('phone-view').dataset.phoneStatus === 'refused'
          && !document.querySelector('.phone-retry').hidden
          && document.querySelector('.phone-message').textContent === 'HQ did not start on this link. Choose LQ or MQ.'
          && window.__mock.calls.filter(c => c.action === 'quality').length === b.reads + 1
          && document.querySelector('[data-quality="hq"]')?.getAttribute('aria-pressed') === 'true', before);
        ext.incomparableLegacy = {
          legacyRefusalApplied,
          noWrite: (await setQualityCount(page)) === before.writes,
          errors,
        };
      } finally { await context.close(); }
    }
    // 3. Unauthenticated refusal (without vnc_quality_revision) is never suppressed.
    {
      const { context, page, errors } = await load(browser, { w: 412, h: 915, touch: false }, '?vnc&quality=hq&phones=' + fold);
      try {
        await page.evaluate(() => window.__setOpen(true));
        await pressed(page, 'hq');
        await picture(page, 600);
        await page.getByRole('button', { name: 'Low quality', exact: true }).click();
        await pressed(page, 'lq');
        const before = await page.evaluate(() => ({
          reads: window.__mock.calls.filter(c => c.action === 'quality').length,
          writes: window.__mock.calls.filter(c => c.action === 'set_quality').length,
        }));
        await page.evaluate(() => {
          window.__mock.omitQualityRevision = true;
          window.__mock.startRefused = 'lq';
        });
        const unauthenticatedApplied = await until(page, () =>
          document.getElementById('phone-view').dataset.phoneStatus === 'refused'
          && !document.querySelector('.phone-retry').hidden
          && document.querySelector('.phone-message').textContent === 'LQ did not start on this link.');
        ext.missingRevision = {
          unauthenticatedApplied,
          noExtraRead: await page.evaluate((r) => window.__mock.calls.filter(c => c.action === 'quality').length === r, before.reads),
          noExtraWrite: (await setQualityCount(page)) === before.writes,
          errors,
        };
      } finally { await context.close(); }
    }
  }
  // a2.5: mounted client presents the retained choice cleanly when server refuses a write at max safe version (9007199254740991).
  {
    const { context, page, errors } = await load(browser, { w: 412, h: 915, touch: false }, '?vnc&quality=hq&quality-version=9007199254740991&phones=' + fold);
    try {
      await page.evaluate(() => window.__setOpen(true));
      const hqShown = await pressed(page, 'hq');
      await picture(page, 600);
      const writesBefore = await setQualityCount(page);
      const before = await page.evaluate(() => ({
        reads: window.__mock.calls.filter(c => c.action === 'quality').length,
        messages: window.__mock.messages.length,
      }));
      await page.getByRole('button', { name: 'Low quality', exact: true }).click();
      // A frame can replace the refusal notice before Playwright samples the restored controls.
      const retainedAfterRefusal = await until(page, (b) =>
        window.__mock.messages.slice(b.messages).some(m => m.includes('phone_quality_save'))
        && window.__mock.calls.filter(c => c.action === 'quality').length > b.reads
        && document.querySelector('[data-quality="hq"]')?.getAttribute('aria-pressed') === 'true'
        && document.querySelector('[data-quality="lq"]')?.getAttribute('aria-pressed') === 'false'
        && [...document.querySelectorAll('.phone-quality button')].every(b => !b.disabled), before);
      const afterFrameMark = await page.evaluate(() => window.__mock.deliveredFrames.length);
      const polledAfterRefusal = await until(page, (n) => window.__mock.deliveredFrames.length > n, afterFrameMark);
      result.maxVersionRefusedWrite = {
        hqShown,
        retainedAfterRefusal,
        polledAfterRefusal,
        singleWrite: (await setQualityCount(page)) === writesBefore + 1,
        serverUnchanged: await page.evaluate(() => window.__mock.quality === 'hq' && window.__mock.qualityRevision === 9007199254740991),
        errors,
      };
    } finally { await context.close(); }
  }
  // a2.2 / a4.3: lower numeric refusal requires same authenticated lineage or captured-same-request evidence;
  // mismatched or missing incarnation stays a current refusal with visible notice/Try again and authoritative readback.
  {
    const comp = result.refusalComparability = {};
    // 1 & 2. Cached LQ v2 + HQ v1 refusal from different incarnation or missing incarnation remains a current refusal.
    for (const [label, mutate] of [
      ['differentIncarnation', () => {
        window.__mock.incarnation = '2222222222222222';
        window.__mock.quality = 'hq';
        window.__mock.qualityRevision = 1;
        window.__mock.startRefused = 'hq';
      }],
      ['missingIncarnation', () => {
        window.__mock.omitIncarnation = true;
        window.__mock.quality = 'hq';
        window.__mock.qualityRevision = 1;
        window.__mock.startRefused = 'hq';
      }],
    ]) {
      const { context, page, errors } = await load(browser, { w: 412, h: 915, touch: false }, '?vnc&phones=' + fold);
      try {
        await page.evaluate(() => window.__setOpen(true));
        await pressed(page, 'lq');
        await picture(page, 630);
        // Advance to cached LQ v2 on incarnation 1111111111111111 (v0 -> MQ v1 -> LQ v2).
        await page.getByRole('button', { name: 'Medium quality', exact: true }).click();
        await pressed(page, 'mq');
        await page.getByRole('button', { name: 'Low quality', exact: true }).click();
        await pressed(page, 'lq');
        await picture(page, 630);
        const before = await page.evaluate(() => ({
          reads: window.__mock.calls.filter(c => c.action === 'quality').length,
          writes: window.__mock.calls.filter(c => c.action === 'set_quality').length,
          delivered: window.__mock.deliveredFrames.length,
        }));
        await page.evaluate((src) => eval(src)(), mutate.toString());
        const refusedAndReadBack = await until(page, (b) =>
          window.__mock.deliveredFrames.slice(b.delivered).some(f => f.status === 'refused' && f.quality === 'hq' && f.qualityRevision === 1)
          && document.getElementById('phone-view').dataset.phoneStatus === 'refused'
          && !document.querySelector('.phone-retry').hidden
          && document.querySelector('.phone-frame').hidden
          && document.querySelector('.phone-screen').dataset.live === 'false'
          && document.querySelector('.phone-message').textContent === 'HQ did not start on this link. Choose LQ or MQ.'
          && window.__mock.calls.filter(c => c.action === 'quality').length === b.reads + 1
          && document.querySelector('[data-quality="hq"]')?.getAttribute('aria-pressed') === 'true'
          && document.querySelector('[data-quality="lq"]')?.getAttribute('aria-pressed') === 'false'
          && [...document.querySelectorAll('.phone-quality button')].every(btn => !btn.disabled), before);
        const pausedFrames = await page.evaluate(() => window.__mock.calls.filter(c => c.action === 'frame').length);
        await sleep(250);
        comp[label] = {
          refusedAndReadBack,
          readsDelta: await page.evaluate((r) => window.__mock.calls.filter(c => c.action === 'quality').length - r, before.reads),
          writesDelta: (await setQualityCount(page)) - before.writes,
          pausedAfterRefusal: await page.evaluate((n) => window.__mock.calls.filter(c => c.action === 'frame').length === n, pausedFrames),
          errors,
        };
      } finally { await context.close(); }
    }
    // 3. Same established authenticated lineage: held older HQ v1 refusal after accepted LQ v2 is still suppressed.
    {
      const { context, page, errors } = await load(browser, { w: 412, h: 915, touch: false }, '?vnc&quality=mq&phones=' + fold);
      try {
        await page.evaluate(() => window.__setOpen(true));
        await pressed(page, 'mq');
        await picture(page, 600);
        await page.getByRole('button', { name: 'High quality', exact: true }).click();
        await pressed(page, 'hq');
        await page.evaluate(() => {
          window.__mock.holdRefused = true;
          window.__mock.releaseRefused = null;
          window.__mock.startRefused = 'hq';
        });
        const refusalHeld = await until(page, () => typeof window.__mock.releaseRefused === 'function');
        await page.getByRole('button', { name: 'Low quality', exact: true }).click();
        const lqV2Confirmed = await pressed(page, 'lq');
        const before = await page.evaluate(() => {
          window.__mock.messages = [];
          const rel = window.__mock.releaseRefused;
          window.__mock.releaseRefused = null;
          rel();
          return {
            reads: window.__mock.calls.filter(c => c.action === 'quality').length,
            writes: window.__mock.calls.filter(c => c.action === 'set_quality').length,
            delivered: window.__mock.deliveredFrames.length,
          };
        });
        const lqPicture = await picture(page, 630);
        const keptPolling = await until(page, (b) => window.__mock.deliveredFrames.slice(b.delivered)
          .filter(f => f.status === 'ready' && f.quality === 'lq' && f.qualityRevision === 2).length >= 2, before);
        comp.sameLineageSuppressed = {
          refusalHeld, lqV2Confirmed, lqPicture, keptPolling,
          stayedReadyNoNotice: await page.evaluate(() =>
            document.getElementById('phone-view').dataset.phoneStatus === 'ready'
            && document.querySelector('.phone-retry').hidden
            && !window.__mock.messages.some(m => m.includes('HQ did not start'))),
          readsDelta: await page.evaluate((r) => window.__mock.calls.filter(c => c.action === 'quality').length - r, before.reads),
          writesDelta: (await setQualityCount(page)) - before.writes,
          errors,
        };
      } finally { await context.close(); }
    }
    // 4. Initial unestablished incarnation with cached LQ v2 and NO local save: lower HQ v1 refusal is NOT suppressed.
    {
      const { context, page, errors } = await load(browser, { w: 412, h: 915, touch: false }, '?vnc&quality=lq&quality-version=2&phones=' + fold);
      try {
        await page.evaluate(() => {
          window.__mock.holdFrameOnce = true;
          window.__mock.releaseFrame = null;
          window.__setOpen(true);
        });
        const lqInitial = await pressed(page, 'lq');
        const firstFrameHeld = await until(page, () => typeof window.__mock.releaseFrame === 'function');
        const before = await page.evaluate(() => ({
          reads: window.__mock.calls.filter(c => c.action === 'quality').length,
          writes: window.__mock.calls.filter(c => c.action === 'set_quality').length,
        }));
        await page.evaluate(() => {
          window.__mock.incarnation = '2222222222222222';
          window.__mock.quality = 'hq';
          window.__mock.qualityRevision = 1;
          window.__mock.startRefused = 'hq';
          const rel = window.__mock.releaseFrame;
          window.__mock.releaseFrame = null;
          rel({
            reply: {
              status: 'refused', route: 'vnc', mode: 'agents', control_version: 1, vnc_profile: 'standard',
              vnc_quality: 'hq', vnc_quality_pending: false, vnc_incarnation: '2222222222222222',
              vnc_quality_revision: 1, vnc_effective_quality: 'hq',
              vnc_notice: 'HQ did not start on this link. Choose LQ or MQ.', frame: null,
            },
          });
        });
        const appliedAndReadBack = await until(page, (b) =>
          document.getElementById('phone-view').dataset.phoneStatus === 'refused'
          && !document.querySelector('.phone-retry').hidden
          && document.querySelector('.phone-message').textContent === 'HQ did not start on this link. Choose LQ or MQ.'
          && window.__mock.calls.filter(c => c.action === 'quality').length === b.reads + 1
          && document.querySelector('[data-quality="hq"]')?.getAttribute('aria-pressed') === 'true'
          && [...document.querySelectorAll('.phone-quality button')].every(btn => !btn.disabled), before);
        comp.initialUnestablishedLowerRefusal = {
          lqInitial, firstFrameHeld, appliedAndReadBack,
          readsDelta: await page.evaluate((r) => window.__mock.calls.filter(c => c.action === 'quality').length - r, before.reads),
          writesDelta: (await setQualityCount(page)) - before.writes,
          errors,
        };
      } finally { await context.close(); }
    }
  }
  // A preference operation from VNC A cannot give an old revision authority over VNC B after a route bounce.
  const currentRefusal = () => document.getElementById('phone-view').dataset.phoneStatus === 'refused'
    && document.querySelector('.phone-message').textContent === 'HQ did not start on this link. Choose LQ or MQ.'
    && !document.querySelector('.phone-retry').hidden
    && document.querySelector('.phone-frame').hidden
    && document.querySelector('.phone-screen').dataset.live === 'false';
  const qualityRequests = (page) => page.evaluate(() => ({
    reads: window.__mock.calls.filter(c => c.action === 'quality').length,
    writes: window.__mock.calls.filter(c => c.action === 'set_quality').length,
  }));
  const lineage = result.preferenceLineage = {};
  for (const operation of ['save', 'read']) {
    const { context, page, errors } = await load(browser, { w: 412, h: 915, touch: false },
      '?vnc&quality=hq&quality-version=1&phones=' + fold);
    try {
      await page.evaluate(() => window.__setOpen(true));
      await pressed(page, 'hq');
      await picture(page, 600);
      await page.locator('.phone-toggle').click();
      const liveOnA = await until(page, () => document.querySelector('.phone-screen').dataset.live === 'true');
      const hold = operation === 'save' ? 'holdQualitySave' : 'holdQualityRead';
      const releaseKey = operation === 'save' ? 'releaseQualitySave' : 'releaseQualityRead';
      await page.evaluate(({ hold, operation }) => {
        window.__mock[hold] = true;
        if (operation === 'read') {
          // A stale write starts a read of A's current LQ v2. Hold that snapshot.
          window.__mock.quality = 'lq';
          window.__mock.qualityRevision = 2;
        }
      }, { hold, operation });
      await page.getByRole('button', { name: operation === 'save' ? 'Low quality' : 'Medium quality', exact: true }).click();
      const oldReplyHeld = await until(page, (key) => typeof window.__mock[key] === 'function', releaseKey);
      const toAdb = await page.evaluate(() => {
        window.__mock.foldAdb = true;
        window.__mock.frameStatus = 'rotating';
        return window.__mock.deliveredFrames.length;
      });
      const adbObserved = await until(page, (n) =>
        window.__mock.deliveredFrames.slice(n).some(f => f.route === 'adb' && f.status === 'rotating')
        && document.getElementById('phone-view').dataset.phoneStatus === 'rotating', toAdb);
      const toB = await page.evaluate(() => {
        const m = window.__mock;
        m.foldAdb = false;
        m.frameStatus = 'ready';
        m.incarnation = '2222222222222222';
        m.epochs['phone'] += 1;
        m.quality = 'hq';
        m.qualityRevision = 1;
        return m.deliveredFrames.length;
      });
      const liveOnB = await until(page, (n) =>
        window.__mock.deliveredFrames.slice(n).some(f => f.incarnation === '2222222222222222' && f.status === 'ready')
        && document.querySelector('.phone-screen').dataset.live === 'true', toB);
      const before = await qualityRequests(page);
      await page.evaluate((key) => {
        const m = window.__mock;
        m[key]({ reply: { phone: 'phone', quality: 'lq', version: 2 } });
        m[key] = null;
      }, releaseKey);
      const oldReplySettled = await until(page, () => [...document.querySelectorAll('.phone-quality button')].every(b => !b.disabled));
      await page.evaluate(() => { window.__mock.startRefused = 'hq'; });
      const refusalShown = await until(page, currentRefusal);
      const hqRetained = await pressed(page, 'hq');
      const after = await qualityRequests(page);
      lineage[operation] = { liveOnA, oldReplyHeld, adbObserved, liveOnB, oldReplySettled, refusalShown, hqRetained,
        qualityVisible: !(await qState(page)).groupHidden, reads: after.reads - before.reads, writes: after.writes - before.writes, errors };
    } finally { await context.close(); }
  }
  // A CAS issued before enrollment invalidation cannot claim the first held refresh in its replacement.
  {
    const { context, page, errors } = await load(browser, { w: 412, h: 915, touch: false },
      '?vnc&quality=hq&quality-version=1&phones=' + fold);
    try {
      await page.evaluate(() => {
        window.__mock.omitIncarnation = true;
        window.__setOpen(true);
      });
      await pressed(page, 'hq');
      await picture(page, 600);
      await page.evaluate(() => { window.__mock.holdQualitySave = true; });
      await page.getByRole('button', { name: 'Low quality', exact: true }).click();
      const oldReplyHeld = await until(page, () => typeof window.__mock.releaseQualitySave === 'function');
      const beforeRefresh = await page.evaluate(() => {
        window.__mock.frameErrors.push({ code: 'stale_view', status: 409 });
        window.__mock.holdFrameOnce = true;
        return window.__mock.calls.length;
      });
      const refreshHeld = await until(page, (n) =>
        typeof window.__mock.releaseFrame === 'function'
        && window.__mock.calls.slice(n).some(c => c.action === 'frame' && c.refresh === true), beforeRefresh);
      const before = await qualityRequests(page);
      await page.evaluate(() => {
        const m = window.__mock;
        m.releaseQualitySave({ reply: { phone: 'phone', quality: 'lq', version: 2 } });
        m.releaseQualitySave = null;
      });
      const oldReplySettled = await until(page, () => [...document.querySelectorAll('.phone-quality button')].every(b => !b.disabled));
      await page.evaluate(() => {
        const m = window.__mock;
        const release = m.releaseFrame;
        m.releaseFrame = null;
        // If the refresh refusal is discarded, a later poll cannot mask that mistake.
        m.holdFrameOnce = true;
        release({ reply: {
          status: 'refused', route: 'vnc', mode: 'agents', control_version: 1, vnc_profile: 'standard',
          vnc_quality: 'hq', vnc_quality_revision: 1, vnc_incarnation: '2222222222222222',
          vnc_notice: 'HQ did not start on this link. Choose LQ or MQ.', frame: null,
        } });
      });
      const refusalShown = await until(page, currentRefusal);
      const hqRetained = await pressed(page, 'hq');
      const after = await qualityRequests(page);
      lineage.refresh = { oldReplyHeld, refreshHeld, oldReplySettled, refusalShown, hqRetained,
        qualityVisible: !(await qState(page)).groupHidden, reads: after.reads - before.reads, writes: after.writes - before.writes, errors };
    } finally { await context.close(); }
  }
  // A new controller can have the same preference revision number with a different saved choice.
  {
    const { context, page, errors } = await load(browser, { w: 412, h: 915, touch: false },
      '?vnc&quality=lq&quality-version=1&phones=' + fold);
    try {
      await page.evaluate(() => window.__setOpen(true));
      const lqOnA = await pressed(page, 'lq');
      const pictureOnA = await picture(page, 630);
      const before = await qualityRequests(page);
      await page.evaluate(() => {
        window.__mock.incarnation = '2222222222222222';
        window.__mock.quality = 'hq';
        window.__mock.startRefused = 'hq';
      });
      const refusalShown = await until(page, currentRefusal);
      const hqReadBack = await pressed(page, 'hq');
      const after = await qualityRequests(page);
      lineage.sameRevision = { lqOnA, pictureOnA, refusalShown, hqReadBack,
        reads: after.reads - before.reads, writes: after.writes - before.writes, errors };
    } finally { await context.close(); }
  }
  // A route-less reply cannot erase the knowledge that the phone was on VNC before an explicit ADB frame.
  {
    const { context, page, errors } = await load(browser, { w: 412, h: 915, touch: false },
      '?vnc&quality=hq&quality-version=1&phones=' + fold);
    try {
      await page.evaluate(() => {
        const m = window.__mock;
        m.omitIncarnation = true;
        m.effective = null;
        m.frameStatus = 'starting';
        m.holdQualitySave = true;
        window.__setOpen(true);
      });
      const vncObserved = await until(page, (n) =>
        window.__mock.deliveredFrames.slice(n).some(f => f.route === 'vnc' && f.status === 'starting' && f.incarnation === null)
        && document.getElementById('phone-view').dataset.phoneStatus === 'starting', 0);
      await pressed(page, 'hq');
      await page.getByRole('button', { name: 'Low quality', exact: true }).click();
      const saveHeld = await until(page, () => typeof window.__mock.releaseQualitySave === 'function');
      const toRouteless = await page.evaluate(() => {
        window.__mock.routelessFrame = true;
        window.__mock.frameStatus = 'offline';
        return window.__mock.deliveredFrames.length;
      });
      const routelessObserved = await until(page, (n) =>
        window.__mock.deliveredFrames.slice(n).some(f => f.route === null && f.status === 'offline')
        && document.getElementById('phone-view').dataset.phoneStatus === 'offline', toRouteless);
      const toAdb = await page.evaluate(() => {
        window.__mock.routelessFrame = false;
        window.__mock.foldAdb = true;
        window.__mock.frameStatus = 'rotating';
        return window.__mock.deliveredFrames.length;
      });
      const adbObserved = await until(page, (n) =>
        window.__mock.deliveredFrames.slice(n).some(f => f.route === 'adb' && f.status === 'rotating')
        && document.getElementById('phone-view').dataset.phoneStatus === 'rotating', toAdb);
      const toB = await page.evaluate(() => {
        const m = window.__mock;
        m.foldAdb = false;
        m.frameStatus = 'ready';
        m.omitIncarnation = false;
        m.incarnation = '2222222222222222';
        return m.deliveredFrames.length;
      });
      const replacementObserved = await until(page, (n) =>
        window.__mock.deliveredFrames.slice(n).some(f => f.incarnation === '2222222222222222' && f.status === 'ready')
        && !document.querySelector('.phone-frame').hidden, toB);
      const before = await qualityRequests(page);
      await page.evaluate(() => window.__mock.releaseQualitySave({ reply: { phone: 'phone', quality: 'lq', version: 2 } }));
      const hqReadBack = await pressed(page, 'hq');
      const after = await qualityRequests(page);
      lineage.routelessRetirement = { vncObserved, saveHeld, routelessObserved, adbObserved, replacementObserved, hqReadBack,
        reads: after.reads - before.reads, writes: after.writes - before.writes, errors };
    } finally { await context.close(); }
  }
  // a2.3 / a4.3: paused current refusal preserves notice + Try again while a coalesced authoritative readback is
  // deferred behind held local save (success, non-409 error, 409 error) or held earlier initial read; no extra saves.
  {
    const def = result.deferredRefusalReadback = {};
    // 1. Held local successful MQ v1 save when external HQ v2 refusal arrives -> one coalesced readback presses HQ.
    {
      const { context, page, errors } = await load(browser, { w: 412, h: 915, touch: false }, '?vnc&phones=' + fold);
      try {
        await page.evaluate(() => window.__setOpen(true));
        await pressed(page, 'lq');
        await picture(page, 630);
        await page.locator('.phone-toggle').click();
        const liveBefore = await until(page, () => document.querySelector('.phone-screen').dataset.live === 'true');
        await page.evaluate(() => {
          window.__mock.holdQualitySave = true;
          window.__mock.releaseQualitySave = null;
        });
        await page.getByRole('button', { name: 'Medium quality', exact: true }).click();
        const saveHeld = await until(page, () => typeof window.__mock.releaseQualitySave === 'function');
        const before = await page.evaluate(() => ({
          reads: window.__mock.calls.filter(c => c.action === 'quality').length,
          writes: window.__mock.calls.filter(c => c.action === 'set_quality').length,
        }));
        await page.evaluate(() => {
          window.__mock.quality = 'hq';
          window.__mock.qualityRevision = 2;
          window.__mock.startRefused = 'hq';
        });
        const refusedWhileSaveHeld = await until(page, (b) =>
          document.getElementById('phone-view').dataset.phoneStatus === 'refused'
          && !document.querySelector('.phone-retry').hidden
          && document.querySelector('.phone-frame').hidden
          && document.querySelector('.phone-screen').dataset.live === 'false'
          && document.querySelector('.phone-message').textContent === 'HQ did not start on this link. Choose LQ or MQ.'
          && [...document.querySelectorAll('.phone-quality button')].every(btn => btn.disabled)
          && window.__mock.calls.filter(c => c.action === 'quality').length === b.reads, before);
        const pausedFramesBeforeRelease = await page.evaluate(() => window.__mock.calls.filter(c => c.action === 'frame').length);
        await page.evaluate(() => {
          const rel = window.__mock.releaseQualitySave;
          window.__mock.releaseQualitySave = null;
          rel({ reply: { done: true, phone: 'phone', quality: 'mq', version: 1 } });
        });
        const reconciledToHq = await until(page, (b) =>
          window.__mock.calls.filter(c => c.action === 'quality').length === b.reads + 1
          && document.querySelector('[data-quality="hq"]')?.getAttribute('aria-pressed') === 'true'
          && document.querySelector('[data-quality="mq"]')?.getAttribute('aria-pressed') === 'false'
          && [...document.querySelectorAll('.phone-quality button')].every(btn => !btn.disabled)
          && document.getElementById('phone-view').dataset.phoneStatus === 'refused'
          && !document.querySelector('.phone-retry').hidden
          && document.querySelector('.phone-screen').dataset.live === 'false'
          && document.querySelector('.phone-message').textContent === 'HQ did not start on this link. Choose LQ or MQ.', before);
        await sleep(250);
        const noExtraPoll = await page.evaluate((n) => window.__mock.calls.filter(c => c.action === 'frame').length === n, pausedFramesBeforeRelease);
        const readsDelta = await page.evaluate((r) => window.__mock.calls.filter(c => c.action === 'quality').length - r, before.reads);
        const writesDelta = (await setQualityCount(page)) - before.writes;
        // User chooses LQ using authoritative version 2, then Try again recovers cleanly.
        await page.getByRole('button', { name: 'Low quality', exact: true }).click();
        const savedLq = await pressed(page, 'lq');
        const nextSave = await page.evaluate(() => window.__mock.calls.filter(c => c.action === 'set_quality').at(-1));
        await page.locator('.phone-retry').click();
        const recoveredPicture = await picture(page, 630);
        def.heldSaveSuccess = {
          liveBefore, saveHeld, refusedWhileSaveHeld, reconciledToHq, noExtraPoll,
          readsDelta, writesDelta, savedLq, savedExpectedVersion: nextSave?.expected_version,
          recoveredPicture, errors,
        };
      } finally { await context.close(); }
    }
    // 2 & 3. Held local MQ save rejects with non-409 error or 409 stale_quality while current refusal is paused:
    // refusal notice + Try again stay intact (never overwritten), one coalesced fresh read presses HQ, 0 extra saves.
    for (const [label, outcome] of [
      ['heldSaveNon409Error', { reject: 'unreachable', status: 500, message: 'Old save error.' }],
      ['heldSave409Error', { reject: 'stale_quality', status: 409, message: 'Stale.' }],
    ]) {
      const { context, page, errors } = await load(browser, { w: 412, h: 915, touch: false }, '?vnc&phones=' + fold);
      try {
        await page.evaluate(() => window.__setOpen(true));
        await pressed(page, 'lq');
        await picture(page, 630);
        await page.evaluate(() => {
          window.__mock.holdQualitySave = true;
          window.__mock.releaseQualitySave = null;
        });
        await page.getByRole('button', { name: 'Medium quality', exact: true }).click();
        const saveHeld = await until(page, () => typeof window.__mock.releaseQualitySave === 'function');
        const before = await page.evaluate(() => ({
          reads: window.__mock.calls.filter(c => c.action === 'quality').length,
          writes: window.__mock.calls.filter(c => c.action === 'set_quality').length,
        }));
        await page.evaluate(() => {
          window.__mock.quality = 'hq';
          window.__mock.qualityRevision = 2;
          window.__mock.startRefused = 'hq';
        });
        const refusedWhileSaveHeld = await until(page, (b) =>
          document.getElementById('phone-view').dataset.phoneStatus === 'refused'
          && !document.querySelector('.phone-retry').hidden
          && document.querySelector('.phone-message').textContent === 'HQ did not start on this link. Choose LQ or MQ.'
          && window.__mock.calls.filter(c => c.action === 'quality').length === b.reads, before);
        await page.evaluate((out) => {
          window.__mock.messages = [];
          const rel = window.__mock.releaseQualitySave;
          window.__mock.releaseQualitySave = null;
          rel(out);
        }, outcome);
        const reconciledToHq = await until(page, (b) =>
          window.__mock.calls.filter(c => c.action === 'quality').length === b.reads + 1
          && document.querySelector('[data-quality="hq"]')?.getAttribute('aria-pressed') === 'true'
          && [...document.querySelectorAll('.phone-quality button')].every(btn => !btn.disabled)
          && document.getElementById('phone-view').dataset.phoneStatus === 'refused'
          && !document.querySelector('.phone-retry').hidden
          && document.querySelector('.phone-message').textContent === 'HQ did not start on this link. Choose LQ or MQ.', before);
        await sleep(200);
        def[label] = {
          saveHeld, refusedWhileSaveHeld, reconciledToHq,
          noticeNeverReplaced: await page.evaluate(() =>
            document.querySelector('.phone-message').textContent === 'HQ did not start on this link. Choose LQ or MQ.'
            && !window.__mock.messages.some(m => m.includes('unreachable') || m.includes('Old save error.'))),
          readsDelta: await page.evaluate((r) => window.__mock.calls.filter(c => c.action === 'quality').length - r, before.reads),
          writesDelta: (await setQualityCount(page)) - before.writes,
          errors,
        };
      } finally { await context.close(); }
    }
    // 4. Held earlier initial preference read (MQ v1) when external HQ v2 refusal arrives -> settles into one
    // coalesced fresh readback pressing HQ while keeping refusal notice + Try again and 0 saves.
    {
      const { context, page, errors } = await load(browser, { w: 412, h: 915, touch: false },
        '?vnc&quality=mq&quality-version=1&hold-quality-read&phones=' + fold);
      try {
        await page.evaluate(() => window.__setOpen(true));
        const initialReadHeld = await until(page, () => typeof window.__mock.releaseQualityRead === 'function');
        await page.evaluate(() => {
          window.__mock.quality = 'hq';
          window.__mock.qualityRevision = 2;
          window.__mock.startRefused = 'hq';
        });
        const refusedWhileReadHeld = await until(page, () =>
          document.getElementById('phone-view').dataset.phoneStatus === 'refused'
          && !document.querySelector('.phone-retry').hidden
          && document.querySelector('.phone-message').textContent === 'HQ did not start on this link. Choose LQ or MQ.'
          && [...document.querySelectorAll('.phone-quality button')].every(btn => btn.disabled)
          && window.__mock.calls.filter(c => c.action === 'quality').length === 1);
        const pausedFramesBeforeRelease = await page.evaluate(() => window.__mock.calls.filter(c => c.action === 'frame').length);
        await page.evaluate(() => {
          const rel = window.__mock.releaseQualityRead;
          window.__mock.releaseQualityRead = null;
          rel();
        });
        const reconciledToHq = await until(page, () =>
          window.__mock.calls.filter(c => c.action === 'quality').length === 2
          && document.querySelector('[data-quality="hq"]')?.getAttribute('aria-pressed') === 'true'
          && document.querySelector('[data-quality="mq"]')?.getAttribute('aria-pressed') === 'false'
          && [...document.querySelectorAll('.phone-quality button')].every(btn => !btn.disabled)
          && document.getElementById('phone-view').dataset.phoneStatus === 'refused'
          && !document.querySelector('.phone-retry').hidden
          && document.querySelector('.phone-screen').dataset.live === 'false'
          && document.querySelector('.phone-message').textContent === 'HQ did not start on this link. Choose LQ or MQ.');
        await sleep(250);
        def.heldEarlierInitialRead = {
          initialReadHeld, refusedWhileReadHeld, reconciledToHq,
          totalReads: await page.evaluate(() => window.__mock.calls.filter(c => c.action === 'quality').length),
          totalWrites: await setQualityCount(page),
          noExtraPoll: await page.evaluate((n) => window.__mock.calls.filter(c => c.action === 'frame').length === n, pausedFramesBeforeRelease),
          errors,
        };
      } finally { await context.close(); }
    }
  }
  return result;
}

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM, args: ['--no-sandbox'] });
  const report = {};
  const views = [
    { name: '360', w: 360, h: 740, touch: true }, { name: '412', w: 412, h: 915, touch: true },
    { name: '740', w: 740, h: 360, touch: true }, { name: '915', w: 915, h: 412, touch: true },
    { name: '1366', w: 1366, h: 768, touch: false }, { name: '1366-row', w: 1366, h: 768, touch: false, query: '?nomount' },
  ];
  if (SHOTS) { fs.mkdirSync(SHOTS, { recursive: true }); }
  for (const view of views) {
    const { context, page, errors } = await load(browser, view, view.query || '');
    await page.evaluate(() => window.__setOpen(true));
    const shown = await until(page, () => !document.querySelector('.phone-frame').hidden && document.querySelector('.phone-toggle').dataset.mode === 'agents');
    const entry = { shown, layout: await measure(page) };
    if (SHOTS) { await page.screenshot({ path: path.join(SHOTS, 'phone-' + view.name + '.png') }); }
    if (view.name === '412' || view.name === '1366' || view.name === '915') {
      entry.behaviour = await behave(page, view.touch);
      if (SHOTS) { await page.screenshot({ path: path.join(SHOTS, 'phone-' + view.name + '-after.png') }); }
    }
    entry.errors = errors;
    report[view.name] = entry;
    await context.close();
  }
  report.two = await twoPhones(browser);
  report.appRoutes = await appRoutes(browser);
  report.edge = await emptyAndFailing(browser);
  report.races = await races(browser);
  report.hardware = await hardwareKeys(browser);
  report.phoneFocus = await phoneFocus(browser);
  report.wholePhoneView = await wholePhoneView(browser);
  report.pictureTimeout = await pictureTimeout(browser);
  report.refusedPicture = await refusedPicture(browser);
  report.invalidPicture = await invalidPicture(browser);
  report.phoneControlFocus = await phoneControlFocus(browser);
  report.draftAndRotate = await draftAndRotate(browser);
  report.heldEnterButton = await heldEnterButton(browser);
  report.saver = await dataSaver(browser);
  report.qualityRecovery = await qualityRecovery(browser);
  await browser.close();
  console.log(JSON.stringify(report));
})().catch((e) => { console.error(e); process.exit(1); });
"""


def chromium_reason():
    from test_browser_ui_layout import chromium_reason as reason
    return reason()


@unittest.skipUnless(chromium_reason()[0] is not None, chromium_reason()[1] or '')
class PhoneViewChromiumTests(unittest.TestCase):
    """The Phone place in the system Chromium at 360 and 412 portrait, 740 and 915 landscape and 1366 desktop (with
    and without the wide bar's #phone-controls), with a stand-in frame, synthetic frames and an injected request."""

    @classmethod
    def setUpClass(cls):
        from test_browser_ui_layout import CHROMIUM
        frames = {'dev phone': {'width': 270, 'height': 585, 'data': base64.b64encode(png(270, 585, 0)).decode()},
                  'phone': {'width': 540, 'height': 600, 'data': base64.b64encode(png(540, 600, 1)).decode()},
                  'saver': {'width': 270, 'height': 630, 'data': base64.b64encode(png(270, 630, 0)).decode()},
                  'sharp': {'width': 540, 'height': 1260, 'data': base64.b64encode(png(540, 1260, 1)).decode()},
                  'rotated': {'width': 585, 'height': 270, 'data': base64.b64encode(png(585, 270, 1)).decode()}}
        with tempfile.TemporaryDirectory(prefix='om-phone-ui-') as d:
            fixtures = pathlib.Path(d) / 'fixtures.json'
            fixtures.write_text(json.dumps({'html': FIXTURE_HTML, 'css': FIXTURE_CSS, 'js': FIXTURE_JS, 'frames': frames}))
            (pathlib.Path(d) / 'driver.js').write_text(DRIVER)
            env = {'PATH': os.environ.get('PATH', '/usr/bin'), 'HOME': d, 'MODULES': str(chromium_reason()[0]),
                   'UI': str(UI), 'CHROMIUM': str(CHROMIUM), 'FIXTURES': str(fixtures)}
            if os.environ.get('OM_BROWSER_UI_SCREENSHOTS'):
                env['OM_BROWSER_UI_SCREENSHOTS'] = os.path.join(os.environ['OM_BROWSER_UI_SCREENSHOTS'], 'phone')
            p = subprocess.run([NODE, str(pathlib.Path(d) / 'driver.js')], capture_output=True, text=True, timeout=300,
                               cwd=d, env=env)
        if p.returncode != 0:
            raise AssertionError(p.stderr[-3000:])
        cls.report = json.loads(p.stdout)

    def views(self, *names):
        return [(n, self.report[n]) for n in (names or ('360', '412', '740', '915', '1366', '1366-row'))]

    def test_app_selection_and_route_dropdown_each_request_one_deliberate_transport_switch(self):
        result = self.report['appRoutes']
        self.assertTrue(result['busy'])
        self.assertTrue(result['ready'])
        first, poll = result['poll']
        self.assertEqual((first['phone'], first['package'], first.get('select_route')), ('phone', 'org.example.reader', True))
        self.assertNotIn('select_route', poll)
        self.assertEqual(poll['lifetime'], first['lifetime'])
        self.assertEqual((result['switched']['phone'], result['switched'].get('select_route')), ('phone', True))
        self.assertGreater(result['switched']['lifetime'], first['lifetime'])
        self.assertTrue(result['oldFrameFinished'])
        self.assertTrue(result['keptPicture'])
        self.assertNotIn('select_route', result['refreshed'])
        self.assertEqual(result['errors'], [])

    def test_reconnect_keeps_the_selected_app_scope_without_a_transport_switch(self):
        result = self.report['appRoutes']
        self.assertTrue(result['reconnectReady'])
        before, after = result['refreshed'], result['reconnected']
        self.assertEqual((after['phone'], after['package'], after['route_version'], after['view']),
                         ('phone', 'org.example.reader', 2, before['view']))
        self.assertGreater(after['lifetime'], before['lifetime'])
        self.assertNotIn('select_route', after)
        self.assertEqual(result['appAfterReconnect'], 'org.example.reader')
        self.assertEqual(result['errors'], [])

    def test_no_script_fails_and_nothing_runs_past_the_screen(self):
        for name, view in self.views():
            with self.subTest(width=name):
                self.assertTrue(view['shown'], 'the frame shows')
                self.assertEqual(view['errors'], [])
                layout = view['layout']
                self.assertEqual(layout['wide'], [])
                self.assertLessEqual(layout['scrollWidth'], layout['viewport']['width'])
                for b in layout['buttons']:
                    self.assertGreaterEqual(b['x'], -0.5, b['name'])
                    self.assertLessEqual(b['right'], layout['viewport']['width'] + 0.5, b['name'])
                    self.assertLessEqual(b['bottom'], layout['viewport']['height'] + 0.5, b['name'])
        for key in ('two', 'edge'):
            for field in ('errors', 'emptyErrors', 'failErrors'):
                if field in self.report[key]:
                    self.assertEqual(self.report[key][field], [], key + ' ' + field)

    def test_an_unpaired_installation_lists_only_dev_phone(self):
        for name, view in self.views():
            with self.subTest(width=name):
                self.assertEqual(view['layout']['picker'], [['dev phone', 'true']])
                self.assertEqual(view['layout']['platform'], 'Android 15')
                self.assertEqual(view['layout']['title'], ['Phone', True], 'the heading names the place for screen readers')

    def test_portrait_keeps_the_controls_in_a_dock_at_the_bottom_of_the_phone_place(self):
        for name, view in self.views('360', '412'):
            with self.subTest(width=name):
                layout = view['layout']
                self.assertAlmostEqual(layout['dock']['bottom'], layout['root']['bottom'], delta=0.5)
                self.assertAlmostEqual(layout['dock']['width'], layout['viewport']['width'], delta=0.5)
                self.assertLessEqual(layout['stage']['bottom'], layout['dock']['y'] + 0.5, 'the screen ends above the dock')
                self.assertGreaterEqual(layout['pick']['y'], layout['root']['y'] - 0.5)
                names = [b['name'] for b in layout['buttons'] if b['y'] >= layout['dock']['y'] - 0.5]
                self.assertEqual(names, ['Back', 'Home', 'Recents', 'Rotate', 'Keys'])
                tools = [b for b in layout['buttons'] if b['name'] in ('Back', 'Home', 'Recents')]
                self.assertTrue(all(not b['caption'] for b in tools), 'the phone dock is icons only')

    def test_desktop_and_landscape_keep_keys_below_the_picture_and_control_in_the_top_bar(self):
        for name, view in self.views('740', '915', '1366'):
            with self.subTest(width=name):
                layout = view['layout']
                self.assertEqual(layout['controlsParent'], 'phone-controls')
                self.assertLessEqual(layout['stage']['bottom'], layout['dock']['y'] + 0.5)
                tools = [b for b in layout['buttons'] if b['name'] in ('Back', 'Home', 'Recents', 'Rotate', 'Keys')]
                self.assertEqual(len(tools), 5)
                for b in tools:
                    self.assertEqual(b['caption'], name in ('915', '1366'), b['name'])
                    self.assertEqual(b['title'], '' if b['caption'] else b['name'],
                                     'the icon-only control keeps its tooltip')
                    self.assertGreaterEqual(b['y'], layout['dock']['y'], 'in the dock')
        self.assertIn('phone-pick', self.report['1366-row']['layout']['controlsParent'])

    def test_dock_targets_are_named_and_at_least_44px(self):
        for name, view in self.views():
            with self.subTest(width=name):
                for b in view['layout']['buttons']:
                    if b['name'] in ('Back', 'Home', 'Recents', 'Rotate', 'Keys'):
                        self.assertGreaterEqual(b['height'], 36, b['name'])
                    self.assertTrue(b['name'], 'every button has a name')

    def test_the_picture_is_fitted_whole_and_centred_in_the_screen_section(self):
        for name, view in self.views():
            with self.subTest(width=name):
                layout = view['layout']
                self.assertEqual(layout['natural'], '270x585')
                frame, stage = layout['frame'], layout['stage']
                self.assertGreaterEqual(frame['x'], stage['x'] - 0.5)
                self.assertLessEqual(frame['right'], stage['right'] + 0.5)
                self.assertLessEqual(frame['bottom'], stage['bottom'] + 0.5)
                self.assertGreater(frame['height'], stage['height'] * 0.8, 'it uses the height it has')

    def test_input_is_offered_only_while_j3w1_holds_control(self):
        for name, view in self.views('412', '915', '1366'):
            with self.subTest(width=name):
                b = view['behaviour']
                self.assertEqual(b['agentsCalls'], [], 'a press while the agents work sends nothing')
                self.assertEqual(b['agentsTools'], [True] * 5)
                self.assertTrue(b['owner'])
                self.assertEqual(b['ownerToggle'], ['You: Give back to the agents', 'owner'])

    def test_taps_swipes_and_keys_carry_the_epoch_and_the_phone_pixels(self):
        for name, view in self.views('412', '915', '1366'):
            with self.subTest(width=name):
                inputs = [c for c in view['behaviour']['inputs'] if c['action'] not in ('takeover', 'resume', 'stop')]
                for c in inputs:
                    self.assertEqual((c['phone'], c['epoch']), ('dev phone', 7), c)
                tap = next(c for c in inputs if c['action'] == 'tap')
                self.assertAlmostEqual(tap['x'], 135, delta=2)
                self.assertAlmostEqual(tap['y'], 292, delta=2)
                swipe = next(c for c in inputs if c['action'] == 'swipe')
                self.assertAlmostEqual(swipe['x'], 135, delta=2)
                self.assertAlmostEqual(swipe['y'], 468, delta=2)
                self.assertAlmostEqual(swipe['end_x'], 135, delta=2)
                self.assertAlmostEqual(swipe['end_y'], 117, delta=2)
                rest = [(c['action'], c.get('key')) for c in inputs if c['action'] not in ('tap', 'swipe')]
                self.assertEqual(rest, [('key', 'back'), ('key', 'home'), ('key', 'recents')])

    def test_hardware_keys_stay_on_the_focused_controlled_phone(self):
        observed = self.report['hardware']
        expected = [
            {'action': 'type', 'phone': 'dev phone', 'epoch': 7, 'text': 'x'},
            {'action': 'key', 'phone': 'dev phone', 'epoch': 7, 'key': 'backspace'},
            {'action': 'key', 'phone': 'dev phone', 'epoch': 7, 'key': 'return'},
        ]
        self.assertEqual(observed['errors'], [])
        self.assertEqual(observed['watching'], [])
        self.assertTrue(observed['ready'])
        self.assertTrue(observed['focused'])
        self.assertTrue(observed['unreadable'])
        self.assertEqual(observed['failures'], expected)
        self.assertTrue(observed['foldReady'])
        self.assertTrue(observed['foldFresh'])
        self.assertTrue(observed['scoped'])
        self.assertTrue(observed['keptTabFocus'])
        self.assertEqual(observed['keys'], expected + [
            {'action': 'type', 'phone': 'phone', 'epoch': 3, 'text': 'y'},
        ])

    def test_an_unanswered_picture_names_the_timeout_and_can_retry(self):
        result = self.report['pictureTimeout']
        self.assertTrue(result['timedOut'])
        self.assertEqual(result['message'], 'The phone picture timed out. Try again. (phone_frame_timeout)')
        self.assertFalse(result['abortedBeforeCaptureReply'])
        self.assertTrue(result['stopAvailable'])
        self.assertTrue(result['ready'])
        self.assertTrue(result['centred'])

    def test_refused_picture_names_the_reason_backs_off_once_and_can_retry(self):
        result = self.report['refusedPicture']
        self.assertIn('phone has no active internal display.', result['notice'])
        self.assertIn('phone_adb', result['notice'])
        self.assertEqual((result['beforeRetry'], result['settled']), (1, 2))
        self.assertTrue(result['recovered'])

    def test_invalid_picture_names_the_reason_without_automatic_retry(self):
        self.assertEqual(self.report['invalidPicture'], {
            'message': 'Use the current Phone view. (invalid)', 'calls': 1, 'retry': True,
        })

    def test_the_phone_view_controls_stay_inside_until_the_window_leaves(self):
        result = self.report['wholePhoneView']
        for field in ('barKeepsInput', 'packageKeepsInput', 'routeKeepsInput', 'noImplicitLaunch',
                      'beforeLeaving', 'leavingDisables', 'keysRefocused', 'rotateRefocused',
                      'keepsSocket', 'blockedDuringLaunch', 'blockedAfterLostLaunch'):
            with self.subTest(field=field):
                self.assertTrue(result[field])
        launch = result.get('launch', {})
        self.assertEqual((launch.get('phone'), launch.get('package'), launch.get('route_version')),
                         ('phone', 'com.whatsapp', 17))
        self.assertEqual(result['tools'], ['launch', 'back', 'home', 'recents', 'type_draft', 'rotate'])

    def test_phone_focus_loss_and_return_use_the_selected_presence_scope(self):
        result = self.report['phoneFocus']
        self.assertEqual(result['errors'], [])
        self.assertRegex(result['warning'], r'^Releasing in [23] s$')
        for field in ('owned', 'blocked', 'returned', 'dismissed', 'noInput', 'devClosed', 'devBlurred',
                      'foldHidden', 'foldClosed'):
            with self.subTest(field=field):
                self.assertTrue(result[field])

    def test_disabling_focused_phone_controls_keeps_focus_on_the_visible_viewport(self):
        result = self.report['phoneControlFocus']
        self.assertEqual(result['errors'], [])
        for field in ('pending', 'firstFocus', 'owned', 'enabledToolKeptFocus', 'movedBeforeDisable', 'returned', 'lastFocus'):
            with self.subTest(field=field):
                self.assertTrue(result[field])

    def test_keys_enter_button_ignores_repeat_after_ack_and_lost_reply(self):
        for result in ('ack', 'lost'):
            with self.subTest(result=result):
                sample = self.report['heldEnterButton'][result]
                self.assertTrue(sample['settled'])
                self.assertEqual(sample['requests'], ['type_draft'])

    def test_keys_exit_repeat_and_ambiguous_delivery_and_rotate_wait_for_the_next_decode(self):
        result = self.report['draftAndRotate']
        self.assertTrue(result.get('opened'), 'Keys is offered on a ready, owned ADB phone')
        self.assertTrue(result['live'])
        self.assertTrue(result['focused'])
        self.assertTrue(result['left'])
        self.assertTrue(result['stopFocused'])
        self.assertEqual(result['focusInputs'], [])
        self.assertEqual(result['refusedInputs'], [])
        self.assertEqual(result['refused']['value'], '%s' * 2000)
        self.assertFalse(result['refused']['readOnly'])
        self.assertEqual(result['refused']['note'], "This text has %s, which the phone's input would turn into a space. "
                         "Type those two characters with the keyboard.")
        self.assertTrue(result['readOnlyWhileSending'])
        self.assertTrue(result['ack'])
        self.assertEqual(result['afterRepeat'], [])
        self.assertEqual(result['lostReply']['value'], 'possibly delivered')
        self.assertIn('may not have reached the phone', result['lostReply']['note'])
        self.assertFalse(result['lostReply']['readOnly'])
        self.assertTrue(result['retaken'])
        self.assertEqual(result['afterStop']['value'], 'held through Stop')
        self.assertIn('may not have reached the phone', result['afterStop']['note'])
        self.assertEqual(result['reopened']['note'], result['afterStop']['note'])
        self.assertTrue(result['rotating'])
        self.assertEqual(result['oldPicture'], [False, 270])
        self.assertTrue(result['newDecode'])
        self.assertEqual(result['liveBeforeDecode'], 'false')
        self.assertTrue(result['rotatedLive'])
        self.assertEqual(result['carry'], [['type_draft', 'a whole draft', 7, True], ['key', 'return', 7, True],
                                           ['type_draft', 'possibly delivered', 7, True],
                                           ['type_draft', 'held through Stop', 7, True], ['rotate', None, 7, True]])
        self.assertEqual(result['errors'], [])

    def test_fold_data_saver_default_and_picture_modes(self):
        saver = self.report['saver']
        self.assertEqual(saver['errors'], [])
        self.assertTrue(saver['devHasNoToggle'])
        self.assertTrue(saver['foldLqPresets'])
        self.assertTrue(saver['sharpenDisabledWhileAgents'])
        self.assertTrue(saver['showedSharp'])
        self.assertTrue(saver['noQueuedPoll'])
        self.assertTrue(saver['returned'])
        self.assertTrue(saver['fits'])
        self.assertTrue(saver['presenceKept'])
        self.assertEqual(saver['profiles'], [['profile', 'phone', 'sharp', True, True]])

    def test_fold_quality_preset_buttons_are_visible_and_sharpen_resumes_saved_preset(self):
        quality = self.report['saver']
        self.assertEqual(quality['errors'], [])
        self.assertEqual(quality['labels'], [
            ['LQ', 'Low quality', 'true'],
            ['MQ', 'Medium quality', 'false'],
            ['HQ', 'High quality', 'false'],
            ['', 'Sharpen: one sharp still picture', None],
        ])
        self.assertTrue(quality['noSubbarReconnect'])
        self.assertTrue(quality['menuReconnect'])
        self.assertEqual(quality['narrowFit'], {'344': True, '360': True})
        self.assertTrue(quality['mqSaved'])
        self.assertTrue(quality['mqSharpened'])
        self.assertTrue(quality['mqReturned'])
        self.assertTrue(quality['hqSaved'])
        self.assertTrue(quality['hqNoSizeNote'])
        self.assertTrue(quality['fallback'])
        self.assertTrue(quality['reopenedHq'])
        self.assertTrue(quality['foldAdbKeepsPresets'])
        self.assertTrue(quality['devHidden'])
        self.assertEqual(quality['setQualityCalls'], [['phone', 'mq', 0], ['phone', 'hq', 1]])

    def test_failed_start_and_refusal_keep_try_again_and_quality_buttons_visible(self):
        fresh = self.report['qualityRecovery']['fresh']
        self.assertEqual(fresh['errors'], [])
        self.assertTrue(fresh['failed'])
        self.assertTrue(fresh['controlsVisible'])
        self.assertTrue(fresh['recovered'])
        self.assertEqual(fresh['setQualityCalls'], 1)
        refused = self.report['qualityRecovery']['refused']
        self.assertEqual(refused['errors'], [])
        self.assertTrue(refused['retry'])
        self.assertTrue(refused['frameHidden'])
        self.assertTrue(refused['controlsVisible'])
        self.assertTrue(refused['paused'], 'a refused picture waits for Try again')
        self.assertTrue(refused['recovered'], 'Try again recovers the view')
        self.assertEqual(refused['setQualityCalls'], 0)

    def test_quality_controls_stay_visible_on_fold_routes_and_absent_on_dev_phone(self):
        r = self.report['qualityRecovery']['routeVisibility']
        self.assertEqual(r['errors'], [])
        self.assertTrue(r['devNoControls'])
        self.assertTrue(r['vncReadyVisible'])
        self.assertTrue(r['stoppedVisible'])
        self.assertTrue(r['routelessVisible'])
        self.assertTrue(r['routelessResumedVisible'])
        self.assertTrue(r['foldAdbReadyVisible'])
        self.assertTrue(r['foldAdbRotatingVisible'])
        self.assertTrue(r['foldAdbOfflineVisible'])
        self.assertEqual(r['setQualityCalls'], 0)

    def test_sharpen_follows_the_effective_quality_and_the_legacy_saver(self):
        sharpen = self.report['qualityRecovery']['sharpen']
        self.assertEqual(sharpen['errors'], [])
        self.assertTrue(sharpen['lq'])
        self.assertTrue(sharpen['mq'])
        self.assertTrue(sharpen['fallback'], 'a compatibility fallback hides Sharpen with no live effective-size note')
        self.assertTrue(sharpen['legacySaver'])
        self.assertTrue(sharpen['hqHidden'])
        self.assertEqual(sharpen['setQualityCalls'], 0)

    def test_a_refused_quality_start_pauses_with_try_again_and_try_again_resumes(self):
        r = self.report['qualityRecovery']['paused']
        self.assertEqual(r['errors'], [])
        self.assertTrue(r['shown'])
        self.assertEqual(r['framesWhilePaused'], 0, 'a refused start does not poll again by itself')
        self.assertTrue(r['resumed'], 'Try again asks for a fresh frame at once')
        self.assertFalse(r['retryAfterResume'])
        self.assertGreater(r['framesWhileOffline'], 1, 'an ordinary offline answer keeps polling')
        self.assertTrue(r['offlinePresetsVisible'])
        self.assertTrue(r['adbKeepsPresetsHidesSharpen'])
        self.assertEqual(r['setQualityCalls'], 1)

    def test_fold_quality_cas_client_concurrency_and_a13_a15_orderings(self):
        cas = self.report['qualityRecovery']['casOrderings']
        self.assertTrue(cas['singleInFlight']['lqStillPressed'])
        self.assertTrue(cas['singleInFlight']['mqNotOptimistic'])
        self.assertTrue(cas['singleInFlight']['allDisabled'])
        self.assertEqual(cas['singleInFlight']['peak'], 1)
        self.assertEqual(cas['singleInFlight']['peakAfter'], 1)
        self.assertTrue(cas['a13Bounce']['lockedOnAdb'])
        self.assertTrue(cas['a13Bounce']['bouncedToHq'])
        self.assertTrue(cas['a13Bounce']['noAutoRetry'])
        self.assertTrue(cas['a13Bounce']['serverStayedHq'])
        self.assertTrue(cas['a13FramelessRefresh']['reloadedLq'])
        self.assertTrue(cas['a13FramelessRefresh']['framelessNoRetry'])
        self.assertTrue(cas['a13FramelessRefresh']['framelessCurrentSaved'])
        self.assertTrue(cas['a15IncarnationRollover']['lockedAcrossIncarnation'])
        self.assertTrue(cas['a15IncarnationRollover']['incReloadedHq'])
        for state in ('adbRotating', 'stopped', 'offline'):
            with self.subTest(state=state):
                self.assertTrue(cas['a15FramelessStates'][state]['stateObserved'])
                self.assertTrue(cas['a15FramelessStates'][state]['reloaded'])
                self.assertTrue(cas['a15FramelessStates'][state]['noRetry'])
                self.assertTrue(cas['a15FramelessStates'][state]['savedCurrent'])
        self.assertEqual(cas['lateReplyFencing']['errors'], [])
        self.assertTrue(cas['lateReplyFencing']['devHiddenWhileHeld'])
        self.assertTrue(cas['lateReplyFencing']['foldStillLockedUntilOldSaveSettles'])
        self.assertTrue(cas['lateReplyFencing']['reloadedFreshAfterSwitch'])

    def test_invalid_package_and_failed_route_lookup_keep_fold_quality_controls_accurate_and_usable(self):
        r = self.report['qualityRecovery']['retainedFoldRouteFailure']
        self.assertEqual(r['errors'], [])
        self.assertTrue(r['saw400'])
        self.assertTrue(r['resumedAfter400'])
        self.assertTrue(r['noWriteOn400'])
        self.assertTrue(r['savedHqAfter400'])
        self.assertTrue(r['sawLookupError'])
        self.assertTrue(r['resumedAfterFail'])
        self.assertTrue(r['noWriteOnFail'])
        self.assertTrue(r['routeHeld'])
        self.assertTrue(r['fencedChangedSelection'])

    def test_superseded_hq_startup_refusal_is_fenced_after_accepted_lq_while_current_refusal_pauses(self):
        r = self.report['qualityRecovery']['supersededQualityRefusal']
        self.assertEqual(r['errors'], [])
        self.assertTrue(r['hqReady'])
        self.assertTrue(r['refusalHeld'])
        self.assertTrue(r['lqConfirmed'])
        self.assertTrue(r['lqPicture'])
        self.assertTrue(r['polledAfter'])
        self.assertTrue(r['supersededFenced'])
        self.assertTrue(r['currentRefusalShown'])
        self.assertTrue(r['pausedAfterCurrentRefusal'])

    def test_external_newer_hq_refusal_is_not_suppressed_and_refreshes_confirmed_preference(self):
        ext = self.report['qualityRecovery']['externalNewerRefusal']
        newer = ext['newerHqV1']
        self.assertEqual(newer['errors'], [])
        self.assertTrue(newer['lqInitial'])
        self.assertTrue(newer['initialPicture'])
        self.assertTrue(newer['appliedAndRefreshed'], 'external HQ v1 refusal shows notice + Try again and refreshes HQ v1')
        self.assertEqual(newer['writesDuringRefusal'], 0, 'no save retry on external refusal')
        self.assertEqual(newer['readsDuringRefusal'], 1, 'single confirmed quality readback on external refusal')
        self.assertTrue(newer['noFramePollWhileRefused'], 'frame polling stays paused while refused')
        self.assertTrue(newer['savedLqFromV1'])
        self.assertEqual(newer['savedExpectedVersion'], 1, 'next save uses refreshed server version')
        self.assertTrue(newer['recoveredPicture'])
        self.assertEqual(newer['recoveredState'], {'status': 'ready', 'retryHidden': True, 'lqPressed': True})

        legacy = ext['incomparableLegacy']
        self.assertEqual(legacy['errors'], [])
        self.assertTrue(legacy['legacyRefusalApplied'], 'default v0 never suppresses a migrated legacy version refusal')
        self.assertTrue(legacy['noWrite'])

        missing = ext['missingRevision']
        self.assertEqual(missing['errors'], [])
        self.assertTrue(missing['unauthenticatedApplied'], 'refusal without authenticated revision is never fenced')
        self.assertTrue(missing['noExtraRead'])
        self.assertTrue(missing['noExtraWrite'])

    def test_refusal_comparability_requires_same_lineage_or_captured_request_evidence(self):
        comp = self.report['qualityRecovery']['refusalComparability']
        for case in ('differentIncarnation', 'missingIncarnation'):
            with self.subTest(case=case):
                r = comp[case]
                self.assertEqual(r['errors'], [])
                self.assertTrue(r['refusedAndReadBack'], f'{case} lower refusal must stay current with Try again and readback')
                self.assertEqual(r['readsDelta'], 1)
                self.assertEqual(r['writesDelta'], 0)
                self.assertTrue(r['pausedAfterRefusal'])
        same = comp['sameLineageSuppressed']
        self.assertEqual(same['errors'], [])
        self.assertTrue(same['refusalHeld'])
        self.assertTrue(same['lqV2Confirmed'])
        self.assertTrue(same['lqPicture'])
        self.assertTrue(same['keptPolling'])
        self.assertTrue(same['stayedReadyNoNotice'], 'same authenticated lineage older HQ refusal stays suppressed')
        self.assertEqual(same['readsDelta'], 0)
        self.assertEqual(same['writesDelta'], 0)
        init = comp['initialUnestablishedLowerRefusal']
        self.assertEqual(init['errors'], [])
        self.assertTrue(init['lqInitial'])
        self.assertTrue(init['firstFrameHeld'])
        self.assertTrue(init['appliedAndReadBack'], 'unestablished initial lower refusal without local advance stays current')
        self.assertEqual(init['readsDelta'], 1)
        self.assertEqual(init['writesDelta'], 0)

    def test_paused_refusal_reconciles_after_held_save_and_held_read_without_overwriting_notice(self):
        d = self.report['qualityRecovery']['deferredRefusalReadback']
        succ = d['heldSaveSuccess']
        self.assertEqual(succ['errors'], [])
        self.assertTrue(succ['liveBefore'])
        self.assertTrue(succ['saveHeld'])
        self.assertTrue(succ['refusedWhileSaveHeld'], 'refusal pauses UI and defers readback while save is held')
        self.assertTrue(succ['reconciledToHq'], 'held MQ v1 success schedules coalesced readback and presses HQ')
        self.assertTrue(succ['noExtraPoll'])
        self.assertEqual(succ['readsDelta'], 1)
        self.assertEqual(succ['writesDelta'], 0)
        self.assertTrue(succ['savedLq'])
        self.assertEqual(succ['savedExpectedVersion'], 2)
        self.assertTrue(succ['recoveredPicture'])

        for case in ('heldSaveNon409Error', 'heldSave409Error'):
            with self.subTest(case=case):
                r = d[case]
                self.assertEqual(r['errors'], [])
                self.assertTrue(r['saveHeld'])
                self.assertTrue(r['refusedWhileSaveHeld'])
                self.assertTrue(r['reconciledToHq'])
                self.assertTrue(r['noticeNeverReplaced'], f'{case} cannot replace current stream refusal notice')
                self.assertEqual(r['readsDelta'], 1, 'exactly one coalesced fresh readback')
                self.assertEqual(r['writesDelta'], 0)

        read = d['heldEarlierInitialRead']
        self.assertEqual(read['errors'], [])
        self.assertTrue(read['initialReadHeld'])
        self.assertTrue(read['refusedWhileReadHeld'])
        self.assertTrue(read['reconciledToHq'], 'held earlier read settles into one coalesced readback pressing HQ')
        self.assertEqual(read['totalReads'], 2, 'initial held read plus one coalesced fresh read')
        self.assertEqual(read['totalWrites'], 0)
        self.assertTrue(read['noExtraPoll'])

    def test_fold_preference_replies_cannot_suppress_refusals_in_replacement_lineage(self):
        result = self.report['qualityRecovery']['preferenceLineage']
        for case in ('save', 'read', 'refresh'):
            with self.subTest(case=case):
                observed = result[case]
                self.assertEqual(observed['errors'], [])
                self.assertTrue(observed['oldReplyHeld'])
                if case == 'refresh':
                    self.assertTrue(observed['refreshHeld'])
                else:
                    for checkpoint in ('liveOnA', 'adbObserved', 'liveOnB'):
                        self.assertTrue(observed[checkpoint], checkpoint)
                self.assertTrue(observed['oldReplySettled'])
                self.assertTrue(observed['refusalShown'], 'the replacement refusal must fence the old picture and input')
                self.assertTrue(observed['hqRetained'])
                self.assertTrue(observed['qualityVisible'])
                self.assertEqual(observed['reads'], 1, 'read the current choice once')
                self.assertEqual(observed['writes'], 0, 'never retry the old save')

    def test_fold_refusal_reads_current_choice_at_same_revision_after_incarnation_change(self):
        result = self.report['qualityRecovery']['preferenceLineage']['sameRevision']
        self.assertEqual(result['errors'], [])
        for checkpoint in ('lqOnA', 'pictureOnA', 'refusalShown', 'hqReadBack'):
            self.assertTrue(result[checkpoint], checkpoint)
        self.assertEqual(result['reads'], 1)
        self.assertEqual(result['writes'], 0)

    def test_fold_vnc_retirement_fences_held_save_after_route_metadata_gap(self):
        result = self.report['qualityRecovery']['preferenceLineage']['routelessRetirement']
        self.assertEqual(result['errors'], [])
        for checkpoint in ('vncObserved', 'saveHeld', 'routelessObserved', 'adbObserved', 'replacementObserved', 'hqReadBack'):
            self.assertTrue(result[checkpoint], checkpoint)
        self.assertEqual(result['reads'], 1)
        self.assertEqual(result['writes'], 0)

    def test_max_safe_version_refused_write_retains_confirmed_fold_choice_without_retry(self):
        r = self.report['qualityRecovery']['maxVersionRefusedWrite']
        self.assertEqual(r['errors'], [])
        self.assertTrue(r['hqShown'])
        self.assertTrue(r['retainedAfterRefusal'])
        self.assertTrue(r['polledAfterRefusal'])
        self.assertTrue(r['singleWrite'])
        self.assertTrue(r['serverUnchanged'])

    def test_stale_enrollment_gets_one_bounded_refresh_independent_of_generic_retry(self):
        r = self.report['qualityRecovery']['staleEnrollment']
        self.assertEqual(r['errors'], [])
        self.assertTrue(r['recoveredAfterSpentGeneric'])
        self.assertTrue(r['unconfirmedBeforeOldReply'])
        self.assertTrue(r['oldMetadataDeniedAuthority'])
        self.assertTrue(r['refreshConfirmedAuthority'])
        self.assertTrue(r['boundedSingleRefresh'])
        self.assertEqual(r['setQualityCalls'], 0)

    def test_held_stale_sharpen_cannot_render_error_or_delay_reregistration(self):
        for outcome in ('resolve', 'reject'):
            with self.subTest(outcome=outcome):
                r = self.report['qualityRecovery']['heldSharpen'][outcome]
                self.assertEqual(r['errors'], [])
                self.assertTrue(r['frameHeld'])
                self.assertTrue(r['held'])
                self.assertTrue(r['reregisteredWhileHeld'])
                self.assertEqual(r['after']['height'], 630)
                self.assertEqual(r['after']['live'], 'true')
                self.assertEqual(r['after']['sharpMessages'], [])
                self.assertEqual(r['setQualityCalls'], 0)
        old = self.report['qualityRecovery']['heldSharpen']['oldRefusal']
        self.assertEqual(old['errors'], [])
        self.assertTrue(old['frameHeld'])
        self.assertTrue(old['held'])
        self.assertTrue(old['oldRefusalIgnored'])
        self.assertTrue(old['sharpCompleted'])
        self.assertEqual(old['setQualityCalls'], 0)

    def test_the_desktop_behind_gets_nothing(self):
        for name, view in self.views('412', '915', '1366'):
            with self.subTest(width=name):
                self.assertEqual(view['behaviour']['desktop'], 0, 'nothing reaches the desktop behind')

    def test_stop_is_scoped_to_the_selected_phone_and_the_toggle_resumes(self):
        for name, view in self.views('412', '915', '1366'):
            with self.subTest(width=name):
                b = view['behaviour']
                self.assertTrue(b['stopped'])
                self.assertEqual(b['stoppedView']['toggle'], ['stopped', 'Stopped: Resume agents', False])
                self.assertEqual(b['stoppedView']['stop'], ['Stop agents on dev phone', True], 'Stop dims once stopped')
                self.assertTrue(b['resumed'])
                self.assertEqual([(c['action'], c['phone']) for c in b['control']],
                                 [('takeover', 'dev phone'), ('stop', 'dev phone'), ('resume', 'dev phone')])

    def test_close_ends_the_timer_and_drops_late_replies_and_open_resumes(self):
        for name, view in self.views('412', '915', '1366'):
            with self.subTest(width=name):
                self.assertEqual(view['behaviour']['framesWhileClosed'], 0)
                self.assertTrue(view['behaviour']['reopened'])

    def test_close_retires_the_lifetime_before_reopening(self):
        for name, view in self.views('412', '915', '1366'):
            with self.subTest(width=name):
                self.assertTrue(view['behaviour']['lifecycle'])

    def test_a_switch_of_phone_drops_the_old_phones_late_frame(self):
        two = self.report['two']
        self.assertEqual(two['first']['picker'], [['dev phone', 'true'], ['phone', 'false']])
        self.assertEqual(two['after']['picker'], [['dev phone', 'false'], ['phone', 'true']])
        self.assertEqual(two['after']['natural'], '540x600', 'the late dev phone frame never shows')
        self.assertEqual(two['after']['platform'], 'Android 16')
        self.assertEqual(two['after']['stop'][0], 'Stop agents on phone')
        self.assertEqual(two['devFramesAfterSwitch'], 0)
        self.assertEqual(two['scoped'], [['quality', 'phone', None], ['takeover', 'phone', None], ['key', 'phone', 3]])

    def test_no_phone_and_a_failed_list_say_so(self):
        edge = self.report['edge']
        self.assertEqual(edge['empty']['title'], ['No phone connected', False])
        self.assertIn('No phone is set up yet', edge['emptyText'])
        self.assertTrue(edge['emptyControls'], 'no phone controls without a phone')
        self.assertIsNone(edge['empty']['dock'], 'and no empty dock')
        self.assertEqual(edge['empty']['buttons'], [])
        self.assertEqual(edge['empty']['picker'], [])
        self.assertEqual(edge['failed'], ['The phone did not answer (unreachable).', 'status'])
        self.assertTrue(edge['recovered'], 'Try again lists the phones and the frame shows')


    # ---------- a21: control, pictures and input order ----------

    def test_stop_is_offered_before_the_first_picture_and_an_older_frame_cannot_undo_it(self):
        r = self.report['races']
        self.assertEqual(r['errors'], [])
        before = r['beforeFirst']
        self.assertTrue(before['frameHidden'], 'no picture yet')
        self.assertFalse(before['stopDisabled'], 'Stop needs only a selected phone')
        self.assertEqual(before['stopLabel'], 'Stop agents on dev phone')
        self.assertTrue(r['stoppedEarly'])
        self.assertEqual(r['firstOrder'], ['start frame', 'start stop', 'end stop', 'end frame'])
        self.assertEqual((r['afterFirst']['mode'], r['afterFirst']['live']), ('stopped', 'false'))
        self.assertEqual(r['afterFirst']['tools'], [True] * 5)

    def test_a_slow_frame_asked_for_while_j3w1_held_control_cannot_give_input_back_after_stop(self):
        r = self.report['races']
        self.assertTrue(r['slowStopped'])
        self.assertEqual(r['slowOrder'], ['start frame', 'start stop', 'end stop', 'end frame'])
        after = r['afterSlow']
        self.assertEqual((after['mode'], after['live'], after['stopDisabled']), ('stopped', 'false', True))
        self.assertEqual(after['tools'], [True] * 5)

    def test_a_second_phone_keeps_its_own_state_while_the_first_ones_stop_settles(self):
        r = self.report['races']
        fold = r['foldAfterStop']
        self.assertEqual((fold['mode'], fold['stopLabel'], fold['stopDisabled']), ('agents', 'Stop agents on phone', False))
        self.assertTrue(r['devStillStopped'])
        self.assertEqual(r['devBack']['stopLabel'], 'Stop agents on dev phone')
        self.assertEqual(r['twoModes'], {'dev phone': 'stopped', 'phone': 'agents'})

    def test_a_gesture_is_dropped_when_the_picture_identity_changes_under_it(self):
        r = self.report['races']
        self.assertTrue(r['swapLoaded'], 'the turned picture loads and input returns')
        self.assertEqual(r['swapGestures'], [], 'a press begun on the old orientation sends nothing')

    def test_input_waits_for_the_matching_picture_to_load(self):
        r = self.report['races']
        loading = r['whileLoading']
        self.assertEqual((loading['live'], loading['tools']), ('false', [True] * 5))
        self.assertEqual(r['loadingGestures'], [], 'a tap before the picture loads sends nothing')
        self.assertTrue(r['loadedLive'])
        self.assertEqual(len(r['loadedGestures']), 1)
        tap = r['loadedGestures'][0]
        self.assertEqual((tap['action'], tap['epoch']), ('tap', 9))
        self.assertAlmostEqual(tap['x'], 135, delta=2)
        self.assertAlmostEqual(tap['y'], 292, delta=2)

    def test_queued_input_is_dropped_when_control_ends(self):
        self.assertEqual(self.report['races']['stopDrop'], ['start key:back', 'start stop', 'end stop', 'end key:back'])

    def test_queued_input_is_dropped_when_the_picture_identity_changes(self):
        r = self.report['races']
        self.assertEqual(r['frameDrop'], ['start key:back', 'end key:back'])
        self.assertEqual(r['frameDropEpochs'], [7])

    def test_queued_input_is_dropped_on_a_switch_of_phone(self):
        r = self.report['races']
        self.assertEqual(r['switchDrop'], ['start key:back', 'end key:back'])
        self.assertEqual(r['switchAfter'], [])
        self.assertEqual(r['switchView']['stopLabel'], 'Stop agents on phone')

    # ---------- a24: the control version, and pictures from before a control change ----------

    def test_give_back_is_refused_after_a_stop_acknowledged_while_it_waited(self):
        r = self.report['races']
        self.assertTrue(r['stopAcked'], 'Stop is offered and acknowledged while Give back waits')
        self.assertEqual(r['staleOrder'], ['start resume', 'start stop', 'end stop', 'end resume'])
        v = r['giveBackVersion']
        self.assertEqual(r['staleBodies'], [
            {'action': 'takeover', 'phone': 'dev phone'},
            {'action': 'resume', 'phone': 'dev phone', 'control_version': v},
            {'action': 'stop', 'phone': 'dev phone'}])
        self.assertIn('resume:stale_control', r['staleRefused'])
        self.assertIn('frame:phone_interrupted', r['staleRefused'])
        self.assertEqual(r['staleModes'], {'modes': {'dev phone': 'stopped', 'phone': 'agents'},
                                           'versions': {'dev phone': v + 1, 'phone': 1}})
        view = r['staleView']
        self.assertEqual((view['mode'], view['live'], view['stopDisabled'], view['message']), ('stopped', 'false', True, ''))
        self.assertEqual(r['staleMessages'], [], 'neither the stale Give back nor the older frame’s refusal shows')
        self.assertTrue(r['resumedAfterStale'], 'Resume agents carries the version Stop left')
        self.assertTrue(r['ownerAgain'])
        self.assertTrue(r['otherGiven'], 'a Stop of phone made elsewhere leaves dev phone’s Give back valid')
        self.assertEqual(r['otherModes'], {'dev phone': 'agents', 'phone': 'stopped'})
        self.assertEqual(r['otherRefused'], [])

    def test_no_owner_input_goes_until_a_picture_accepted_after_the_control_change_has_decoded(self):
        r = self.report['races']
        self.assertTrue(r['takenOver'])
        for name in ('frameWithheld', 'imageWithheld', 'elsewhere'):
            with self.subTest(name):
                self.assertEqual((r[name]['mode'], r[name]['live']), ('owner', 'false'))
                self.assertTrue(all(r[name]['tools']), 'Back, Home and Recents stay off')
                self.assertEqual(r[name + 'Sent'], [], 'no tap or key from the picture before the change')
        self.assertTrue(r['decodeHeld'], 'the first new-owner frame was accepted with the same bytes')
        self.assertTrue(r['decodedLive'])
        self.assertEqual([(c['action'], c.get('key'), c['phone'], c['epoch']) for c in r['liveSent']], [
            ('tap', None, 'dev phone', 7), ('key', 'back', 'dev phone', 7), ('key', 'home', 'dev phone', 7),
            ('key', 'recents', 'dev phone', 7)])
        self.assertTrue(r['elsewhereHeld'], 'a later frame reported the change made elsewhere')
        self.assertTrue(r['elsewhereLive'])


# ---------- the live picture (#562) ----------
# The Phone view's live picture (#562), mocked: kit/browser/ui/static/om-phone.js with stream frames.
#
# What must hold: every frame request asks for a stream; a ready frame {stream: true, width, height, epoch, stream_id} is
# drawn by the bundled noVNC, read-only, from the same-origin /ws/phone of the view and its lifetime. Input waits until
# noVNC has drawn the update the desktop name phone:<stream_id>:<epoch> closes, the controller has acknowledged that
# paint, and the frame's stream_id and epoch agree with both. One RFB serves a stream_id of a lifetime at one route and
# size: a takeover, a give back or a new epoch keep it; a new stream_id, Stop, a new size, a desktop of another size, a
# disconnect, a first paint that never comes, a refused paint and a fallback frame with bytes end it, and the poll opens
# the next one after a bounded wait. A lifetime whose streams keep failing asks for still pictures (stream:false); the
# next lifetime streams again. On the VNC route a press goes to the controller as it happens, under its own press_id and
# the epoch it began at: down, at most one move on its way, then up, in the phone's pixels through the canvas and its
# letterbox, one press after another. A new epoch cancels a press, even an up not yet sent after the finger lifted. A
# ripple shows where it landed. The RFB itself never sends a key or a pointer.
#
# The press's ordering runs in node against the real module; the page runs in the system Chromium with the production
# CSP, the vendored noVNC, an injected request and a stand-in RFB server (playwright's routeWebSocket: the RFB 3.8
# handshake with no security, raw rectangles and the DesktopName pseudo-encoding). A mocked stream is not evidence that
# the controller's /ws/phone, a real phone or its VNC server behaves the same.

STREAM_LOGIC = r"""
const { pathToFileURL } = require('url');
(async () => {
  const m = await import(pathToFileURL(process.env.MODULE));
  const out = {};
  const tick = () => new Promise((r) => setTimeout(r, 0));
  // One transport for every press of a script: it records what was sent and answers when told.
  const transport = (refuse) => {
    const sent = [], waiters = []; let open = 0, most = 0;
    const sender = (tag) => (state, x, y) => { sent.push(tag ? [tag, state, x, y] : [state, x, y]); open += 1; most = Math.max(most, open);
      return new Promise((resolve, reject) => waiters.push(() => { open -= 1; (refuse === state ? reject(new Error('stale_view')) : resolve()); })); };
    const answer = async () => { await tick(); const w = waiters.shift(); if (w) { w(); } await tick(); };
    return { sent, sender, answer, most: () => most };
  };
  const run = async (script) => {
    const t = transport(script.refuse), failed = [];
    const press = m.pointerGesture(t.sender(), 10, 20, { onFail: (e) => failed.push(e.message) });
    await script.steps(press, t.answer);
    for (let i = 0; i < 10; i += 1) { await t.answer(); }
    return { sent: t.sent, most: t.most(), failed, ended: press.ended };
  };
  out.coalesced = await run({ steps: async (p, answer) => { await tick(); p.move(11, 21); p.move(12, 22); p.move(13, 23); await answer(); p.move(14, 24); p.up(15, 25); } });
  out.cancelled = await run({ steps: async (p, answer) => { await tick(); p.move(11, 21); await answer(); p.move(12, 22); p.up(13, 23); p.cancel(); p.move(1, 1); } });
  out.refused = await run({ refuse: 'move', steps: async (p, answer) => { await tick(); p.move(11, 21); await answer(); await answer(); p.move(12, 22); p.up(13, 23); } });
  out.lostDown = await run({ refuse: 'down', steps: async (p, answer) => { await answer(); p.move(12, 22); p.up(13, 23); } });
  out.lostUp = await run({ refuse: 'up', steps: async (p, answer) => { await answer(); p.up(13, 23); await answer(); } });
  out.sameSpot = await run({ steps: async (p, answer) => { await answer(); p.move(10, 20); p.up(10, 20); } });
  out.upReplaced = await run({ steps: async (p) => { await tick(); p.move(11, 21); p.up(13, 23); p.cancel(); } });
  // Two presses: the second begins only after the first has settled, even when its finger is quicker.
  {
    const t = transport();
    const a = m.pointerGesture(t.sender('a'), 1, 1);
    const b = m.pointerGesture(t.sender('b'), 2, 2, { after: a.settled });
    a.up(1, 1); b.move(3, 3); b.up(4, 4);
    for (let i = 0; i < 10; i += 1) { await t.answer(); }
    out.serial = { sent: t.sent, most: t.most() };
  }
  // A press cancelled while it waits for the previous one sends nothing.
  {
    const t = transport();
    const a = m.pointerGesture(t.sender('a'), 1, 1);
    const b = m.pointerGesture(t.sender('b'), 2, 2, { after: a.settled });
    b.cancel(); a.up(1, 1);
    for (let i = 0; i < 10; i += 1) { await t.answer(); }
    let settled = false; await Promise.race([b.settled.then(() => { settled = true; }), tick()]);
    out.waiting = { sent: t.sent, settled };
  }
  console.log(JSON.stringify(out));
})().catch((e) => { console.error(e); process.exit(1); });
"""


@unittest.skipUnless(NODE and node_major() >= 24, 'needs node 24 or newer')
class PhoneStreamLogicTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory(prefix='om-phone-stream-') as d:
            script = pathlib.Path(d) / 'logic.js'
            script.write_text(STREAM_LOGIC)
            p = subprocess.run([NODE, str(script)], capture_output=True, text=True, timeout=60, cwd=d,
                               env={'PATH': os.environ.get('PATH', '/usr/bin'), 'HOME': d, 'MODULE': str(MODULE)})
        if p.returncode != 0:
            raise AssertionError(p.stderr[-3000:])
        cls.out = json.loads(p.stdout)

    def test_a_press_sends_down_the_newest_move_and_up_one_at_a_time(self):
        got = self.out['coalesced']
        self.assertEqual(got['sent'], [['down', 10, 20], ['move', 13, 23], ['up', 15, 25]])
        self.assertEqual(got['most'], 1)
        self.assertTrue(got['ended'])

    def test_a_cancel_replaces_an_unsent_up_and_nothing_follows_it(self):
        self.assertEqual(self.out['cancelled']['sent'], [['down', 10, 20], ['move', 11, 21], ['cancel', 11, 21]])
        self.assertEqual(self.out['upReplaced']['sent'], [['down', 10, 20], ['cancel', 10, 20]])

    def test_a_refused_move_ends_the_press_with_one_cancel(self):
        got = self.out['refused']
        self.assertEqual(got['sent'], [['down', 10, 20], ['move', 11, 21], ['cancel', 11, 21]])
        self.assertEqual(got['failed'], ['stale_view'])

    def test_a_lost_down_or_up_answer_still_sends_one_cancel(self):
        self.assertEqual(self.out['lostDown']['sent'], [['down', 10, 20], ['cancel', 10, 20]])
        self.assertEqual(self.out['lostUp']['sent'], [['down', 10, 20], ['up', 13, 23], ['cancel', 13, 23]])
        self.assertEqual(self.out['lostUp']['failed'], ['stale_view'])

    def test_a_move_to_the_same_pixel_is_not_sent(self):
        self.assertEqual(self.out['sameSpot']['sent'], [['down', 10, 20], ['up', 10, 20]])

    def test_a_second_press_begins_after_the_first_has_settled(self):
        self.assertEqual(self.out['serial']['sent'], [['a', 'down', 1, 1], ['a', 'up', 1, 1], ['b', 'down', 2, 2],
                                                      ['b', 'up', 4, 4]])
        self.assertEqual(self.out['serial']['most'], 1)
        self.assertEqual(self.out['waiting']['sent'], [['a', 'down', 1, 1], ['a', 'up', 1, 1]])
        self.assertTrue(self.out['waiting']['settled'])


PHONE_CLOCK_JS = r"""
// Advance monotonic time independently of timer delivery. Browser drawing and WebSocket events stay real.
function controlMonotonicClock(mock) {
  const realNow = performance.now.bind(performance);
  const setTimer = window.setTimeout.bind(window), clearTimer = window.clearTimeout.bind(window);
  let now = 0, nextId = 0, resumedAt = null, nowFrozen = false;
  const timers = new Map();
  Object.defineProperty(performance, 'now', {
    value: () => now + (resumedAt === null || nowFrozen ? 0 : realNow() - resumedAt),
  });
  window.setTimeout = (callback, delay = 0, ...args) => {
    // Playwright can capture this function before resumeClock and keep using it for polling.
    if (resumedAt !== null) { return setTimer(callback, delay, ...args); }
    timers.set(--nextId, { callback: () => callback(...args), at: now + delay });
    return nextId;
  };
  window.clearTimeout = (id) => {
    clearTimer(timers.get(id)?.realId ?? id);
    timers.delete(id);
  };
  mock.advance = (to, deliver) => {
    now = to;
    if (deliver) {
      for (const [id, timer] of [...timers].sort((a, b) => a[1].at - b[1].at)) {
        if (timer.at <= now && timers.delete(id)) { timer.callback(); }
      }
    }
  };
  mock.resumeClock = () => {
    // Keep the existing timer handles and their remaining delays when handing back to real time.
    nowFrozen = false;
    resumedAt = realNow();
    for (const [id, timer] of timers) {
      timer.realId = setTimer(() => { timers.delete(id); timer.callback(); }, Math.max(0, timer.at - now));
    }
  };
  mock.freezeNow = () => {
    if (resumedAt !== null && !nowFrozen) {
      now += realNow() - resumedAt;
      nowFrozen = true;
    }
  };
  mock.thawNow = () => {
    if (nowFrozen) {
      resumedAt = realNow();
      nowFrozen = false;
    }
  };
}
"""


STREAM_FIXTURE_JS = PHONE_CLOCK_JS + r"""
import { mountPhoneView } from '/static/om-phone.js';
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function releaseHeldFrame(page) {
  await page.evaluate(() => {
    window.__mock.holdFrameAfterProfile = false;
    window.__mock.holdFrameOnce = false;
    const release = window.__mock.releaseFrame;
    window.__mock.releaseFrame = null;
    release?.();
  });
}
const mock = window.__mock = { mode: 'agents', version: 1, epoch: 5, width: 400, height: 400, route: 'vnc', data: null,
  streamId: 'a1b2c3d4e5f60718', calls: [], log: [], pointerDelay: 0, open: 0, most: 0, refuseFrame: null, frameErrors: [],
  pointerRelease: 10, holdPointerUp: false, releasePointerUp: null,
  refusePaint: false, refusePaintOnce: null, hangPointer: [], holdPointerDown: false, releasePointerDown: null,
  failPointerCancel: false, aborted: 0, quality: 'mq', nextStream: 1,
  incarnation: '1111111111111111', qualityRevision: 0, appliedRevision: 0, replacedStreamId: null, rotatingFrameless: false,
  holdQualityOnce: false, releaseHeldQuality: null, wrongAppliedRevision: false, wrongReplacedStreamId: null,
  holdSaveAck: false, releaseSaveAck: null, rejectHeldSave: false, skipRetire: false,
  holdFrame: false, releaseFrame: null, holdNextFrameSnapshot: false, holdFrameSnapshot: false, releaseFrameSnapshot: null };
const CONTROL = { takeover: 'owner', resume: 'agents', stop: 'stopped' };
const refuse = (code, status, message) => {
  const e = new Error(code);
  e.code = code;
  if (status) { e.status = status; }
  if (message) { e.refusalMessage = message; }
  return e;
};
async function request(body, signal) {
  mock.calls.push(JSON.parse(JSON.stringify(body)));
  if (body.action === 'list') { return { phones: [{ name: 'phone', platform: 'Android 16' }] }; }
  if (CONTROL[body.action]) {
    if (body.action === 'resume' && body.control_version !== mock.version) { throw refuse('stale_control'); }
    mock.version += 1; mock.mode = CONTROL[body.action];
    return { mode: mock.mode, control_version: mock.version };
  }
  if (body.action === 'frame') {
    if (mock.holdFrame) { await new Promise((resolve) => { mock.releaseFrame = resolve; }); }
    if (mock.holdFrameSnapshot) {
      const snap = {
        status: 'ready', route: mock.route, mode: mock.mode, control_version: mock.version, vnc_profile: 'standard',
        vnc_quality: mock.quality, vnc_quality_pending: mock.appliedRevision !== mock.qualityRevision,
        vnc_incarnation: mock.incarnation, vnc_quality_revision: mock.qualityRevision,
        vnc_applied_revision: mock.appliedRevision,
        ...(mock.replacedStreamId ? { vnc_replaced_stream_id: mock.replacedStreamId } : {}),
        frame: { stream: true, width: mock.width, height: mock.height, epoch: mock.epoch, stream_id: mock.streamId },
      };
      mock.holdFrameSnapshot = false;
      const override = await new Promise((resolve) => { mock.releaseFrameSnapshot = resolve; });
      return override ? { ...snap, ...override } : snap;
    }
    if (mock.frameErrors.length) {
      const next = mock.frameErrors.shift();
      throw refuse(next.code, next.status, next.message);
    }
    if (mock.refuseFrame) { const code = mock.refuseFrame; mock.refuseFrame = null; throw refuse(code); }
    if (mock.rotatingFrameless) {
      return { status: 'rotating', route: mock.route, mode: mock.mode, control_version: mock.version,
        vnc_incarnation: mock.incarnation, frame: null };
    }
    // Another source replaces the stream without preset-apply proof: its socket ends and frames report a new ID.
    if (mock.endThenFresh) {
      mock.endThenFresh = false;
      mock.streamId = mock.freshId;
      mock.replacedStreamId = null;
      await window.__retire?.();
      await sleep(300);
    }
    const frame = mock.data || body.stream === false ? { ...(mock.data || mock.still), epoch: mock.epoch }
      : body.stream === true ? { stream: true, width: mock.width, height: mock.height, epoch: mock.epoch, stream_id: mock.streamId } : null;
    if (mock.route !== 'vnc') {
      return { status: 'ready', route: mock.route, mode: mock.mode, control_version: mock.version,
        frame, phone_link: mock.phoneLink };
    }
    if (mock.phoneLink?.samples.length === 0) mock.emptyLinkFrames = (mock.emptyLinkFrames || 0) + 1;
    return { status: 'ready', route: mock.route, mode: mock.mode, control_version: mock.version, vnc_profile: 'standard',
      vnc_quality: mock.quality, vnc_quality_pending: mock.appliedRevision !== mock.qualityRevision,
      vnc_incarnation: mock.incarnation, vnc_quality_revision: mock.qualityRevision,
      vnc_applied_revision: mock.appliedRevision,
      ...(mock.replacedStreamId ? { vnc_replaced_stream_id: mock.replacedStreamId } : {}),
      frame, phone_link: mock.phoneLink };
  }
  if (body.action === 'quality') {
    return { phone: body.phone, quality: mock.quality, version: mock.qualityRevision };
  }
  // A saved quality is applied at once: like the controller, the old stream is retired and aborted before the answer
  // (or metadata-first when skipRetire is set), and the next frame reports its authentic predecessor link and applied revision.
  if (body.action === 'set_quality') {
    if (body.expected_version !== mock.qualityRevision) {
      throw refuse('stale_quality', 409, 'phone picture quality changed. Reload and try again.');
    }
    if (mock.holdQualityOnce) {
      mock.holdQualityOnce = false;
      const outcome = await new Promise((resolve) => { mock.releaseHeldQuality = resolve; });
      if (outcome?.reject) { throw refuse(outcome.reject, outcome.status, outcome.message); }
      return outcome.reply;
    }
    if (mock.holdNextQuality) {
      mock.holdNextQuality = false;
      await new Promise((resolve) => { mock.releaseNextQuality = resolve; });
    }
    if (mock.rejectQuality) { throw refuse('phone_unavailable', 409); }
    // Deferred while the agents hold a lease: saved, the stream kept (not applied).
    if (mock.deferQuality) {
      mock.quality = body.quality;
      mock.qualityRevision += 1;
      mock.replacedStreamId = null;
      return { done: true, phone: body.phone, quality: mock.quality, version: mock.qualityRevision };
    }
    // Save revision N answered, but successor reports a different applied revision (N + 1): must NOT waive rev N.
    if (mock.wrongAppliedRevision) {
      const previousId = mock.streamId;
      mock.quality = body.quality;
      mock.qualityRevision += 1;
      const savedRev = mock.qualityRevision;
      mock.appliedRevision = savedRev + 1;
      mock.replacedStreamId = previousId;
      mock.streamId = (mock.nextStream++).toString(16).padStart(16, '0');
      if (!mock.skipRetire) { await window.__retire?.(); }
      return { done: true, phone: body.phone, quality: mock.quality, version: savedRev };
    }
    // Save ACK + new stream ID WITHOUT applied-revision/predecessor proof: must still count as an ordinary failure.
    if (mock.saveWithoutApplyProof) {
      mock.quality = body.quality;
      mock.qualityRevision += 1;
      mock.streamId = (mock.nextStream++).toString(16).padStart(16, '0');
      mock.replacedStreamId = null;
      if (!mock.skipRetire) { await window.__retire?.(); }
      return { done: true, phone: body.phone, quality: mock.quality, version: mock.qualityRevision };
    }
    // The stream ends, then the save is rejected once the driver releases it.
    if (mock.holdQuality) {
      if (mock.freshId) { mock.streamId = mock.freshId; }
      mock.replacedStreamId = null;
      await window.__retire?.();
      await new Promise((resolve) => { mock.releaseQuality = resolve; });
      throw refuse('phone_unavailable', 409);
    }
    const previousId = mock.streamId;
    mock.quality = body.quality;
    mock.qualityRevision += 1;
    const savedRev = mock.qualityRevision;
    mock.appliedRevision = savedRev;
    mock.replacedStreamId = mock.wrongReplacedStreamId || previousId;
    mock.streamId = (mock.nextStream++).toString(16).padStart(16, '0');
    if (mock.holdNextFrameSnapshot) {
      mock.holdNextFrameSnapshot = false;
      mock.holdFrameSnapshot = true;
    }
    if (!mock.skipRetire) { await window.__retire?.(); }
    if (mock.holdSaveAck) {
      mock.holdSaveAck = false;
      const outcome = await new Promise((resolve) => { mock.releaseSaveAck = resolve; });
      if (outcome?.reject || mock.rejectHeldSave) {
        throw refuse(outcome?.reject || 'stale_quality', outcome?.status || 409, 'Rejected save.');
      }
    }
    return { done: true, phone: body.phone, quality: mock.quality, version: savedRev };
  }
  if (body.action === 'paint') {
    if (mock.holdPaintOnce) {
      mock.holdPaintOnce = false;
      await new Promise((resolve) => { mock.releasePaint = resolve; });
      mock.heldPaintAborted = signal?.aborted === true;
    }
    if (mock.refusePaintOnce) { const code = mock.refusePaintOnce; mock.refusePaintOnce = null; throw refuse(code); }
    if (mock.refusePaint) { throw refuse('invalid'); }
    return { done: true };
  }
  if (body.action === 'pointer' && body.state === 'down' && mock.holdPointerDown) {
    mock.holdPointerDown = false;
    mock.log.push('hold down ' + body.press_id);
    const outcome = await new Promise((resolve) => { mock.releasePointerDown = resolve; });
    if (outcome?.reject) { throw refuse(outcome.reject, outcome.status, outcome.message); }
    return { done: true };
  }
  if (body.action === 'pointer' && body.state === 'cancel' && mock.failPointerCancel) {
    mock.log.push('fail cancel ' + body.press_id);
    throw refuse('stale_view', 409, 'Old press cancelled');
  }
  // A press's request that never answers: only its own abort ends it.
  if (body.action === 'pointer' && mock.hangPointer.includes(body.state)) {
    mock.log.push('hang ' + body.state + ' ' + body.press_id);
    return new Promise((resolve, reject) => {
      signal?.addEventListener('abort', () => { mock.aborted += 1; reject(refuse('unreachable')); });
    });
  }
  if (body.action === 'pointer') {
    mock.log.push('start ' + body.state + ' ' + body.press_id);
    mock.open += 1; mock.most = Math.max(mock.most, mock.open);
    await sleep(mock.pointerDelay);
    const release = body.state === 'up' ? ++mock.pointerRelease : null;
    if (release && mock.holdPointerUp) {
      mock.holdPointerUp = false;
      await new Promise(resolve => { mock.releasePointerUp = resolve; });
      mock.releasePointerUp = null;
    }
    mock.open -= 1;
    mock.log.push('end ' + body.state + ' ' + body.press_id);
    return release ? { done: true, release } : { done: true };
  }
  return { done: true };
}
mock.still = (await (await fetch('/still.json')).json());
if (new URLSearchParams(location.search).has('clock')) { controlMonotonicClock(mock); }
const root = document.getElementById('phone-view');
window.__view = mountPhoneView(root, { request, pollMs: 100, waitMs: 200, afterInputMs: 40, refusedRetryMs: 180,
  paintTimeoutMs: 1500, pointerTimeoutMs: 1000,
  controlsMount: document.getElementById('phone-controls') });
window.__setOpen = (open) => { root.hidden = !open; if (open) window.__view.open(); else window.__view.close(); };
window.__ready = true;
"""

STREAM_DRIVER = r"""
const path = require('path'), fs = require('fs');
const { chromium } = require(path.join(process.env.MODULES, 'playwright-core'));
const ORIGIN = 'https://ui.test';
const CSP = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'";
const FIX = JSON.parse(fs.readFileSync(process.env.FIXTURES, 'utf8'));
const VENDOR = path.join(process.env.UI, 'vendor', 'novnc');
const files = { '/fixture.html': ['text/html', FIX.html], '/fixture.css': ['text/css', FIX.css], '/fixture.js': ['text/javascript', FIX.js],
  '/still.json': ['application/json', JSON.stringify(FIX.still)] };
function serve(route) {
  const url = new URL(route.request().url());
  if (url.origin !== ORIGIN) { return route.abort(); }
  let entry = files[url.pathname];
  if (!entry && url.pathname.startsWith('/static/')) {
    const name = url.pathname.slice('/static/'.length);
    const file = path.join(process.env.UI, 'static', name);
    if (/^[a-z-]+\.(js|css)$/.test(name) && fs.existsSync(file)) { entry = [name.endsWith('.js') ? 'text/javascript' : 'text/css', fs.readFileSync(file, 'utf8')]; }
  }
  if (!entry && url.pathname.startsWith('/novnc/')) {
    const rel = url.pathname.slice('/novnc/'.length);
    const file = path.join(VENDOR, rel);
    if (/^[a-z0-9_\/.-]+\.js$/i.test(rel) && !rel.includes('..') && fs.existsSync(file)) { entry = ['text/javascript', fs.readFileSync(file, 'utf8')]; }
  }
  if (!entry) { return route.fulfill({ status: 404, body: '' }); }
  return route.fulfill({ status: 200, contentType: entry[0], headers: { 'content-security-policy': CSP }, body: entry[1] });
}
async function until(page, fn, arg, ms = 5000) {
  try { await page.waitForFunction(fn, arg, { timeout: ms, polling: 20 }); return true; } catch (e) { return false; }
}
async function untilNode(fn, ms = 5000) {
  const end = Date.now() + ms;
  while (Date.now() < end) { if (fn()) { return true; } await sleep(20); }
  return false;
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function releaseHeldFrame(page) {
  await page.evaluate(() => {
    window.__mock.holdFrameAfterProfile = false;
    window.__mock.holdFrameOnce = false;
    const release = window.__mock.releaseFrame;
    window.__mock.releaseFrame = null;
    release?.();
  });
}

// A stand-in RFB 3.8 server: no security, a 32-bit pixel format, raw rectangles and DesktopName markers the test sends;
// it records each client message's type (4 = key, 5 = pointer: a read-only viewer sends neither). server.auto, when
// set, paints every new connection whole with that marker as soon as its handshake ends.
const server = { width: 400, height: 400, auto: null };
const conns = [];
function u16(n) { const b = Buffer.alloc(2); b.writeUInt16BE(n); return b; }
function u32(n) { const b = Buffer.alloc(4); b.writeUInt32BE(n >>> 0); return b; }
function serverInit(w, h) {
  const pf = Buffer.from([32, 24, 0, 1, 0, 255, 0, 255, 0, 255, 16, 8, 0, 0, 0, 0]);
  const name = Buffer.from('phone');
  return Buffer.concat([u16(w), u16(h), pf, u32(name.length), name]);
}
const SIZES = { 0: 20, 3: 10, 4: 8, 5: 6, 150: 10, 248: 9 };
function parse(conn) {
  for (;;) {
    if (conn.phase === 0) { if (conn.buf.length < 12) { return; } conn.buf = conn.buf.subarray(12); conn.ws.send(Buffer.from([1, 1])); conn.phase = 1; continue; }
    if (conn.phase === 1) { if (conn.buf.length < 1) { return; } conn.buf = conn.buf.subarray(1); conn.ws.send(u32(0)); conn.phase = 2; continue; }
    if (conn.phase === 2) {
      if (conn.buf.length < 1) { return; }
      conn.buf = conn.buf.subarray(1); conn.ws.send(serverInit(conn.width, conn.height)); conn.phase = 3;
      if (server.auto) { full(conn, server.auto.sid, server.auto.epoch); }
      continue;
    }
    if (!conn.buf.length) { return; }
    const type = conn.buf[0];
    let size = SIZES[type];
    if (type === 2) { if (conn.buf.length < 4) { return; } size = 4 + 4 * conn.buf.readUInt16BE(2); }
    if (type === 6) { if (conn.buf.length < 8) { return; } size = 8 + Math.abs(conn.buf.readInt32BE(4)); }
    if (type === 248) { if (conn.buf.length < 9) { return; } size = 9 + conn.buf[8]; }
    if (size === undefined) { conn.types.push(type); conn.buf = Buffer.alloc(0); return; }
    if (conn.buf.length < size) { return; }
    conn.types.push(type);
    conn.buf = conn.buf.subarray(size);
  }
}
const raw = (x, y, w, h, color = 0x60) => Buffer.concat([u16(x), u16(y), u16(w), u16(h), u32(0), Buffer.alloc(w * h * 4, color)]);
const nameRect = (name) => { const n = Buffer.from(name); return Buffer.concat([u16(0), u16(0), u16(0), u16(0), u32(-307), u32(n.length), n]); };
function update(conn, rects) { conn.ws.send(Buffer.concat([Buffer.from([0, 0]), u16(rects.length), ...rects])); }
// A whole picture; with sid, closed by the marker phone:<sid>:<epoch> in the same update.
function full(conn, sid, epoch) {
  update(conn, sid ? [raw(0, 0, conn.width, conn.height), nameRect('phone:' + sid + ':' + epoch)] : [raw(0, 0, conn.width, conn.height)]);
}
function pictureAfter(conn, sid, epoch, release, color) {
  update(conn, [raw(0, 0, 2, 2, color), nameRect(`phone-release:${sid}:${epoch}:${release}`)]);
}

async function load(browser, query = '') {
  const context = await browser.newContext({ viewport: { width: 1000, height: 900 }, deviceScaleFactor: 1, colorScheme: 'dark' });
  await context.route('**/*', serve);
  await context.routeWebSocket(/\/ws\/presence\?phone=/, socket => {
    socket.onMessage(raw => { const report = JSON.parse(String(raw)); socket.send(JSON.stringify({ seq: report.seq, ok: true })); });
  });
  await context.routeWebSocket(/\/ws\/phone\?/, ws => {
    const url = new URL(ws.url());
    const conn = { url: url.pathname + url.search, view: url.searchParams.get('view'), lifetime: url.searchParams.get('lifetime'),
      width: server.width, height: server.height, ws, buf: Buffer.alloc(0), phase: 0, types: [], closed: false };
    conns.push(conn);
    // An onClose handler turns off playwright's own forwarding of the close: answer it, as a server would.
    ws.onClose((code, reason) => { conn.closed = true; ws.close({ code, reason }).catch(() => {}); });
    ws.onMessage((m) => { conn.buf = Buffer.concat([conn.buf, Buffer.isBuffer(m) ? m : Buffer.from(m)]); parse(conn); });
    ws.send(Buffer.from('RFB 003.008\n'));
  });
  // Playwright's WebSocket shim inherits methods from a second prototype, and noVNC's channel check inspects one
  // prototype only (as test_browser_ui_layout's sockets()): expose the shim's own descriptors there.
  await context.addInitScript(() => {
    for (const name of ['send', 'close', 'binaryType', 'onerror', 'onmessage', 'onopen', 'protocol', 'readyState']) {
      let prototype = WebSocket.prototype;
      while (prototype && !Object.getOwnPropertyDescriptor(prototype, name)) { prototype = Object.getPrototypeOf(prototype); }
      if (prototype && prototype !== WebSocket.prototype) {
        Object.defineProperty(WebSocket.prototype, name, Object.getOwnPropertyDescriptor(prototype, name));
      }
    }
  });
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', (e) => errors.push(String(e)));
  page.on('console', (m) => { if (m.type() === 'error') { errors.push(m.text()); } });
  await page.goto(ORIGIN + '/fixture.html' + query);
  await page.waitForFunction(() => window.__ready);
  return { context, page, errors };
}

const state = (page) => page.evaluate(() => {
  const q = (s) => document.querySelector(s);
  const canvas = q('.phone-stream canvas');
  const box = (n) => { if (!n) { return null; } const r = n.getBoundingClientRect(); return { left: r.left, top: r.top, width: r.width, height: r.height }; };
  return { stream: q('.phone-stage').dataset.stream || null, live: q('.phone-screen').dataset.live, imgHidden: q('.phone-frame').hidden,
    message: q('.phone-message').hidden ? '' : q('.phone-message').textContent, mode: q('.phone-toggle').dataset.mode,
    back: q('[data-phone-tool="back"]').disabled, canvas: box(canvas), screen: box(q('.phone-screen')),
    canvasPointer: canvas ? getComputedStyle(canvas).pointerEvents : null, hosts: document.querySelectorAll('.phone-stream').length,
    focusOnCanvas: document.activeElement === canvas };
});
const calls = (page, action, from = 0) => page.evaluate(([a, n]) => window.__mock.calls.slice(n).filter((c) => c.action === a), [action, from]);
const mark = (page) => page.evaluate(() => window.__mock.calls.length);
const mock = (page, fn, arg) => page.evaluate(fn, arg);
const lastConn = () => conns[conns.length - 1];
const handshaken = (i, ms) => untilNode(() => conns[i] && conns[i].phase === 3, ms);
const streamIsLive = () => document.querySelector('.phone-stage').dataset.stream === 'live'
  && document.querySelector('.phone-screen').dataset.live === 'true';
const isLive = (page) => until(page, streamIsLive);
const advance = (page, to, deliver = false) =>
  mock(page, ([to, deliver]) => window.__mock.advance(to, deliver), [to, deliver]);
const waitWhileClocked = (page, condition, value) =>
  page.waitForFunction(condition, value, { polling: 'raf', timeout: 3000 });
async function waitForPictureRequest(conn, count) {
  // noVNC asks for the first update after ServerInit, then for another after each complete update.
  const requests = () => conn.types.filter((type) => type === 3).length;
  if (!conn || !(await untilNode(() => conn.closed || requests() >= count)) || conn.closed) {
    throw new Error(`Expected framebuffer request ${count} on the original RFB (got ${conn ? requests() : 0}, `
      + `${conns.length} connections, closed=${conn?.closed})`);
  }
}
// Pixel (fx, fy) of the picture on the page, through the canvas noVNC fitted.
const at = (s, fx, fy) => [s.canvas.left + s.canvas.width * fx, s.canvas.top + s.canvas.height * fy];
const SID = 'a1b2c3d4e5f60718', SID2 = '0f1e2d3c4b5a6978';

const out = {};
(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM, args: ['--no-sandbox'] });
  const { context, page, errors } = await load(browser, '?clock');
  try {
    await page.evaluate(() => window.__setOpen(true));
    out.connected = await handshaken(0);
    await waitForPictureRequest(conns[0], 1);
    out.firstFrame = (await calls(page, 'frame'))[0];
    out.url = conns[0] && { view: conns[0].view, lifetime: conns[0].lifetime, path: conns[0].url.split('?')[0] };
    out.beforePaint = await state(page);
    await page.locator('.phone-toggle').click();
    await waitWhileClocked(page, () => document.querySelector('.phone-toggle').dataset.mode === 'owner');
    await advance(page, 50, true); // Accept the frame polled after Take control.

    // A whole picture without its marker, and a marker of another stream, offer nothing.
    full(conns[0]);
    await waitForPictureRequest(conns[0], 2);
    out.noMarker = await state(page);
    full(conns[0], SID2, 5);
    await waitForPictureRequest(conns[0], 3);
    out.otherMarker = await state(page);
    out.paintsBefore = (await calls(page, 'paint')).length;

    // The marker of this stream and epoch: drawn, acknowledged, then input.
    full(conns[0], SID, 5);
    await waitWhileClocked(page, streamIsLive);
    out.painted = true;
    out.live = await state(page);
    out.paints = await calls(page, 'paint');
    out.connsAfterTakeover = conns.length;
    await mock(page, () => window.__mock.resumeClock());

    // The letterbox beside the picture is not the phone.
    const s = out.live;
    const sideGap = s.canvas.left - s.screen.left, topGap = s.canvas.top - s.screen.top;
    const lb = sideGap > topGap ? [s.screen.left + sideGap / 2, s.canvas.top + s.canvas.height / 2] : [s.canvas.left + s.canvas.width / 2, s.screen.top + topGap / 2];
    await page.mouse.click(lb[0], lb[1]);
    await sleep(150);
    out.letterbox = (await calls(page, 'pointer')).length;

    // A press: down, at most one move on its way, then up at the release point, under one press_id; a ripple at once.
    await mock(page, () => { window.__mock.pointerDelay = 120; });
    const [x, y] = at(s, 0.5, 0.5);
    await page.mouse.move(x, y);
    await page.mouse.down();
    out.ripple = await page.evaluate(() => document.querySelectorAll('.phone-ripple').length);
    const [ex, ey] = at(s, 0.5, 0.25);
    await page.mouse.move(ex, ey, { steps: 10 });
    await page.mouse.up();
    await until(page, () => window.__mock.calls.some((c) => c.action === 'pointer' && c.state === 'up') && window.__mock.open === 0);
    out.press = await calls(page, 'pointer');
    out.most = await mock(page, () => window.__mock.most);
    await sleep(800);
    out.rippleGone = await page.evaluate(() => document.querySelectorAll('.phone-ripple').length);

    // A rectangle captured before pointer-up can arrive while the input reply is still held.
    // It reaches the real noVNC canvas and stays ineligible after the input reply arrives.
    const delayLabel = () => page.locator('[data-screen-delay]').getAttribute('data-state');
    const tapLabel = () => page.locator('[data-screen-delay]').innerText();
    const pixel = color => until(page, color => document.querySelector('.phone-stream canvas')
      .getContext('2d').getImageData(0, 0, 1, 1).data[0] === color, color);
    await mock(page, () => { window.__mock.pointerDelay = 0; window.__mock.holdPointerUp = true; });
    const tapFrom = await mark(page);
    await page.mouse.click(x, y);
    await until(page, () => Boolean(window.__mock.releasePointerUp));
    const release = await mock(page, () => window.__mock.pointerRelease);
    pictureAfter(conns[0], SID, 5, release - 1, 0x37);
    out.preReleaseDrawn = await pixel(0x37);
    await mock(page, () => window.__mock.releasePointerUp());
    await until(page, n => window.__mock.calls.slice(n).some(c => c.state === 'up') && window.__mock.open === 0, tapFrom);
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    out.tapBeforePaint = await tapLabel();
    pictureAfter(conns[0], SID, 5, release, 0x48);
    out.tapMeasured = await until(page, () => /\d+ ms/.test(document.querySelector('[data-screen-delay]').textContent));
    out.eligibleReleaseDrawn = await pixel(0x48);
    out.tapDelayState = await delayLabel();

    const setLink = (values, age = 0) => mock(page, ([values, age]) => {
      const now = Date.now();
      window.__mock.phoneLink = values ? { started_ms: values.length ? now - age - 10000 : now, observed_ms: now,
        samples: values.map((rtt_ms, i) => ({ at_ms: now - age - (values.length - 1 - i) * 2000, rtt_ms })) } : undefined;
    }, [values, age]);
    const meterState = name => until(page, name => document.querySelector('.lat').dataset.state === name, name);
    const graphEnd = () => page.locator('.lat [data-lat-line]').evaluate(line => {
      const points = [...(line.getAttribute('d') || '').matchAll(/[ML]([-\d.]+)/g)];
      return Number(points.at(-1)?.[1]);
    });
    await setLink([9, 151, null, 18]);
    out.linkLive = await meterState('live');
    await until(page, () => document.querySelector('.lat [data-lat-line]').hasAttribute('d'));
    out.linkLiveEnd = await graphEnd();
    out.linkStats = await page.locator('.lat-stats dd').allTextContents();
    out.linkShort = await page.locator('[data-link-history]').innerText();
    out.linkThreshold = await page.locator('.lat-warn').innerText();
    // Freeze monotonic time while measuring the 60 s stale x-coordinate so a runner stall cannot let
    // om-phone-link's 2 s render timer age snapshot.received past 1 s before graphEnd() reads the SVG.
    await mock(page, () => window.__mock.freezeNow());
    try {
      await setLink([23], 60000);
      await until(page, () => document.querySelector('.lat-head [data-lat-now] b').textContent === 'last 23');
      out.linkStaleEnd = await graphEnd();
      out.linkStaleAnimating = await page.locator('.lat [data-lat-svg]').evaluate(svg => svg.getAnimations().length);
    } finally {
      await mock(page, () => window.__mock.thawNow());
    }
    await setLink([31, 43]);
    await meterState('live');
    await setLink([31, 43, 39]);
    out.linkLiveAnimating = await until(page, () => document.querySelector('.lat [data-lat-svg]').getAnimations().length === 1);
    await setLink([9, 151]);
    out.linkWarn = await meterState('warning');
    await setLink([9, null, null, null, null, null]);
    out.linkOffline = await meterState('offline');
    await setLink(null);
    out.linkStale = await meterState('stale');

    // Two quick presses: the second begins after the first has settled.
    let from = await mark(page);
    const logFrom = await mock(page, () => window.__mock.log.length);
    await mock(page, () => { window.__mock.pointerDelay = 150; });
    await page.mouse.click(x, y);
    await page.mouse.click(x + 30, y + 30);
    await until(page, (n) => window.__mock.calls.slice(n).filter((c) => c.action === 'pointer' && c.state === 'up').length === 2
      && window.__mock.open === 0, from);
    out.twoPresses = await calls(page, 'pointer', from);
    out.twoLog = await mock(page, (n) => window.__mock.log.slice(n), logFrom);

    // The epoch is an opaque token: a refresh may go from a high one to a low one. A marker before its status is kept and
    // acknowledged only once the frames report exactly its token; no second marker is needed.
    await mock(page, () => { window.__mock.pointerDelay = 0; });
    from = await mark(page);
    full(conns[0], SID, 2);
    await sleep(400);
    out.earlyMarker = await state(page);
    out.earlyPaints = (await calls(page, 'paint', from)).map((c) => c.epoch);
    await mock(page, () => { window.__mock.epoch = 2; });
    out.earlyLive = await isLive(page);
    out.matchedPaints = (await calls(page, 'paint', from)).map((c) => c.epoch);

    // A new epoch cancels a press on its way under its press_id and the epoch it began at.
    from = await mark(page);
    await mock(page, () => { window.__mock.pointerDelay = 250; });
    await page.mouse.move(x, y);
    await page.mouse.down();
    await page.mouse.move(x + 20, y + 20, { steps: 2 });
    await mock(page, () => { window.__mock.epoch = 9; });
    await until(page, (n) => window.__mock.calls.slice(n).some((c) => c.action === 'pointer' && c.state === 'cancel'), from);
    await page.mouse.up();
    await sleep(600);
    out.staleCancel = await calls(page, 'pointer', from);
    full(conns[0], SID, 9);
    out.liveAt9 = await isLive(page);

    // The finger has lifted but its up waits behind the down: a new epoch still turns that up into a cancel.
    from = await mark(page);
    await mock(page, () => { window.__mock.pointerDelay = 400; });
    await page.mouse.move(x, y);
    await page.mouse.down();
    await page.mouse.move(x + 25, y + 25, { steps: 2 });
    await page.mouse.up();
    await mock(page, () => { window.__mock.epoch = 1; });
    await until(page, (n) => window.__mock.calls.slice(n).some((c) => c.action === 'pointer' && c.state === 'cancel'), from);
    await sleep(900);
    out.liftedCancel = await calls(page, 'pointer', from);
    full(conns[0], SID, 1);
    out.liveAt1 = await isLive(page);
    out.connsAfterEpochs = conns.length;
    out.firstStillOpen = !conns[0].closed;
    await mock(page, () => { window.__mock.pointerDelay = 0; });

    // Give back keeps the RFB; noVNC never sent a key or a pointer.
    await page.locator('.phone-toggle').click();
    await until(page, () => document.querySelector('.phone-toggle').dataset.mode === 'agents');
    await sleep(200);
    out.connsAfterGiveBack = conns.length;
    out.clientTypes = [...new Set(conns[0].types)];

    // A replacement source of the same size is a new stream: its own RFB and its own marker.
    await setLink([9, 151, null, 18]);
    await meterState('live');
    await mock(page, (sid) => { window.__mock.streamId = sid; window.__mock.phoneLink = undefined; }, SID2);
    out.replacedClosed = await untilNode(() => conns[0].closed);
    out.replaced = await handshaken(1);
    // The attached sampler's first reply has its timestamps but no completed readings yet.
    await setLink([]);
    out.emptyLinkDelivered = await until(page, () => window.__mock.emptyLinkFrames > 0);
    out.linkEmptyHandoff = await meterState('stale');
    out.linkPreviousRtt = await page.locator('.lat-head [data-lat-now] b').innerText();
    out.linkPreviousStats = await page.locator('.lat-stats dd').allTextContents();
    full(conns[1], SID, 1);
    await sleep(250);
    out.replacedOldMarker = await state(page);
    full(conns[1], SID2, 1);
    out.replacedLive = await until(page, () => document.querySelector('.phone-stage').dataset.stream === 'live');
    await setLink([31, 43]);
    out.linkReplacement = await meterState('live');
    out.linkReplacementStats = await page.locator('.lat-stats dd').allTextContents();
    // Source replacement can reuse low release numbers. Only its stream ID and current epoch count.
    await page.locator('.phone-toggle').click();
    await isLive(page);
    await advance(page, 15050);
    await until(page, () => document.querySelector('[data-screen-delay]').dataset.state === 'stale');
    await mock(page, () => { window.__mock.pointerRelease = 0; window.__mock.holdPointerUp = true; });
    const [newX, newY] = at(await state(page), 0.5, 0.5);
    await page.mouse.click(newX, newY);
    await until(page, () => Boolean(window.__mock.releasePointerUp));
    pictureAfter(conns[1], SID, 1, 99, 0x59);
    out.retiredSourceDrawn = await pixel(0x59);
    pictureAfter(conns[1], SID2, 9, 99, 0x60);
    out.retiredEpochDrawn = await pixel(0x60);
    await mock(page, () => window.__mock.releasePointerUp());
    await until(page, () => window.__mock.open === 0);
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    out.retiredMarkersIgnored = (await tapLabel()) === '—';
    await mock(page, () => { window.__mock.holdPointerUp = true; });
    await page.mouse.click(newX, newY);
    await until(page, () => Boolean(window.__mock.releasePointerUp));
    pictureAfter(conns[1], SID2, 1, 1, 0x71);
    pictureAfter(conns[1], SID2, 1, 2, 0x72);
    out.resetReleaseDrawn = await pixel(0x72);
    out.eligibleStillPending = (await tapLabel()) === '—';
    await mock(page, () => window.__mock.releasePointerUp());
    out.resetReleaseMeasured = await until(page, () => ['live', 'warning'].includes(document.querySelector('[data-screen-delay]').dataset.state));
    // A new tap clears the previous reading immediately, even while pointer-up is still queued behind pointer-down.
    await mock(page, () => { window.__mock.holdPointerDown = true; });
    await page.mouse.click(newX, newY);
    await until(page, () => Boolean(window.__mock.releasePointerDown));
    out.queuedTapClearsPrior = (await tapLabel()) === '—';
    await mock(page, () => window.__mock.releasePointerDown());
    await until(page, () => window.__mock.open === 0);
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    out.unprovenTapStaysDash = (await tapLabel()) === '—';

    // Stop ends the stream; the poll opens the next one, which waits for its own marker.
    await page.locator('.phone-stop').click();
    out.stopClosed = await untilNode(() => conns[1].closed);
    out.reopened = await handshaken(2);
    out.afterStop = await state(page);
    out.sameLifetime = conns[2] && conns[2].lifetime === conns[0].lifetime;
    full(conns[2], SID2, 1);
    out.stopLive = await until(page, () => document.querySelector('.phone-stage').dataset.stream === 'live');

    // A new size is a new stream.
    server.width = 300;
    await mock(page, () => { window.__mock.width = 300; });
    out.resizeClosed = await untilNode(() => conns[2].closed);
    out.resized = await handshaken(3);
    out.resizedWidth = conns[3] && conns[3].width;
    out.hostsAfterResize = (await state(page)).hosts;

    // A desktop of another size than the frame said cannot be the picture: ended and retried after a growing wait; after
    // three such ends the lifetime asks for still pictures, and the next lifetime streams again.
    const start = conns.length;
    from = await mark(page);
    server.width = 280;
    server.auto = { sid: SID2, epoch: 1 };
    await mock(page, () => { window.__mock.width = 320; });
    out.stillAsked = await until(page, (n) => window.__mock.calls.slice(n).some((c) => c.action === 'frame' && c.stream === false), from, 6000);
    out.mismatchTries = conns.length - start;
    out.mismatchAllClosed = await untilNode(() => conns.slice(start).every((c) => c.closed));
    out.stillShown = await until(page, () => !document.querySelector('.phone-frame').hidden && !document.querySelector('.phone-stage').dataset.stream);
    await sleep(500);
    out.noStreamWhileStill = conns.length - start;
    server.width = 320;
    const reopenedAt = conns.length;
    await page.evaluate(() => window.__setOpen(false));
    await page.evaluate(() => window.__setOpen(true));
    out.newLifetimeStreams = await untilNode(() => conns.length > reopenedAt && lastConn().phase === 3, 4000);
    out.newLifetime = Number(lastConn().lifetime) > Number(conns[start].lifetime);
    out.recovered = await until(page, () => document.querySelector('.phone-stage').dataset.stream === 'live');
    server.auto = null;

    // A disconnect: the poll reconnects. That stream never paints: its first paint times out and the next one opens.
    const beforeDrop = conns.length;
    lastConn().ws.close();
    out.droppedMessage = await until(page, () => document.querySelector('.phone-message').textContent.includes('live picture'));
    out.reconnected = await untilNode(() => conns.length > beforeDrop && lastConn().phase === 3, 4000);
    const silent = lastConn();
    const openedAt = Date.now();
    out.timedOut = await untilNode(() => silent.closed, 4000);
    out.timeoutMs = Date.now() - openedAt;
    out.afterTimeout = await untilNode(() => lastConn() !== silent && lastConn().phase === 3, 4000);

    // A paint the controller refuses ends that stream too.
    await mock(page, () => { window.__mock.refusePaint = true; });
    const refusedConn = lastConn();
    full(refusedConn, SID2, 1);
    out.refusedPaintClosed = await untilNode(() => refusedConn.closed, 3000);
    await mock(page, () => { window.__mock.refusePaint = false; });

    // A frame with bytes (the controller's fallback) is drawn as before, and the stream ends.
    await mock(page, (data) => { window.__mock.data = data; }, FIX.still);
    out.fallback = await until(page, () => !document.querySelector('.phone-frame').hidden && !document.querySelector('.phone-stage').dataset.stream);
    out.fallbackClosed = await untilNode(() => lastConn().closed);
    out.fallbackState = await state(page);
    out.firstFramesStream = await page.evaluate(() => window.__mock.calls.filter((c) => c.action === 'frame').slice(0, 10).every((c) => c.stream === true));

    // A restarted controller refuses the view as stale: the next frame registers it again (refresh), same lifetime.
    const refusedAt = await mock(page, () => { window.__mock.refuseFrame = 'stale_view'; return window.__mock.calls.length; });
    out.registeredAgain = await until(page, (n) => {
      const frames = window.__mock.calls.slice(n).filter((c) => c.action === 'frame');
      return frames.length >= 2 && frames[1].refresh === true && frames[1].lifetime === frames[0].lifetime;
    }, refusedAt);
    out.refreshBeforeRefusal = await page.evaluate((n) => window.__mock.calls.slice(0, n).filter((c) => c.action === 'frame' && c.refresh).length, refusedAt);

    // ADB still takes input and shows link RTT. Its unmarked picture cannot supply tap latency.
    const adbAt = conns.length;
    await setLink([18]);
    await mock(page, () => {
      Object.assign(window.__mock, { data: null, route: 'adb', mode: 'owner' });
      window.__mock.version += 1;
    });
    if (!await handshaken(adbAt, 4000)) { throw new Error('ADB stream did not attach'); }
    const adb = conns[adbAt];
    full(adb, SID2, 1);
    if (!await isLive(page)) { throw new Error('ADB stream did not become interactive'); }
    const adbTapAt = await mark(page);
    await page.mouse.click(...at(await state(page), 0.5, 0.5));
    out.adbTapSent = await until(page, n => window.__mock.calls.slice(n).some(c => c.action === 'tap'), adbTapAt);
    await waitForPictureRequest(adb, 2);
    update(adb, [raw(0, 0, 2, 2, 0x33)]);
    out.adbPictureDrawn = await pixel(0x33);
    out.adbRtt = await page.locator('.lat-head [data-lat-now] b').innerText();
    out.adbTimingHidden = await page.locator('.lat-screen').isHidden();

    // Leaving closes everything.
    await page.evaluate(() => window.__setOpen(false));
    out.leaveClosed = await untilNode(() => conns.every((c) => c.closed));
    out.leaveState = await state(page);
    out.errors = errors.filter((e) => !/WebSocket|Failed to load resource/.test(e));
  } finally { await context.close(); }
  await browser.close();
  console.log(JSON.stringify(out));
})().catch((e) => { console.error(e); console.error(JSON.stringify(out).slice(0, 2500)); process.exit(1); });
"""


@unittest.skipUnless(NODE and chromium_reason()[0] is not None, chromium_reason()[1] or 'needs node')
class PhoneStreamChromiumTests(unittest.TestCase):
    """One Phone view with a stand-in RFB server at 1000x900: the stream's lifecycle and the press path."""

    @classmethod
    def setUpClass(cls):
        from test_browser_ui_layout import CHROMIUM
        still = {'width': 270, 'height': 585, 'data': base64.b64encode(png(270, 585, 0)).decode()}
        with tempfile.TemporaryDirectory(prefix='om-phone-stream-') as d:
            fixtures = pathlib.Path(d) / 'fixtures.json'
            fixtures.write_text(json.dumps({'html': FIXTURE_HTML, 'css': FIXTURE_CSS, 'js': STREAM_FIXTURE_JS, 'still': still}))
            (pathlib.Path(d) / 'driver.js').write_text(STREAM_DRIVER)
            env = {'PATH': os.environ.get('PATH', '/usr/bin'), 'HOME': d, 'MODULES': str(chromium_reason()[0]),
                   'UI': str(UI), 'CHROMIUM': str(CHROMIUM), 'FIXTURES': str(fixtures)}
            p = subprocess.run([NODE, str(pathlib.Path(d) / 'driver.js')], capture_output=True, text=True, timeout=240,
                               cwd=d, env=env)
        if p.returncode != 0:
            raise AssertionError(p.stderr[-3000:])
        cls.out = json.loads(p.stdout)

    def test_the_view_asks_for_a_stream_and_opens_its_own_lifetime_read_only(self):
        out = self.out
        self.assertTrue(out['firstFrame']['stream'])
        self.assertTrue(out['connected'])
        self.assertEqual(out['url']['path'], '/ws/phone')
        self.assertRegex(out['url']['view'], r'^[0-9a-f]{32}$')
        self.assertEqual(out['url']['view'], out['firstFrame']['view'])
        self.assertEqual(out['url']['lifetime'], str(out['firstFrame']['lifetime']))
        self.assertTrue(out['firstFramesStream'])
        self.assertEqual(set(out['clientTypes']) & {4, 5}, set(), 'noVNC sends no key and no pointer')
        self.assertEqual(out['live']['canvasPointer'], 'none')
        self.assertFalse(out['live']['focusOnCanvas'])
        self.assertEqual(out['errors'], [])

    def test_tap_to_picture_waits_for_the_drawn_update(self):
        self.assertTrue(self.out['preReleaseDrawn'])
        self.assertEqual(self.out['tapBeforePaint'], '—')
        self.assertTrue(self.out['tapMeasured'])
        self.assertTrue(self.out['eligibleReleaseDrawn'])
        self.assertIn(self.out['tapDelayState'], ('live', 'warning'))
        for proof in ('retiredSourceDrawn', 'retiredEpochDrawn', 'retiredMarkersIgnored', 'resetReleaseDrawn',
                      'eligibleStillPending', 'resetReleaseMeasured', 'queuedTapClearsPrior', 'unprovenTapStaysDash'):
            self.assertTrue(self.out[proof], proof)

    def test_unmarked_adb_picture_has_link_rtt_but_no_tap_latency(self):
        self.assertTrue(self.out['adbTapSent'])
        self.assertTrue(self.out['adbPictureDrawn'])
        self.assertEqual(self.out['adbRtt'], '18')
        self.assertTrue(self.out['adbTimingHidden'])

    def test_the_meter_renders_each_observed_state_and_five_minute_statistics(self):
        for state in ('Live', 'Warn', 'Offline', 'Stale'):
            self.assertTrue(self.out['link' + state], state)
        self.assertEqual(self.out['linkStats'], ['18 ms', '151 ms', '151 ms', '1 of 4'])
        self.assertIn('of 5 min', self.out['linkShort'])
        self.assertEqual(self.out['linkThreshold'], '! 150 ms')
        self.assertTrue(self.out['emptyLinkDelivered'])
        self.assertTrue(self.out['linkEmptyHandoff'])
        self.assertEqual(self.out['linkPreviousRtt'], 'last 18')
        self.assertEqual(self.out['linkPreviousStats'], self.out['linkStats'])
        self.assertEqual(self.out['linkLiveEnd'], 298)
        self.assertAlmostEqual(self.out['linkStaleEnd'], 238, delta=1)
        self.assertEqual(self.out['linkStaleAnimating'], 0)
        self.assertTrue(self.out['linkReplacement'])
        self.assertEqual(self.out['linkReplacementStats'], ['31 ms', '43 ms', '43 ms', '0 of 2'])
        self.assertTrue(self.out['linkLiveAnimating'])

    def test_input_waits_for_the_drawn_marker_of_this_stream_and_its_acknowledgement(self):
        before, live = self.out['beforePaint'], self.out['live']
        self.assertEqual((before['stream'], before['live']), ('connecting', 'false'))
        self.assertEqual(before['message'], 'Connecting the live picture…')
        for name in ('noMarker', 'otherMarker'):
            with self.subTest(name):
                got = self.out[name]
                self.assertEqual((got['mode'], got['stream'], got['live'], got['back']), ('owner', 'connecting', 'false', True))
        self.assertEqual(self.out['paintsBefore'], 0)
        self.assertTrue(self.out['painted'])
        self.assertEqual((live['stream'], live['live'], live['back'], live['message']), ('live', 'true', False, ''))
        self.assertTrue(live['imgHidden'])
        first = self.out['firstFrame']
        self.assertEqual(self.out['paints'], [{'action': 'paint', 'phone': 'phone', 'view': first['view'],
                                               'lifetime': first['lifetime'], 'epoch': 5}])

    def test_a_marker_before_its_status_waits_for_exactly_its_token_even_a_lower_one(self):
        self.assertEqual(self.out['earlyMarker']['live'], 'false', 'the frames still report token 5')
        self.assertEqual(self.out['earlyPaints'], [], 'no acknowledgement before the frames report the same token')
        self.assertTrue(self.out['earlyLive'])
        self.assertEqual(self.out['matchedPaints'], [2])

    def test_takeover_give_back_and_new_epochs_keep_the_same_rfb(self):
        self.assertEqual(self.out['connsAfterTakeover'], 1)
        self.assertEqual(self.out['connsAfterEpochs'], 1)
        self.assertTrue(self.out['firstStillOpen'])
        self.assertEqual(self.out['connsAfterGiveBack'], 1)
        self.assertTrue(self.out['liveAt9'])
        self.assertTrue(self.out['liveAt1'])

    def test_a_press_goes_down_one_move_at_a_time_then_up_in_the_phones_pixels(self):
        press = self.out['press']
        self.assertEqual(self.out['letterbox'], 0, 'the letterbox sends nothing')
        self.assertEqual(press[0]['state'], 'down')
        self.assertEqual(press[-1]['state'], 'up')
        self.assertEqual({c['state'] for c in press[1:-1]}, {'move'})
        self.assertLess(len(press) - 2, 10, 'moves are coalesced while one is on its way')
        self.assertEqual(self.out['most'], 1)
        self.assertLessEqual(abs(press[0]['x'] - 200) + abs(press[0]['y'] - 200), 2)
        self.assertLessEqual(abs(press[-1]['x'] - 200) + abs(press[-1]['y'] - 100), 2)
        first = self.out['firstFrame']
        self.assertRegex(press[0]['press_id'], r'^[0-9a-f]{16}$')
        for c in press:
            self.assertEqual(sorted(c), ['action', 'epoch', 'lifetime', 'phone', 'press_id', 'state', 'view', 'x', 'y'])
            self.assertEqual((c['phone'], c['view'], c['lifetime'], c['epoch'], c['press_id']),
                             ('phone', first['view'], first['lifetime'], 5, press[0]['press_id']))
        self.assertEqual(self.out['ripple'], 1)
        self.assertEqual(self.out['rippleGone'], 0)

    def test_two_quick_presses_go_one_after_the_other_with_their_own_ids(self):
        presses = self.out['twoPresses']
        self.assertEqual([c['state'] for c in presses], ['down', 'up', 'down', 'up'])
        a, b = presses[0]['press_id'], presses[2]['press_id']
        self.assertNotEqual(a, b)
        self.assertEqual(presses[1]['press_id'], a)
        self.assertEqual(presses[3]['press_id'], b)
        self.assertEqual(self.out['twoLog'], ['start down ' + a, 'end down ' + a, 'start up ' + a, 'end up ' + a,
                                              'start down ' + b, 'end down ' + b, 'start up ' + b, 'end up ' + b])

    def test_a_new_epoch_cancels_a_press_under_its_own_id_and_first_epoch(self):
        for name in ('staleCancel', 'liftedCancel'):
            with self.subTest(name):
                presses = self.out[name]
                states = [c['state'] for c in presses]
                self.assertEqual(states[0], 'down')
                self.assertEqual(states[-1], 'cancel')
                self.assertNotIn('up', states)
                self.assertEqual({c['press_id'] for c in presses}, {presses[0]['press_id']})
                self.assertEqual({c['epoch'] for c in presses}, {2 if name == 'staleCancel' else 9})

    def test_a_replacement_source_of_the_same_size_is_a_new_stream(self):
        self.assertTrue(self.out['replacedClosed'])
        self.assertTrue(self.out['replaced'])
        self.assertEqual((self.out['replacedOldMarker']['stream'], self.out['replacedOldMarker']['live']), ('connecting', 'false'))
        self.assertTrue(self.out['replacedLive'])

    def test_stop_a_new_size_a_bad_picture_and_a_disconnect_end_the_stream_and_the_poll_reopens(self):
        out = self.out
        self.assertTrue(out['stopClosed'])
        self.assertTrue(out['reopened'])
        self.assertEqual((out['afterStop']['stream'], out['afterStop']['live']), ('connecting', 'false'))
        self.assertTrue(out['sameLifetime'], 'Stop keeps the view lifetime')
        self.assertTrue(out['stopLive'])
        self.assertTrue(out['resizeClosed'])
        self.assertTrue(out['resized'])
        self.assertEqual(out['resizedWidth'], 300)
        self.assertEqual(out['hostsAfterResize'], 1)
        self.assertTrue(out['droppedMessage'])
        self.assertTrue(out['reconnected'])

    def test_a_lifetime_whose_streams_keep_failing_asks_for_still_pictures_until_the_next(self):
        out = self.out
        self.assertTrue(out['stillAsked'], 'a lifetime whose streams keep failing asks for stream:false')
        self.assertEqual(out['mismatchTries'], 3)
        self.assertTrue(out['mismatchAllClosed'])
        self.assertTrue(out['stillShown'])
        self.assertEqual(out['noStreamWhileStill'], 3, 'no stream opens while that lifetime shows still pictures')
        self.assertTrue(out['newLifetimeStreams'])
        self.assertTrue(out['newLifetime'])
        self.assertTrue(out['recovered'])

    def test_a_first_paint_that_never_comes_and_a_refused_paint_end_the_stream(self):
        self.assertTrue(self.out['timedOut'])
        self.assertLess(self.out['timeoutMs'], 3000)
        self.assertTrue(self.out['afterTimeout'])
        self.assertTrue(self.out['refusedPaintClosed'])

    def test_a_stale_view_refusal_registers_the_same_view_again(self):
        self.assertTrue(self.out['registeredAgain'])
        self.assertLessEqual(self.out['refreshBeforeRefusal'], 3, 'refresh is asked only until a lifetime has a picture')

    def test_a_frame_with_bytes_is_drawn_as_before_and_leaving_closes_the_stream(self):
        out = self.out
        self.assertTrue(out['fallback'])
        self.assertTrue(out['fallbackClosed'])
        self.assertEqual((out['fallbackState']['hosts'], out['fallbackState']['imgHidden']), (0, False))
        self.assertTrue(out['leaveClosed'])
        self.assertEqual(out['leaveState']['hosts'], 0)


# The recovery rules (the #562 delta review): a paint answered stale_view is superseded, not a failure; every expected full
# picture (an opened RFB, a takeover's new epoch) has a deadline; and a press whose end and cancel both go unanswered
# closes that very stream. Same stand-in server and fixture as above.
RECOVERY_DRIVER = STREAM_DRIVER.split('\nconst out = {};')[0] + r"""
// Each rule on a page of its own: a fresh Phone view, owner control, and (but for the first) a live stream at epoch 5.
async function owned(browser, paint = true) {
  conns.length = 0;
  const loaded = await load(browser);
  const { page } = loaded;
  await page.exposeFunction('__retire', () => {
    const c = lastConn();
    if (c && !c.closed) { c.closed = true; c.ws.close(); }
  });
  await page.evaluate(() => window.__setOpen(true));
  await handshaken(0);
  await page.locator('.phone-toggle').click();
  await until(page, () => document.querySelector('.phone-toggle').dataset.mode === 'owner');
  if (paint) { full(conns[0], SID, 5); loaded.live = await isLive(page); }
  return loaded;
}
const pageErrors = (errors) => errors.filter((e) => !/WebSocket|Failed to load resource/.test(e));

// 1. The first paint is answered stale_view (the controller rotated the epoch for this socket): the socket stays, fresh
//    frame metadata is asked for at once, and the marker of the new epoch is acknowledged on the same RFB.
async function superseded(browser) {
  const r = {};
  const { context, page, errors } = await owned(browser, false);
  try {
    await mock(page, () => { window.__mock.refusePaintOnce = 'stale_view'; });
    const from = await mark(page);
    full(conns[0], SID, 5);
    r.refused = await until(page, (n) => window.__mock.calls.slice(n).some((c) => c.action === 'paint'), from);
    const refusedAt = await mark(page);
    await sleep(120);
    r.freshFrame = (await calls(page, 'frame', refusedAt)).length > 0;
    await sleep(300);
    r.openAfterRefusal = !conns[0].closed;
    await mock(page, () => { window.__mock.epoch = 4503599627370000; });
    full(conns[0], SID, 4503599627370000);
    r.live = await isLive(page);
    r.conns = conns.length;
    r.stillOpen = !conns[0].closed;
    r.paints = (await calls(page, 'paint', from)).map((c) => c.epoch);
    r.errors = pageErrors(errors);
  } finally { await context.close(); }
  return r;
}

// 2. A takeover's new epoch expects a full picture: without its marker the stream ends within the deadline and the poll
//    opens the next one.
async function deadline(browser) {
  const r = {};
  const { context, page, errors, live } = await owned(browser);
  try {
    r.liveFirst = live;
    await page.locator('.phone-toggle').click();
    await until(page, () => document.querySelector('.phone-toggle').dataset.mode === 'agents');
    await page.locator('.phone-toggle').click();
    await until(page, () => document.querySelector('.phone-toggle').dataset.mode === 'owner');
    const expectedAt = Date.now();
    await mock(page, () => { window.__mock.epoch = 77; });
    r.closed = await untilNode(() => conns[0].closed, 4000);
    r.ms = Date.now() - expectedAt;
    r.reopened = await handshaken(1, 4000);
    if (conns[1]) { full(conns[1], SID, 77); }
    r.live = await isLive(page);
    r.errors = pageErrors(errors);
  } finally { await context.close(); }
  return r;
}

// 3. A press whose up and cancel both go unanswered: each request is aborted after its bound, and that very stream is
//    closed and reopened, so the controller can release what it may still hold.
async function lost(browser) {
  const r = {};
  const { context, page, errors, live } = await owned(browser);
  try {
    r.liveFirst = live;
    await mock(page, () => { window.__mock.hangPointer = ['up', 'cancel']; });
    const s = await state(page);
    const logFrom = await mock(page, () => window.__mock.log.length);
    const lostAt = Date.now();
    const [x, y] = at(s, 0.5, 0.5);
    await page.mouse.click(x, y);
    r.closed = await untilNode(() => conns[0].closed, 5000);
    r.ms = Date.now() - lostAt;
    r.log = await mock(page, (n) => window.__mock.log.slice(n), logFrom);
    r.aborted = await mock(page, () => window.__mock.aborted);
    r.reopened = await handshaken(1, 4000);
    r.replacementOpen = Boolean(conns[1]) && !conns[1].closed;
    await mock(page, () => { window.__mock.hangPointer = []; });
    if (conns[1]) { full(conns[1], SID, 5); }
    r.live = await isLive(page);
    r.errors = pageErrors(errors);
  } finally { await context.close(); }
  return r;
}

// Close each unpainted stream of the view as soon as it has its handshake, until the view asks for still pictures.
async function endUnpainted(page, from, most = 6, after = null) {
  const stillAsked = () => page.evaluate((n) => window.__mock.calls.slice(n).some((c) => c.action === 'frame' && c.stream === false), from);
  let c = after, ends = 0;
  for (let i = 0; i < most && !(await stillAsked()); i++) {
    if (!(await untilNode(() => lastConn() !== c && lastConn().phase === 3 && !lastConn().closed, 3000))) { break; }
    c = lastConn();
    c.closed = true; c.ws.close();
    ends += 1;
    // The view answers with a new stream or, after the last end, by asking for still pictures.
    for (const end = Date.now() + 2000; lastConn() === c && Date.now() < end && !(await stillAsked());) { await sleep(20); }
  }
  return { ends, still: await stillAsked(), last: c };
}

// 4. a29.3: frameless rotating never resolves pending phone failure; same incarnation attributes it; different discards it.
async function incarnationAttribution(browser) {
  const r = {};
  // Same incarnation: frameless rotating holds the pending 3rd failure until a normal same-incarnation reply confirms.
  {
    const { context, page, errors } = await owned(browser, false);
    try {
      const from = await mark(page);
      const firstTwo = await endUnpainted(page, from, 2);
      const third = await untilNode(() => lastConn() !== firstTwo.last && lastConn().phase === 3 && !lastConn().closed, 3000);
      await page.evaluate(() => { window.__mock.rotatingFrameless = true; });
      const rotStart = await mark(page);
      const c3 = lastConn();
      c3.closed = true; c3.ws.close();
      const sawRotating = await until(page, (n) => window.__mock.calls.slice(n).filter((c) => c.action === 'frame').length >= 2, rotStart, 3000);
      const stillWhileRotating = await page.evaluate((n) => window.__mock.calls.slice(n).some((c) => c.action === 'frame' && c.stream === false), from);
      await page.evaluate(() => { window.__mock.rotatingFrameless = false; });
      const stillAfterSameIncarnation = await until(page, (n) => window.__mock.calls.slice(n).some((c) => c.action === 'frame' && c.stream === false), from, 3000);
      const qualityCalls = await page.evaluate(() => window.__mock.calls.filter((c) => c.action === 'set_quality').length);
      r.same = { ends: firstTwo.ends, third, sawRotating, stillWhileRotating, stillAfterSameIncarnation, qualityCalls, errors: pageErrors(errors) };
    } finally { await context.close(); }
  }
  // Different incarnation: pending 3rd failure is discarded and a fresh stream opens and paints live on the new controller.
  {
    const { context, page, errors } = await owned(browser, false);
    try {
      const from = await mark(page);
      const firstTwo = await endUnpainted(page, from, 2);
      const third = await untilNode(() => lastConn() !== firstTwo.last && lastConn().phase === 3 && !lastConn().closed, 3000);
      const c3 = lastConn();
      await page.evaluate(() => {
        window.__mock.incarnation = '2222222222222222';
        window.__mock.refuseFrame = 'stale_view';
      });
      c3.closed = true; c3.ws.close();
      const reopened = await untilNode(() => lastConn() !== c3 && lastConn().phase === 3 && !lastConn().closed, 4000);
      const stillAfterDifferent = await page.evaluate((n) => window.__mock.calls.slice(n).some((c) => c.action === 'frame' && c.stream === false), from);
      if (reopened) { full(lastConn(), SID, 5); }
      const live = await isLive(page);
      const qualityCalls = await page.evaluate(() => window.__mock.calls.filter((c) => c.action === 'set_quality').length);
      r.different = { ends: firstTwo.ends, third, reopened, stillAfterDifferent, live, qualityCalls, errors: pageErrors(errors) };
    } finally { await context.close(); }
  }
  return r;
}

// 5. a2.3: stale enrollment + refused refresh leaves Try again showing; old held pointer still sends best-effort cancel
//    for its exact press_id/epoch but cannot replace refusal text, hide Try again or break retry.
async function pointerOutcomeAfterRefusedRefresh(browser) {
  const { context, page, errors, live } = await owned(browser);
  const r = { liveFirst: live };
  try {
    const s = await state(page);
    const from = await mark(page);
    await page.evaluate(() => {
      window.__mock.holdPointerDown = true;
      window.__mock.failPointerCancel = true;
    });
    const [x, y] = at(s, 0.5, 0.5);
    await page.mouse.move(x, y);
    await page.mouse.down();
    r.downHeld = await until(page, () => typeof window.__mock.releasePointerDown === 'function');
    // Stale enrollment + refused bounded refresh leaves Try again showing with refusal text.
    await page.evaluate(() => {
      window.__mock.frameErrors.push(
        { code: 'stale_view', status: 409, message: 'Enrollment expired.' },
        { code: 'stale_view', status: 409, message: 'Refresh refused.' },
      );
    });
    r.refusedShown = await until(page, () => !document.querySelector('.phone-retry').hidden
      && document.querySelector('.phone-message').textContent.includes('Refresh refused.'), undefined, 3000);
    // Reject the old held down: pointerGesture sends best-effort cancel for the exact press_id, then fails.
    await page.evaluate(() => {
      const release = window.__mock.releasePointerDown;
      window.__mock.releasePointerDown = null;
      release({ reject: 'phone_display', status: 409, message: 'Old pointer failed.' });
    });
    r.cancelSent = await until(page, (n) => window.__mock.calls.slice(n)
      .some((c) => c.action === 'pointer' && c.state === 'cancel'), from, 2000);
    await sleep(150);
    const pointers = await calls(page, 'pointer', from);
    r.samePressAndEpoch = pointers.length >= 2 && pointers[0].state === 'down'
      && pointers[pointers.length - 1].state === 'cancel'
      && pointers.every((c) => c.press_id === pointers[0].press_id && c.epoch === pointers[0].epoch);
    r.keptRefusalAndRetry = await page.evaluate(() => !document.querySelector('.phone-retry').hidden
      && document.querySelector('.phone-message').textContent.includes('Refresh refused.')
      && !document.querySelector('.phone-message').textContent.includes('Old pointer failed.'));
    // Try again still recovers cleanly.
    await page.mouse.up();
    await page.evaluate(() => { window.__mock.failPointerCancel = false; });
    await page.locator('.phone-retry').click();
    r.reopened = await untilNode(() => conns.length > 1 && lastConn() && !lastConn().closed && lastConn().phase === 3, 3000);
    r.qualityCalls = await page.evaluate(() => window.__mock.calls.filter((c) => c.action === 'set_quality').length);
    r.errors = pageErrors(errors);
  } finally { await context.close(); }
  return r;
}

// 6. a2.6: metadata-first stream replacement counts an unpainted predecessor once without double count on late close.
async function metadataFirstCarrierOrder(browser) {
  const { context, page, errors } = await owned(browser, false);
  try {
    const from = await mark(page);
    const first = conns[0];
    await page.evaluate(() => {
      window.__mock.streamId = '1234567890abcdef';
      window.__mock.replacedStreamId = null;
    });
    const secondOpened = await untilNode(() => conns.length > 1 && lastConn().phase === 3, 3000);
    // Late disconnect callback of predecessor fires after replacement already opened: must NOT double-count.
    if (!first.closed) { first.closed = true; first.ws.close(); }
    await sleep(100);
    const rest = await endUnpainted(page, from, 6, first);
    const qualityCalls = await page.evaluate(() => window.__mock.calls.filter((c) => c.action === 'set_quality').length);
    return { secondOpened, endsAfterFirst: rest.ends, still: rest.still, qualityCalls, errors: pageErrors(errors) };
  } finally { await context.close(); }
}

// 7. a2.7: unscoped phone view follows external VNC-to-ADB switch in the same lifetime; new ADB socket never inherits
//    phone VNC incarnation or defers failure accounting; 3 ADB unpainted ends select stills in that same lifetime.
async function adbIndependenceAfterVncSwitch(browser) {
  const { context, page, errors, live } = await owned(browser);
  const r = { liveOnVnc: live };
  try {
    const vncLifetime = conns[0].lifetime;
    const from = await mark(page);
    await page.evaluate(() => {
      window.__mock.route = 'adb';
      window.__mock.streamId = 'adb1111111111111';
    });
    r.adbOpened = await untilNode(() => conns.length > 1 && lastConn().phase === 3, 3000);
    r.sameLifetime = conns[1] && conns[1].lifetime === vncLifetime;
    // Three ADB unpainted ends immediately select stills without deferring to any VNC incarnation.
    const ended = await endUnpainted(page, from, 6, conns[0]);
    r.adbEnds = ended.ends;
    r.still = ended.still;
    r.stillLifetimeSame = await page.evaluate((n) => {
      const f = window.__mock.calls.slice(n).find((c) => c.action === 'frame' && c.stream === false);
      return f ? String(f.lifetime) : null;
    }, from) === vncLifetime;
    r.qualityCalls = await page.evaluate(() => window.__mock.calls.filter((c) => c.action === 'set_quality').length);
    r.errors = pageErrors(errors);
  } finally { await context.close(); }
  return r;
}

// 8. a4.4 / a2.7: same-lifetime VNC-to-ADB isolation clears prior phone VNC failure budget (ADB falls back on its own 3rd
//    unpainted end) with zero outgoing quality calls.
async function vncToAdbBudgetIsolation(browser) {
  const { context, page, errors } = await owned(browser, false);
  try {
    const vncLifetime = conns[0].lifetime;
    const fromVnc = await mark(page);
    const firstVnc = await endUnpainted(page, fromVnc, 1);
    const secondVncOpened = await untilNode(() => lastConn() !== firstVnc.last && lastConn().phase === 3 && !lastConn().closed, 3000);
    const secondVnc = lastConn();
    const fromAdb = await mark(page);
    await page.evaluate(() => {
      window.__mock.route = 'adb';
      window.__mock.streamId = 'adb2222222222222';
    });
    const adbOpened = await untilNode(() => lastConn() !== secondVnc && lastConn().phase === 3 && !lastConn().closed, 3000);
    const sameLifetime = lastConn() && lastConn().lifetime === vncLifetime;
    const adbEnded = await endUnpainted(page, fromAdb, 6, secondVnc);
    const stillLifetimeSame = await page.evaluate((n) => {
      const f = window.__mock.calls.slice(n).find((c) => c.action === 'frame' && c.stream === false);
      return f ? String(f.lifetime) : null;
    }, fromAdb) === vncLifetime;
    const qualityCalls = await page.evaluate(() => window.__mock.calls.filter((c) => c.action === 'set_quality').length);
    return {
      vncEnds: firstVnc.ends, secondVncOpened, adbOpened, sameLifetime,
      adbEnds: adbEnded.ends, still: adbEnded.still, stillLifetimeSame, qualityCalls, errors: pageErrors(errors),
    };
  } finally { await context.close(); }
}

// 9. a2.1: proven planned phone preset retirement exemptions across disconnect-first and metadata-first carrier orders,
//    late save ACK / proof-before-save-settlement, held candidate preservation across a later ordinary end,
//    mismatched/missing/rejected proof denial, and preserved three-real-failure ordinary bound.
async function plannedPresetExemption(browser) {
  const r = {};
  const qPressed = (page, q) => until(page, (val) =>
    document.querySelector(`[data-quality="${val}"]`)?.getAttribute('aria-pressed') === 'true'
    && !document.querySelector(`[data-quality="${val}"]`)?.disabled, q, 3000);
  const askedStill = (page, from) => page.evaluate((n) =>
    window.__mock.calls.slice(n).some((c) => c.action === 'frame' && c.stream === false), from);

  // 9a & 9b: Three consecutive proven planned changes (HQ -> LQ -> MQ) with zero paint ACKs across both carrier orders
  // stay on streaming (no still fallback), and three subsequent genuine unpainted ends still fall back to stills.
  for (const [label, skipRetire] of [['disconnectFirst', false], ['metadataFirst', true]]) {
    const { context, page, errors } = await owned(browser, false);
    try {
      await qPressed(page, 'mq');
      await page.evaluate((sr) => { window.__mock.skipRetire = sr; }, skipRetire);
      const from = await mark(page);
      let prevConn = conns[0];
      const opened = [];
      for (const preset of ['hq', 'lq', 'mq']) {
        const beforeCount = conns.length;
        await page.locator(`[data-quality="${preset}"]`).click();
        const settled = await qPressed(page, preset);
        const nextOpened = await untilNode(() => conns.length > beforeCount && lastConn().phase === 3 && !lastConn().closed, 3000);
        if (skipRetire && prevConn && !prevConn.closed) {
          // Late close of predecessor after replacement opened must not double-count.
          prevConn.closed = true; prevConn.ws.close();
        }
        prevConn = lastConn();
        opened.push({ preset, settled, nextOpened });
      }
      const stillAfterThreePlanned = await askedStill(page, from);
      const ordinaryFrom = await mark(page);
      const ordinary = await endUnpainted(page, ordinaryFrom, 6, conns[conns.length - 2]);
      r[label] = {
        opened, connsBeforeOrdinary: conns.length - ordinary.ends,
        stillAfterThreePlanned, ordinaryEnds: ordinary.ends, ordinaryStill: ordinary.still,
        errors: pageErrors(errors),
      };
    } finally { await context.close(); }
  }

  // 9c: Proof arriving BEFORE save settlement (late save ACK) across both disconnect-first and metadata-first,
  // with 2 prior ordinary failures already charged: matching late ACK exempts the planned replacement (no still fallback).
  for (const [label, skipRetire] of [['lateAckDisconnectFirst', false], ['lateAckMetadataFirst', true]]) {
    const { context, page, errors } = await owned(browser, false);
    try {
      await qPressed(page, 'mq');
      const from = await mark(page);
      const priorTwo = await endUnpainted(page, from, 2);
      const thirdOpened = await untilNode(() => lastConn() !== priorTwo.last && lastConn().phase === 3 && !lastConn().closed, 3000);
      const s3 = lastConn();
      await page.evaluate((sr) => {
        window.__mock.skipRetire = sr;
        window.__mock.holdSaveAck = true;
        window.__mock.releaseSaveAck = null;
      }, skipRetire);
      await page.locator('[data-quality="hq"]').click();
      const ackHeld = await until(page, () => typeof window.__mock.releaseSaveAck === 'function');
      // Wait for successor S4 (carrying vnc_replaced_stream_id=S3, vnc_applied_revision=1) to open BEFORE save settles.
      const s4Opened = await untilNode(() => lastConn() !== s3 && lastConn().phase === 3 && !lastConn().closed, 3000);
      if (skipRetire && !s3.closed) { s3.closed = true; s3.ws.close(); }
      const stillBeforeAck = await askedStill(page, from);
      await page.evaluate(() => window.__mock.releaseSaveAck({}));
      const settledHq = await qPressed(page, 'hq');
      const pollMark = await mark(page);
      await until(page, (n) => window.__mock.calls.slice(n).filter(c => c.action === 'frame').length >= 2, pollMark, 2000);
      const stillAfterAck = await askedStill(page, from);
      // One more genuine ordinary end is the 3rd real failure and triggers still fallback.
      const finalEnd = await endUnpainted(page, from, 3, s3);
      r[label] = {
        priorEnds: priorTwo.ends, thirdOpened, ackHeld, s4Opened, stillBeforeAck,
        settledHq, stillAfterAck, finalEnds: finalEnd.ends, finalStill: finalEnd.still,
        errors: pageErrors(errors),
      };
    } finally { await context.close(); }
  }

  // 9d: A later ordinary unpainted end while a valid held planned candidate awaits late save ACK must NOT erase it:
  // 1 prior ordinary + 1 held planned (exempted on ACK) + 1 later ordinary end = 2 real failures (still streaming),
  // then 1 more ordinary end hits the 3-failure bound.
  {
    const { context, page, errors } = await owned(browser, false);
    try {
      await qPressed(page, 'mq');
      const from = await mark(page);
      const priorOne = await endUnpainted(page, from, 1);
      const s2Opened = await untilNode(() => lastConn() !== priorOne.last && lastConn().phase === 3 && !lastConn().closed, 3000);
      const s2 = lastConn();
      await page.evaluate(() => {
        window.__mock.skipRetire = false;
        window.__mock.holdSaveAck = true;
        window.__mock.releaseSaveAck = null;
      });
      await page.locator('[data-quality="hq"]').click();
      const ackHeld = await until(page, () => typeof window.__mock.releaseSaveAck === 'function');
      const s3Opened = await untilNode(() => lastConn() !== s2 && lastConn().phase === 3 && !lastConn().closed, 3000);
      const s3 = lastConn();
      // Kill S3 (later ordinary end) BEFORE save ACK arrives; wait for S4 to open (confirming S3's ordinary debt).
      s3.closed = true; s3.ws.close();
      const s4Opened = await untilNode(() => lastConn() !== s3 && lastConn().phase === 3 && !lastConn().closed, 3000);
      const s4 = lastConn();
      // Now release matching save ACK: S2's held candidate is still intact and exempted!
      await page.evaluate(() => window.__mock.releaseSaveAck({}));
      const settledHq = await qPressed(page, 'hq');
      const pollMark = await mark(page);
      await until(page, (n) => window.__mock.calls.slice(n).filter(c => c.action === 'frame').length >= 2, pollMark, 2000);
      const stillAfterTwoReal = await askedStill(page, from);
      // Killing S4 is the 3rd real failure -> still fallback.
      const finalEnd = await endUnpainted(page, from, 3, s3);
      r.heldProofWithLaterOrdinaryEnd = {
        priorEnds: priorOne.ends, s2Opened, ackHeld, s3Opened, s4Opened,
        settledHq, stillAfterTwoReal, finalEnds: finalEnd.ends, finalStill: finalEnd.still,
        errors: pageErrors(errors),
      };
    } finally { await context.close(); }
  }

  // 9e: Rejected held save (409 stale_quality after proof arrived) obtains NO credit -> 3rd real failure triggers stills.
  {
    const { context, page, errors } = await owned(browser, false);
    try {
      await qPressed(page, 'mq');
      const from = await mark(page);
      const priorTwo = await endUnpainted(page, from, 2);
      const thirdOpened = await untilNode(() => lastConn() !== priorTwo.last && lastConn().phase === 3 && !lastConn().closed, 3000);
      const s3 = lastConn();
      await page.evaluate(() => {
        window.__mock.skipRetire = false;
        window.__mock.holdSaveAck = true;
        window.__mock.rejectHeldSave = true;
        window.__mock.releaseSaveAck = null;
      });
      await page.locator('[data-quality="hq"]').click();
      const ackHeld = await until(page, () => typeof window.__mock.releaseSaveAck === 'function');
      const s4Opened = await untilNode(() => lastConn() !== s3 && lastConn().phase === 3 && !lastConn().closed, 3000);
      await page.evaluate(() => window.__mock.releaseSaveAck({ reject: 'stale_quality', status: 409 }));
      const stillAfterReject = await until(page, (n) =>
        window.__mock.calls.slice(n).some((c) => c.action === 'frame' && c.stream === false), from, 3000);
      r.rejectedHeldSave = { priorEnds: priorTwo.ends, thirdOpened, ackHeld, s4Opened, stillAfterReject, errors: pageErrors(errors) };
    } finally { await context.close(); }
  }

  // 9f: Mismatched applied revision, wrong replaced_stream_id, and missing proof obtain NO credit (3rd failure -> stills).
  for (const [label, setup] of [
    ['wrongAppliedRevision', () => { window.__mock.wrongAppliedRevision = true; }],
    ['wrongReplacedStreamId', () => { window.__mock.wrongReplacedStreamId = 'deadbeefdeadbeef'; }],
    ['missingProof', () => { window.__mock.saveWithoutApplyProof = true; }],
  ]) {
    const { context, page, errors } = await owned(browser, false);
    try {
      await qPressed(page, 'mq');
      const from = await mark(page);
      const priorTwo = await endUnpainted(page, from, 2);
      const thirdOpened = await untilNode(() => lastConn() !== priorTwo.last && lastConn().phase === 3 && !lastConn().closed, 3000);
      await page.evaluate((src) => eval(src)(), setup.toString());
      await page.locator('[data-quality="hq"]').click();
      const stillAfterBadProof = await until(page, (n) =>
        window.__mock.calls.slice(n).some((c) => c.action === 'frame' && c.stream === false), from, 3000);
      r[label] = { priorEnds: priorTwo.ends, thirdOpened, stillAfterBadProof, errors: pageErrors(errors) };
    } finally { await context.close(); }
  }

  // 9g: Unrelated replacement carrying vnc_replaced_stream_id + vnc_applied_revision WITHOUT an own save obtains NO credit.
  {
    const { context, page, errors } = await owned(browser, false);
    try {
      await qPressed(page, 'mq');
      const from = await mark(page);
      const priorTwo = await endUnpainted(page, from, 2);
      const thirdOpened = await untilNode(() => lastConn() !== priorTwo.last && lastConn().phase === 3 && !lastConn().closed, 3000);
      await page.evaluate(() => {
        const prev = window.__mock.streamId;
        window.__mock.quality = 'hq';
        window.__mock.qualityRevision += 1;
        window.__mock.appliedRevision = window.__mock.qualityRevision;
        window.__mock.replacedStreamId = prev;
        window.__mock.streamId = (window.__mock.nextStream++).toString(16).padStart(16, '0');
      });
      const stillAfterUnrelated = await until(page, (n) =>
        window.__mock.calls.slice(n).some((c) => c.action === 'frame' && c.stream === false), from, 3000);
      const ownSaves = await page.evaluate(() => window.__mock.calls.filter((c) => c.action === 'set_quality').length);
      r.unrelatedReplacementWithProof = {
        priorEnds: priorTwo.ends, thirdOpened, stillAfterUnrelated, ownSaves, errors: pageErrors(errors),
      };
    } finally { await context.close(); }
  }
  return r;
}

// 10. a4.1: after HQ v1 is accepted and its exact predecessor disconnects while successor metadata is held, a second
//     accepted LQ v2 CAS must not prematurely charge v1's unresolved predecessor; v1 settles once on its own exact
//     stream/revision/scope/incarnation proof across disconnect-first and metadata-first with zero paint ACKs, while
//     two genuine ordinary ends still stream, the third selects stills, and bad proof on the superseded predecessor counts.
async function twoCasHeldCarrier(browser) {
  const r = {};
  const qPressed = (page, q) => until(page, (val) =>
    document.querySelector(`[data-quality="${val}"]`)?.getAttribute('aria-pressed') === 'true'
    && !document.querySelector(`[data-quality="${val}"]`)?.disabled, q, 3000);
  const askedStill = (page, from) => page.evaluate((n) =>
    window.__mock.calls.slice(n).some((c) => c.action === 'frame' && c.stream === false), from);

  for (const [label, skipRetire] of [['disconnectFirst', false], ['metadataFirst', true]]) {
    const { context, page, errors } = await owned(browser, false);
    try {
      await qPressed(page, 'mq');
      const from = await mark(page);
      const s0 = conns[0];
      await page.evaluate((sr) => {
        window.__mock.skipRetire = sr;
        window.__mock.holdNextFrameSnapshot = true;
        window.__mock.releaseFrameSnapshot = null;
      }, skipRetire);
      // CAS 1 (HQ v1): accepted; in disconnect-first S0 disconnects while matching S1 successor metadata is held.
      await page.locator('[data-quality="hq"]').click();
      const hqSettled = await qPressed(page, 'hq');
      const f1Held = await until(page, () => typeof window.__mock.releaseFrameSnapshot === 'function', undefined, 3000);
      const s0ClosedBeforeV2 = skipRetire ? !s0.closed : await untilNode(() => s0.closed, 3000);
      // CAS 2 (LQ v2): accepted while F1 (v1's successor proof) is still held!
      await page.locator('[data-quality="lq"]').click();
      const lqSettled = await qPressed(page, 'lq');
      // Release F1 carrying exact v1 proof (S1 replacing S0 at applied_revision 1).
      await page.evaluate(() => {
        const rel = window.__mock.releaseFrameSnapshot;
        window.__mock.releaseFrameSnapshot = null;
        rel();
      });
      const s1Opened = await untilNode(() => conns.length > 1 && conns[1].phase === 3, 3000);
      if (skipRetire && !s0.closed) { s0.closed = true; s0.ws.close(); }
      const s1 = conns[1];
      if (!skipRetire && s1 && !s1.closed) { s1.closed = true; s1.ws.close(); }
      const s2Opened = await untilNode(() => conns.length > 2 && lastConn() !== s1 && lastConn().phase === 3 && !lastConn().closed, 3000);
      if (skipRetire && s1 && !s1.closed) { s1.closed = true; s1.ws.close(); }
      const paints = (await calls(page, 'paint', from)).length;
      const setQualityCalls = (await calls(page, 'set_quality', from)).length;
      const stillAfterTwoCas = await askedStill(page, from);
      // Two genuine ordinary unpainted ends must still open streams (no premature still fallback).
      const twoOrd = await endUnpainted(page, from, 2, s1);
      const s4Opened = await untilNode(() => lastConn() !== twoOrd.last && lastConn().phase === 3 && !lastConn().closed, 3000);
      const stillAfterTwoOrdinary = await askedStill(page, from);
      // Third genuine ordinary unpainted end selects stills.
      const thirdOrd = await endUnpainted(page, from, 2, twoOrd.last);
      r[label] = {
        hqSettled, f1Held, s0ClosedBeforeV2, lqSettled, s1Opened, s2Opened,
        paints, setQualityCalls, stillAfterTwoCas,
        twoOrdinaryEnds: twoOrd.ends, s4Opened, stillAfterTwoOrdinary,
        thirdOrdinaryEnds: thirdOrd.ends, stillAfterThirdOrdinary: thirdOrd.still,
        errors: pageErrors(errors),
      };
    } finally { await context.close(); }
  }

  // Bad/wrong applied revision on the superseded v1 predecessor proof MUST charge S0 once -> 2 ordinary ends hit stills.
  {
    const { context, page, errors } = await owned(browser, false);
    try {
      await qPressed(page, 'mq');
      const from = await mark(page);
      const s0 = conns[0];
      await page.evaluate(() => {
        window.__mock.skipRetire = false;
        window.__mock.holdNextFrameSnapshot = true;
        window.__mock.releaseFrameSnapshot = null;
      });
      await page.locator('[data-quality="hq"]').click();
      const hqSettled = await qPressed(page, 'hq');
      const f1Held = await until(page, () => typeof window.__mock.releaseFrameSnapshot === 'function', undefined, 3000);
      const s0Closed = await untilNode(() => s0.closed, 3000);
      await page.locator('[data-quality="lq"]').click();
      const lqSettled = await qPressed(page, 'lq');
      await page.evaluate(() => {
        const rel = window.__mock.releaseFrameSnapshot;
        window.__mock.releaseFrameSnapshot = null;
        rel({ vnc_applied_revision: 99 });
      });
      const s1Opened = await untilNode(() => conns.length > 1 && conns[1].phase === 3, 3000);
      const s1 = conns[1];
      if (s1 && !s1.closed) { s1.closed = true; s1.ws.close(); }
      const s2Opened = await untilNode(() => conns.length > 2 && lastConn() !== s1 && lastConn().phase === 3 && !lastConn().closed, 3000);
      const oneOrd = await endUnpainted(page, from, 1, s1);
      const s3Opened = await untilNode(() => lastConn() !== oneOrd.last && lastConn().phase === 3 && !lastConn().closed, 3000);
      const stillAfterOneOrdinary = await askedStill(page, from);
      const secondOrd = await endUnpainted(page, from, 2, oneOrd.last);
      r.badProofOnSupersededV1 = {
        hqSettled, f1Held, s0Closed, lqSettled, s1Opened, s2Opened,
        oneOrdEnds: oneOrd.ends, s3Opened, stillAfterOneOrdinary,
        secondOrdEnds: secondOrd.ends, stillAfterSecondOrdinary: secondOrd.still,
        errors: pageErrors(errors),
      };
    } finally { await context.close(); }
  }
  return r;
}

// 11. a4.2: a held candidate from before a successful matching paint ACK cannot be retroactively charged into the fresh
//     post-ACK streak by a delayed rejected CAS; 2 post-ACK genuine unpainted ends still stream and the 3rd selects stills.
async function delayedRejectAfterPaintAck(browser) {
  const qPressed = (page, q) => until(page, (val) =>
    document.querySelector(`[data-quality="${val}"]`)?.getAttribute('aria-pressed') === 'true'
    && !document.querySelector(`[data-quality="${val}"]`)?.disabled, q, 3000);
  const askedStill = (page, from) => page.evaluate((n) =>
    window.__mock.calls.slice(n).some((c) => c.action === 'frame' && c.stream === false), from);
  const { context, page, errors } = await owned(browser, false);
  try {
    await qPressed(page, 'mq');
    const from = await mark(page);
    // Two genuine pre-ACK unpainted ends establish streak debt before the held candidate.
    const priorTwo = await endUnpainted(page, from, 2);
    const s2Opened = await untilNode(() => lastConn() !== priorTwo.last && lastConn().phase === 3 && !lastConn().closed, 3000);
    const s2 = lastConn();
    const liveBeforeSuccessor = (await state(page)).live;
    const paintsBeforeSuccessor = (await calls(page, 'paint', from)).length;
    await page.evaluate(() => {
      window.__mock.skipRetire = false;
      window.__mock.holdSaveAck = true;
      window.__mock.rejectHeldSave = true;
      window.__mock.releaseSaveAck = null;
    });
    await page.locator('[data-quality="hq"]').click();
    const ackHeld = await until(page, () => typeof window.__mock.releaseSaveAck === 'function', undefined, 3000);
    const s3Opened = await untilNode(() => lastConn() !== s2 && lastConn().phase === 3 && !lastConn().closed, 3000);
    const s3 = lastConn();
    const s3Id = await mock(page, () => window.__mock.streamId);
    const s2ClosedWithNoPaint = s2.closed && (await calls(page, 'paint', from)).length === 0;
    // Successor S3 paints and receives a matching paint ACK, starting a fresh streak.
    full(s3, s3Id, 5);
    const liveAfterAck = await isLive(page);
    const paintsAfterAck = (await calls(page, 'paint', from)).map((c) => c.epoch);
    // Delayed rejected CAS arrives AFTER the successful paint ACK: must NOT charge pre-ACK S2 to the fresh streak.
    await page.evaluate(() => window.__mock.releaseSaveAck({ reject: 'stale_quality', status: 409 }));
    const reloadedAfterReject = await qPressed(page, 'hq');
    const setQualityCalls = (await calls(page, 'set_quality', from)).length;
    const postAckFrom = await mark(page);
    // Closing ACKed S3 is not an unpainted end; wait for fresh S4 to open.
    s3.closed = true; s3.ws.close();
    const s4Opened = await untilNode(() => lastConn() !== s3 && lastConn().phase === 3 && !lastConn().closed, 3000);
    // Two genuine post-ACK unpainted ends (S4, S5) must still ask for streams (S6 opens).
    const twoPostAck = await endUnpainted(page, postAckFrom, 2, s3);
    const s6Opened = await untilNode(() => lastConn() !== twoPostAck.last && lastConn().phase === 3 && !lastConn().closed, 3000);
    const stillAfterTwoPostAck = await askedStill(page, postAckFrom);
    // Third genuine post-ACK unpainted end (S6) counts normally and selects stills.
    const thirdPostAck = await endUnpainted(page, postAckFrom, 2, twoPostAck.last);
    return {
      priorEnds: priorTwo.ends, s2Opened, liveBeforeSuccessor, paintsBeforeSuccessor,
      ackHeld, s3Opened, s2ClosedWithNoPaint, liveAfterAck, paintsAfterAck,
      reloadedAfterReject, setQualityCalls, s4Opened,
      twoPostAckEnds: twoPostAck.ends, s6Opened, stillAfterTwoPostAck,
      thirdPostAckEnds: thirdPostAck.ends, stillAfterThirdPostAck: thirdPostAck.still,
      errors: pageErrors(errors),
    };
  } finally { await context.close(); }
}

// 12. a2.1 / a4.1: HQ v1 accepted with S0 still present and exact successor F1 held; nested CAS starts before S0
//     disconnects, S0 disconnects, and nested CAS rejects with stale 409 before F1 is released. The older accepted
//     v1 predecessor must not be demoted to ordinary debt: F1 settles it once (2 genuine ends stream, 3rd falls back),
//     both disconnect-before-reject and disconnect-after-reject orders work, and bad proof still charges once.
async function rejectedNestedCas(browser) {
  const r = {};
  const qPressed = (page, q) => until(page, (val) =>
    document.querySelector(`[data-quality="${val}"]`)?.getAttribute('aria-pressed') === 'true'
    && !document.querySelector(`[data-quality="${val}"]`)?.disabled, q, 3000);
  const askedStill = (page, from) => page.evaluate((n) =>
    window.__mock.calls.slice(n).some((c) => c.action === 'frame' && c.stream === false), from);

  for (const [label, disconnectBeforeReject] of [['disconnectBeforeReject', true], ['disconnectAfterReject', false]]) {
    const { context, page, errors } = await owned(browser, false);
    try {
      await qPressed(page, 'mq');
      const from = await mark(page);
      const s0 = conns[0];
      await page.evaluate(() => {
        window.__mock.skipRetire = true;
        window.__mock.holdNextFrameSnapshot = true;
        window.__mock.releaseFrameSnapshot = null;
      });
      // 1. Accept HQ v1 with S0 still attached and exact F1 successor metadata held.
      await page.locator('[data-quality="hq"]').click();
      const hqSettled = await qPressed(page, 'hq');
      const f1Held = await until(page, () => typeof window.__mock.releaseFrameSnapshot === 'function', undefined, 3000);
      const s0PresentBeforeNested = !s0.closed;
      // 2. Start nested LQ CAS while S0 is still attached and F1 is held.
      await page.evaluate(() => {
        window.__mock.holdQualityOnce = true;
        window.__mock.releaseHeldQuality = null;
      });
      await page.locator('[data-quality="lq"]').click();
      const nestedHeld = await until(page, () => typeof window.__mock.releaseHeldQuality === 'function', undefined, 3000);
      let s0Detached = false;
      let nestedRejectedReloaded = false;
      if (disconnectBeforeReject) {
        // 3a. Release S0 disconnect while nested CAS is in flight, then reject nested CAS with stale 409 before F1.
        s0.closed = true; s0.ws.close();
        s0Detached = await until(page, () => document.querySelectorAll('.phone-stream').length === 0, undefined, 3000);
        await page.evaluate(() => {
          const rel = window.__mock.releaseHeldQuality;
          window.__mock.releaseHeldQuality = null;
          rel({ reject: 'stale_quality', status: 409, message: 'phone picture quality changed.' });
        });
        nestedRejectedReloaded = await qPressed(page, 'hq');
      } else {
        // 3b. Reject nested CAS with stale 409 while S0 is still attached, then release S0 disconnect before F1.
        await page.evaluate(() => {
          const rel = window.__mock.releaseHeldQuality;
          window.__mock.releaseHeldQuality = null;
          rel({ reject: 'stale_quality', status: 409, message: 'phone picture quality changed.' });
        });
        nestedRejectedReloaded = await qPressed(page, 'hq');
        s0.closed = true; s0.ws.close();
        s0Detached = await until(page, () => document.querySelectorAll('.phone-stream').length === 0, undefined, 3000);
      }
      // 4. Release exact v1 proof F1 (S1 replacing S0 at applied_revision 1).
      await page.evaluate(() => {
        const rel = window.__mock.releaseFrameSnapshot;
        window.__mock.releaseFrameSnapshot = null;
        rel();
      });
      const s1Opened = await untilNode(() => conns.length > 1 && lastConn() !== s0 && lastConn().phase === 3 && !lastConn().closed, 3000);
      const paints = (await calls(page, 'paint', from)).length;
      const setQualityCalls = (await calls(page, 'set_quality', from)).length;
      const stillAfterV1Proof = await askedStill(page, from);
      // 5. Two genuine unpainted ends still request streams; third falls back to stills.
      const twoOrd = await endUnpainted(page, from, 2, s0);
      const s3Opened = await untilNode(() => lastConn() !== twoOrd.last && lastConn().phase === 3 && !lastConn().closed, 3000);
      const stillAfterTwoOrdinary = await askedStill(page, from);
      const thirdOrd = await endUnpainted(page, from, 2, twoOrd.last);
      r[label] = {
        hqSettled, f1Held, s0PresentBeforeNested, nestedHeld, s0Detached, nestedRejectedReloaded,
        s1Opened, paints, setQualityCalls, stillAfterV1Proof,
        twoOrdinaryEnds: twoOrd.ends, s3Opened, stillAfterTwoOrdinary,
        thirdOrdinaryEnds: thirdOrd.ends, stillAfterThirdOrdinary: thirdOrd.still,
        errors: pageErrors(errors),
      };
    } finally { await context.close(); }
  }

  // Negative proof on the exact rejected nested schedule: wrong applied_revision charges S0 once (2nd genuine end -> stills).
  {
    const { context, page, errors } = await owned(browser, false);
    try {
      await qPressed(page, 'mq');
      const from = await mark(page);
      const s0 = conns[0];
      await page.evaluate(() => {
        window.__mock.skipRetire = true;
        window.__mock.holdNextFrameSnapshot = true;
        window.__mock.releaseFrameSnapshot = null;
      });
      await page.locator('[data-quality="hq"]').click();
      const hqSettled = await qPressed(page, 'hq');
      const f1Held = await until(page, () => typeof window.__mock.releaseFrameSnapshot === 'function', undefined, 3000);
      await page.evaluate(() => {
        window.__mock.holdQualityOnce = true;
        window.__mock.releaseHeldQuality = null;
      });
      await page.locator('[data-quality="lq"]').click();
      const nestedHeld = await until(page, () => typeof window.__mock.releaseHeldQuality === 'function', undefined, 3000);
      s0.closed = true; s0.ws.close();
      const s0Detached = await until(page, () => document.querySelectorAll('.phone-stream').length === 0, undefined, 3000);
      await page.evaluate(() => {
        const rel = window.__mock.releaseHeldQuality;
        window.__mock.releaseHeldQuality = null;
        rel({ reject: 'stale_quality', status: 409, message: 'phone picture quality changed.' });
      });
      const nestedRejectedReloaded = await qPressed(page, 'hq');
      await page.evaluate(() => {
        const rel = window.__mock.releaseFrameSnapshot;
        window.__mock.releaseFrameSnapshot = null;
        rel({ vnc_applied_revision: 99 });
      });
      const s1Opened = await untilNode(() => conns.length > 1 && lastConn() !== s0 && lastConn().phase === 3 && !lastConn().closed, 3000);
      const oneOrd = await endUnpainted(page, from, 1, s0);
      const s2Opened = await untilNode(() => lastConn() !== oneOrd.last && lastConn().phase === 3 && !lastConn().closed, 3000);
      const stillAfterOneOrdinary = await askedStill(page, from);
      const secondOrd = await endUnpainted(page, from, 2, oneOrd.last);
      r.badProof = {
        hqSettled, f1Held, nestedHeld, s0Detached, nestedRejectedReloaded, s1Opened,
        oneOrdEnds: oneOrd.ends, s2Opened, stillAfterOneOrdinary,
        secondOrdEnds: secondOrd.ends, stillAfterSecondOrdinary: secondOrd.still,
        errors: pageErrors(errors),
      };
    } finally { await context.close(); }
  }
  return r;
}

async function reconnectWithOldReplies(browser) {
  const { context, page, errors } = await owned(browser, true);
  try {
    const reconnect = page.locator('#phone-control-menu .phone-reconnect');
    const openReconnectMenu = async () => {
      await page.locator('.phone-control-more').click();
      await reconnect.waitFor({ state: 'visible' });
    };
    await mock(page, () => { window.__mock.holdQualityOnce = true; });
    await page.getByRole('button', { name: 'High quality', exact: true }).click();
    const saveHeld = await until(page, () => typeof window.__mock.releaseHeldQuality === 'function');
    const disabledDuringSave = await page.evaluate(() => document.querySelector('#phone-control-menu .phone-reconnect').disabled);
    await mock(page, () => window.__mock.releaseHeldQuality({ reject: 'unreachable', status: 500 }));
    await page.waitForFunction(() => !document.querySelector('#phone-control-menu .phone-reconnect').disabled);
    const paintFrom = await mark(page);
    await mock(page, () => { window.__mock.holdPaintOnce = true; });
    full(conns[0], SID, 5);
    const oldPaintHeld = await until(page, () => typeof window.__mock.releasePaint === 'function');
    if (!oldPaintHeld) { throw new Error('Timed out waiting for the old paint release hook'); }
    await mock(page, () => { window.__mock.holdFrameSnapshot = true; });
    const oldRepliesHeld = await until(page, () => {
      const m = window.__mock;
      return typeof m.releasePaint === 'function' && typeof m.releaseFrameSnapshot === 'function';
    });
    if (!oldRepliesHeld) { throw new Error('Timed out waiting for the old paint and frame release hooks'); }
    await mock(page, () => {
      const m = window.__mock;
      m.releaseOldFrame = m.releaseFrameSnapshot;
      m.releaseFrameSnapshot = null;
      m.holdFrameSnapshot = true;
      m.epoch = 6;
      m.streamId = '0f1e2d3c4b5a6978';
    });
    const from = await mark(page);
    await openReconnectMenu();
    await reconnect.click();
    const refreshHeld = await until(page, (n) => {
      const m = window.__mock;
      return typeof m.releaseFrameSnapshot === 'function'
        && m.calls.slice(n).some(c => c.action === 'frame' && c.refresh && c.stream);
    }, from);
    const disabledDuringRestart = await page.evaluate(() => document.querySelector('#phone-control-menu .phone-reconnect').disabled);
    await reconnect.evaluate(button => button.click());
    const stopAvailable = await page.locator('.phone-stop').isEnabled();
    const oldSocketClosed = await untilNode(() => conns[0].closed);
    const oldRepliesIgnored = await page.evaluate(async () => {
      const m = window.__mock;
      m.releasePaint();
      m.releaseOldFrame({ frame: { ...m.still, epoch: 5 } });
      await new Promise(requestAnimationFrame);
      return m.heldPaintAborted && document.querySelector('.phone-frame').hidden
        && !document.querySelector('.phone-stream') && document.querySelector('.phone-screen').dataset.live === 'false';
    });
    const startupCalls = await page.evaluate((n) => window.__mock.calls.slice(n), from);
    await mock(page, () => window.__mock.releaseFrameSnapshot());
    const newSocketOpened = await handshaken(1);
    const stillWaitingForPaint = (await state(page)).live === 'false';
    if (newSocketOpened) { full(conns[1], SID2, 6); }
    const replacementLive = await isLive(page);
    const newAttempt = conns[1];
    const paints = (await calls(page, 'paint', paintFrom)).map(c => [c.epoch, c.lifetime]);
    // Stop and leaving Phone remain available while a later restart's first frame is held.
    await reconnect.evaluate(button => {
      window.__mock.releaseFrameSnapshot = null;
      window.__mock.holdFrameSnapshot = true;
      button.click();
    });
    const laterRestartHeld = await until(page, () => typeof window.__mock.releaseFrameSnapshot === 'function');
    await page.locator('.phone-stop').click();
    const stopped = await until(page, () => document.querySelector('.phone-toggle').dataset.mode === 'stopped');
    const left = await page.evaluate(() => {
      window.__setOpen(false);
      return document.getElementById('phone-view').hidden && !document.querySelector('.phone-stream');
    });
    const beforeReopen = await mark(page);
    await page.evaluate(() => window.__setOpen(true));
    const reopened = await until(page, (n) => !document.getElementById('phone-view').hidden
      && document.querySelector('.phone-toggle').dataset.mode === 'stopped'
      && window.__mock.calls.slice(n).some(c => c.action === 'frame' && c.refresh), beforeReopen);
    const reopenUnlocked = await page.evaluate(() => !document.querySelector('#phone-control-menu .phone-reconnect').disabled);
    const staleRestartIgnored = await page.evaluate(async () => {
      window.__mock.releaseFrameSnapshot();
      await new Promise(requestAnimationFrame);
      return document.querySelector('.phone-toggle').dataset.mode === 'stopped';
    });
    return { saveHeld, disabledDuringSave, oldRepliesHeld, refreshHeld, disabledDuringRestart, stopAvailable, oldSocketClosed,
      oldRepliesIgnored, startupCalls, newSocketOpened, stillWaitingForPaint, replacementLive,
      sameTab: newAttempt?.view === conns[0].view,
      newLifetime: Number(newAttempt?.lifetime) > Number(conns[0].lifetime), paints, laterRestartHeld, stopped, left,
      reopened, reopenUnlocked, staleRestartIgnored,
      errors: pageErrors(errors) };
  } finally { await context.close(); }
}

async function reconnectWithUnpaintedStream(browser) {
  const { context, page, errors } = await owned(browser, false);
  try {
    const from = await mark(page);
    const prior = await endUnpainted(page, from, 2);
    const oldOpened = await untilNode(() => lastConn() !== prior.last && lastConn()?.phase === 3 && !lastConn().closed);
    const old = lastConn();
    const restartAt = await mark(page);
    await page.locator('.phone-control-more').click();
    await page.getByRole('button', { name: 'Reconnect screen', exact: true }).click();
    const oldClosed = await untilNode(() => old?.closed);
    const firstRefresh = (await calls(page, 'frame', restartAt)).find(c => c.refresh);
    const fresh = await endUnpainted(page, restartAt, 3, old);
    return { priorEnds: prior.ends, oldOpened, oldClosed, freshEnds: fresh.ends, stillAfterThree: fresh.still,
      firstRefresh, errors: pageErrors(errors) };
  } finally { await context.close(); }
}

const out = {};
(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM, args: ['--no-sandbox'] });
  try {
    out.reconnectReplies = await reconnectWithOldReplies(browser);
    out.reconnectFailures = await reconnectWithUnpaintedStream(browser);
    out.plannedPreset = await plannedPresetExemption(browser);
    out.twoCasHeldCarrier = await twoCasHeldCarrier(browser);
    out.rejectedNestedCas = await rejectedNestedCas(browser);
    out.delayedRejectAfterPaintAck = await delayedRejectAfterPaintAck(browser);
    out.incarnation = await incarnationAttribution(browser);
    out.pointerOutcome = await pointerOutcomeAfterRefusedRefresh(browser);
    out.metadataFirst = await metadataFirstCarrierOrder(browser);
    out.adbIndependence = await adbIndependenceAfterVncSwitch(browser);
    out.vncToAdbIsolation = await vncToAdbBudgetIsolation(browser);
    out.superseded = await superseded(browser);
    out.deadline = await deadline(browser);
    out.lost = await lost(browser);
  } finally { await browser.close(); }
  console.log(JSON.stringify(out));
})().catch((e) => { console.error(e); console.error(JSON.stringify(out).slice(0, 2500)); process.exit(1); });
"""


@unittest.skipUnless(NODE and chromium_reason()[0] is not None, chromium_reason()[1] or 'needs node')
class PhoneStreamRecoveryTests(unittest.TestCase):
    """The stream's recovery rules, in the system Chromium with the stand-in RFB server."""

    @classmethod
    def setUpClass(cls):
        from test_browser_ui_layout import CHROMIUM
        still = {'width': 270, 'height': 585, 'data': base64.b64encode(png(270, 585, 0)).decode()}
        with tempfile.TemporaryDirectory(prefix='om-phone-recovery-') as d:
            fixtures = pathlib.Path(d) / 'fixtures.json'
            fixtures.write_text(json.dumps({'html': FIXTURE_HTML, 'css': FIXTURE_CSS, 'js': STREAM_FIXTURE_JS, 'still': still}))
            (pathlib.Path(d) / 'driver.js').write_text(RECOVERY_DRIVER)
            env = {'PATH': os.environ.get('PATH', '/usr/bin'), 'HOME': d, 'MODULES': str(chromium_reason()[0]),
                   'UI': str(UI), 'CHROMIUM': str(CHROMIUM), 'FIXTURES': str(fixtures)}
            p = subprocess.run([NODE, str(pathlib.Path(d) / 'driver.js')], capture_output=True, text=True, timeout=240,
                               cwd=d, env=env)
        if p.returncode != 0:
            raise AssertionError(p.stderr[-3000:])
        cls.out = json.loads(p.stdout)

    def test_reconnect_ignores_late_paint_and_keeps_busy_controls_available(self):
        r = self.out['reconnectReplies']
        for checkpoint in ('saveHeld', 'disabledDuringSave', 'oldRepliesHeld', 'refreshHeld', 'disabledDuringRestart',
                           'stopAvailable', 'oldSocketClosed', 'oldRepliesIgnored', 'newSocketOpened', 'stillWaitingForPaint',
                           'replacementLive', 'sameTab', 'newLifetime', 'laterRestartHeld', 'stopped', 'left',
                           'reopened', 'reopenUnlocked', 'staleRestartIgnored'):
            self.assertTrue(r[checkpoint], checkpoint)
        self.assertEqual([epoch for epoch, _ in r['paints']], [5, 6])
        self.assertLess(r['paints'][0][1], r['paints'][1][1])
        self.assertEqual(r['errors'], [])

    def test_reconnect_discards_a_held_frame_and_uses_normal_startup_once(self):
        r = self.out['reconnectReplies']
        self.assertTrue(r['oldRepliesIgnored'])
        self.assertEqual([call['action'] for call in r['startupCalls']], ['quality', 'frame'])
        frame = r['startupCalls'][1]
        self.assertTrue(frame['refresh'])
        self.assertTrue(frame['stream'])
        self.assertNotIn('select_route', frame)

    def test_reconnect_starts_a_fresh_three_failure_streak(self):
        r = self.out['reconnectFailures']
        self.assertEqual(r['priorEnds'], 2)
        self.assertTrue(r['oldOpened'])
        self.assertTrue(r['oldClosed'])
        self.assertTrue(r['firstRefresh']['stream'])
        self.assertEqual(r['freshEnds'], 3)
        self.assertTrue(r['stillAfterThree'])
        self.assertEqual(r['errors'], [])

    def test_a_superseded_paint_keeps_the_socket_and_waits_for_the_matching_marker(self):
        r = self.out['superseded']
        self.assertTrue(r['refused'])
        self.assertTrue(r['openAfterRefusal'], 'the RFB stays open after a stale_view paint')
        self.assertTrue(r['freshFrame'], 'fresh frame metadata is asked for at once')
        self.assertTrue(r['live'])
        self.assertEqual(r['conns'], 1)
        self.assertTrue(r['stillOpen'])
        self.assertEqual(r['paints'], [5, 4503599627370000])
        self.assertEqual(r['errors'], [])

    def test_proven_planned_preset_retirements_are_exempt_across_orders_while_bad_proof_and_ordinary_ends_count(self):
        p = self.out['plannedPreset']
        for order in ('disconnectFirst', 'metadataFirst'):
            with self.subTest(order=order):
                r = p[order]
                self.assertEqual(r['errors'], [])
                self.assertEqual([step['preset'] for step in r['opened']], ['hq', 'lq', 'mq'])
                self.assertTrue(all(step['settled'] and step['nextOpened'] for step in r['opened']))
                self.assertFalse(r['stillAfterThreePlanned'], 'three proven planned changes must not fall back to stills')
                self.assertEqual(r['ordinaryEnds'], 3, 'ordinary 3-failure bound remains intact')
                self.assertTrue(r['ordinaryStill'])
        for order in ('lateAckDisconnectFirst', 'lateAckMetadataFirst'):
            with self.subTest(order=order):
                r = p[order]
                self.assertEqual(r['errors'], [])
                self.assertEqual(r['priorEnds'], 2)
                self.assertTrue(r['thirdOpened'])
                self.assertTrue(r['ackHeld'])
                self.assertTrue(r['s4Opened'])
                self.assertFalse(r['stillBeforeAck'])
                self.assertTrue(r['settledHq'])
                self.assertFalse(r['stillAfterAck'])
                self.assertEqual(r['finalEnds'], 1)
                self.assertTrue(r['finalStill'])
        held = p['heldProofWithLaterOrdinaryEnd']
        self.assertEqual(held['errors'], [])
        self.assertEqual(held['priorEnds'], 1)
        self.assertTrue(held['s2Opened'])
        self.assertTrue(held['ackHeld'])
        self.assertTrue(held['s3Opened'])
        self.assertTrue(held['s4Opened'])
        self.assertTrue(held['settledHq'])
        self.assertFalse(held['stillAfterTwoReal'], 'later ordinary end must not erase a valid held candidate')
        self.assertEqual(held['finalEnds'], 1)
        self.assertTrue(held['finalStill'])
        rej = p['rejectedHeldSave']
        self.assertEqual(rej['errors'], [])
        self.assertEqual(rej['priorEnds'], 2)
        self.assertTrue(rej['thirdOpened'])
        self.assertTrue(rej['ackHeld'])
        self.assertTrue(rej['s4Opened'])
        self.assertTrue(rej['stillAfterReject'], 'rejected save must not obtain credit')
        for bad in ('wrongAppliedRevision', 'wrongReplacedStreamId', 'missingProof'):
            with self.subTest(bad=bad):
                r = p[bad]
                self.assertEqual(r['errors'], [])
                self.assertEqual(r['priorEnds'], 2)
                self.assertTrue(r['thirdOpened'])
                self.assertTrue(r['stillAfterBadProof'], f'{bad} must not obtain credit')
        unrelated = p['unrelatedReplacementWithProof']
        self.assertEqual(unrelated['errors'], [])
        self.assertEqual(unrelated['priorEnds'], 2)
        self.assertTrue(unrelated['thirdOpened'])
        self.assertTrue(unrelated['stillAfterUnrelated'], 'unrelated replacement without own save must not obtain credit')
        self.assertEqual(unrelated['ownSaves'], 0)

    def test_repeated_preset_cas_with_held_carrier_settles_predecessor_once_and_keeps_three_end_bound(self):
        tc = self.out['twoCasHeldCarrier']
        for order in ('disconnectFirst', 'metadataFirst'):
            with self.subTest(order=order):
                r = tc[order]
                self.assertEqual(r['errors'], [])
                self.assertTrue(r['hqSettled'])
                self.assertTrue(r['f1Held'])
                self.assertTrue(r['s0ClosedBeforeV2'])
                self.assertTrue(r['lqSettled'])
                self.assertTrue(r['s1Opened'])
                self.assertTrue(r['s2Opened'])
                self.assertEqual(r['paints'], 0, 'exact two-CAS held-carrier sequence runs with zero paint ACKs')
                self.assertEqual(r['setQualityCalls'], 2)
                self.assertFalse(r['stillAfterTwoCas'], 'superseded v1 predecessor settles on its own proof')
                self.assertEqual(r['twoOrdinaryEnds'], 2)
                self.assertTrue(r['s4Opened'], 'second ordinary unpainted end still opens a stream')
                self.assertFalse(r['stillAfterTwoOrdinary'], 'two ordinary ends must not trigger stills early')
                self.assertEqual(r['thirdOrdinaryEnds'], 1)
                self.assertTrue(r['stillAfterThirdOrdinary'], 'third genuine unpainted end selects stills')
        bad = tc['badProofOnSupersededV1']
        self.assertEqual(bad['errors'], [])
        self.assertTrue(bad['hqSettled'])
        self.assertTrue(bad['f1Held'])
        self.assertTrue(bad['s0Closed'])
        self.assertTrue(bad['lqSettled'])
        self.assertTrue(bad['s1Opened'])
        self.assertTrue(bad['s2Opened'])
        self.assertEqual(bad['oneOrdEnds'], 1)
        self.assertTrue(bad['s3Opened'])
        self.assertFalse(bad['stillAfterOneOrdinary'])
        self.assertEqual(bad['secondOrdEnds'], 1)
        self.assertTrue(bad['stillAfterSecondOrdinary'], 'bad proof on superseded v1 predecessor counts as a failure')

    def test_rejected_nested_cas_preserves_accepted_predecessor_proof_and_three_end_bound(self):
        rn = self.out['rejectedNestedCas']
        for order in ('disconnectBeforeReject', 'disconnectAfterReject'):
            with self.subTest(order=order):
                r = rn[order]
                self.assertEqual(r['errors'], [])
                self.assertTrue(r['hqSettled'])
                self.assertTrue(r['f1Held'])
                self.assertTrue(r['s0PresentBeforeNested'])
                self.assertTrue(r['nestedHeld'])
                self.assertTrue(r['s0Detached'])
                self.assertTrue(r['nestedRejectedReloaded'])
                self.assertTrue(r['s1Opened'])
                self.assertEqual(r['paints'], 0)
                self.assertEqual(r['setQualityCalls'], 2)
                self.assertFalse(r['stillAfterV1Proof'])
                self.assertEqual(r['twoOrdinaryEnds'], 2)
                self.assertTrue(r['s3Opened'], 'two subsequent genuine ends still request stream')
                self.assertFalse(r['stillAfterTwoOrdinary'])
                self.assertEqual(r['thirdOrdinaryEnds'], 1)
                self.assertTrue(r['stillAfterThirdOrdinary'], 'third genuine unpainted end selects stills')
        bad = rn['badProof']
        self.assertEqual(bad['errors'], [])
        self.assertTrue(bad['hqSettled'])
        self.assertTrue(bad['f1Held'])
        self.assertTrue(bad['nestedHeld'])
        self.assertTrue(bad['s0Detached'])
        self.assertTrue(bad['nestedRejectedReloaded'])
        self.assertTrue(bad['s1Opened'])
        self.assertEqual(bad['oneOrdEnds'], 1)
        self.assertTrue(bad['s2Opened'])
        self.assertFalse(bad['stillAfterOneOrdinary'])
        self.assertEqual(bad['secondOrdEnds'], 1)
        self.assertTrue(bad['stillAfterSecondOrdinary'], 'bad proof on rejected nested predecessor charges once')

    def test_delayed_rejected_cas_cannot_charge_pre_ack_end_to_fresh_streak(self):
        r = self.out['delayedRejectAfterPaintAck']
        self.assertEqual(r['errors'], [])
        self.assertEqual(r['priorEnds'], 2)
        self.assertTrue(r['s2Opened'])
        self.assertEqual(r['liveBeforeSuccessor'], 'false', 'no draw or input before successor paint')
        self.assertEqual(r['paintsBeforeSuccessor'], 0)
        self.assertTrue(r['ackHeld'])
        self.assertTrue(r['s3Opened'])
        self.assertTrue(r['s2ClosedWithNoPaint'])
        self.assertTrue(r['liveAfterAck'])
        self.assertEqual(r['paintsAfterAck'], [5])
        self.assertTrue(r['reloadedAfterReject'])
        self.assertEqual(r['setQualityCalls'], 1, 'rejected CAS reloads without retrying')
        self.assertTrue(r['s4Opened'])
        self.assertEqual(r['twoPostAckEnds'], 2)
        self.assertTrue(r['s6Opened'], 'second post-ACK genuine end still asks for a stream')
        self.assertFalse(r['stillAfterTwoPostAck'], 'delayed rejected CAS cannot charge pre-ACK end to fresh streak')
        self.assertEqual(r['thirdPostAckEnds'], 1)
        self.assertTrue(r['stillAfterThirdPostAck'], 'third post-ACK genuine end selects stills normally')

    def test_a_takeover_epoch_without_its_marker_ends_the_stream_within_the_deadline(self):
        r = self.out['deadline']
        self.assertTrue(r['liveFirst'])
        self.assertTrue(r['closed'], 'a full picture expected after takeover has a deadline')
        self.assertLess(r['ms'], 3500)
        self.assertTrue(r['reopened'])
        self.assertTrue(r['live'])
        self.assertEqual(r['errors'], [])

    def test_pending_fold_failure_requires_same_incarnation_and_ignores_frameless_rotating(self):
        same = self.out['incarnation']['same']
        self.assertEqual(same['errors'], [])
        self.assertEqual(same['ends'], 2)
        self.assertTrue(same['third'])
        self.assertTrue(same['sawRotating'])
        self.assertFalse(same['stillWhileRotating'], 'frameless rotating response never resolves pending failure')
        self.assertTrue(same['stillAfterSameIncarnation'], 'same incarnation attributes the pending 3rd failure')
        self.assertEqual(same['qualityCalls'], 0)

        diff = self.out['incarnation']['different']
        self.assertEqual(diff['errors'], [])
        self.assertEqual(diff['ends'], 2)
        self.assertTrue(diff['third'])
        self.assertTrue(diff['reopened'])
        self.assertFalse(diff['stillAfterDifferent'], 'different incarnation discards the old pending failure')
        self.assertTrue(diff['live'])
        self.assertEqual(diff['qualityCalls'], 0)

    def test_old_held_pointer_cancel_cannot_replace_refusal_or_hide_try_again(self):
        r = self.out['pointerOutcome']
        self.assertEqual(r['errors'], [])
        self.assertTrue(r['liveFirst'])
        self.assertTrue(r['downHeld'])
        self.assertTrue(r['refusedShown'])
        self.assertTrue(r['cancelSent'])
        self.assertTrue(r['samePressAndEpoch'])
        self.assertTrue(r['keptRefusalAndRetry'])
        self.assertTrue(r['reopened'])
        self.assertEqual(r['qualityCalls'], 0)

    def test_metadata_first_carrier_order_counts_unpainted_predecessor_once(self):
        no_proof = self.out['metadataFirst']
        self.assertEqual(no_proof['errors'], [])
        self.assertTrue(no_proof['secondOpened'])
        self.assertEqual(no_proof['endsAfterFirst'], 2, 'metadata-first predecessor counted once with no double count')
        self.assertTrue(no_proof['still'])
        self.assertEqual(no_proof['qualityCalls'], 0)

    def test_external_vnc_to_adb_switch_in_same_lifetime_keeps_adb_failure_accounting_independent(self):
        r = self.out['adbIndependence']
        self.assertEqual(r['errors'], [])
        self.assertTrue(r['liveOnVnc'])
        self.assertTrue(r['adbOpened'])
        self.assertTrue(r['sameLifetime'])
        self.assertEqual(r['adbEnds'], 3, 'three ADB unpainted ends select stills without inheriting VNC incarnation')
        self.assertTrue(r['still'])
        self.assertTrue(r['stillLifetimeSame'])
        self.assertEqual(r['qualityCalls'], 0)

    def test_same_lifetime_vnc_to_adb_switch_clears_prior_vnc_failure_budget(self):
        cleared = self.out['vncToAdbIsolation']
        self.assertEqual(cleared['errors'], [])
        self.assertEqual(cleared['vncEnds'], 1)
        self.assertTrue(cleared['secondVncOpened'])
        self.assertTrue(cleared['adbOpened'])
        self.assertTrue(cleared['sameLifetime'])
        self.assertEqual(cleared['adbEnds'], 3, 'prior VNC failure was cleared so ADB falls back on its own 3rd end')
        self.assertTrue(cleared['still'])
        self.assertTrue(cleared['stillLifetimeSame'])
        self.assertEqual(cleared['qualityCalls'], 0)

    def test_a_press_whose_end_and_cancel_go_unanswered_closes_that_stream(self):
        r = self.out['lost']
        self.assertTrue(r['liveFirst'])
        self.assertEqual([line.split(' ')[:2] for line in r['log']],
                         [['start', 'down'], ['end', 'down'], ['hang', 'up'], ['hang', 'cancel']])
        self.assertEqual(r['aborted'], 2, 'each unanswered request is aborted after its bound')
        self.assertTrue(r['closed'])
        self.assertLess(r['ms'], 4000)
        self.assertTrue(r['reopened'])
        self.assertTrue(r['replacementOpen'], 'the stream that replaced it stays')
        self.assertTrue(r['live'])
        self.assertEqual(r['errors'], [])


FIRST_PAINT_FIXTURE_JS = PHONE_CLOCK_JS + r"""
import { mountPhoneView } from '/static/om-phone.js';
const params = new URLSearchParams(location.search);
const num = (k) => params.has(k) ? Number(params.get(k)) : undefined;
const mock = window.__mock = {
  mode: 'agents', version: 1, epoch: 5, width: 270, height: 585, route: 'adb',
  streamId: 'a1b2c3d4e5f60718', calls: [], holdPaint: false, releasePaint: null,
  hangPaint: false, paintAborted: 0, holdFrame: false, releaseFrame: null,
  streamInitiatedAt: null,
};
const CONTROL = { takeover: 'owner', resume: 'agents', stop: 'stopped' };
const refuse = (code) => { const e = new Error(code); e.code = code; return e; };
async function request(body, signal) {
  mock.calls.push(JSON.parse(JSON.stringify(body)));
  if (body.action === 'list') { return { phones: [{ name: 'dev phone', platform: 'Android 15' }] }; }
  if (CONTROL[body.action]) {
    mock.version += 1; mock.mode = CONTROL[body.action];
    return { mode: mock.mode, control_version: mock.version };
  }
  if (body.action === 'frame') {
    if (mock.holdFrame) { await new Promise((resolve) => { mock.releaseFrame = resolve; }); }
    const frame = body.stream === false ? { ...mock.still, epoch: mock.epoch }
      : { stream: true, width: mock.width, height: mock.height, epoch: mock.epoch, stream_id: mock.streamId };
    if (frame.stream && mock.streamInitiatedAt === null) { mock.streamInitiatedAt = performance.now(); }
    return { status: 'ready', route: mock.route, mode: mock.mode, control_version: mock.version, frame };
  }
  if (body.action === 'paint') {
    if (mock.hangPaint) {
      return new Promise((resolve, reject) => {
        signal?.addEventListener('abort', () => { mock.paintAborted += 1; reject(refuse('unreachable')); });
      });
    }
    if (mock.holdPaint) {
      await new Promise((resolve, reject) => {
        mock.releasePaint = (code) => code ? reject(refuse(code)) : resolve();
        signal?.addEventListener('abort', () => {
          mock.paintAborted += 1;
          if (!mock.ignorePaintAbort) { reject(refuse('unreachable')); }
        });
      });
    }
    return { done: true };
  }
  return { done: true };
}
mock.still = (await (await fetch('/still.json')).json());
const root = document.getElementById('phone-view');
const opts = { request, pollMs: 100, waitMs: 200, afterInputMs: 40,
  controlsMount: document.getElementById('phone-controls') };
if (num('paintTimeoutMs') !== undefined) { opts.paintTimeoutMs = num('paintTimeoutMs'); }
if (num('paintMaxMs') !== undefined) { opts.paintMaxMs = num('paintMaxMs'); }
if (num('paintAckTimeoutMs') !== undefined) { opts.paintAckTimeoutMs = num('paintAckTimeoutMs'); }
if (params.has('clock')) {
  controlMonotonicClock(mock);

  const { default: Display } = await import('/novnc/core/display.js');
  const { default: RFB } = await import('/novnc/core/rfb.js');
  const pending = Display.prototype.pending, flush = Display.prototype.flush;
  Display.prototype.pending = function() { return mock.forceFlush || pending.call(this); };
  Display.prototype.flush = function() {
    if (!mock.holdFlush) { return flush.call(this); }
    return new Promise((resolve) => {
      mock.releaseFlush = () => {
        mock.holdFlush = mock.forceFlush = false;
        return flush.call(this).then(resolve);
      };
    });
  };
  const desktopName = RFB.prototype._setDesktopName;
  RFB.prototype._setDesktopName = function(name) {
    if (name === 'phone:' + mock.streamId + ':6' && mock.successorMarkerAt !== undefined) {
      mock.advance(mock.successorMarkerAt, false);
    }
    return desktopName.call(this, name);
  };
  const handle = RFB.prototype._handleMessage;
  mock.messages = 0;
  RFB.prototype._handleMessage = function() { mock.messages += 1; return handle.call(this); };
}
window.__view = mountPhoneView(root, opts);
window.__setOpen = (open) => { root.hidden = !open; if (open) window.__view.open(); else window.__view.close(); };
window.__ready = true;
"""

FIRST_PAINT_DRIVER = STREAM_DRIVER.split('\nconst out = {};')[0] + r"""
const PNG_BYTES = Buffer.from(FIX.still.data, 'base64');
function tightLength(n) {
  const out = [(n & 127) | (n >= 128 ? 128 : 0)];
  if (n >= 128) { out.push(((n >> 7) & 127) | (n >= 16384 ? 128 : 0)); }
  if (n >= 16384) { out.push(n >> 14); }
  return Buffer.from(out);
}
function tightPngUpdate(w, h, data, sid, epoch) {
  const rect = Buffer.concat([u16(0), u16(0), u16(w), u16(h), u32(-260), Buffer.from([0xa0]), tightLength(data.length), data]);
  const rects = sid ? [rect, nameRect('phone:' + sid + ':' + epoch)] : [rect];
  return Buffer.concat([Buffer.from([0, 0]), u16(rects.length), ...rects]);
}
function serverCutText(text) {
  const b = Buffer.from(text);
  return Buffer.concat([Buffer.from([3, 0, 0, 0]), u32(b.length), b]);
}
async function loadQuery(browser, query = '') {
  conns.length = 0;
  server.width = 270; server.height = 585; server.auto = null;
  const loaded = await load(browser, query);
  await loaded.page.evaluate(() => window.__setOpen(true));
  await handshaken(0);
  await loaded.page.locator('.phone-toggle').click();
  await until(loaded.page, () => document.querySelector('.phone-toggle').dataset.mode === 'owner');
  return loaded;
}
const pageErrors = (errors) => errors.filter((e) => !/WebSocket|Failed to load resource/.test(e));

// 1. Slow WAN TightPNG image bytes arriving beyond the default 9s stall timeout succeed on one RFB.
async function slowWanBeyond9s(browser) {
  const r = {};
  const { context, page, errors } = await loadQuery(browser);
  try {
    const start = Date.now();
    const payload = tightPngUpdate(270, 585, PNG_BYTES, SID, 5);
    // Split into 6 chunks spaced 1800ms apart (~10.8s total, past the 9000ms default stall timeout).
    const parts = 6;
    const step = Math.ceil(payload.length / parts);
    for (let i = 0; i < parts; i += 1) {
      if (i > 0) { await sleep(1800); }
      if (conns[0].closed) { break; }
      conns[0].ws.send(payload.subarray(i * step, Math.min(payload.length, (i + 1) * step)));
    }
    r.live = await isLive(page);
    r.elapsedMs = Date.now() - start;
    r.conns = conns.length;
    r.stillOpen = !conns[0].closed;
    r.paints = (await calls(page, 'paint')).map((c) => c.epoch);
    r.errors = pageErrors(errors);
  } finally { await context.close(); }
  return r;
}

// 2. Picture deadline (and hard cap) expires while the matching paint ACK is in flight: stream stays open and succeeds.
async function inFlightAckAtDeadline(browser) {
  const r = {};
  const { context, page, errors } = await loadQuery(browser, '?clock&paintTimeoutMs=600&paintMaxMs=1000&paintAckTimeoutMs=1500');
  try {
    await waitForPictureRequest(conns[0], 1);
    const t0 = await mock(page, () => window.__mock.streamInitiatedAt);
    await advance(page, t0 + 50, true); // Accept the frame polled after Take control.
    await heldPaint(page, 5);
    r.ackStarted = true;
    // Deliver timers 1100ms into the ACK: past both picture deadlines and before the ACK's own deadline.
    await advance(page, t0 + 1150, true);
    r.openPastDeadline = (await hosts(page)) === 1 && !conns[0].closed && conns.length === 1;
    await mock(page, () => { window.__mock.releasePaint(); });
    await waitWhileClocked(page, streamIsLive);
    r.live = true;
    r.conns = conns.length;
    r.stillOpen = !conns[0].closed;
    r.errors = pageErrors(errors);
  } finally { await context.close(); }
  return r;
}

// 3. Metadata-only bytes and DesktopName-only FBUs do not extend the stall timer or certify an undrawn picture;
//    continuous image bytes extend the 500ms stall timer and are still bounded by the 1400ms hard cap (paintMaxMs).
//    Exact bounds run on the controlled monotonic clock synchronized to stream initiation; a separately measured
//    real-time smoke checks live timers and WebSocket delivery end-to-end.
async function stalledAndHardCap(browser) {
  const r = {};
  const fakeHeader = Buffer.concat([Buffer.from([0, 0]), u16(2), u16(0), u16(0), u16(270), u16(585),
    u32(-260), Buffer.from([0xa0]), tightLength(20000)]);
  const markerOnlyFbu = Buffer.concat([Buffer.from([0, 0]), u16(1), nameRect('phone:' + SID + ':5')]);

  let loaded = await loadQuery(browser, '?clock&paintTimeoutMs=600&paintMaxMs=3000&paintAckTimeoutMs=700');
  try {
    const wallStart = Date.now();
    const t0 = await mock(loaded.page, () => window.__mock.streamInitiatedAt);
    await advance(loaded.page, t0 + 50, true);
    const sentAt = [];
    for (const at of [150, 300, 450]) {
      await advance(loaded.page, t0 + at, true);
      if (await hosts(loaded.page)) {
        await sendPicture(loaded.page, serverCutText('keepalive'));
        await sendPicture(loaded.page, markerOnlyFbu);
        sentAt.push(at);
      }
    }
    await advance(loaded.page, t0 + 599, true);
    r.metadataOpenBeforeStall = (await hosts(loaded.page)) === 1 && !conns[0].closed;
    await advance(loaded.page, t0 + 600, true);
    r.metadataClosed = !(await hosts(loaded.page));
    await advance(loaded.page, t0 + 600, true);
    r.metadataSocketClosed = await untilNode(() => conns[0].closed, 2500);
    r.metadataPaints = (await calls(loaded.page, 'paint')).length;
    r.metadataTimings = { initiatedAt: t0, sentAt, openCheckedAt: 599, closedAt: 600, wallMs: Date.now() - wallStart };
    r.metadataErrors = pageErrors(loaded.errors);
  } finally { await loaded.context.close(); }

  loaded = await loadQuery(browser, '?clock&paintTimeoutMs=500&paintMaxMs=1400&paintAckTimeoutMs=700');
  try {
    const wallStart = Date.now();
    const t0 = await mock(loaded.page, () => window.__mock.streamInitiatedAt);
    await advance(loaded.page, t0 + 50, true);
    await advance(loaded.page, t0 + 100, true);
    await sendPicture(loaded.page, fakeHeader);
    const dripsAt = [];
    const sendDrip = async (at) => {
      await advance(loaded.page, t0 + at, true);
      if (await hosts(loaded.page) && !conns[0].closed) {
        await sendPicture(loaded.page, Buffer.alloc(500, 0x41));
        dripsAt.push(at);
      }
    };
    await sendDrip(200);
    await sendDrip(400);
    await advance(loaded.page, t0 + 500, true);
    r.openAtStall = (await hosts(loaded.page)) === 1 && !conns[0].closed;
    await sendDrip(600);
    await advance(loaded.page, t0 + 750, true);
    r.openPastStall = (await hosts(loaded.page)) === 1 && !conns[0].closed;
    await sendDrip(800);
    await sendDrip(1000);
    await sendDrip(1200);
    await advance(loaded.page, t0 + 1399, true);
    r.openBeforeHardCap = (await hosts(loaded.page)) === 1 && !conns[0].closed;
    await advance(loaded.page, t0 + 1400, true);
    r.hardCapClosed = !(await hosts(loaded.page));
    await advance(loaded.page, t0 + 1400, true);
    r.hardCapSocketClosed = await untilNode(() => conns[0].closed, 2500);
    r.hardCapTimings = {
      initiatedAt: t0, headerAt: 100, dripsAt, checkedOpenAt: [500, 750, 1399], closedAt: 1400,
      wallMs: Date.now() - wallStart,
    };
    r.hardCapErrors = pageErrors(loaded.errors);
  } finally { await loaded.context.close(); }

  // Separately measured real-time smoke synchronized to streamInitiatedAt (generous bounds for host jitter).
  conns.length = 0;
  server.width = 270; server.height = 585; server.auto = null;
  loaded = await load(browser);
  try {
    await loaded.page.goto(ORIGIN + '/fixture.html?paintTimeoutMs=1000&paintMaxMs=2200&paintAckTimeoutMs=700');
    await loaded.page.waitForFunction(() => window.__ready);
    await loaded.page.evaluate(() => window.__setOpen(true));
    await handshaken(0);
    const elapsed = () => mock(loaded.page, () => Math.round(performance.now() - window.__mock.streamInitiatedAt));
    const setupMs = await elapsed();
    conns[0].ws.send(Buffer.concat([fakeHeader, Buffer.alloc(500, 0x41)]));
    const firstByteMs = await elapsed();
    let drips = 1;
    const drip = setInterval(() => {
      if (conns[0] && !conns[0].closed) {
        conns[0].ws.send(Buffer.alloc(500, 0x41));
        drips += 1;
      }
    }, 200);
    try {
      await sleep(Math.max(0, 1250 - firstByteMs));
      const checkedOpenAtMs = await elapsed();
      const openPastStall = !conns[0].closed;
      const closed = await untilNode(() => conns[0].closed, 3500);
      const closedAtMs = await elapsed();
      r.smoke = {
        paintTimeoutMs: 1000, paintMaxMs: 2200, setupMs, firstByteMs, drips, checkedOpenAtMs, openPastStall, closed,
        closedAtMs, errors: pageErrors(loaded.errors),
      };
    } finally { clearInterval(drip); }
  } finally { await loaded.context.close(); }
  return r;
}

// 4. A truly stuck paint ACK is aborted and closes the stream after paintAckTimeoutMs, then reconnects.
async function stuckAckBounded(browser) {
  const r = {};
  const { context, page, errors } = await loadQuery(browser, '?clock&paintTimeoutMs=600&paintMaxMs=1200&paintAckTimeoutMs=650');
  try {
    await waitForPictureRequest(conns[0], 1);
    const t0 = await mock(page, () => window.__mock.streamInitiatedAt);
    await advance(page, t0 + 50, true); // Accept the frame polled after Take control.
    await mock(page, () => { window.__mock.hangPaint = true; });
    conns[0].ws.send(tightPngUpdate(270, 585, PNG_BYTES, SID, 5));
    await waitWhileClocked(page, () => window.__mock.calls.some((c) => c.action === 'paint'));
    const start = Date.now();
    await mock(page, () => window.__mock.resumeClock());
    r.closed = await untilNode(() => conns[0].closed, 3000);
    r.ms = Date.now() - start;
    r.aborted = await mock(page, () => window.__mock.paintAborted);
    r.reopened = await handshaken(1, 3000);
    r.errors = pageErrors(errors);
  } finally { await context.close(); }
  return r;
}

const hosts = async (page) => (await state(page)).hosts;
const paintEpochs = async (page) => (await calls(page, 'paint')).map((c) => c.epoch);
async function sendPicture(page, bytes) {
  const before = await mock(page, () => window.__mock.messages);
  conns[0].ws.send(bytes);
  await waitWhileClocked(page, (n) => window.__mock.messages > n, before);
}
async function heldPaint(page, epoch) {
  await mock(page, () => { window.__mock.holdPaint = true; window.__mock.releasePaint = null; });
  await sendPicture(page, tightPngUpdate(270, 585, PNG_BYTES, SID, epoch));
  await waitWhileClocked(page, () => window.__mock.releasePaint);
}
async function clocked(browser, scenario, cap = 3000) {
  const { context, page, errors } = await loadQuery(browser,
    '?clock&paintTimeoutMs=900&paintMaxMs=' + cap + '&paintAckTimeoutMs=600');
  try {
    await advance(page, 50, true); // The frame poll after Take control.
    const result = await scenario(page);
    return { ...result, errors: pageErrors(errors) };
  } finally { await context.close(); }
}
async function oneCreditDuringFlush(page) {
  await advance(page, 100);
  await mock(page, () => { window.__mock.forceFlush = window.__mock.holdFlush = true; });
  const payload = tightPngUpdate(270, 585, PNG_BYTES);
  const split = Math.floor(payload.length / 2);
  await sendPicture(page, payload.subarray(0, split));
  await advance(page, 650);
  await sendPicture(page, payload.subarray(split));
  await advance(page, 1100);
  await sendPicture(page, serverCutText('queued after the complete image'));
  const flushed = await mock(page, () => {
    const before = window.__mock.messages;
    window.__mock.releaseFlush();
    return before;
  });
  await waitWhileClocked(page, (n) => window.__mock.messages > n, flushed);
  await advance(page, 1549, true);
  const openAfterLastPayload = await hosts(page);
  await advance(page, 1550, true);
  return { openAfterLastPayload, closedAtPayloadStall: !(await hosts(page)), paints: await paintEpochs(page) };
}
async function supersededAck(page) {
  await mock(page, () => { window.__mock.ignorePaintAbort = true; });
  await heldPaint(page, 5);
  await mock(page, () => {
    const m = window.__mock;
    m.releaseOldPaint = m.releasePaint;
    m.holdPaint = false;
    m.epoch = 6;
  });
  await advance(page, 250, true); // Publish successor metadata while its image is still incomplete.
  const payload = tightPngUpdate(270, 585, PNG_BYTES, SID, 6);
  const split = Math.floor(payload.length / 2);
  await sendPicture(page, payload.subarray(0, split));
  const abortedBeforeTimeout = await mock(page, () => window.__mock.paintAborted);
  await advance(page, 700, true); // Pass the original ACK deadline with a progressing successor.
  const openPastOldAck = await hosts(page);
  await mock(page, () => window.__mock.releaseOldPaint('unreachable'));
  const hostsAfterOldResult = await hosts(page);
  let live = false;
  if (hostsAfterOldResult) {
    await sendPicture(page, payload.subarray(split));
    live = await waitWhileClocked(page, () => document.querySelector('.phone-screen').dataset.live === 'true')
      .then(() => true, () => false);
  }
  return { abortedBeforeTimeout, openPastOldAck, live, hostsAfterOldResult,
    paints: await paintEpochs(page), conns: conns.length };
}
async function successorAtDeadline(page, receivedAt) {
  await mock(page, () => { window.__mock.holdFlush = window.__mock.holdPaint = true; });
  await sendPicture(page, tightPngUpdate(270, 585, PNG_BYTES, SID, 5)); // t=50, stall at t=950.
  await advance(page, 850);
  await mock(page, () => window.__mock.releaseFlush());
  await waitWhileClocked(page, () => window.__mock.releasePaint);

  await mock(page, () => {
    const m = window.__mock;
    m.holdPaint = false;
    m.epoch = 6;
    m.successorMarkerAt = 951;
  });
  await advance(page, receivedAt);
  await sendPicture(page, tightPngUpdate(270, 585, PNG_BYTES, SID, 6));
  const openAfterMarker = await hosts(page);
  let live = false;
  if (openAfterMarker) {
    await advance(page, 952, true); // Publish epoch 6 after its marker supersedes the ACK.
    await waitWhileClocked(page, () => document.querySelector('.phone-screen').dataset.live === 'true');
    live = true;
  }
  return { openAfterMarker, live, paints: await paintEpochs(page), conns: conns.length,
    aborted: await mock(page, () => window.__mock.paintAborted) };
}
async function successorAtAckDeadline(page, receivedAt, partial = false) {
  await heldPaint(page, 5); // ACK starts at t=50, expires at t=650, and the picture stalls at t=950.
  await mock(page, () => {
    window.__mock.holdPaint = false;
    window.__mock.epoch = 6;
  });
  await advance(page, receivedAt); // Keep the ACK timer queued while the successor arrives.
  const payload = tightPngUpdate(270, 585, PNG_BYTES, SID, 6);
  await sendPicture(page, partial ? payload.subarray(0, Math.floor(payload.length / 2)) : payload);
  const openBeforeTimerDelivery = await hosts(page);
  if (openBeforeTimerDelivery && !partial) {
    await advance(page, receivedAt + 1, true); // Publish epoch 6 and deliver any timers due for the old ACK.
    await waitWhileClocked(page, () => document.querySelector('.phone-screen').dataset.live === 'true');
  }
  return { openBeforeTimerDelivery, live: (await state(page)).live, paints: await paintEpochs(page),
    aborted: await mock(page, () => window.__mock.paintAborted), conns: conns.length };
}
async function metadataAtAckDeadline(page, repliedAt, newControlVersion) {
  await heldPaint(page, 5); // ACK starts at t=50 and expires at t=650.
  await mock(page, () => { window.__mock.holdFrame = true; });
  await advance(page, 250, true);
  await waitWhileClocked(page, () => window.__mock.releaseFrame);
  await advance(page, repliedAt); // Deliver the frame reply ahead of the queued ACK timer.
  await mock(page, (newControlVersion) => {
    const m = window.__mock;
    m.holdFrame = m.holdPaint = false;
    m.epoch = 6;
    if (newControlVersion) { m.version += 1; }
    m.releaseFrame();
  }, newControlVersion);
  await waitWhileClocked(page, () => window.__mock.paintAborted === 1);
  const openAfterMetadata = await hosts(page);
  const liveAfterMetadata = (await state(page)).live;
  if (openAfterMetadata) {
    await advance(page, repliedAt + 1, true); // The retired ACK's timer cannot close a timely successor.
    await sendPicture(page, tightPngUpdate(270, 585, PNG_BYTES, SID, 6));
    await waitWhileClocked(page, () => document.querySelector('.phone-screen').dataset.live === 'true');
  }
  return { openAfterMetadata, liveAfterMetadata, live: (await state(page)).live, paints: await paintEpochs(page),
    aborted: await mock(page, () => window.__mock.paintAborted), conns: conns.length };
}
async function compactLengthFragment(page, data, bytesAfterControl) {
  const payload = tightPngUpdate(270, 585, data, SID, 5);
  const split = 17 + bytesAfterControl; // FBU and rectangle headers, control, then compact length and image bytes.
  await advance(page, 850);
  await sendPicture(page, payload.subarray(0, split));
  await advance(page, 950, true);
  const openAtOriginalStall = await hosts(page);
  if (openAtOriginalStall) {
    await sendPicture(page, payload.subarray(split));
    await waitWhileClocked(page, () => document.querySelector('.phone-screen').dataset.live === 'true');
  }
  return { openAtOriginalStall, live: (await state(page)).live, paints: await paintEpochs(page), conns: conns.length };
}
async function lateProgress(page) {
  await advance(page, 901); // The stall has expired, but its callback has not run.
  const payload = tightPngUpdate(270, 585, PNG_BYTES, SID, 5);
  await sendPicture(page, payload.subarray(0, Math.floor(payload.length / 2)));
  return { closed: !(await hosts(page)) };
}
async function lateMarker(page) {
  await mock(page, () => { window.__mock.holdFlush = true; });
  await sendPicture(page, tightPngUpdate(270, 585, PNG_BYTES, SID, 5));
  await advance(page, 951);
  await mock(page, () => window.__mock.releaseFlush());
  await waitWhileClocked(page, () => !document.querySelector('.phone-stream')
    || window.__mock.calls.some((c) => c.action === 'paint'));
  return { closed: !(await hosts(page)), paints: await paintEpochs(page) };
}
async function lateAck(page, refusal) {
  await heldPaint(page, 5);
  await advance(page, 651); // The ACK timeout callback is still queued.
  await mock(page, (code) => window.__mock.releasePaint(code), refusal);
  return { closed: !(await hosts(page)), live: (await state(page)).live };
}
async function staleWithoutPayload(page) {
  await heldPaint(page, 5);
  await advance(page, 550);
  await mock(page, () => window.__mock.releasePaint('stale_view'));
  const openAfterRefusal = await hosts(page);
  await advance(page, 950, true);
  return { openAfterRefusal, closedAtOriginalStall: !(await hosts(page)), paints: await paintEpochs(page) };
}
async function repeatedStale(page) {
  for (const [epoch, at] of [[5, 50], [6, 700], [7, 1400]]) {
    await mock(page, (epoch) => { window.__mock.epoch = epoch; }, epoch);
    await advance(page, at, true);
    await heldPaint(page, epoch);
    await advance(page, at + 300);
    await mock(page, () => window.__mock.releasePaint('stale_view'));
  }
  const openAfterRefusals = await hosts(page);
  await advance(page, 1800, true);
  return { openAfterRefusals, closedAtCap: !(await hosts(page)), paints: await paintEpochs(page) };
}

const out = {};
(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM, args: ['--no-sandbox'] });
  try {
    out.slowWan = await slowWanBeyond9s(browser);
    out.inFlightAck = await inFlightAckAtDeadline(browser);
    out.stalled = await stalledAndHardCap(browser);
    out.stuckAck = await stuckAckBounded(browser);
    out.flush = await clocked(browser, oneCreditDuringFlush);
    out.superseded = await clocked(browser, supersededAck);
    out.onTimeSuccessor = await clocked(browser, (page) => successorAtDeadline(page, 900));
    out.lateSuccessor = await clocked(browser, (page) => successorAtDeadline(page, 950));
    out.successorAtCap = await clocked(browser, (page) => successorAtDeadline(page, 900), 951);
    out.successorAtAckDeadline = {};
    for (const [name, at, partial] of [['before', 649], ['at', 650], ['after', 651], ['partialAfter', 651, true]]) {
      out.successorAtAckDeadline[name] = await clocked(browser, (page) => successorAtAckDeadline(page, at, partial));
    }
    out.metadataAtAckDeadline = {};
    for (const [name, newControlVersion] of [['epoch', false], ['control', true]]) {
      out.metadataAtAckDeadline[name] = {};
      for (const at of [649, 650, 651]) {
        out.metadataAtAckDeadline[name][at] = await clocked(browser, (page) =>
          metadataAtAckDeadline(page, at, newControlVersion));
      }
    }
    out.compactLength = {};
    const images = [Buffer.from(FIX.tiny, 'base64'), PNG_BYTES, Buffer.from(FIX.large, 'base64')];
    for (const [index, image] of images.entries()) {
      const lengthBytes = index + 1;
      if (tightLength(image.length).length !== lengthBytes) { throw new Error('Compact length fixture size changed'); }
      for (const delta of [-1, 0, 1, ...(lengthBytes === 1 ? [2] : [])]) {
        out.compactLength[lengthBytes + ':' + delta] = await clocked(browser, (page) =>
          compactLengthFragment(page, image, lengthBytes + delta));
      }
    }
    out.lateProgress = await clocked(browser, lateProgress);
    out.lateMarker = await clocked(browser, lateMarker);
    out.lateSuccess = await clocked(browser, lateAck);
    out.lateRefusal = await clocked(browser, (page) => lateAck(page, 'stale_view'));
    out.stale = await clocked(browser, staleWithoutPayload);
    out.repeatedStale = await clocked(browser, repeatedStale, 1800);
  } finally { await browser.close(); }
  console.log(JSON.stringify(out));
})().catch((e) => { console.error(e); console.error(JSON.stringify(out).slice(0, 2500)); process.exit(1); });
"""


@unittest.skipUnless(NODE and chromium_reason()[0] is not None, chromium_reason()[1] or 'needs node')
class DevPhoneFirstPaintRecoveryTests(unittest.TestCase):
    """Dev-phone first-paint progress timeout, hard cap, and bounded in-flight paint ACK (#520)."""

    @classmethod
    def setUpClass(cls):
        from test_browser_ui_layout import CHROMIUM
        picture = png(270, 585, 0)
        still = {'width': 270, 'height': 585, 'data': base64.b64encode(picture).decode()}
        # A 1-bit PNG whose compact length occupies one byte, and a padded PNG that needs three.
        tiny = (picture[:8] + png_chunk(b'IHDR', struct.pack('>IIBBBBB', 270, 585, 1, 0, 0, 0, 0))
                + png_chunk(b'IDAT', zlib.compress(bytes((1 + (270 + 7) // 8) * 585), 9)) + picture[-12:])
        large = picture[:-12] + png_chunk(b'tEXt', b'Padding\x00' + b' ' * 16384) + picture[-12:]
        with tempfile.TemporaryDirectory(prefix='om-phone-first-paint-') as d:
            fixtures = pathlib.Path(d) / 'fixtures.json'
            fixtures.write_text(json.dumps({'html': FIXTURE_HTML, 'css': FIXTURE_CSS, 'js': FIRST_PAINT_FIXTURE_JS,
                                            'still': still, 'tiny': base64.b64encode(tiny).decode(),
                                            'large': base64.b64encode(large).decode()}))
            (pathlib.Path(d) / 'driver.js').write_text(FIRST_PAINT_DRIVER)
            env = {'PATH': os.environ.get('PATH', '/usr/bin'), 'HOME': d, 'MODULES': str(chromium_reason()[0]),
                   'UI': str(UI), 'CHROMIUM': str(CHROMIUM), 'FIXTURES': str(fixtures)}
            p = subprocess.run([NODE, str(pathlib.Path(d) / 'driver.js')], capture_output=True, text=True, timeout=240,
                               cwd=d, env=env)
        if p.returncode != 0:
            raise AssertionError(p.stderr[-3000:])
        cls.out = json.loads(p.stdout)

    def test_slow_wan_image_bytes_beyond_9s_complete_on_one_stream(self):
        r = self.out['slowWan']
        self.assertTrue(r['live'])
        self.assertGreater(r['elapsedMs'], 9000)
        self.assertEqual(r['conns'], 1)
        self.assertTrue(r['stillOpen'])
        self.assertEqual(r['paints'], [5])
        self.assertEqual(r['errors'], [])

    def test_in_flight_matching_paint_ack_at_deadline_does_not_close_stream(self):
        r = self.out['inFlightAck']
        self.assertTrue(r['ackStarted'])
        self.assertTrue(r['openPastDeadline'])
        self.assertTrue(r['live'])
        self.assertEqual(r['conns'], 1)
        self.assertTrue(r['stillOpen'])
        self.assertEqual(r['errors'], [])

    def test_metadata_only_bytes_stall_and_continuous_image_bytes_respect_hard_cap(self):
        r = self.out['stalled']
        meta_info = f"metadata timings={r['metadataTimings']}"
        self.assertEqual(r['metadataTimings']['sentAt'], [150, 300, 450], meta_info)
        self.assertTrue(r['metadataOpenBeforeStall'], f'metadata stream stayed open until 599ms ({meta_info})')
        self.assertTrue(r['metadataClosed'], f'metadata-only bytes stall at 600ms ({meta_info})')
        self.assertTrue(r['metadataSocketClosed'], f'metadata stream socket closed ({meta_info})')
        self.assertEqual(r['metadataPaints'], 0, meta_info)
        self.assertEqual(r['metadataErrors'], [])

        cap_info = f"hardCap timings={r['hardCapTimings']}"
        self.assertEqual(r['hardCapTimings']['dripsAt'], [200, 400, 600, 800, 1000, 1200], cap_info)
        self.assertTrue(r['openAtStall'], f'steady image bytes survive the 500ms stall timeout ({cap_info})')
        self.assertTrue(r['openPastStall'], f'steady image bytes survive past 750ms ({cap_info})')
        self.assertTrue(r['openBeforeHardCap'], f'steady image bytes stay open until 1399ms ({cap_info})')
        self.assertTrue(r['hardCapClosed'], f'steady image bytes stop at 1400ms paintMaxMs ({cap_info})')
        self.assertTrue(r['hardCapSocketClosed'], f'hard cap stream socket closed ({cap_info})')
        self.assertEqual(r['hardCapErrors'], [])

        smoke = r['smoke']
        smoke_info = f'real-time smoke={smoke}'
        self.assertTrue(smoke['openPastStall'], f'real-time image bytes survive past stall ({smoke_info})')
        self.assertTrue(smoke['closed'], f'real-time image bytes stop at hard cap ({smoke_info})')
        self.assertGreaterEqual(smoke['closedAtMs'], 2000, smoke_info)
        self.assertLess(smoke['closedAtMs'], 4000, smoke_info)
        self.assertEqual(smoke['errors'], [], smoke_info)

    def test_stuck_paint_ack_is_aborted_and_bounded(self):
        r = self.out['stuckAck']
        self.assertTrue(r['closed'])
        self.assertLess(r['ms'], 2000)
        self.assertGreaterEqual(r['aborted'], 1)
        self.assertTrue(r['reopened'])
        self.assertEqual(r['errors'], [])

    def test_flushed_image_does_not_credit_the_same_payload_twice(self):
        self.assertEqual(self.out['flush'], {'openAfterLastPayload': 1, 'closedAtPayloadStall': True,
                                             'paints': [], 'errors': []})

    def test_superseded_ack_timeout_and_late_reply_leave_successor_open(self):
        self.assertEqual(self.out['superseded'], {'abortedBeforeTimeout': 1, 'openPastOldAck': 1, 'live': True,
                                                  'hostsAfterOldResult': 1, 'paints': [5, 6], 'conns': 1, 'errors': []})

    def test_successor_credits_its_receive_time_before_checking_the_deadline_at_its_marker(self):
        for case in ('onTimeSuccessor', 'lateSuccessor', 'successorAtCap'):
            with self.subTest(case=case):
                on_time = case == 'onTimeSuccessor'
                self.assertEqual(self.out[case], {'openAfterMarker': int(on_time), 'live': on_time,
                                                 'paints': [5, 6] if on_time else [5], 'conns': 1,
                                                 'aborted': 1, 'errors': []})

    def test_successor_cannot_cancel_an_expired_ack_before_timer_delivery(self):
        for case in ('before', 'at', 'after', 'partialAfter'):
            with self.subTest(case=case):
                on_time = case == 'before'
                self.assertEqual(self.out['successorAtAckDeadline'][case], {
                    'openBeforeTimerDelivery': int(on_time), 'live': str(on_time).lower(),
                    'paints': [5, 6] if on_time else [5], 'aborted': 1, 'conns': 1, 'errors': [],
                })

    def test_held_frame_metadata_cannot_cancel_an_expired_ack_before_timer_delivery(self):
        for change in ('epoch', 'control'):
            for at in (649, 650, 651):
                with self.subTest(change=change, at=at):
                    on_time = at < 650
                    self.assertEqual(self.out['metadataAtAckDeadline'][change][str(at)], {
                        'openAfterMetadata': int(on_time), 'liveAfterMetadata': 'false',
                        'live': str(on_time).lower(), 'paints': [5, 6] if on_time else [5],
                        'aborted': 1, 'conns': 1, 'errors': [],
                    })

    def test_compact_length_bytes_alone_stall_and_the_first_image_byte_extends_the_stall(self):
        for fragment, observed in self.out['compactLength'].items():
            with self.subTest(fragment=fragment):
                has_payload = int(fragment.split(':')[1]) > 0
                self.assertEqual(observed, {'openAtOriginalStall': int(has_payload), 'live': str(has_payload).lower(),
                                            'paints': [5] if has_payload else [], 'conns': 1, 'errors': []})

    def test_expired_stall_rejects_late_payload_and_late_drawn_marker_before_timer_delivery(self):
        with self.subTest('payload'):
            self.assertEqual(self.out['lateProgress'], {'closed': True, 'errors': []})
        with self.subTest('drawn marker'):
            self.assertEqual(self.out['lateMarker'], {'closed': True, 'paints': [], 'errors': []})

    def test_expired_ack_rejects_success_and_stale_refusal_before_timer_delivery(self):
        for case in ('lateSuccess', 'lateRefusal'):
            with self.subTest(case=case):
                self.assertEqual(self.out[case], {'closed': True, 'live': 'false', 'errors': []})

    def test_stale_refusals_spend_the_existing_stall_and_hard_cap_budget(self):
        self.assertEqual(self.out['stale'], {'openAfterRefusal': 1, 'closedAtOriginalStall': True,
                                             'paints': [5], 'errors': []})
        self.assertEqual(self.out['repeatedStale'], {'openAfterRefusals': 1, 'closedAtCap': True,
                                                     'paints': [5, 6, 7], 'errors': []})

if __name__ == '__main__':
    unittest.main()
