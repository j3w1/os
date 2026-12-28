import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';

const base = new URL('../../kit/browser/ui/static/', import.meta.url);
const page = content => {
  globalThis.document = {
    body: { textContent: '' },
    getElementById: () => ({}),
    querySelector: s => s === 'meta[name="om-deployment"]' && content != null ? { content } : null,
    addEventListener() {},
  };
};

const fault = /time zone/i;
await assert.rejects(import(new URL('common.js?no-document', base)), fault);
for (const [i, content] of [null, '{', '{}', '{"timeZone":""}', '{"timeZone":false}',
  '{"timeZone":"Mars/Olympus"}', '{"timeZone":"+08:00"}'].entries()) {
  page(content);
  await assert.rejects(import(new URL('common.js?bad=' + i, base)), fault);
  assert.match(document.body.textContent, fault);
}

page('{"timeZone":"Asia/Shanghai"}');
const cn = await import(new URL('common.js?shanghai', base));
const now = Date.parse('2026-12-03T11:02:00Z');
assert.equal(cn.chinaClock(now), '19:02');
assert.equal(cn.chinaDay(now), '2026-12-03');
assert.equal(cn.chinaWeekday(now), 'Thu');
assert.equal(cn.chinaDate(now), 'Dec 3');
assert.equal(cn.fmtYear.format(now), '2026');
assert.equal(cn.dayStart(now), Date.parse('2026-12-02T16:00:00Z'));
assert.equal(cn.calendarTime('2026-12-03', 8), Date.parse('2026-12-03T00:00:00Z'));
for (const [stamp, expected] of [
  ['2026-12-02T16:00:00Z', '00:00'], ['2026-12-02T15:59:00Z', 'Wed 23:59'],
  ['2026-11-26T16:00:00Z', 'Fri 00:00'], ['2026-11-26T15:59:00Z', 'Nov 26'],
  ['2026-12-03T16:00:00Z', 'Dec 4'], ['2027-01-01T00:00:00Z', 'Jan 1, 2027'],
]) assert.equal(cn.chinaWhen(Date.parse(stamp), now, { year: true }), expected);
assert.equal(cn.chinaWhen(Date.parse('2025-11-03'), now), 'Nov 3');
assert.equal(cn.chinaWhen(NaN, now), '');

page('{"timeZone":"Europe/Berlin"}');
const de = await import(new URL('common.js', base));
const work = await import(new URL('om-work-read.js', base));
const { buildDashboardModel } = await import(new URL('om-dashboard.js', base));
for (const [date, start, morning, hours, label] of [
  ['2026-03-29', '2026-03-28T23:00Z', '2026-03-29T06:00Z', 23, 'Mar 29'],
  ['2026-10-25', '2026-10-24T22:00Z', '2026-10-25T07:00Z', 25, 'Oct 25'],
]) {
  const midnight = Date.parse(start);
  const end = midnight + hours * 3600000;
  const noon = de.calendarTime(date);
  assert.equal(de.chinaDate(noon), label);
  assert.equal(de.chinaClock(noon), '12:00');
  assert.equal(de.chinaDay(midnight), date);
  assert.equal(de.chinaClock(midnight), '00:00');
  assert.equal(de.dayStart(noon), midnight);
  assert.equal(de.dayStart(end), end);
  assert.equal(de.dayStart(noon, 1), end);
  assert.equal(de.calendarTime(date, 8), Date.parse(morning));
  assert.equal(de.dayElapsed(Date.parse(morning)), (hours - 16) / hours);
  assert.equal(de.dayDelta(end, midnight), 1);
  assert.equal(de.chinaWhen(end - 1, end), 'Sun 23:59');
  assert.equal(work.chinaWhen(end - 1, midnight), '23:59');
  assert.equal(work.chinaWhen(end, midnight), de.chinaDate(end));
  const model = buildDashboardModel({ board: { work: [], agents: [], build: [] } }, null, noon);
  assert.equal(model.timeline.ticks[0].label, '08:00');
  assert.equal(model.shipped.days.at(-1).key, date);
}
assert.equal(de.chinaClock(Date.parse('2026-03-29T01:00Z')), '03:00');
assert.equal(de.chinaClock(Date.parse('2026-10-25T01:00Z')), '02:00');

globalThis.window = { CEUI: { PLACES: [], useSink() {} } };
await import(new URL('om-site.js', base));
await window.CESite.timeReady;
assert.equal(window.CESite.barArgs({ working: 1, at: now }).status, 'updated 12:02');

// Classic om-site.js handles rejected common.js import cleanly both before and after DOMContentLoaded,
// with zero unhandled rejections, skipping boot and preserving the visible configuration fault.
for (const readyState of ['loading', 'complete']) {
  const probe = `
    import assert from 'node:assert/strict';
    let onReady = null;
    let bootQueries = 0;
    let bodyText = '';
    let markFault;
    const faultShown = new Promise(r => { markFault = r; });
    globalThis.document = {
      readyState: ${JSON.stringify(readyState)},
      body: {
        get textContent() { return bodyText; },
        set textContent(v) { bodyText = String(v); if (/time zone/i.test(bodyText)) markFault(); },
      },
      getElementById: () => ({}),
      querySelector: s => {
        if (s === '[data-page-root]') { bootQueries += 1; return null; }
        return null;
      },
      addEventListener(ev, fn) { if (ev === 'DOMContentLoaded') onReady = fn; },
    };
    globalThis.window = { CEUI: { PLACES: [], useSink() {} } };
    await import(${JSON.stringify(new URL('om-site.js', base).href)});
    // Wait for pageZone() to write the visible fault and yield a full event-loop turn BEFORE
    // touching timeReady, so --unhandled-rejections=throw catches a missing early .catch().
    await faultShown;
    await new Promise(r => setImmediate(r));
    const beforeReadyQueries = bootQueries;
    if (${JSON.stringify(readyState)} === 'loading') {
      assert.equal(typeof onReady, 'function');
      await onReady();
      await new Promise(r => setImmediate(r));
      assert.equal(bootQueries, beforeReadyQueries);
    } else {
      assert.equal(bootQueries, 0);
    }
    await assert.rejects(window.CESite.timeReady, /time zone/i);
    assert.match(document.body.textContent, /time zone/i);
  `;
  execFileSync(process.execPath, ['--unhandled-rejections=throw', '--input-type=module', '-e', probe], { stdio: 'pipe' });
}
