"""Browser history on the real private UI server, with mocked controllers and no live network."""
import support  # noqa: F401  (kit/lib on the path)
import asyncio
from contextlib import AsyncExitStack
import json
import os
import pathlib
import socket
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import idle_clock
from test_browser_ui import FakeFacade, LOGIN, ORIGIN, OWNER_NODE, PEER, SETTINGS
from test_browser_ui_layout import CHROMIUM, LAYOUT_FIXTURES, chromium_reason

import om_browser_instances as instances
from om_browser_ctl.control import Refused
from om_browser_ctl.phone_view import PhoneView
from om_browser_ui import server, settings as ui_settings
import om_evidence


REAL_EVIDENCE_HOME = om_evidence.HOME

TRANSPORT_HELPER = r"""
const _http = require('node:http');
const _net = require('node:net');

function createSocketTransport({ listeners, proxyHeaders = null, login = null, peer = null, getBeforeServe }) {
    return async function serveFromSocket(route) {
        const req = route.request();
        const url = new URL(req.url());
        const before = getBeforeServe?.();
        const settleRoute = async fn => {
            try { return await fn(); }
            catch (err) {
                if (/Target.*closed|Route is already handled/i.test(String(err))) return;
                throw err;
            }
        };
        if (before) {
            const action = await before(url, req);
            if (action === 'abort') return settleRoute(() => route.abort('failed'));
            if (action && typeof action === 'object' && 'status' in action) return settleRoute(() => route.fulfill(action));
        }
        // this proxy answers a request only once its response ends: the Agent Map's live stream never ends, so it gets no
        // content here (an EventSource does not reconnect after 204), never a request held open forever
        if (url.pathname === '/api/om/comms/stream') return route.fulfill({ status: 204, body: '' });
        const socketPath = listeners[url.origin];
        if (!socketPath) throw Error('Unexpected origin ' + url.origin + ' for ' + url.href);
        const headers = { ...await req.allHeaders(), host: url.host };
        delete headers['accept-encoding'];
        if (proxyHeaders) {
            for (const k of Object.keys(headers)) {
                if (k.startsWith('tailscale-') || k.startsWith('x-forwarded-')) delete headers[k];
            }
        } else {
            headers['tailscale-user-login'] = login;
            headers['x-forwarded-for'] = peer;
        }
        const data = req.postDataBuffer();
        if (data) headers['content-length'] = String(data.length);
        const answer = await new Promise((resolve, reject) => {
            const opts = { method: req.method(), path: url.pathname + url.search, headers };
            if (proxyHeaders) {
                const proxyBuf = Buffer.from(proxyHeaders[url.origin], 'hex');
                const agent = new _http.Agent({ keepAlive: false });
                agent.createConnection = () => {
                    const sock = _net.createConnection(socketPath);
                    sock.write(proxyBuf);
                    return sock;
                };
                opts.agent = agent;
            } else {
                opts.socketPath = socketPath;
            }
            const forwarded = _http.request(opts, response => {
                const chunks = [];
                response.on('data', chunk => chunks.push(chunk));
                response.on('end', () => resolve({
                    status: response.statusCode, headers: response.headers, body: Buffer.concat(chunks),
                }));
                response.on('error', reject);
            });
            forwarded.on('error', reject);
            forwarded.end(data || undefined);
        });
        if (answer.status === 303) {
            // Playwright skips route handlers for the next URL of a fulfilled HTTP redirect.
            // Replace the entry here so the destination also goes through the fixture socket.
            const destination = JSON.stringify(answer.headers.location);
            await route.fulfill({ contentType: 'text/html', body: '<script>const url = new URL(' + destination + ', location.href); '
                + 'if (!url.hash) url.hash = location.hash; location.replace(url)</script>' });
            return;
        }
        if (req.isNavigationRequest() && answer.status >= 400) {
            throw Error('Navigation returned ' + answer.status + ' for ' + url.href);
        }
        await settleRoute(() => route.fulfill(answer));
    };
}
"""


DRIVER = r"""
const assert = require('node:assert/strict');
const [executablePath, listeners, login, peer, inPage, crawl, reloadScope] = JSON.parse(process.argv[2]);
const main = 'https://dev.example.com';

// The phone sends one full raw rectangle followed by the DesktopName paint marker.
function phoneStream(socket) {
    let phase = 0;
    let painted = false;
    socket.send(Buffer.from('RFB 003.008\n'));
    socket.onMessage(raw => {
        if (phase++ === 0) { socket.send(Buffer.from([1, 1])); return; }
        if (phase === 2) { socket.send(Buffer.alloc(4)); return; }
        if (phase === 3) {
            const init = Buffer.alloc(24);
            init.writeUInt16BE(320, 0); init.writeUInt16BE(180, 2);
            init.set([32, 24, 0, 1, 0, 255, 0, 255, 0, 255, 16, 8, 0], 4);
            socket.send(init);
            return;
        }
        if (painted || Buffer.from(raw)[0] !== 3) return;
        painted = true;
        const picture = Buffer.alloc(16 + 320 * 180 * 4);
        picture[3] = 2;
        picture.writeUInt16BE(320, 8); picture.writeUInt16BE(180, 10);
        const label = Buffer.from('phone:' + 'a'.repeat(16) + ':1');
        const marker = Buffer.alloc(16);
        marker.writeInt32BE(-307, 8); marker.writeUInt32BE(label.length, 12);
        socket.send(Buffer.concat([picture, marker, label]));
    });
}

let beforeServe = null;
const serveFromSocket = createSocketTransport({ listeners, login, peer, getBeforeServe: () => beforeServe });

(async () => {
    const browser = await chromium.launch({ executablePath, headless: true,
        args: ['--host-resolver-rules=MAP * ~NOTFOUND'] });
    try {
        const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
        await context.route('**/*', serveFromSocket);
        const connections = [];
        await sockets(context, undefined, [], undefined, socket => {
            const url = new URL(socket.url());
            if (!['/ws/vnc', '/ws/phone'].includes(url.pathname)) return;
            const connection = { url, closed: false };
            socket.onClose(() => { connection.closed = true; });
            connections.push(connection);
            if (url.pathname === '/ws/phone') phoneStream(socket);
        });
        await context.addInitScript(() => {
            window.fixtureDocument = Math.random();
        });
        const page = await context.newPage();
        page.setDefaultTimeout(4000);
        page.setDefaultNavigationTimeout(8000);
        const errors = [];
        const consoleErrors = [];
        page.on('pageerror', error => {
            if (error?.name === 'InvalidStateError' && !error?.stack
                && error?.message === 'Transition was aborted because of invalid state. ViewTransition opt-in disabled') return;
            errors.push(error.stack || error.message || String(error));
        });
        page.on('console', message => {
            if (message.type() === 'error') consoleErrors.push(message.text());
        });
        const at = subpath => page.waitForURL(main + subpath);
        const opens = async (subpath, target) => {
            await at(subpath);
            try {
                await target?.waitFor({ state: 'attached' });
            } catch (error) {
                const frames = await Promise.all(page.frames().map(async frame => [
                    frame.url(), await frame.locator('body').innerText({ timeout: 500 }).catch(() => ''),
                ]));
                throw Error(JSON.stringify({ subpath, target: String(target), frames, errors, consoleErrors }),
                    { cause: error });
            }
        };
        const reload = async (subpath, target) => { await at(subpath); await page.reload(); await opens(subpath, target); };
        const back = async (subpath, target) => { await page.goBack(); await opens(subpath, target); };
        const forward = async (subpath, target) => { await page.goForward(); await opens(subpath, target); };
        const switcher = root => root.locator('#instance-switcher, .utb-nav');
        const part = (root, name) => switcher(root).getByText(name, { exact: true });
        const activeWork = () => page.locator('[data-om-mount="agents-page"]');
        const activePhone = name => page.locator('#phone-view .phone-chip:has(+ .phone-picker-menu [data-phone-option="' + name + '"][aria-pressed="true"])');
        const openPhoneMenu = async () => {
            if (!await page.locator('.phone-picker-menu').isVisible())
                await page.getByRole('button', {name: /^Phone: .*Change phone or open an app$/}).click();
        };
        const phoneFrame = (name, selectingRoute = false) => page.waitForResponse(response => {
            if (!response.url().endsWith('/api/phone') || response.status() !== 200) return false;
            const body = response.request().postDataJSON();
            return body.action === 'frame' && body.phone === name
                && (selectingRoute ? body.select_route === true : body.package === undefined);
        });
        const enter = (path, root = page) => root.evaluate(target => {
            const link = document.body.appendChild(document.createElement('a'));
            link.href = target;
            link.click();
            link.remove();
        }, path);

        if (crawl) {
            await page.goto(main + '/');
            const documents = [];
            const phoneReads = [];
            page.on('request', request => { if (request.isNavigationRequest()) documents.push(request.url()); });
            page.on('request', request => {
                const url = new URL(request.url());
                if (url.origin === main && /^\/phone(?:\/|$)/.test(url.pathname)) {
                    phoneReads.push([request.url(), request.resourceType()]);
                }
            });
            const witness = async () => ({
                top: await page.evaluate(() => window.fixtureDocument),
                requestIndex: documents.length, phoneIndex: phoneReads.length,
            });
            const nativeDocument = async (target, prior) => {
                await page.waitForFunction(marker => window.fixtureDocument !== marker, prior.top);
                const requests = documents.slice(prior.requestIndex);
                const expected = main + target.split('#')[0];
                assert.ok(requests.includes(expected), `no document request for ${target}: ${requests.join(', ')}`);
                if (target === '/phone' || target.startsWith('/phone/')) {
                    await page.locator('#phone-view [data-phone]').first().waitFor();
                    assert.deepEqual(phoneReads.slice(prior.phoneIndex), [[expected, 'document']]);
                    assert.equal(await page.locator('iframe').count(), 0);
                }
            };
            const areas = [
                ['/agents', '[data-om-mount="agents-page"]'],
                ['/phone', '#phone-view [data-phone]'],
            ];
            const isInternal = (href) => {
                const url = new URL(href);
                if (url.origin === main) return /^\/(?:agents(?:\/|$)|phone(?:\/|$))/.test(url.pathname);
            };
            const readyAt = async (subpath, root, ready) => {
                const selectors = Array.isArray(ready) ? ready : [ready];
                for (const selector of selectors) await opens(subpath, root.locator(selector).first());
            };
            for (const [path, ready] of areas) {
                const root = page;
                await enter(path);
                await readyAt(path, root, ready);
                const inventory = await root.locator('a[href]').evaluateAll(links => links
                    .filter(link => link.checkVisibility() && !link.classList.contains('skip-link')
                        && !link.hasAttribute('data-page-skip')
                        && ['', '_self', '_top'].includes(link.target) && !link.hasAttribute('download'))
                    .map(link => [link.getAttribute('href'), link.href]));
                const links = inventory.filter(([, href]) => isInternal(href));
                assert.ok(links.length > 0, 'fixture links on ' + path);
                const occurrences = new Map();
                for (const [raw, href] of links) {
                    await enter(path);
                    await readyAt(path, root, ready);
                    const index = occurrences.get(raw) ?? 0;
                    occurrences.set(raw, index + 1);
                    const link = root.locator('a[href=' + JSON.stringify(raw) + ']:visible').nth(index);
                    const url = new URL(href);
                    let target = url.pathname + url.search + url.hash;
                    const prior = await witness();
                    await link.click();
                    await at(target);
                    await nativeDocument(target, prior);
                }
                console.log('Crawled', path, links.length, 'app links');
            }
            // Same-document fragment jumps and the Phone picker outside the anchor inventory.
            await enter('/phone');
            await opens('/phone', activePhone('dev phone'));
            await page.evaluate(() => {
                const target = document.createElement('p');
                target.id = 'fixture-jump';
                target.tabIndex = -1;
                document.body.append(target);
                const link = document.createElement('a');
                link.href = '/phone#fixture-jump';
                link.target = '_top';
                document.body.append(link);
                link.click();
                link.remove();
            });
            await at('/phone#fixture-jump');
            await page.waitForFunction(() => document.activeElement?.id === 'fixture-jump');
            await page.goto(main + '/agents');
            await opens('/agents', activeWork());
            const prior = await witness();
            await part(page, 'Phone').click();
            await opens('/phone', activePhone('dev phone'));
            await nativeDocument('/phone', prior);
            const phoneDocument = await page.evaluate(() => window.fixtureDocument);
            await openPhoneMenu();
            await page.locator('.phone-picker [data-phone-option="phone"]').click();
            await opens('/phone/device', activePhone('phone'));
            assert.equal(await page.evaluate(() => window.fixtureDocument), phoneDocument);
            await back('/phone', activePhone('dev phone'));
            await forward('/phone/device', activePhone('phone'));
            assert.equal(await page.evaluate(() => window.fixtureDocument), phoneDocument);

            // These links retain browser-native behavior even when the destination is an app path.
            const append = attrs => page.evaluate(attributes => {
                const link = document.querySelector('.utb-nav').appendChild(document.createElement('a'));
                for (const [key, value] of Object.entries(attributes)) link.setAttribute(key, value);
                link.textContent = 'Fixture link';
            }, attrs);
            await append({ href: '/', target: '_blank' });
            const [popup] = await Promise.all([page.waitForEvent('popup'), page.getByText('Fixture link', { exact: true }).click()]);
            await popup.waitForURL(main + '/');
            await popup.close();
            await page.getByText('Fixture link', { exact: true }).evaluate(link => link.remove());
            await append({ href: '/', download: 'fixture.html' });
            const [download] = await Promise.all([page.waitForEvent('download'), page.getByText('Fixture link', { exact: true }).click()]);
            assert.equal(download.suggestedFilename(), 'fixture.html');
            assert.equal(await page.evaluate(() => window.fixtureDocument), phoneDocument);
            await page.getByText('Fixture link', { exact: true }).evaluate(link => link.remove());
            const outside = 'https://outside.test/fixture';
            await page.route(outside, route => route.fulfill({ contentType: 'text/html', body: '<p>External fixture</p>' }));
            await append({ href: outside });
            await page.getByText('Fixture link', { exact: true }).click();
            await page.waitForURL(outside);
            assert.notEqual(await page.evaluate(() => window.fixtureDocument), phoneDocument, 'an external link still navigates natively');

            // Migrated template pages (/browser, /files, /passwords) navigate as real full documents from legacy pages.
            await page.goto(main + '/phone');
            await activePhone('dev phone').waitFor();
            const legacyMarker = await page.evaluate(() => window.fixtureDocument);
            await part(page, 'Browser').click();
            await opens('/browser', page.locator('#screen canvas'));
            const browserMarker = await page.evaluate(() => window.fixtureDocument);
            assert.notEqual(browserMarker, legacyMarker, 'migrated /browser performs a real full document navigation');
            await page.goto(main + '/files');
            await opens('/files', page.locator('#files-drop'));
            assert.notEqual(await page.evaluate(() => window.fixtureDocument), browserMarker, '/files is its own template document');
            await page.goto(main + '/passwords');
            await opens('/passwords', page.locator('#waits'));
            await part(page, 'Work').click();
            await opens('/', page.locator('[data-om-mount="dashboard"]'));
            assert.deepEqual(errors, []);
            return;
        }

        if (inPage) {
            await page.goto(main + '/phone');
            console.log('In-page fixture: Phone and Work');
            await activePhone('dev phone').waitFor();
            let marker = await page.evaluate(() => window.fixtureDocument);
            const hintFor = root => root.locator('.live-control-hint');
            const tapForHint = async (screen, hint) => {
                await screen.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
                const box = await screen.boundingBox();
                const x = Math.round(box.x + box.width / 2), y = Math.round(box.y + box.height / 2);
                await page.mouse.click(x, y);
                await hint.waitFor().catch(async error => {
                    const sample = await screen.evaluate(node => {
                        const { x, y, width, height } = node.getBoundingClientRect();
                        const target = document.elementFromPoint(x + width / 2, y + height / 2);
                        const overlay = document.getElementById('takeover-overlay');
                        return { path: location.pathname, target: target?.outerHTML.slice(0, 140),
                            overlay: !overlay ? 'absent' : overlay.hidden ? 'hidden' : 'visible' };
                    });
                    throw Error(JSON.stringify(sample), { cause: error });
                });
                assert.equal(await hint.count(), 1);
                assert.equal(await hint.innerText(), 'Agents have control');
                const actual = await hint.boundingBox();
                assert.ok(Math.abs(actual.x + actual.width / 2 - x) <= 2, 'hint uses the tap x-coordinate');
                assert.ok(Math.abs(actual.y + actual.height / 2 - y) <= 2, 'hint uses the tap y-coordinate');
                assert.equal(await hint.evaluate(node => {
                    const { x, y, width, height } = node.getBoundingClientRect();
                    node.style.pointerEvents = 'auto';
                    const front = node.contains(document.elementFromPoint(x + width / 2, y + height / 2));
                    node.style.removeProperty('pointer-events');
                    return front;
                }), true, 'the hint paints in front of any takeover prompt');
            };
            await openPhoneMenu();
            // The canvas appears before the controller acknowledges its first painted frame.
            const painted = page.waitForResponse(response => {
                if (!response.url().endsWith('/api/phone') || response.status() !== 200) return false;
                const body = response.request().postDataJSON();
                return body.action === 'paint' && body.phone === 'phone' && body.epoch === 1;
            });
            await page.locator('.phone-picker [data-phone-option="phone"]').click();
            await opens('/phone/device', activePhone('phone'));
            await (await painted).finished();
            await page.locator('.phone-stream canvas').waitFor();
            const phoneHint = hintFor(page);
            assert.equal(await phoneHint.isHidden(), true);
            await tapForHint(page.locator('.phone-stream canvas'), phoneHint);
            const phoneSocket = connections.findLast(item => item.url.pathname === '/ws/phone');
            assert.ok(phoneSocket);
            const phoneMarker = marker;
            await part(page, 'Browser').click();
            await opens('/browser', page.locator('#screen canvas'));
            await page.waitForFunction(() => !document.querySelector('#phone-view'));
            await back('/phone/device', activePhone('phone'));
            await page.locator('.phone-stream canvas').waitFor();
            assert.equal(await phoneHint.isHidden(), true, 'leaving Phone dismisses its hint');
            await enter('/agents');
            await opens('/agents', activeWork('agents'));
            marker = await page.evaluate(() => window.fixtureDocument);
            assert.notEqual(marker, phoneMarker, 'the Phone view never shares the Workboard document');
            assert.equal(await page.locator('#phone-view').count(), 0);

            await part(page, 'Phone').click();
            await opens('/phone', activePhone('dev phone'));
            assert.notEqual(await page.evaluate(() => window.fixtureDocument), marker);
            const phoneDoc = await page.evaluate(() => window.fixtureDocument);
            await part(page, 'Browser').click();
            await opens('/browser', page.locator('#screen canvas'));
            assert.notEqual(await page.evaluate(() => window.fixtureDocument), phoneDoc,
                'clicking Browser from Phone performs a real full document navigation');
            assert.deepEqual(errors, []);

            console.log('In-page fixture: /browser#om-reauth and modern Workboard hash preservation');
            {
                const migContext = await browser.newContext();
                await migContext.route('**/*', serveFromSocket);
                await sockets(migContext);
                const mig = await migContext.newPage();
                mig.setDefaultTimeout(4000);
                // Direct /browser#om-reauth strips the one-shot fragment and preserves query.
                await mig.goto(main + '/browser#om-reauth');
                await mig.waitForURL(main + '/browser');
                await mig.locator('#screen canvas').waitFor();
                await mig.goto(main + '/browser?check=1#om-reauth');
                await mig.waitForURL(main + '/browser?check=1');
                await mig.locator('#screen canvas').waitFor();
                // Modern paths and non-exact hashes stay undisturbed on renovation Workboard pages.
                await mig.goto(main + '/agents#waits');
                await mig.locator('[data-om-mount="agents-page"]').waitFor();
                assert.equal(mig.url(), main + '/agents#waits');
                await mig.goto(main + '/releases#om-reauth');
                await mig.locator('[data-om-mount="releases-page"]').waitFor();
                assert.equal(mig.url(), main + '/releases#om-reauth');
                await migContext.close();
            }
            return;
        }

        if (!reloadScope || reloadScope === 'work-phone') {
            await page.goto(main + '/agents');
            await reload('/agents', page.locator('[data-om-mount="agents-page"]'));
            await part(page, 'Phone').click();
            await opens('/phone', activePhone('dev phone'));
            const fold = phoneFrame('phone');
            await openPhoneMenu();
            await page.locator('.phone-picker [data-phone-option="phone"]').click();
            await opens('/phone/device', activePhone('phone'));
            await fold;
            const reloaded = phoneFrame('phone');
            await reload('/phone/device', activePhone('phone'));
            await reloaded;
            await back('/phone', activePhone('dev phone'));
            await forward('/phone/device', activePhone('phone'));
            await back('/phone', activePhone('dev phone'));

            await page.goto(main + '/agents');
            await opens('/agents', page.locator('[data-om-mount="agents-page"]'));
            await part(page, 'Browser').click();
            await opens('/browser', page.locator('#screen-wrap'));
            await back('/agents', page.locator('[data-om-mount="agents-page"]'));
            await page.goto(main + '/browser#phone');
            await opens('/browser#phone', page.locator('#screen-wrap'));
            assert.equal(await page.locator('#phone-view').count(), 0);
            await page.goto(main + '/phone/dev-phone');
            await opens('/phone/dev-phone', activePhone('dev phone'));
            await openPhoneMenu();
            await page.getByRole('textbox', { name: 'Android app package' }).fill('example.fixture');
            const appFrame = phoneFrame('phone', true);
            await page.getByRole('button', { name: 'Open', exact: true }).click();
            await opens('/phone/device', activePhone('phone'));
            await appFrame;
            const watchFrame = phoneFrame('phone');
            await reload('/phone/device', activePhone('phone'));
            await watchFrame;
            await back('/phone/dev-phone', activePhone('dev phone'));
            await page.clock.install();
            await page.goto(main + '/phone');
            await opens('/phone', activePhone('dev phone'));
            await openPhoneMenu();
            await page.getByRole('textbox', { name: 'Android app package' }).fill('example.stale');
            const recovered = page.waitForResponse(response => {
                if (!response.url().endsWith('/api/phone') || response.status() !== 200) return false;
                const body = response.request().postDataJSON();
                return body.action === 'frame' && body.package === 'example.stale' && body.route_version === 2;
            });
            await page.getByRole('button', { name: 'Open', exact: true }).click();
            await page.getByText('The fixture app route changed. (stale_route)', { exact: true }).waitFor();
            await page.clock.fastForward(15_000);
            const recoveredFrame = (await recovered).request().postDataJSON();
            assert.equal(recoveredFrame.phone, 'dev phone');
            assert.equal(recoveredFrame.select_route, undefined);
            assert.equal(page.url(), main + '/phone/dev-phone', 'stale route recovery should update the shown device URL');
            await activePhone('dev phone').waitFor();
            const recoveredWatch = phoneFrame('dev phone');
            await reload('/phone/dev-phone', activePhone('dev phone'));
            await recoveredWatch;
            await back('/phone', activePhone('dev phone'));
            await forward('/phone/dev-phone', activePhone('dev phone'));
        }

        assert.deepEqual(errors, []);
    } finally {
        await browser.close();
    }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


PHONE_STALE_DIGEST_DRIVER = r"""
const assert = require('node:assert/strict');
const [executablePath, listeners, login, peer, oldSock, newSock, oldPrefix, newPrefix] = JSON.parse(process.argv[2]);
const main = 'https://dev.example.com';
let switched = false;
const servePhoneDocument = createSocketTransport({ listeners, login, peer, getBeforeServe: () => url => {
    if (url.pathname === oldPrefix + 'app/om-phone.js') {
        switched = true;
        listeners[main] = newSock;
    }
} });
(async () => {
    const browser = await chromium.launch({ executablePath, headless: true,
        args: ['--host-resolver-rules=MAP * ~NOTFOUND'] });
    try {
        const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
        await context.route('**/*', servePhoneDocument);
        await sockets(context);
        const page = await context.newPage();
        page.setDefaultTimeout(5000);
        const route = main + '/phone/device?fixture=1';
        const missing = page.waitForResponse(r => new URL(r.url()).pathname === oldPrefix + 'app/om-phone.js');
        await page.goto(route);
        assert.equal(switched, true);
        assert.equal((await missing).status(), 404);
        await page.getByText('Starting the Phone viewer…', { exact: true }).waitFor();
        assert.equal(await page.getByText('No phone connected', { exact: true }).count(), 0);
        const mounted = page.waitForResponse(r => new URL(r.url()).pathname === newPrefix + 'app/om-phone.js');
        await page.getByRole('link', { name: 'Reload this page' }).click();
        assert.equal((await mounted).status(), 200);
        await page.locator('.phone-chip[data-phone="phone"]').waitFor();
        assert.equal(page.url(), route);
        assert.equal(await page.locator('#screen-wrap').count(), 0);
        await context.close();
    } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


TOOLBAR_ORDER_DRIVER = r"""
const assert = require('node:assert/strict');
const [executablePath, listeners, login, peer, main, uiHarness] = JSON.parse(process.argv[2]);
const EXPECTED = ['Work', 'Browser', 'Phone'];

const serveFromSocket = createSocketTransport({ listeners, login, peer });

async function assertToolbarOrder(page, scope, { label, current, expectedControls = null, navSelector = '#instance-switcher' }) {
    await scope.locator(navSelector).waitFor({ state: 'visible' });
    const measured = await scope.evaluate(sel => {
        const nav = document.querySelector(sel);
        if (!nav) return null;
        const items = [...nav.children].map(el => {
            const rect = el.getBoundingClientRect();
            const cs = getComputedStyle(el);
            return {
                label: el.textContent.trim(),
                tag: el.tagName.toLowerCase(),
                id: el.id || null,
                href: el.tagName === 'A' ? el.href : null,
                target: el.getAttribute('target'),
                ariaCurrent: el.getAttribute('aria-current'),
                ariaPressed: el.getAttribute('aria-pressed'),
                visible: rect.width > 0 && rect.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none',
                left: rect.left,
                right: rect.right,
                top: rect.top,
            };
        });
        return items;
    }, navSelector);
    assert.ok(measured && measured.length === 3, `${label}: expected 3 toolbar controls, got ${JSON.stringify(measured)}`);
    assert.deepEqual(measured.map(i => i.label), EXPECTED, `${label}: DOM order mismatch: ${JSON.stringify(measured)}`);
    for (const item of measured) {
        assert.equal(item.visible, true, `${label}: ${item.label} must be visible: ${JSON.stringify(item)}`);
    }
    const visualOrder = [...measured].sort((a, b) => a.left - b.left).map(i => i.label);
    assert.deepEqual(visualOrder, EXPECTED, `${label}: rendered left-to-right order mismatch: ${JSON.stringify(measured)}`);
    for (let i = 0; i + 1 < measured.length; i++) {
        assert.ok(measured[i].left < measured[i + 1].left,
            `${label}: ${measured[i].label} (${measured[i].left}) must render left of ${measured[i + 1].label} (${measured[i + 1].left})`);
        assert.ok(Math.abs(measured[i].top - measured[0].top) <= 4,
            `${label}: ${measured[i].label} must stay on the same toolbar row: ${JSON.stringify(measured)}`);
    }
    assert.deepEqual(measured.filter(i => i.ariaCurrent === 'page').map(i => i.label), [current],
        `${label}: expected aria-current="page" on ${current}: ${JSON.stringify(measured)}`);
    if (expectedControls) {
        assert.deepEqual(
            measured.map(({ label: name, tag, href, target }) => ({ label: name, tag, href, target })),
            expectedControls,
            `${label}: toolbar destinations mismatch`,
        );
    }
    // Verify keyboard Tab order matches reading order (Work -> Browser -> Phone).
    await scope.locator(navSelector + ' > *').first().focus();
    const tabOrder = [];
    for (let i = 0; i < EXPECTED.length; i++) {
        const active = await scope.evaluate(sel => {
            const el = document.activeElement;
            return el && el.closest(sel) ? el.textContent.trim() : null;
        }, navSelector);
        tabOrder.push(active);
        if (i + 1 < EXPECTED.length) await page.keyboard.press('Tab');
    }
    assert.deepEqual(tabOrder, EXPECTED, `${label}: keyboard Tab order mismatch: ${JSON.stringify(tabOrder)}`);
}

(async () => {
    const browser = await chromium.launch({ executablePath, headless: true,
        args: ['--host-resolver-rules=MAP * ~NOTFOUND'] });
    try {
        const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
        await context.route('**/*', serveFromSocket);
        await sockets(context);
        const page = await context.newPage();
        page.setDefaultTimeout(5000);
        page.setDefaultNavigationTimeout(8000);
        const errors = [];
        page.on('pageerror', err => errors.push(err.stack || String(err)));

        const mainWorkLinks = [
            { label: 'Work', tag: 'a', href: main + '/', target: null },
            { label: 'Browser', tag: 'a', href: main + '/browser', target: null },
            { label: 'Phone', tag: 'a', href: main + '/phone', target: null },
        ];
        for (const [routePath, readySelector, current] of [
            ['/agents', '[data-om-mount="agents-page"]', 'Work'],
            ['/browser', '#screen canvas', 'Browser'],
            ['/files', '#files-drop', 'Browser'],
            ['/passwords', '#waits', 'Browser'],
        ]) {
            await page.goto(main + routePath);
            await page.locator(readySelector).waitFor();
            await assertToolbarOrder(page, page, {
                label: routePath,
                current,
                expectedControls: mainWorkLinks,
                navSelector: '.utb-nav',
            });
        }

        await page.goto(main + '/phone');
        await page.locator('#phone-view[data-phone-mounted="true"] .phone-chip:has(+ .phone-picker-menu [data-phone-option="dev phone"][aria-pressed="true"])').waitFor();
        const { assertInformativeTooltips } = await import(require('node:url').pathToFileURL(uiHarness));
        await assertInformativeTooltips(page);
        await assertToolbarOrder(page, page, {
            label: '/phone',
            current: 'Phone',
            expectedControls: mainWorkLinks,
            navSelector: '.utb-nav',
        });

        await page.goto(main + '/phone/device');
        await page.locator('#phone-view[data-phone-mounted="true"] .phone-chip:has(+ .phone-picker-menu [data-phone-option="phone"][aria-pressed="true"])').waitFor();
        await assertInformativeTooltips(page);
        await assertToolbarOrder(page, page, {
            label: '/phone/device',
            current: 'Phone',
            expectedControls: mainWorkLinks,
            navSelector: '.utb-nav',
        });

        assert.deepEqual(errors, []);
        await context.close();
    } finally {
        await browser.close();
    }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


class SiteRoutesChromiumTests(unittest.IsolatedAsyncioTestCase):
    async def test_toolbar_order_is_work_browser_phone_across_all_views(self):
        """Work, Browser and Phone keep their destinations, current state, DOM, visual and keyboard order."""

        modules, reason = chromium_reason()
        if modules is None:
            self.skipTest(reason)

        main = ui_settings.UNIFIED_MAIN_ORIGIN
        main_app, main_facade = self.app(instances.MAIN, main)

        devices = {'phones': [{'name': 'dev phone'}, {'name': 'phone'}]}

        def phone_reply(doc, *, session=None, session_live=None):
            if doc['action'] == 'list':
                return devices
            if doc['action'] == 'quality':
                return {'phone': doc['phone'], 'quality': 'lq', 'version': 0}
            return {'mode': 'agents', 'control_version': 7, 'status': 'offline', 'frame': None}

        main_facade.ctl = SimpleNamespace(journal=Mock())
        view = main_facade.ctl.owner_phone_view = PhoneView(main_facade.ctl)
        view.request = AsyncMock(side_effect=phone_reply)
        main_facade.om_board = AsyncMock(return_value=_fixture_om_board())
        _attach_compact_om(main_facade)
        await _run_chromium_fixture(
            self, main_app, main, main_app.downloads, 'toolbar-order.cjs', TOOLBAR_ORDER_DRIVER,
            [str(CHROMIUM), None, LOGIN, PEER, main, str(support.ROOT / 'tests/ui/harness.mjs')],
            modules, timeout=60, label='Toolbar order Chromium regression')
        self.assertNotIn('takeover', main_facade.calls)

    async def test_browser_compact_place_menu_styling(self):
        modules, reason = chromium_reason()
        if modules is None:
            self.skipTest(reason)

        driver = r"""
const assert = require('node:assert/strict');
const [executablePath, listeners, login, peer, main] = JSON.parse(process.argv[2]);
const serveFromSocket = createSocketTransport({ listeners, login, peer });
const recordPageError = errors => err => {
    if (err?.name === 'InvalidStateError' && !err?.stack
        && err?.message === 'Transition was aborted because of invalid state. ViewTransition opt-in disabled') return;
    errors.push(err.stack || err.message || String(err));
};

(async () => {
    const browser = await chromium.launch({ executablePath, headless: true, args: ['--host-resolver-rules=MAP * ~NOTFOUND'] });
    try {
        {
            const context = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
            await context.route('**/*', route => serveFromSocket(route));
            const page = await context.newPage();
            const errors = [];
            page.on('pageerror', recordPageError(errors));
            await page.goto(main + '/browser', { waitUntil: 'domcontentloaded' });
            const place = page.locator('header.utb .utb-place');
            await place.waitFor({ state: 'visible', timeout: 10000 });
            await place.tap();
            await page.locator('.utb-nav[data-place-menu]').waitFor({ state: 'visible', timeout: 5000 });
            const browserMenu = await page.evaluate(() => {
                const bar = document.querySelector('header.utb');
                const nav = document.querySelector('.utb-nav[data-place-menu]');
                const cur = nav.querySelector('a[aria-current="page"]');
                return {
                    barBottom: bar.getBoundingClientRect().bottom,
                    navTop: nav.getBoundingClientRect().top,
                    navShadow: getComputedStyle(nav).boxShadow,
                    activeBg: getComputedStyle(cur).backgroundColor,
                    activeShadow: getComputedStyle(cur).boxShadow,
                };
            });
            assert.ok(Math.abs(browserMenu.navTop - browserMenu.barBottom) <= 1,
                '/browser base place menu stays flush at top: 100%: ' + JSON.stringify(browserMenu));
            assert.equal(browserMenu.navShadow, 'none', '/browser base place menu has no shadow');
            assert.notEqual(browserMenu.activeBg, 'rgb(83, 19, 16)', '/browser keeps base active link background');
            assert.notEqual(browserMenu.activeShadow, 'none', '/browser keeps base active link box-shadow');
            assert.deepEqual(errors, []);
            await context.close();
        }
    } finally {
        await browser.close();
    }
})().catch(e => { console.error(e); process.exitCode = 1; });
"""

        main = ui_settings.UNIFIED_MAIN_ORIGIN
        main_app, main_facade = self.app(instances.MAIN, main)
        main_facade.ctl = SimpleNamespace(journal=Mock())
        view = main_facade.ctl.owner_phone_view = PhoneView(main_facade.ctl)
        view.request = AsyncMock(side_effect=lambda doc, **_: (
            {'phones': [{'name': 'dev phone'}, {'name': 'phone'}]} if doc['action'] == 'list'
            else {'phone': doc['phone'], 'quality': 'lq', 'version': 0} if doc['action'] == 'quality'
            else {'mode': 'agents', 'control_version': 7, 'status': 'offline', 'frame': None}
        ))
        for facade in (main_facade,):
            facade.om_board = AsyncMock(return_value=_fixture_om_board())
            _attach_compact_om(facade)
        await _run_chromium_fixture(
            self, main_app, main, main_app.downloads, 'browser-menu.cjs', driver,
            [str(CHROMIUM), None, LOGIN, PEER, main],
            modules, timeout=120, label='Compact browser menu Chromium regression')

    async def test_a_missing_phone_adapter_offers_a_reload_on_the_same_route(self):
        """A release can retire a digest during page load. The Phone document offers its own reload."""
        modules, reason = chromium_reason()
        if modules is None:
            self.skipTest(reason)

        main = ui_settings.UNIFIED_MAIN_ORIGIN
        old_app, old_facade = self.app(instances.MAIN, main)
        new_app, new_facade = self.app(instances.MAIN, main)

        old_digest = 'e98ea591779caca2' if new_app.assets.digest != 'e98ea591779caca2' else '0123456789abcdef'
        orig_prefix = old_app.assets.prefix
        old_app.assets.digest = old_digest
        old_app.assets.prefix = f'/static/{old_digest}/'
        old_app.assets.icons = old_app.assets.icons.replace(orig_prefix, old_app.assets.prefix)

        self.assertIsNone(new_app.assets.static(old_app.assets.prefix + 'app/om-phone.js'))

        devices = {'phones': [{'name': 'dev phone'}, {'name': 'phone'}]}

        def phone_reply(doc, *, session=None, session_live=None):
            if doc['action'] == 'list':
                return devices
            if doc['action'] == 'quality':
                return {'phone': doc['phone'], 'quality': 'lq', 'version': 0}
            return {'mode': 'agents', 'control_version': 7, 'status': 'offline', 'frame': None}

        for facade in (old_facade, new_facade):
            facade.ctl = SimpleNamespace(journal=Mock())
            view = facade.ctl.owner_phone_view = PhoneView(facade.ctl)
            view.request = AsyncMock(side_effect=phone_reply)
            facade.om_board = AsyncMock(return_value=_fixture_om_board())
            _attach_compact_om(facade)
        async with AsyncExitStack() as stack:
            old_sock = old_app.downloads / 'ui-old.sock'
            new_sock = new_app.downloads / 'ui-new.sock'
            await stack.enter_async_context(await asyncio.start_unix_server(old_app.connection, path=old_sock))
            await stack.enter_async_context(await asyncio.start_unix_server(new_app.connection, path=new_sock))
            listeners = {main: str(old_sock)}
            with patch.object(server, 'PEER_UID', os.getuid()), \
                 support.isolate_om_projection(new_app.downloads):
                driver = new_app.downloads / 'phone-stale-digest.cjs'
                driver.write_text(LAYOUT_FIXTURES + TRANSPORT_HELPER + PHONE_STALE_DIGEST_DRIVER)
                args = [str(CHROMIUM), listeners, LOGIN, PEER, str(old_sock), str(new_sock),
                        old_app.assets.prefix, new_app.assets.prefix]
                proc = await asyncio.create_subprocess_exec(
                    'node', str(driver), json.dumps(args),
                    env={'PATH': os.environ.get('PATH', '/usr/bin'), 'HOME': str(new_app.downloads),
                         'MODULES': str(modules), 'UI_ORIGIN': main,
                         'FRAME_WIDTH': '320', 'FRAME_HEIGHT': '180'},
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
                read = asyncio.create_task(proc.stdout.read())
                try:
                    await idle_clock.wait_for(proc.wait(), 90, cpu=180)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
                    self.fail('Stale-digest Phone recovery Chromium regression timed out:\n' + (await read).decode())
                output = await read
        self.assertEqual(proc.returncode, 0, output.decode())
        self.assertNotIn('takeover', old_facade.calls)
        self.assertNotIn('takeover', new_facade.calls)

    async def test_reload_back_and_forward_across_work_and_phone_devices(self):
        await self.exercise(in_page=False, reload_scope='work-phone')

    async def test_links_keep_the_document_live_streams_and_drafts(self):
        await self.exercise(in_page=True)

    async def test_crawl_clickable_main_and_template_app_links(self):
        await self.exercise(in_page=False, crawl='main')

    async def exercise(self, *, in_page, crawl=False,
                       reload_scope=None):
        modules, reason = chromium_reason()
        if modules is None:
            self.skipTest(reason)

        main = ui_settings.UNIFIED_MAIN_ORIGIN
        main_app, main_facade = self.app(instances.MAIN, main)

        devices = {'phones': [{'name': 'dev phone'}, {'name': 'phone'}]}
        stale = False

        def phone_reply(doc, *, session=None, session_live=None):
            nonlocal stale
            package = doc.get('package')
            if doc['action'] == 'list':
                return devices
            if doc['action'] == 'quality':
                return {'phone': doc['phone'], 'quality': 'lq', 'version': 0}
            if doc['action'] == 'route':
                recovered = package == 'example.stale' and stale
                target = ({'phone': 'dev phone', 'route': 'adb'} if recovered or package == 'example.delayed'
                          else {'phone': 'phone', 'route': 'vnc'})
                return {**target, 'package': package, 'available': True,
                        'route_version': 2 if recovered else 1, 'choices': [target]}
            if doc.get('action') == 'frame' and package == 'example.stale' and doc.get('route_version') == 1:
                stale = True
                raise Refused('stale_route', 'The fixture app route changed.')
            if (in_page and doc['action'] == 'frame' and package is None
                    and doc['phone'] == 'phone' and doc.get('stream')):
                return {'mode': 'agents', 'control_version': 7, 'status': 'ready', 'frame': {
                    'width': 320, 'height': 180, 'stream': True, 'epoch': 1, 'stream_id': 'a' * 16,
                }}
            return {'mode': 'agents', 'control_version': 7, 'status': 'offline', 'frame': None}

        phone = AsyncMock(side_effect=phone_reply)
        main_facade.ctl = SimpleNamespace(journal=Mock())
        view = main_facade.ctl.owner_phone_view = PhoneView(main_facade.ctl)
        view.request = phone
        main_facade.om_board = AsyncMock(return_value=_fixture_om_board())
        _attach_compact_om(main_facade)
        output = await _run_chromium_fixture(
            self, main_app, main, main_app.downloads, 'site-routes.cjs', DRIVER,
            [str(CHROMIUM), None, LOGIN, PEER, in_page, crawl, reload_scope],
            modules, timeout=70, label='Chromium routing fixture')
        self.assertNotIn('takeover', main_facade.calls)
        if crawl:
            return
        calls = [args.args[0] for args in phone.await_args_list]
        if in_page:
            self.assertTrue(any(doc['action'] == 'paint' and doc['phone'] == 'phone' and doc['epoch'] == 1
                                for doc in calls), calls)
            return
        if reload_scope and reload_scope != 'work-phone':
            return
        main_facade.ctl.journal.assert_called_once_with(
            op='phone.owner.failure', principal='owner_viewer', kind='frame',
            outcome='refused:stale_route', detail='phone=phone phase=frame reason=stale_route',
        )
        actions = {doc['action'] for doc in calls}
        self.assertLessEqual({'list', 'frame'}, actions)
        self.assertLessEqual(actions, {'list', 'frame', 'close', 'route', 'quality'})
        self.assertEqual({doc['phone'] for doc in calls if doc['action'] == 'frame'}, {'dev phone', 'phone'})
        self.assertEqual([doc for doc in calls if doc['action'] == 'route'],
                         [{'action': 'route', 'package': package}
                          for package in ('example.fixture', 'example.stale', 'example.stale')])
        self.assertEqual([(doc['package'], doc['phone']) for doc in calls if doc.get('select_route')],
                         [('example.fixture', 'phone'), ('example.stale', 'phone')])
        explicit = next(i for i, doc in enumerate(calls) if doc['action'] == 'route')
        self.assertFalse(any('package' in doc or 'route' in doc for doc in calls[:explicit]), calls)

    def app(self, instance, origin):
        folder = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory(prefix='om-site-routes-')))
        facade = FakeFacade(folder)
        port = instance.viewer_port
        fallback = ORIGIN if port == 443 else f'{ORIGIN}:{port}'
        doc = dict(SETTINGS, origin=fallback, port=port, names=[instances.UNIFIED_VIEWER_NAME])
        app = server.App(facade, doc, instance=instance, downloads=folder, local_addresses=lambda: [],
                         whois=lambda _: OWNER_NODE)
        # The socket bridge supplies the selected origin that the TLS listener would give this request.
        app.settings.fixed = dict(doc, origin=origin)
        return app, facade


def _fixture_om_board():
    return {
        'work': [{'id': 'repo#1', 'item': 'Fixture linked row', 'stage': 'next'}],
        'agents': [], 'releases': [], 'steps': [],
        'build': [{'id': 'fixture', 'at': '2026-11-20T20:00:00Z'}],
    }


def _attach_compact_om(facade):
    from om_work.board import now_page
    facade.om_now = AsyncMock(return_value=now_page(facade.om_board.return_value, 0))
    facade.om_tab = AsyncMock(return_value={'agents': [], 'work': [], 'build': {}})


async def _run_chromium_fixture(test, main_app, main_origin, workdir, filename, script,
                                argv, modules, *, proxy=False, timeout=60, label='Chromium fixture'):
    async with AsyncExitStack() as stack:
        # Files never lists the evidence of the real home, hundreds of thousands of files: a test names its own or gets none.
        # Set before the servers start, so it holds until they are closed.
        if om_evidence.HOME == REAL_EVIDENCE_HOME:
            stack.enter_context(patch.object(om_evidence, 'HOME', main_app.downloads))
        listeners = {}
        proxy_headers = {}
        for origin, app in ((main_origin, main_app),):
            sock_path = app.downloads / 'ui.sock'
            await stack.enter_async_context(await asyncio.start_unix_server(app.connection, path=sock_path))
            listeners[origin] = str(sock_path)
            if proxy:
                proxy_headers[origin] = _proxy_v2_header(PEER, instances.UNIFIED_VIEWER_NAME).hex()
        args = list(argv)
        args[1] = listeners
        if proxy:
            args[2] = proxy_headers
        with patch.object(server, 'PEER_UID', os.getuid()), \
             support.isolate_om_projection(main_app.downloads):
            driver = workdir / filename
            driver.write_text(LAYOUT_FIXTURES + TRANSPORT_HELPER + script)
            proc = await asyncio.create_subprocess_exec(
                'node', str(driver), json.dumps(args),
                env={'PATH': os.environ.get('PATH', '/usr/bin'), 'HOME': str(workdir),
                     'MODULES': str(modules), 'UI_ORIGIN': main_origin,
                     'FRAME_WIDTH': '320', 'FRAME_HEIGHT': '180'},
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            read = asyncio.create_task(proc.stdout.read())
            try:
                # Seconds in which the driver, its browser and this server only waited: a busy host uses none of them (#1319).
                await idle_clock.wait_for(proc.wait(), timeout, cpu=max(120, 2 * timeout))
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                test.fail(f'{label} timed out:\n' + (await read).decode())
            output = await read
    test.assertEqual(proc.returncode, 0, output.decode())
    return output


class ChromiumFixtureLimitTests(unittest.IsolatedAsyncioTestCase):
    """The limit of a page test counts waiting, not a busy host (#1319). No browser starts,
    but the driver needs the same modules, so it is skipped where the page tests are."""

    async def drive(self, script, timeout, connection=None):
        modules, reason = chromium_reason()
        if modules is None:
            self.skipTest(reason)
        with tempfile.TemporaryDirectory() as directory:
            apps = []
            for name in ('main',):
                pathlib.Path(directory, name).mkdir()
                apps.append(SimpleNamespace(downloads=pathlib.Path(directory, name), connection=connection or AsyncMock()))
            return await _run_chromium_fixture(self, *apps, 'https://main', pathlib.Path(directory),
                                               'limit.js', script, [None, None], modules, timeout=timeout, label='Limit')

    async def test_a_driver_that_works_longer_than_the_limit_may_finish(self):
        output = await self.drive("const end = Date.now() + 3000; while (Date.now() < end) {} console.log('worked');", 1.5)
        self.assertIn(b'worked', output)

    async def test_a_driver_that_hangs_fails_at_the_limit(self):
        with self.assertRaisesRegex(AssertionError, 'Limit timed out'):
            await self.drive("console.log('waits'); setInterval(() => {}, 1000);", 1.5)

    async def test_the_servers_never_see_the_evidence_of_the_real_home(self):
        homes = []

        async def connection(reader, writer):
            homes.append(om_evidence.HOME)
            writer.close()

        connect = "require('node:net').connect(JSON.parse(process.argv[2])[1]['https://main']).resume();"
        await self.drive(connect, 5, connection)
        self.assertEqual(['main'], [home.name for home in homes])
        self.assertEqual(REAL_EVIDENCE_HOME, om_evidence.HOME)
        with tempfile.TemporaryDirectory() as own, patch.object(om_evidence, 'HOME', pathlib.Path(own)):
            await self.drive(connect, 5, connection)
        self.assertEqual(pathlib.Path(own), homes[1])


def _proxy_v2_header(source_ip: str, authority: str) -> bytes:
    src = socket.inet_pton(socket.AF_INET, source_ip)
    dst = socket.inet_pton(socket.AF_INET, '127.0.0.1')
    auth = authority.encode('ascii')
    tlv = struct.pack('!BH', 0x02, len(auth)) + auth
    body = src + dst + struct.pack('!HH', 54321, 443) + tlv
    return server.PROXY_SIGNATURE + bytes((0x21, 0x11)) + struct.pack('!H', len(body)) + body


FOLD_QUALITY_DRIVER = r"""
const assert = require('node:assert/strict');
const _fs = require('node:fs');
const _path = require('node:path');
const [executablePath, listeners, proxyHeaders, main, shotDir, shotSha] = JSON.parse(process.argv[2]);

const serveFromProxy = createSocketTransport({ listeners, proxyHeaders, getBeforeServe: () => null });

function inspectQualityButtons(page) {
    return page.evaluate(() => {
        const vw = window.innerWidth;
        const vh = window.innerHeight;
        const scrollX = window.scrollX;
        const scrollY = window.scrollY;
        const allButtons = [...document.querySelectorAll('button')];
        const byLabel = {};
        for (const label of ['LQ', 'MQ', 'HQ']) {
            const matches = allButtons.filter(b => (b.textContent || '').trim() === label);
            if (matches.length !== 1) {
                byLabel[label] = { found: matches.length, ok: false, reason: matches.length === 0 ? 'absent' : 'duplicate' };
                continue;
            }
            const btn = matches[0];
            const rect = btn.getBoundingClientRect();
            const cs = getComputedStyle(btn);
            let hiddenAncestor = null;
            for (let el = btn; el; el = el.parentElement) {
                const ecs = getComputedStyle(el);
                if (el.hidden || ecs.display === 'none' || ecs.visibility === 'hidden' || parseFloat(ecs.opacity) <= 0) {
                    hiddenAncestor = el.id || el.className || el.tagName;
                    break;
                }
            }
            const cx = rect.left + rect.width / 2;
            const cy = rect.top + rect.height / 2;
            const inViewport = rect.width > 0 && rect.height > 0
                && rect.left >= 0 && rect.top >= 0 && rect.right <= vw && rect.bottom <= vh;
            const hit = inViewport ? document.elementFromPoint(cx, cy) : null;
            const uncovered = hit === btn;
            const opacity = parseFloat(cs.opacity);
            const ok = rect.width > 0 && rect.height > 0 && !hiddenAncestor
                && opacity > 0 && cs.visibility === 'visible' && cs.display !== 'none'
                && inViewport && uncovered;
            byLabel[label] = {
                found: 1,
                ok,
                disabled: btn.disabled,
                pressed: btn.getAttribute('aria-pressed'),
                rect: { left: rect.left, top: rect.top, right: rect.right, bottom: rect.bottom, width: rect.width, height: rect.height },
                opacity,
                visibility: cs.visibility,
                display: cs.display,
                hiddenAncestor,
                inViewport,
                uncovered,
                hitTag: hit ? (hit.tagName + (hit.className ? '.' + String(hit.className).trim().replace(/\s+/g, '.') : '')) : null,
            };
        }
        return { viewport: { width: vw, height: vh }, scroll: { x: scrollX, y: scrollY }, buttons: byLabel };
    });
}

async function inspectPhoneDock(page) {
    return page.evaluate(() => {
        const dock = document.querySelector('.phone-dock');
        const selectors = ['.phone-toggle', '.phone-stop', ...['back', 'home', 'recents', 'rotate', 'keys']
            .map(tool => `[data-phone-tool="${tool}"]`), '.utb-more'];
        const controls = selectors.map(selector => {
            const button = document.querySelector(selector);
            const { left, top, right, bottom, width, height } = button.getBoundingClientRect();
            const hit = document.elementFromPoint(left + width / 2, top + height / 2);
            const holder = selector === '.phone-toggle' || selector === '.phone-stop';
            const placed = (holder || selector === '.utb-more' ? document.querySelector('.phone-topbar') : dock).contains(button);
            return { selector, placed,
                hittable: button.checkVisibility() && left >= 0 && top >= 0 && right <= innerWidth
                    && bottom <= innerHeight && width >= 24 && height >= 24 && button.contains(hit) };
        });
        return { controls, width: innerWidth,
            docks: [...document.querySelectorAll('.bar-dock, .phone-dock')].filter(n => n.checkVisibility()).length,
            desktop: ['takeover', 'resume', 'control-more', 'stop', 'kbd-button']
                .filter(id => document.getElementById(id)?.checkVisibility()) };
    });
}

async function checkPhoneDock(page) {
    const failures = [];
    const check = (ok, message) => { if (!ok) failures.push(message); };
    const focusToast = page.getByText('Focus the connected desktop before taking control.', { exact: true });
    const desktopTakeover = page.locator('#takeover');
    const overlay = page.locator('#takeover-overlay');
    const phoneTakeover = page.locator('.phone-toggle');
    const view = page.locator('#phone-view');
    const desktopRequests = [];
    page.on('request', req => {
        if (new URL(req.url()).pathname === '/api/control/takeover') desktopRequests.push(req);
    });

    const report = await inspectPhoneDock(page);
    check(report.width === 412, 'expected 412 CSS px');
    check(report.docks === 1 && report.desktop.length === 0, 'Phone must have one dock and no desktop controls: ' + JSON.stringify(report));
    check(report.controls.every(button => button.placed && button.hittable), 'every control must be hittable in its Phone bar: ' + JSON.stringify(report.controls));

    const waitForPhone = (action, key) => page.waitForResponse(res => {
        if (!res.url().endsWith('/api/phone')) return false;
        const body = res.request().postDataJSON();
        return body?.phone === 'phone' && body.action === action && (!key || body.key === key);
    });
    const taken = waitForPhone('takeover');
    await phoneTakeover.tap();
    check((await taken).status() === 200, 'the Phone Agents button must take phone control');
    await view.and(page.locator('[data-phone-mode="owner"]')).waitFor();
    check(!await focusToast.isVisible(), 'the Phone takeover must leave no desktop-focus toast');
    const home = waitForPhone('key', 'home');
    await page.locator('[data-phone-tool="home"]').tap();
    check((await home).status() === 200, 'Home must send an authenticated phone key action');
    const resumed = waitForPhone('resume');
    await phoneTakeover.tap();
    check((await resumed).status() === 200, 'the Phone You button must give back phone control');

    check(await desktopTakeover.count() === 0, 'Phone does not expose the Desktop takeover control');
    await page.locator('.utb-place').tap();
    await page.locator('.utb-nav').getByRole('link', { name: 'Browser', exact: true }).tap();
    await page.waitForURL(main + '/browser');
    await view.waitFor({ state: 'hidden' });
    await page.locator('#screen canvas').click();
    await overlay.waitFor();
    await page.goto(main + '/phone');
    await view.waitFor();
    check(await overlay.count() === 0, 'the Phone document has no Desktop takeover prompt');
    await page.keyboard.press('Enter');
    check(!await focusToast.isVisible(), 'Enter in Phone must not try to confirm a desktop takeover');
    check(desktopRequests.length === 0, 'Phone actions and the abandoned prompt must send no desktop takeover');

    assert.deepEqual(failures, []);

    const more = page.getByRole('button', { name: 'More', exact: true });
    await more.tap();
    const menu = page.locator('.utb-menu[data-om-more-menu]');
    await menu.waitFor();
    assert.equal(await menu.getByRole('menuitem', { name: 'Passwords', exact: true }).getAttribute('href'), '/passwords/sign-ins');
    await page.keyboard.press('Escape');
    await menu.waitFor({ state: 'hidden' });

}

async function checkPhoneFallback(makePage, answer) {
    const { context, page } = await makePage({ width: 412, height: 915, touch: true });
    try {
        await context.route('**/api/phone', route => route.request().postDataJSON()?.action === 'list'
            ? route.fulfill(answer) : route.fallback());
        await page.goto(main + '/phone/device');
        const ready = answer.status === 200 ? '#phone-view[data-phone-empty="true"]' : '.phone-retry:not([hidden])';
        await page.locator(ready).waitFor();
        assert.equal(await page.locator('#stop, #takeover, #takeover-overlay').count(), 0,
            'an unavailable Phone cannot expose Desktop actions');
        assert(!await page.locator('.phone-stop').isVisible(), 'no selected phone offers no Stop');
        if (answer.status === 200) {
            await page.getByRole('heading', { name: 'No phone connected' }).waitFor();
            return;
        }
        await context.unroute('**/api/phone');
        await page.getByRole('button', { name: 'Try again', exact: true }).tap();
        await page.locator('.phone-chip[data-phone="phone"]').waitFor();
        assert(await page.locator('.phone-stop').isVisible(), 'Retry restores the selected Phone Stop');
    } finally {
        await context.close();
    }
}

async function checkPhoneKeysFocus(page) {
    // The socket fixture supplies the desktop RFB only. Use the dev phone's still-frame path.
    await page.route('**/api/phone', route => {
        const body = route.request().postDataJSON();
        return body?.phone === 'dev phone' && body.action === 'frame'
            ? route.fallback({ postData: { ...body, stream: false } }) : route.fallback();
    });
    await page.getByRole('button', {name: /^Phone: .*Change phone or open an app$/}).tap();
    await page.locator('.phone-picker [data-phone-option="dev phone"]').tap();
    await page.locator('.phone-chip:has(+ .phone-picker-menu [data-phone-option="dev phone"][aria-pressed="true"])').waitFor();
    await page.locator('#phone-view .phone-frame:not([hidden])').waitFor();
    await page.locator('.phone-toggle').tap();
    const keys = page.locator('[data-phone-tool="keys"]');
    await keys.tap();
    const field = page.locator('.phone-keys-input');
    const stop = page.locator('.phone-stop');
    assert(await field.evaluate(node => node === document.activeElement), 'opening Keys must focus the field');
    await page.keyboard.press('Shift+Tab');
    assert(await stop.evaluate(node => node === document.activeElement), 'Shift-Tab from Keys must focus Phone Stop');
    assert(await field.evaluate(node => {
        const stop = document.querySelector('.phone-stop');
        return Boolean(stop.compareDocumentPosition(node) & Node.DOCUMENT_POSITION_FOLLOWING);
    }), 'Phone controls must precede the Keys field in reading order');
}

async function checkDesktopReplies(makePage) {
    const { context, page, errors } = await makePage({ width: 412, height: 915, touch: true });
    try {
        await page.addInitScript(() => {
            const fetchRequest = window.fetch;
            window.desktopStopsSettled = 0;
            window.fetch = async (path, ...args) => {
                const response = await fetchRequest(path, ...args);
                if (path !== '/api/control/stop') return response;
                const settled = () => setTimeout(() => { window.desktopStopsSettled++; }, 0);
                if (response.status === 403) settled();
                else {
                    const json = response.json.bind(response);
                    response.json = async () => {
                        const body = await json();
                        settled();
                        return body;
                    };
                }
                return response;
            };
        });
        const stop = page.locator('#stop');
        const view = page.locator('#phone-view');
        const overlay = page.locator('#takeover-overlay');
        const feedback = page.locator('#banner');
        const refuse = code => ({ status: code === 'forbidden' ? 403 : 409, json: { ok: false, code } });

        async function delayedStop(answer, navigate, count) {
            let ready, release;
            const requested = new Promise(resolve => { ready = resolve; });
            const held = new Promise(resolve => { release = resolve; });
            await page.route('**/api/control/stop', async route => {
                ready();
                await held;
                await route.fulfill(answer).catch(() => {});
            }, { times: 1 });
            await stop.tap();
            await requested;
            try {
                await navigate();
            } finally {
                release();
            }
            if (count !== null) {
                await page.waitForFunction(n => window.desktopStopsSettled === n, count);
            }
        }

        await page.goto(main + '/browser');
        await page.locator('#screen canvas').waitFor();
        await stop.waitFor();
        const failures = [];
        const check = (ok, message) => { if (!ok) failures.push(message); };
        const navPhone = async () => {
            await page.goto(main + '/phone');
            await view.waitFor();
        };
        const navBrowserFromLegacy = async () => {
            const picker = page.locator('.utb-place');
            if (await picker.isVisible()) await picker.tap();
            await page.locator('#instance-switcher, .utb-nav').getByRole('link', { name: 'Browser', exact: true }).tap();
            await page.waitForURL(main + '/browser');
            await page.locator('#screen canvas').waitFor();
            await stop.waitFor();
        };
        await delayedStop(refuse('agent_active'), async () => {
            await navPhone();
            await navBrowserFromLegacy();
        }, null);
        check(!await overlay.isVisible(), 'an old refusal must not reopen takeover after a full-navigation round trip through Phone');
        await delayedStop(refuse('agent_active'), async () => {
            await page.goto(main + '/agents');
            await page.locator('[data-om-mount="agents-page"]').waitFor();
            await page.locator('.utb-place').tap();
            await page.locator('[data-place-menu] a[href="/browser"]').tap();
            await page.waitForURL(main + '/browser');
            await page.locator('#screen canvas').waitFor();
            await stop.waitFor();
        }, null);
        check(!await overlay.isVisible(), 'an old refusal must not reopen takeover after a full-navigation round trip through Work');
        await delayedStop(refuse('control_changed'), async () => {}, 1);
        check((await feedback.textContent()).includes('Control changed before that action finished'),
            'a current desktop refusal must still show its banner');
        await delayedStop(refuse('forbidden'), async () => {}, 2);
        check((await feedback.textContent()).includes('This page is no longer allowed to act'),
            'a current desktop session refusal must still show its banner');
        await delayedStop(refuse('agent_active'), async () => {}, 3);
        check(await overlay.isVisible(), 'a current desktop agent refusal must still open takeover');
        assert.deepEqual(failures, []);
        assert.deepEqual(errors, []);
    } finally {
        await context.close();
    }
}

(async () => {
    const browser = await chromium.launch({
        executablePath,
        headless: true,
        args: ['--host-resolver-rules=MAP * ~NOTFOUND'],
    });
    const makePage = async ({ width, height, touch }) => {
        const context = await browser.newContext(touch
            ? { viewport: { width, height }, isMobile: true, hasTouch: true, colorScheme: 'dark' }
            : { viewport: { width, height }, colorScheme: 'dark' });
        await context.route('**/*', serveFromProxy);
        await sockets(context);
        await context.routeWebSocket(/\/ws\/presence\?phone=/, ws => { ws.onMessage(() => {}); });
        const page = await context.newPage();
        page.setDefaultTimeout(5000);
        page.setDefaultNavigationTimeout(8000);
        const errors = [];
        const apiLog = [];
        page.on('pageerror', err => {
            if (err?.name === 'InvalidStateError' && !err?.stack
                && err?.message === 'Transition was aborted because of invalid state. ViewTransition opt-in disabled') return;
            errors.push(err.stack || String(err));
        });
        page.on('response', async res => {
            if (!res.url().endsWith('/api/phone')) return;
            let body = null;
            try { body = res.request().postDataJSON(); } catch {}
            apiLog.push({ action: body?.action, body, status: res.status() });
        });
        return { context, page, errors, apiLog };
    };

    const openDevice = async (page, expectedPressed = 'LQ') => {
        await page.goto(main + '/phone/device');
        await page.locator('#phone-view .phone-chip:has(+ .phone-picker-menu [data-phone-option="phone"][aria-pressed="true"])').waitFor();
        await page.locator('#phone-view .phone-frame:not([hidden])').waitFor();
        await page.waitForFunction((label) => {
            const btns = [...document.querySelectorAll('#phone-view button')];
            const target = btns.find(b => (b.textContent || '').trim() === label);
            return Boolean(target && target.getAttribute('aria-pressed') === 'true' && !target.disabled);
        }, expectedPressed, { timeout: 1500 }).catch(() => {});
    };

    try {
        let mobile = await makePage({ width: 412, height: 915, touch: true });
        let desktop = await makePage({ width: 1440, height: 900, touch: false });
        try {
            await openDevice(mobile.page, 'LQ');
            const mobileReport = await inspectQualityButtons(mobile.page);
            await openDevice(desktop.page, 'LQ');
            const desktopReport = await inspectQualityButtons(desktop.page);

            const failures = [];
            for (const [name, report] of [['412x915', mobileReport], ['1440x900', desktopReport]]) {
                if (report.scroll.x !== 0 || report.scroll.y !== 0) {
                    failures.push(`${name}: unexpected scroll ${JSON.stringify(report.scroll)}`);
                }
                for (const label of ['LQ', 'MQ', 'HQ']) {
                    const b = report.buttons[label];
                    if (!b.ok) {
                        failures.push(`${name}: button ${label} not visible/uncovered: ${JSON.stringify(b)}`);
                    }
                    const wantPressed = label === 'LQ' ? 'true' : 'false';
                    if (b.pressed !== wantPressed) {
                        failures.push(`${name}: button ${label} aria-pressed=${JSON.stringify(b.pressed)} expected ${wantPressed}`);
                    }
                }
            }
            if (failures.length) {
                throw new Error('phone quality preset buttons check failed on first load:\n' + failures.join('\n'));
            }
            assert.deepEqual(mobile.errors, [], 'no mobile pageerror');
            assert.deepEqual(desktop.errors, [], 'no desktop pageerror');
            const controlOptions = mobile.page.getByRole('button', { name: 'Phone control options', exact: true });
            await controlOptions.tap();
            await mobile.page.getByRole('button', { name: 'Reconnect screen', exact: true }).tap({ trial: true });
            await mobile.page.keyboard.press('Escape');

            if (shotDir) {
                _fs.mkdirSync(shotDir, { recursive: true });
                const mobilePath = _path.join(shotDir, `phone-${shotSha}-412.png`);
                const desktopPath = _path.join(shotDir, `phone-${shotSha}-desktop.png`);
                await mobile.page.screenshot({ path: mobilePath });
                await desktop.page.screenshot({ path: desktopPath });
                console.log(JSON.stringify({
                    screenshots: [
                        { path: mobilePath, viewport: mobileReport.viewport },
                        { path: desktopPath, viewport: desktopReport.viewport },
                    ],
                }));
                for (const [width, height, label] of [[360, 740, '360'], [768, 900, 'unfolded-representative-768']]) {
                    const fixture = await makePage({ width, height, touch: true });
                    try {
                        await openDevice(fixture.page, 'LQ');
                        const dock = await inspectPhoneDock(fixture.page);
                        assert.equal(dock.width, width);
                        assert.equal(dock.docks, 1);
                        assert.deepEqual(dock.desktop, []);
                        assert(dock.controls.every(button => button.hittable && button.placed), JSON.stringify(dock));
                        const quality = await inspectQualityButtons(fixture.page);
                        assert(['LQ', 'MQ', 'HQ'].every(label => quality.buttons[label].ok), JSON.stringify(quality));
                        assert.equal(quality.buttons.LQ.pressed, 'true');
                        assert.deepEqual(fixture.errors, []);
                        await fixture.page.screenshot({ path: _path.join(shotDir, `phone-${shotSha}-${label}.png`) });
                    } finally {
                        await fixture.context.close();
                    }
                }
            }

            await checkPhoneDock(mobile.page);

            // Select non-default MQ on desktop, verify authenticated write, reload and verify retained.
            const mqBtn = desktop.page.getByRole('button', { name: 'Medium quality', exact: true });
            const mqSave = desktop.page.waitForResponse(res =>
                res.url().endsWith('/api/phone') && res.request().postDataJSON()?.action === 'set_quality');
            await mqBtn.click();
            const mqRes = await mqSave;
            assert.equal(mqRes.status(), 200);
            const mqJson = await mqRes.json();
            assert.equal(mqJson.quality, 'mq');
            assert.equal(mqJson.version, 1);
            await desktop.page.waitForFunction(() => {
                const q = [...document.querySelectorAll('.phone-quality button')];
                return q.find(b => b.textContent.trim() === 'MQ')?.getAttribute('aria-pressed') === 'true'
                    && q.find(b => b.textContent.trim() === 'LQ')?.getAttribute('aria-pressed') === 'false'
                    && q.find(b => b.textContent.trim() === 'HQ')?.getAttribute('aria-pressed') === 'false';
            });

            await desktop.page.reload();
            await openDevice(desktop.page, 'MQ');
            const reloadedDesktop = await inspectQualityButtons(desktop.page);
            for (const label of ['LQ', 'MQ', 'HQ']) {
                assert.equal(reloadedDesktop.buttons[label].ok, true, `reloaded ${label} visible`);
                assert.equal(reloadedDesktop.buttons[label].pressed, label === 'MQ' ? 'true' : 'false');
            }

            // Advance server preference via the second authenticated session (mobile) from MQ(v1) -> HQ(v2).
            await mobile.page.reload();
            await openDevice(mobile.page, 'MQ');
            const hqSave = mobile.page.waitForResponse(res =>
                res.url().endsWith('/api/phone') && res.request().postDataJSON()?.action === 'set_quality');
            await mobile.page.getByRole('button', { name: 'High quality', exact: true }).tap();
            const hqRes = await hqSave;
            assert.equal(hqRes.status(), 200);
            const hqJson = await hqRes.json();
            assert.equal(hqJson.quality, 'hq');
            assert.equal(hqJson.version, 2);

            // Desktop still holds stale version 1: clicking LQ must hit 409, NOT blindly retry, and reload HQ(v2).
            const beforeConflict = desktop.apiLog.length;
            const conflictSave = desktop.page.waitForResponse(res =>
                res.url().endsWith('/api/phone') && res.request().postDataJSON()?.action === 'set_quality');
            const conflictReload = desktop.page.waitForResponse(res =>
                res.url().endsWith('/api/phone') && res.request().postDataJSON()?.action === 'quality');
            await desktop.page.getByRole('button', { name: 'Low quality', exact: true }).click();
            const cRes = await conflictSave;
            assert.equal(cRes.status(), 409, 'stale expected_version must receive 409');
            const rRes = await conflictReload;
            assert.equal(rRes.status(), 200, '409 must trigger authenticated preference readback');
            await desktop.page.waitForFunction(() => {
                const q = [...document.querySelectorAll('.phone-quality button')];
                return q.find(b => b.textContent.trim() === 'HQ')?.getAttribute('aria-pressed') === 'true'
                    && q.find(b => b.textContent.trim() === 'LQ')?.getAttribute('aria-pressed') === 'false'
                    && !q.find(b => b.textContent.trim() === 'LQ')?.disabled;
            });
            await new Promise(resolve => setTimeout(resolve, 300));
            const afterConflictWrites = desktop.apiLog.slice(beforeConflict).filter(e => e.action === 'set_quality');
            assert.equal(afterConflictWrites.length, 1, '409 must not automatically retry the rejected write');

            // Dev phone must not expose LQ/MQ/HQ buttons.
            await desktop.page.getByRole('button', {name: /^Phone: .*Change phone or open an app$/}).click();
            await desktop.page.locator('.phone-picker [data-phone-option="dev phone"]').click();
            await desktop.page.locator('#phone-view .phone-chip:has(+ .phone-picker-menu [data-phone-option="dev phone"][aria-pressed="true"])').waitFor();
            const devVisible = await desktop.page.evaluate(() =>
                [...document.querySelectorAll('#phone-view button')]
                    .filter(b => /^(LQ|MQ|HQ)$/.test((b.textContent || '').trim()) && b.checkVisibility()).length
            );
            assert.equal(devVisible, 0, 'dev phone must not expose LQ/MQ/HQ buttons');

            assert.deepEqual(mobile.errors, []);
            assert.deepEqual(desktop.errors, []);

            // Close desktop once its checks finish, run mobile keys-focus alone, then close mobile before
            // opening fresh regression contexts so at most one polling context stays live per check (#471).
            await desktop.context.close();
            desktop = null;

            const regressionFailures = [];
            try {
                await checkPhoneKeysFocus(mobile.page);
            } catch (error) {
                regressionFailures.push(error.stack);
            }
            await mobile.context.close();
            mobile = null;

            const regressions = [
                () => checkPhoneFallback(makePage, { status: 200, json: { ok: true, phones: [] } }),
                () => checkPhoneFallback(makePage, { status: 409, json: { ok: false, code: 'unreachable' } }),
                () => checkDesktopReplies(makePage),
            ];
            for (const run of regressions) {
                try { await run(); } catch (error) { regressionFailures.push(error.stack); }
            }
            assert.deepEqual(regressionFailures, []);
        } finally {
            if (mobile) await mobile.context.close();
            if (desktop) await desktop.context.close();
        }
    } finally {
        await browser.close();
    }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


def _blank_png(width: int, height: int, rgb=(26, 29, 36)) -> bytes:
    import zlib
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data) & 0xffffffff)
    row = b'\x00' + bytes(rgb) * width
    raw = zlib.compress(row * height)
    ihdr = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', ihdr) + chunk(b'IDAT', raw) + chunk(b'IEND', b'')


class FoldQualityButtonsChromiumTests(unittest.IsolatedAsyncioTestCase):
    """Real phone Phone page Chromium regression for visible LQ/MQ/HQ controls and CAS persistence."""

    async def test_fold_quality_preset_buttons_visible_persisted_and_conflict_reloaded(self):
        modules, reason = chromium_reason()
        if modules is None:
            self.skipTest(reason)

        from om_browser_ctl import Config
        from om_browser_ctl.fold import FoldSpec
        from om_browser_ctl.phone import FOLD, PhoneRoutes
        from om_browser_ctl.server import Controller

        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory(prefix='om-fold-quality-')))
        main_dir = tmp / 'main'
        main_dir.mkdir()

        main_cfg = dict(SETTINGS, origin=ORIGIN, port=443, names=[instances.UNIFIED_VIEWER_NAME])
        main_cfg_path = tmp / 'browser-ui.json'
        main_cfg_path.write_text(json.dumps(main_cfg))
        os.chmod(main_cfg_path, 0o644)

        blank = _blank_png(270, 585)
        ctl = Controller(
            Config(state=tmp, home=tmp, phone=True,
                   fold=FoldSpec('100.64.0.33', 5900, '11111111-1111-4111-8111-111111111111')),
            log_fn=lambda _: None,
        )
        ctl.phone.ready = tmp / 'dev-ready'
        ctl.phone.ready.touch()
        ctl.phone.adb = SimpleNamespace(
            connect=AsyncMock(return_value=True),
            interrupt=Mock(),
            shell=AsyncMock(return_value=blank),
        )
        ctl.fold.adb = SimpleNamespace(
            paired=Mock(return_value=True),
            generation=Mock(return_value=('adb', 1)),
            connect=AsyncMock(return_value=True),
            shell=AsyncMock(return_value=blank),
            stop=Mock(),
            interrupt=Mock(),
            remember_debugging_port=AsyncMock(),
            remembered_debugging_port=Mock(return_value=None),
        )
        vnc = SimpleNamespace(
            fenced=False,
            input_started=False,
            connected_profile='lq',
            profile='lq',
            view_size=(270, 585),
            profile_notice=None,
            timed_out_quality=None,
            generation=Mock(return_value=('vnc', 1)),
            can_encode=Mock(return_value=False),
            stop=Mock(),
            interrupt=Mock(),
            reset=AsyncMock(),
            cancel_pointer=Mock(),
            screenshot=AsyncMock(return_value=(blank, 270, 585)),
            desktop=SimpleNamespace(key=AsyncMock()),
        )

        async def connect_fold(_view, options, *, before_dispatch):
            before_dispatch()
            if options['route'] == 'vnc':
                chosen = options.get('profile', 'lq')
                vnc.connected_profile = vnc.profile = chosen
                ctl.fold.route = 'vnc'
            else:
                ctl.fold.route = 'adb'
            return True

        ctl.fold.vnc = vnc
        ctl.fold.route = 'vnc'
        ctl.fold.connect_route = AsyncMock(side_effect=connect_fold)

        main_facade = FakeFacade(main_dir)
        main_facade.ctl = ctl
        desktop_status = await main_facade.status()
        desktop_status['control']['activity'] = {'who': 'Fixture agent', 'what': 'checking the desktop'}
        main_facade.status = AsyncMock(return_value=desktop_status)
        main_facade.om_board = AsyncMock(return_value=_fixture_om_board())
        _attach_compact_om(main_facade)

        shot_dir = os.environ.get('OM_PHONE_QUALITY_SCREENSHOTS', '')
        shot_sha = os.environ.get('OM_PHONE_QUALITY_SHA', 'candidate')

        with patch.object(ui_settings, 'OWNER_UID', os.getuid()), \
                patch.object(ui_settings, 'path_for',
                             return_value=main_cfg_path):
            main_app = server.App(main_facade, main_cfg_path, instance=instances.MAIN, downloads=main_dir,
                                  local_addresses=lambda: [], whois=lambda _: OWNER_NODE, transport='proxy')
            main_origin = ui_settings.UNIFIED_MAIN_ORIGIN
            await _run_chromium_fixture(
                self, main_app, main_origin, tmp, 'fold-quality.cjs', FOLD_QUALITY_DRIVER,
                [str(CHROMIUM), None, None, main_origin, shot_dir, shot_sha], modules, proxy=True, timeout=60,
                label='phone quality preset buttons Chromium regression')

        reloaded_store = PhoneRoutes(tmp / 'phone-routes.json')
        self.assertEqual(reloaded_store.vnc_quality(FOLD), 'hq')
        self.assertEqual(reloaded_store.vnc_quality_version(FOLD), 2)
        vnc.desktop.key.assert_awaited_once_with('Home')
        self.assertNotIn('takeover', main_facade.calls)


FILES_EVIDENCE_DRIVER = r"""
const assert = require('node:assert/strict');
const [executablePath, listeners, proxyHeaders, main, evHome] = JSON.parse(process.argv[2]);

const serveFromSocket = createSocketTransport({ listeners, proxyHeaders });

(async () => {
    const browser = await chromium.launch({
        executablePath,
        headless: true,
        args: ['--host-resolver-rules=MAP * ~NOTFOUND'],
    });
    try {
        const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
        const uploadRequests = [];
        const evidenceRequests = [];
        await context.route('**/*', async route => {
            const url = new URL(route.request().url());
            if (url.pathname === '/api/files/upload') {
                uploadRequests.push(url.origin + url.pathname);
            } else if (url.pathname === '/api/evidence') {
                evidenceRequests.push(url.origin + url.pathname + url.search);
            }
            return serveFromSocket(route);
        });
        await sockets(context);
        const page = await context.newPage();
        page.setDefaultTimeout(5000);
        page.setDefaultNavigationTimeout(10000);
        const pageErrors = [];
        const consoleErrors = [];
        page.on('pageerror', err => pageErrors.push('pageerror: ' + err.message));
        page.on('console', msg => { if (msg.type() === 'error') consoleErrors.push(msg.text()); });

        await page.goto(main + '/files');
        await page.locator('#downloads .panel-file').first().waitFor();

        // 1. Root placement: Downloads beside Evidence, Downloads active initially, and ordinary Downloads load/refresh does not scan Evidence.
        const tabs = await page.locator('#files-roots [role="tab"]').evaluateAll(nodes => nodes.map(node => ({
            id: node.id,
            selected: node.getAttribute('aria-selected'),
            rect: node.getBoundingClientRect().toJSON(),
        })));
        assert.deepEqual(tabs.map(t => t.id), ['root-downloads', 'root-evidence']);
        assert.equal(tabs[0].selected, 'true');
        assert.equal(tabs[1].selected, 'false');
        assert.ok(tabs[1].rect.left >= tabs[0].rect.right - 1, 'Evidence tab sits beside Downloads');
        assert.equal(await page.locator('#panel-downloads').isVisible(), true);
        assert.equal(await page.locator('#panel-evidence').isVisible(), false);
        assert.equal((await page.locator('#downloads-count').textContent()).trim(), '1');
        assert.equal(await page.locator('#downloads').innerText().then(t => t.includes('report.pdf')), true);
        assert.equal(evidenceRequests.length, 0, 'initial Downloads load must not scan Evidence');
        await page.getByRole('button', { name: 'More', exact: true }).click();
        await page.locator('#refresh').click();
        await page.keyboard.press('Escape');
        await page.waitForTimeout(100);
        assert.equal(evidenceRequests.length, 0, 'ordinary Downloads refresh must not scan Evidence');

        // 2. Switch to Evidence and check mixed-depth interleaving, deterministic ties, counts, and colliding redacted folders.
        await page.locator('#root-evidence').click();
        await page.locator('#panel-evidence').waitFor({ state: 'visible' });
        await page.locator('#evidence-tree .panel-ev-file').first().waitFor();
        assert.equal(evidenceRequests.length, 1, 'Evidence scans once when opened');
        assert.equal(await page.locator('#panel-downloads').isVisible(), false);
        assert.equal(await page.locator('#root-evidence').getAttribute('aria-selected'), 'true');
        assert.equal((await page.locator('#evidence-count').textContent()).trim(), 'read-only');
        assert.equal(await page.locator('#evidence-summary').count(), 0);

        const treeStructure = await page.locator('#evidence-tree').evaluate(root => {
            const directEntries = (folder) => {
                const list = folder.querySelector(':scope > ul.panel-ev-items');
                if (!list) return [];
                return [...list.children].map(li => {
                    const branch = li.querySelector(':scope > .panel-ev-sub');
                    if (branch) {
                        const head = branch.querySelector(':scope > button.panel-ev-folder-head');
                        return {
                            type: 'folder',
                            id: branch.getAttribute('data-folder-id'),
                            name: head.querySelector('.panel-ev-folder-name').textContent,
                            count: head.querySelector('.panel-ev-count')?.textContent ?? null,
                            files: branch.querySelectorAll(':scope > .panel-ev-items > .panel-ev-item').length,
                        };
                    }
                    const btn = li.querySelector(':scope > button.panel-ev-file');
                    return {
                        type: 'file',
                        id: btn?.getAttribute('data-evidence-id'),
                        name: btn?.querySelector('.panel-ev-file-name')?.textContent,
                    };
                });
            };
            const top = [...root.querySelectorAll(':scope > details.panel-ev-folder')];
            const reports = top[0];
            const repoA = top
                .find(d => d.querySelector(':scope > summary .panel-ev-folder-name')?.textContent === 'repo-a');
            return {
                top: top.map(d => ({
                    name: d.querySelector(':scope > summary .panel-ev-folder-name')?.textContent,
                    count: d.querySelector(':scope > summary .panel-ev-count')?.textContent,
                    id: d.getAttribute('data-folder-id'),
                })),
                reportsChildren: directEntries(reports),
                evidenceChildren: [...root.children].slice(1).map(entry => {
                    const name = entry.querySelector(entry.matches('details') ? ':scope > summary .panel-ev-folder-name' : '.panel-ev-file-name');
                    return (entry.matches('details') ? 'folder:' : 'file:') + name?.textContent;
                }),
                repoAChildren: directEntries(repoA),
            };
        });
        assert.deepEqual(treeStructure.top.map(t => [t.name, t.count]), [
            ['reports', '3'],
            ['repo-a', '3 tasks'],
            ['repo-b', '1 task'],
            ['repo-pre1970', '1 task'],
        ]);
        assert.deepEqual(treeStructure.reportsChildren.map(e => e.type + ':' + e.name), [
            'file:top-new.md',
            'folder:sub',
            'file:top-old.md',
        ]);
        assert.deepEqual(treeStructure.evidenceChildren, [
            'file:loose-new.md',
            'folder:repo-a',
            'file:loose-mid.md',
            'folder:repo-b',
            'file:loose-old.md',
            'file:loose-pre1970-new.md',
            'folder:repo-pre1970',
            'file:loose-pre1970-old.md',
        ]);
        assert.deepEqual(treeStructure.repoAChildren.map(e => e.type + ':' + e.name), [
            'folder:task-1',
            'file:direct-mid.md',
            'file:tie-a.md',
            'file:tie-b.md',
            'folder:password= [REDACTED ASSIGNMENT]',
            'folder:password= [REDACTED ASSIGNMENT]',
            'file:literal-<tag>&"quote".md',
            'file:binary-nul.bin',
            'file:binary-nonutf8.bin',
            'file:direct-old.md',
        ]);

        // Colliding redacted folders keep separate opaque 32-hex IDs and separate files.
        const colliding = treeStructure.repoAChildren.filter(e => e.type === 'folder' && e.name === 'password= [REDACTED ASSIGNMENT]');
        assert.equal(colliding.length, 2);
        assert.match(colliding[0].id, /^[0-9a-f]{32}$/);
        assert.match(colliding[1].id, /^[0-9a-f]{32}$/);
        assert.notEqual(colliding[0].id, colliding[1].id);
        assert.deepEqual(colliding.map(c => c.count), [null, null]);
        assert.deepEqual(colliding.map(c => c.files), [1, 2]);
        await page.locator('#evidence-tree .panel-ev-file', { hasText: 'one.md' }).click();
        await page.waitForFunction(() => document.getElementById('evidence-preview-body')?.textContent.includes('first-colliding-folder-body'));
        await page.locator('#evidence-tree .panel-ev-file', { hasText: 'two-new.md' }).click();
        await page.waitForFunction(() => document.getElementById('evidence-preview-body')?.textContent.includes('second-colliding-folder-body'));

        // Every file button carries only an opaque 32-hex handle, never a path.
        const handles = await page.locator('#evidence-tree .panel-ev-file').evaluateAll(
            nodes => nodes.map(n => n.getAttribute('data-evidence-id'))
        );
        assert.equal(handles.length, 21);
        for (const h of handles) { assert.match(h, /^[0-9a-f]{32}$/); }

        // 3. Literal <, & and double quotes in tree filename, preview title, and preview body (rendered via el() text option).
        const literalNameCheck = await page.locator('#evidence-tree').evaluate(node => ({
            parsedTags: node.querySelectorAll('tag').length,
            hasExactText: [...node.querySelectorAll('.panel-ev-file-name')].some(
                el => el.textContent === 'literal-<tag>&"quote".md'
            ),
        }));
        assert.deepEqual(literalNameCheck, { parsedTags: 0, hasExactText: true });

        await page.locator('#evidence-tree .panel-ev-file', { hasText: 'literal-<tag>&"quote".md' }).click();
        await page.waitForFunction(() => document.getElementById('evidence-preview-body')?.textContent.includes('[REDACTED ASSIGNMENT]'));
        const preview = await page.evaluate(() => {
            const title = document.getElementById('evidence-preview-title');
            const body = document.getElementById('evidence-preview-body');
            return {
                titleText: title.textContent,
                titlePath: title.getAttribute('data-tip'),
                nativeTitle: title.getAttribute('title'),
                titleElements: title.children.length,
                titleTags: title.querySelectorAll('tag').length,
                bodyText: body.textContent,
                bodyElements: [...body.querySelectorAll('*')].map(el => [el.localName, el.className]),
                bodyScripts: body.querySelectorAll('script').length,
            };
        });
        assert.equal(preview.titleElements, 0);
        assert.equal(preview.titleTags, 0);
        assert.equal(preview.titleText, 'literal-<tag>&"quote".md');
        assert.equal(preview.titlePath, 'evidence/repo-a/literal-<tag>&"quote".md');
        assert.equal(preview.nativeTitle, null);
        assert.deepEqual(preview.bodyElements, [
            ['span', 'l'], ['span', 'redact'], ['span', 'ev-newline'],
            ['span', 'l'], ['span', 'ev-newline'], ['span', 'l'],
        ]);
        assert.equal(preview.bodyScripts, 0);
        assert.ok(preview.bodyText.includes('[REDACTED ASSIGNMENT]'));
        assert.ok(preview.bodyText.includes('literal <script>alert(1)</script> & "double quotes"'));
        assert.ok(!preview.bodyText.includes('&lt;script&gt;'));
        const pageDom = await page.evaluate(() => document.documentElement.innerHTML);
        for (const leaked of ['content-secret-456', 'secret-one', 'secret-two', evHome]) {
            assert.ok(!pageDom.includes(leaked), 'leaked ' + leaked);
        }

        // 4. Both NUL binary and NUL-free non-UTF-8 binary refuse cleanly without crashing.
        assert.deepEqual(consoleErrors, []);
        for (const binName of ['binary-nul.bin', 'binary-nonutf8.bin']) {
            await page.locator('#evidence-tree .panel-ev-file', { hasText: binName }).click();
            await page.locator('#evidence-preview-status .alert').waitFor({ state: 'visible' });
            assert.equal((await page.locator('#evidence-preview-status .alert').textContent()).trim(),
                'Binary files cannot be previewed as text.');
        }
        assert.equal(consoleErrors.every(text => text.includes('409')), true, JSON.stringify(consoleErrors));
        consoleErrors.length = 0;

        // 5. Read-only behavior: zero upload/write/rename/delete controls, and drag/drop never leaks to Downloads.
        const writeControls = await page.locator('#panel-evidence').evaluate(node => ({
            fileInputs: node.querySelectorAll('input[type="file"]').length,
            editable: node.querySelectorAll('[contenteditable], textarea, input').length,
            mutatingButtons: [...node.querySelectorAll('button, a')].filter(
                el => /\b(upload|rename|delete|remove|save)\b/i.test(el.textContent || '')
            ).length,
        }));
        assert.deepEqual(writeControls, { fileInputs: 0, editable: 0, mutatingButtons: 0 });

        const dropResult = await page.evaluate(() => {
            const makeEvent = type => {
                const dt = new DataTransfer();
                dt.items.add(new File(['drop-attempt'], 'drop.txt', { type: 'text/plain' }));
                const ev = new DragEvent(type, { bubbles: true, cancelable: true, dataTransfer: dt });
                return { ev, dt };
            };
            const target = document.getElementById('panel-evidence');
            target.dispatchEvent(makeEvent('dragenter').ev);
            const over = makeEvent('dragover');
            target.dispatchEvent(over.ev);
            const dropped = makeEvent('drop');
            target.dispatchEvent(dropped.ev);
            document.body.dispatchEvent(makeEvent('drop').ev);
            const zone = document.getElementById('files-drop');
            return {
                overPrevented: over.ev.defaultPrevented,
                overEffect: over.dt.dropEffect,
                dropPrevented: dropped.ev.defaultPrevented,
                zoneMarked: zone.hasAttribute('data-drop-target'),
            };
        });
        assert.deepEqual(dropResult, {
            overPrevented: true,
            overEffect: 'none',
            dropPrevented: true,
            zoneMarked: false,
        });
        await page.waitForTimeout(100);
        assert.deepEqual(uploadRequests, [], 'dropping on Evidence must never upload to Downloads');

        // 6. No horizontal overflow on desktop or phone widths, and Downloads still works when switched back.
        for (const viewport of [{ width: 1366, height: 900 }, { width: 390, height: 844 }]) {
            await page.setViewportSize(viewport);
            const overflow = await page.evaluate(() => ({
                scrollWidth: document.documentElement.scrollWidth,
                clientWidth: document.documentElement.clientWidth,
            }));
            assert.equal(overflow.scrollWidth, overflow.clientWidth, JSON.stringify({ viewport, overflow }));
        }
        await page.locator('#root-downloads').click();
        await page.locator('#panel-downloads').waitFor({ state: 'visible' });
        assert.equal(await page.locator('#panel-evidence').isVisible(), false);
        assert.equal(await page.locator('#downloads').innerText().then(t => t.includes('report.pdf')), true);

        // A saved evidence link keeps its original path with the compact repository/task display.
        const landingPath = '/files/evidence/repo-a/analysts/task-1/deep/newest.md';
        for (const viewport of [{ width: 1440, height: 900 }, { width: 411, height: 793 }]) {
            await page.setViewportSize(viewport);
            await page.goto(main + landingPath);
            const file = page.locator('#evidence-tree .panel-ev-file[aria-pressed="true"]', { hasText: 'newest.md' });
            await file.waitFor();
            assert.equal(await page.locator('#evidence-summary').count(), 0);
            const ancestors = await file.evaluate(node => {
                const names = [];
                const selector = 'details.panel-ev-folder, .panel-ev-sub';
                for (let folder = node.closest(selector); folder; folder = folder.parentElement.closest(selector)) {
                    names.unshift(folder.querySelector(':scope > .panel-ev-folder-head .panel-ev-folder-name').textContent);
                }
                return names;
            });
            assert.deepEqual(ancestors, ['repo-a', 'task-1', 'deep']);
            await page.waitForFunction(() => document.querySelector('#evidence-preview-body')?.textContent.includes('newest deep text'));
            assert.equal(new URL(page.url()).pathname, landingPath);
        }

        assert.deepEqual(pageErrors, []);
        assert.deepEqual(consoleErrors, []);
    } finally {
        await browser.close();
    }
})().catch(err => { console.error(err); process.exit(1); });
"""


FILES_EVIDENCE_DRAWER_DRIVER = r"""
const assert = require('node:assert/strict');
const [executablePath, listeners, proxyHeaders, main] = JSON.parse(process.argv[2]);

const serveFromSocket = createSocketTransport({ listeners, proxyHeaders });

(async () => {
    const browser = await chromium.launch({
        executablePath,
        headless: true,
        args: ['--host-resolver-rules=MAP * ~NOTFOUND'],
    });
    try {
        const context = await browser.newContext({ viewport: { width: 390, height: 600 } });
        const uploadRequests = [];
        const evidenceRequests = [];
        let forcePartialOnce = false;
        await context.route('**/*', async route => {
            const reqUrl = route.request().url();
            const url = new URL(reqUrl);
            if (url.pathname === '/api/files/upload') {
                uploadRequests.push(reqUrl);
            } else if (url.pathname === '/api/evidence') {
                if (forcePartialOnce && !url.search) {
                    forcePartialOnce = false;
                    const rewritten = url.origin + '/api/evidence?limit=6';
                    evidenceRequests.push(rewritten);
                    const proxiedReq = new Proxy(route.request(), {
                        get(target, prop) {
                            if (prop === 'url') return () => rewritten;
                            const val = target[prop];
                            return typeof val === 'function' ? val.bind(target) : val;
                        },
                    });
                    return serveFromSocket({
                        request: () => proxiedReq,
                        fulfill: opts => route.fulfill(opts),
                        abort: code => route.abort(code),
                    });
                }
                evidenceRequests.push(url.pathname + url.search);
            }
            return serveFromSocket(route);
        });
        await sockets(context);
        const page = await context.newPage();
        page.setDefaultTimeout(5000);
        page.setDefaultNavigationTimeout(10000);
        const pageErrors = [];
        const consoleErrors = [];
        page.on('pageerror', err => pageErrors.push('pageerror: ' + err.message));
        page.on('console', msg => { if (msg.type() === 'error') consoleErrors.push(msg.text()); });

        // 1. Small-height embedded drawer (phone portrait 390x600 and short desktop 1000x480):
        //    both tree and long preview stay bounded inside the drawer with usable independently scrollable regions,
        //    and dropping files in the embedded Evidence drawer is refused without uploading.
        await page.goto(main + '/browser');
        await page.locator('#screen canvas').waitFor();
        await page.locator('#more-toggle').click();
        await page.locator('#files-open').click();
        await page.locator('#files-root #downloads .panel-file').first().waitFor();
        assert.equal(evidenceRequests.length, 0, 'opening Files drawer on Downloads must not scan Evidence');

        await page.locator('#files-root #root-evidence').click();
        await page.locator('#files-root #evidence-tree .panel-ev-file').first().waitFor();
        assert.equal(evidenceRequests.length, 1);
        await page.locator('#files-root #evidence-tree .panel-ev-file', { hasText: 'long-preview.md' }).click();
        await page.waitForFunction(() => document.querySelector('#files-root #evidence-preview-body')?.textContent.includes('line-001'));

        for (const [label, viewport, minRegionHeight] of [
            ['portrait-small', { width: 390, height: 600 }, 48],
            ['desktop-short', { width: 1000, height: 480 }, 80],
        ]) {
            await page.setViewportSize(viewport);
            await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
            const metrics = await page.evaluate(() => {
                const drawer = document.getElementById('files-drawer');
                const tree = document.querySelector('#files-root #evidence-tree');
                const body = document.querySelector('#files-root #evidence-preview-body');
                tree.scrollTop = 0;
                body.scrollTop = 0;
                const dRect = drawer.getBoundingClientRect();
                const tRect = tree.getBoundingClientRect();
                const bRect = body.getBoundingClientRect();
                tree.scrollTop = 60;
                const treeScrolled = tree.scrollTop;
                const bodyAfterTree = body.scrollTop;
                body.scrollTop = 140;
                const bodyScrolled = body.scrollTop;
                const treeAfterBody = tree.scrollTop;
                return {
                    drawerTop: dRect.top,
                    drawerBottom: dRect.bottom,
                    treeTop: tRect.top,
                    treeBottom: tRect.bottom,
                    treeClientH: tree.clientHeight,
                    treeScrollH: tree.scrollHeight,
                    bodyTop: bRect.top,
                    bodyBottom: bRect.bottom,
                    bodyClientH: body.clientHeight,
                    bodyScrollH: body.scrollHeight,
                    treeScrolled,
                    bodyAfterTree,
                    bodyScrolled,
                    treeAfterBody,
                };
            });
            assert.ok(metrics.treeTop >= metrics.drawerTop - 1 && metrics.treeBottom <= metrics.drawerBottom + 1,
                label + ' tree fits in drawer: ' + JSON.stringify(metrics));
            assert.ok(metrics.bodyTop >= metrics.drawerTop - 1 && metrics.bodyBottom <= metrics.drawerBottom + 1,
                label + ' preview body fits in drawer: ' + JSON.stringify(metrics));
            assert.ok(metrics.treeClientH >= minRegionHeight, label + ' tree height usable: ' + JSON.stringify(metrics));
            assert.ok(metrics.bodyClientH >= minRegionHeight, label + ' preview height usable: ' + JSON.stringify(metrics));
            assert.ok(metrics.treeScrollH > metrics.treeClientH, label + ' tree overflows vertically: ' + JSON.stringify(metrics));
            assert.ok(metrics.bodyScrollH > metrics.bodyClientH, label + ' preview overflows vertically: ' + JSON.stringify(metrics));
            assert.ok(metrics.treeScrolled > 0 && metrics.bodyAfterTree === 0,
                label + ' tree scrolls independently: ' + JSON.stringify(metrics));
            assert.ok(metrics.bodyScrolled > 0 && metrics.treeAfterBody === metrics.treeScrolled,
                label + ' preview scrolls independently: ' + JSON.stringify(metrics));
        }

        // Refused file drop in the embedded Evidence drawer (panel, drawer box, and drawer-layer backdrop).
        const embeddedDrop = await page.evaluate(() => {
            const makeEvent = type => {
                const dt = new DataTransfer();
                dt.items.add(new File(['embedded-drop'], 'embedded.txt', { type: 'text/plain' }));
                const ev = new DragEvent(type, { bubbles: true, cancelable: true, dataTransfer: dt });
                return { ev, dt };
            };
            const results = [];
            for (const selector of ['#files-root #panel-evidence', '#files-drawer', '#drawer-layer']) {
                const target = document.querySelector(selector);
                target.dispatchEvent(makeEvent('dragenter').ev);
                const over = makeEvent('dragover');
                target.dispatchEvent(over.ev);
                const dropped = makeEvent('drop');
                target.dispatchEvent(dropped.ev);
                results.push({
                    selector,
                    overPrevented: over.ev.defaultPrevented,
                    overEffect: over.dt.dropEffect,
                    dropPrevented: dropped.ev.defaultPrevented,
                });
            }
            const zone = document.querySelector('#files-root #files-drop');
            return { results, zoneMarked: zone.hasAttribute('data-drop-target') };
        });
        assert.equal(embeddedDrop.zoneMarked, false);
        for (const item of embeddedDrop.results) {
            assert.deepEqual([item.overPrevented, item.overEffect, item.dropPrevented], [true, 'none', true], item.selector);
        }
        await page.waitForTimeout(100);
        assert.deepEqual(uploadRequests, [], 'dropping on embedded Evidence drawer must never upload');

        // 2. Partial-tree rendering: nested groups display truthful visible / total counts against real backend.
        forcePartialOnce = true;
        await page.setViewportSize({ width: 1366, height: 900 });
        await page.goto(main + '/files');
        await page.locator('#downloads .panel-file').first().waitFor();
        await page.locator('#root-evidence').click();
        await page.locator('#evidence-tree .panel-ev-more').waitFor({ state: 'visible' });
        const partialFolders = await page.locator('#evidence-tree .panel-ev-folder-head').evaluateAll(nodes => nodes.map(node => ({
            name: node.querySelector('.panel-ev-folder-name')?.textContent,
            count: node.querySelector('.panel-ev-count')?.textContent,
        })));
        const countByName = Object.fromEntries(partialFolders.map(f => [f.name, f.count]));
        assert.equal(countByName['reports'], '2');
        assert.equal(countByName['repo-a'], '2 / 7');
        assert.equal(countByName['task-1'], '2 / 5');
        assert.equal(countByName['repo-b'], '2 / 5');
        assert.equal((await page.locator('#evidence-tree .panel-ev-more').textContent()).trim(), 'Show more (6 of 14)');

        await page.locator('#evidence-tree .panel-ev-more').click();
        await page.waitForFunction(() => document.querySelectorAll('#evidence-tree .panel-ev-file').length === 14);
        assert.equal(await page.locator('#evidence-tree .panel-ev-more').count(), 0);
        assert.deepEqual(pageErrors, []);
        assert.deepEqual(consoleErrors, []);
    } finally {
        await browser.close();
    }
})().catch(err => { console.error(err); process.exit(1); });
"""


@unittest.skipUnless(chromium_reason()[0] is not None, chromium_reason()[1] or '')
class FilesEvidenceBehaviorTests(unittest.IsolatedAsyncioTestCase):
    def _build_apps(self, tmp):
        main_dir = tmp / 'main'
        main_dir.mkdir()
        (main_dir / 'report.pdf').write_bytes(b'%PDF-1.4\n')

        main_cfg = dict(SETTINGS, origin=ORIGIN, port=443, names=[instances.UNIFIED_VIEWER_NAME])
        main_cfg_path = tmp / 'browser-ui.json'
        main_cfg_path.write_text(json.dumps(main_cfg))
        os.chmod(main_cfg_path, 0o644)

        main_facade = FakeFacade(main_dir)
        main_facade.om_board = AsyncMock(return_value=_fixture_om_board())
        _attach_compact_om(main_facade)
        return main_dir, main_cfg_path, main_facade

    @staticmethod
    def _write_ev(ev_home, rel, content, mtime):
        path = ev_home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding='utf-8')
        os.utime(path, ns=(mtime * 10**9, mtime * 10**9))

    async def test_files_page_evidence_root_behavior_in_chromium(self):
        import om_evidence
        modules, reason = chromium_reason()
        self.assertIsNotNone(modules, reason or '')
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory(prefix='om-files-evidence-')))
        main_dir, main_cfg_path, main_facade = self._build_apps(tmp)
        ev_home = tmp / 'ev-home'

        # Mixed depths, interleaved direct files and branches, deterministic ties, colliding redacted folders,
        # literal markup in filename & preview, and both NUL and NUL-free non-UTF-8 binary files.
        self._write_ev(ev_home, '.local/state/om/reports/top-new.md', 'top new report', 5000)
        self._write_ev(ev_home, '.local/state/om/reports/sub/deep/nested-mid.md', 'nested mid report', 4000)
        self._write_ev(ev_home, '.local/state/om/reports/top-old.md', 'top old report', 3000)
        self._write_ev(ev_home, 'evidence/loose-new.md', 'loose newest', 6000)
        self._write_ev(ev_home, 'evidence/repo-a/analysts/task-1/deep/newest.md', 'newest deep text', 5500)
        self._write_ev(ev_home, 'evidence/repo-a/direct-mid.md', 'direct mid text', 4800)
        self._write_ev(ev_home, 'evidence/repo-a/tie-a.md', 'tie a', 4600)
        self._write_ev(ev_home, 'evidence/repo-a/tie-b.md', 'tie b', 4600)
        self._write_ev(ev_home, 'evidence/repo-a/password=secret-one/one.md', 'first-colliding-folder-body\n', 4500)
        self._write_ev(ev_home, 'evidence/repo-a/password=secret-two/two-new.md', 'second-colliding-folder-body\n', 4400)
        self._write_ev(ev_home, 'evidence/repo-a/password=secret-two/two-old.md', 'second-older\n', 4300)
        self._write_ev(
            ev_home,
            'evidence/repo-a/literal-<tag>&"quote".md',
            'password=content-secret-456\nliteral <script>alert(1)</script> & "double quotes"\n',
            4200,
        )
        self._write_ev(ev_home, 'evidence/repo-a/binary-nul.bin', b'hi\x00bin', 4100)
        self._write_ev(ev_home, 'evidence/repo-a/binary-nonutf8.bin', b'\xff\xfe\x80\x81', 4050)
        self._write_ev(ev_home, 'evidence/repo-a/direct-old.md', 'direct old', 3900)
        self._write_ev(ev_home, 'evidence/loose-mid.md', 'loose mid', 3800)
        self._write_ev(ev_home, 'evidence/repo-b/task-1/item.md', 'repo b item', 3500)
        self._write_ev(ev_home, 'evidence/loose-old.md', 'loose old', 1000)
        self._write_ev(ev_home, 'evidence/loose-pre1970-new.md', 'loose pre-1970 newer', -100)
        self._write_ev(ev_home, 'evidence/repo-pre1970/sub/old.md', 'pre-1970 folder item', -500)
        self._write_ev(ev_home, 'evidence/loose-pre1970-old.md', 'loose pre-1970 older', -1000)

        with patch.object(om_evidence, 'HOME', ev_home), \
                patch.object(ui_settings, 'OWNER_UID', os.getuid()), \
                patch.object(ui_settings, 'path_for',
                             return_value=main_cfg_path):
            main_app = server.App(main_facade, main_cfg_path, instance=instances.MAIN, downloads=main_dir,
                                  local_addresses=lambda: [], whois=lambda _: OWNER_NODE, transport='proxy')
            main_origin = ui_settings.UNIFIED_MAIN_ORIGIN
            await _run_chromium_fixture(
                self, main_app, main_origin, tmp, 'files-evidence.cjs',
                FILES_EVIDENCE_DRIVER, [str(CHROMIUM), None, None, main_origin, str(ev_home)],
                modules, proxy=True, timeout=60, label='Files Evidence root Chromium behavior',
            )

    async def test_files_evidence_embedded_drawer_and_partial_tree_in_chromium(self):
        import om_evidence
        modules, reason = chromium_reason()
        self.assertIsNotNone(modules, reason or '')
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory(prefix='om-files-drawer-')))
        main_dir, main_cfg_path, main_facade = self._build_apps(tmp)
        ev_home = tmp / 'ev-home'

        long_body = ''.join(f'line-{i:03d}: bounded drawer preview scrolling check\n' for i in range(1, 220))
        self._write_ev(ev_home, '.local/state/om/reports/rep-1.md', 'rep 1', 2000)
        self._write_ev(ev_home, '.local/state/om/reports/rep-2.md', 'rep 2', 1900)
        self._write_ev(ev_home, 'evidence/repo-a/task-1/long-preview.md', long_body, 6000)
        for idx in range(1, 5):
            self._write_ev(ev_home, f'evidence/repo-a/task-1/file-{idx}.md', f'file {idx}', 5900 - idx * 10)
        for idx in range(1, 3):
            self._write_ev(ev_home, f'evidence/repo-a/task-2/other-{idx}.md', f'other {idx}', 5000 - idx * 10)
        for idx in range(1, 6):
            self._write_ev(ev_home, f'evidence/repo-b/task-1/b-{idx}.md', f'b {idx}', 4000 - idx * 10)

        with patch.object(om_evidence, 'HOME', ev_home), \
                patch.object(ui_settings, 'OWNER_UID', os.getuid()), \
                patch.object(ui_settings, 'path_for',
                             return_value=main_cfg_path):
            main_app = server.App(main_facade, main_cfg_path, instance=instances.MAIN, downloads=main_dir,
                                  local_addresses=lambda: [], whois=lambda _: OWNER_NODE, transport='proxy')
            main_origin = ui_settings.UNIFIED_MAIN_ORIGIN
            await _run_chromium_fixture(
                self, main_app, main_origin, tmp, 'files-evidence-drawer.cjs',
                FILES_EVIDENCE_DRAWER_DRIVER, [str(CHROMIUM), None, None, main_origin],
                modules, proxy=True, timeout=60, label='Files Evidence small-height drawer and partial tree Chromium behavior',
            )


if __name__ == '__main__':
    unittest.main()
