import { readFileSync } from 'node:fs';

// Reuse the carried checker without changing its pinned bytes.
const source = readFileSync(new URL('./align-check.mjs', import.meta.url), 'utf8');
const sweepMarker = 'const SWEEP = ';
const sweepStart = source.indexOf(sweepMarker);
const sweepEnd = source.indexOf('\n};', sweepStart) + 2;
const boxesStart = source.indexOf('async function readBoxes(');
const boxesEnd = source.indexOf('\nexport async function alignmentCheck', boxesStart);
const sweep = Function('return (' + source.slice(sweepStart + sweepMarker.length, sweepEnd) + ')')();
const readBoxes = Function('return (' + source.slice(boxesStart, boxesEnd).trim() + ')')();

export async function checkPageAlignment(page, { tol = 0.5, forcePseudo = [] } = {}) {
  const original = await page.evaluate(() => {
    const { documentElement, body } = document;
    const attrs = { id: documentElement.getAttribute('id'), frame: body.getAttribute('data-frame') };
    documentElement.id = 'app';
    body.dataset.frame = location.pathname;
    return attrs;
  });
  const cdp = await page.context().newCDPSession(page);
  const forcedNodeIds = [];
  try {
    await cdp.send('DOM.enable');
    await cdp.send('CSS.enable');
    const { root } = await cdp.send('DOM.getDocument', { depth: 0 });
    for (const entry of forcePseudo) {
      if (!entry?.selector || !Array.isArray(entry.states) || !entry.states.length) continue;
      const { nodeIds } = await cdp.send('DOM.querySelectorAll', { nodeId: root.nodeId, selector: entry.selector });
      for (const nodeId of nodeIds || []) {
        await cdp.send('CSS.forcePseudoState', { nodeId, forcedPseudoClasses: entry.states });
        forcedNodeIds.push(nodeId);
      }
    }
    const tags = await page.evaluate(sweep, { mode: 'tag' });
    const geometry = await readBoxes(cdp, root, tags);
    const report = await page.evaluate(sweep, { ...geometry, tol });
    const faults = [...report.faults, ...report.model.map(fault => 'model: ' + fault)];
    const expectedMarks = tags.filter(tag => !tag.f).length;
    if (geometry.pseudo.length < expectedMarks * 0.75) {
      faults.push(`only ${geometry.pseudo.length} of ${expectedMarks} generated marks could be measured`);
    }
    if (!report.rows.length) faults.push('no controls measured on the live page');
    return {
      controls: report.rows.length,
      rows: report.rows.map(r => ({ name: r.name, state: r.state, cls: r.cls, pointer: r.pointer })),
      forcedCount: forcedNodeIds.length,
      faults,
    };
  } finally {
    for (const nodeId of forcedNodeIds) {
      try {
        await cdp.send('CSS.forcePseudoState', { nodeId, forcedPseudoClasses: [] });
      } catch {
        // Node may have detached before cleanup.
      }
    }
    await cdp.detach();
    await page.evaluate(({ id, frame }) => {
      const { documentElement, body } = document;
      if (id === null) documentElement.removeAttribute('id');
      else documentElement.id = id;
      if (frame === null) body.removeAttribute('data-frame');
      else body.dataset.frame = frame;
      for (const control of body.querySelectorAll('[data-c25], [data-c25f]')) {
        control.removeAttribute('data-c25');
        control.removeAttribute('data-c25f');
      }
    }, original);
  }
}
