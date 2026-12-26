"""Run the carried geometry checks on pages routed by the candidate private UI."""
import support

import argparse
import asyncio
import contextlib
import json
import os
import pathlib
import socket
import sys
import tempfile
import time
import unittest
import uuid
from urllib.parse import quote, urlsplit
from unittest.mock import patch

import ce_browser_instances as instances
import ce_browser_ui
import ce_evidence
import ce_priority
from ce_browser_ui import previews, server, system_view, web
from ce_work import projection
import test_browser_ui as ui
from test_browser_ui_layout import chromium_reason
from test_om_ui import (
    _TREE_ENV_KEY,
    _proc_stat_entry,
    format_browser_timeout_context,
    kill_browser_process_tree,
    scale_browser_timeout,
    subreaper_command,
)

SERVED_PAGES_BASE_TIMEOUT = 240

TITLE = 'Priority queue <fixture>'
EVIDENCE_FILE = 'fixture/reading.txt'
# The encoded spelling bypasses the canonical listed bookmark and exercises the path read.
EVIDENCE_BOOKMARK = '/files/evidence/%66ixture/reading.txt'
MAIN_ROUTES = sorted({
    *server.MAIN_ROUTES, *server.RENOVATION_ROUTES,
    '/agents/director', '/previews/fixture', '/steps/fixture',
    '/files/evidence', EVIDENCE_BOOKMARK,
    f'/passwords/accounts/{ui.ACCOUNT_ID}',
})


class ReadOnlyFacade:
    """A fixture controller for the shared bar and the owner-inbox read."""

    async def status(self):
        return {'control': {'mode': 'agents'}}

    async def owner_has_control(self):
        return False

    async def om_answers(self):
        return {'answers': [], 'coverage': 'complete', 'omitted_answers': 0}

    async def cert_tabs(self):
        return {'tabs': []}

    async def pm_cert_list(self):
        return {'accounts': []}

    async def downloads(self):
        return []

    async def auth_waits(self):
        return []

    async def pm_tree(self):
        return {'accounts': [], 'complete': True}

    async def pm_pending(self):
        return {'proposals': 0}

    async def pm_offers(self):
        return {'offers': []}

    async def pm_removed(self):
        return {'items': []}


READS = server.OM_BOARD_TARGETS | server.OM_TAB_TARGETS.keys() | {
    '/api/om?view=answers', '/api/status', '/api/previews', '/api/system', '/api/system?view=machine',
    '/api/files', '/api/auth/waits', '/api/pm/tree', '/api/pm/pending', '/api/pm/offers',
    '/api/pm/cert/tabs', '/api/pm/cert/list', '/api/pm/removed', '/api/evidence',
    f'/api/evidence/file?path={quote(EVIDENCE_FILE, safe="")}',
}
STREAM_READS = {'/api/om/comms/stream?limit=30', '/api/om/comms/stream?scope=links'}


async def fixture_stream(app, request, writer, settings):
    """Leave the snapshot visible without connecting to a live feed."""
    headers = web.security_headers(settings, cache='no-store') + [('Content-Type', 'text/event-stream')]
    await web.send(writer, 200, headers, b'retry: 60000\n: no live events in fixture\n\n')
    return 200


@contextlib.asynccontextmanager
async def serve_instance(root, instance, routes, snapshot):
    """Forward loopback GETs to the actual UI server's fixture Unix socket."""
    host = ui.HOST if instance == instances.MAIN else f'{ui.HOST}:{instance.viewer_port}'
    settings = dict(ui.SETTINGS, port=instance.viewer_port, origin=f'https://{host}')
    socket_path = root / f'{instance.name}.sock'
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(socket_path))
        listener.listen()
        listener.setblocking(False)
        system = system_view.SystemView(
            om_path=snapshot, findings_path=root / 'findings.json', proc=root,
            read_tailscale=lambda: {'Self': {'Online': True}, 'Peer': {}},
            read_disks_fn=lambda: {},
        ) if instance == instances.MAIN else None
        task = asyncio.create_task(ce_browser_ui.serve(
            listener, ReadOnlyFacade(), settings, instance=instance, downloads=root,
            local_addresses=lambda: [], whois=lambda _: dict(ui.OWNER_NODE), system_view=system,
        ))

        async def forward(reader, writer):
            try:
                async with asyncio.timeout(8):
                    raw = await reader.readuntil(b'\r\n\r\n')
                    first, *lines = raw.decode('latin-1').split('\r\n')
                    method, target, _ = first.split()
                    path = urlsplit(target).path
                    if method != 'GET':
                        writer.write(b'HTTP/1.1 405 Method Not Allowed\r\nConnection: close\r\nContent-Length: 0\r\n\r\n')
                        return
                    evidence_id = target.removeprefix('/api/evidence/file?id=')
                    evidence_read = evidence_id != target and server.EVIDENCE_ID.fullmatch(evidence_id)
                    stream_read = instance == instances.MAIN and target in STREAM_READS
                    allowed = path in routes or path.startswith('/static/') or target in READS or evidence_read or stream_read
                    if not target.startswith('/') or target.startswith('//') or not allowed:
                        writer.write(b'HTTP/1.1 404 Not Found\r\nConnection: close\r\nContent-Length: 0\r\n\r\n')
                        return
                    headers = {key.lower(): value.strip() for line in lines
                               for key, _, value in [line.partition(':')]}
                    upstream_reader, upstream = await asyncio.open_unix_connection(str(socket_path))
                    try:
                        upstream.write(ui.request_bytes(
                            'GET', target, host=host, cookie=headers.get('cookie'), csrf=headers.get('x-ce-csrf'),
                        ))
                        await upstream.drain()
                        status, response, body = await ui.read_response(upstream_reader)
                        writer.write(f'HTTP/1.1 {status} Fixture\r\nConnection: close\r\n'.encode())
                        for name, values in response.items():
                            if name != 'connection':
                                for value in values:
                                    writer.write(f'{name}: {value}\r\n'.encode('latin-1'))
                        writer.write(b'\r\n' + body)
                        await writer.drain()
                    finally:
                        upstream.close()
                        await upstream.wait_closed()
            except (asyncio.IncompleteReadError, ConnectionError, TimeoutError):
                pass
            finally:
                writer.close()
                with contextlib.suppress(ConnectionError):
                    await writer.wait_closed()

        try:
            async with await asyncio.start_server(forward, '127.0.0.1', 0) as transport:
                yield f'http://127.0.0.1:{transport.sockets[0].getsockname()[1]}'
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


@contextlib.asynccontextmanager
async def local_site(snapshot, *, routes=None):
    with tempfile.TemporaryDirectory(prefix='ce-ui-route-') as directory:
        root = pathlib.Path(directory)
        registry = root / 'previews'
        registry.mkdir()
        (root / 'evidence' / 'fixture').mkdir(parents=True)
        (root / '.local/state/ce-dev/reports').mkdir(parents=True)
        (root / 'evidence' / EVIDENCE_FILE).write_text('Fixture evidence\n', encoding='utf-8')
        (root / 'meminfo').write_text('MemTotal: 65011712 kB\nMemAvailable: 38797312 kB\n', encoding='utf-8')
        (root / 'loadavg').write_text('1.20 1.10 0.90 1/100 1\n', encoding='utf-8')
        with (support.isolate_om_projection(root),
              patch.object(server, 'OM_PROJECTION_PATH', snapshot),
              patch.object(server, 'PEER_UID', os.getuid()),
              patch.object(server.App, '_trigger_om_refresh', return_value=None),
              patch.object(server.App, 'api_om_comms_stream', fixture_stream),
              patch.object(ce_evidence, 'HOME', root),
              patch.object(previews, 'LOCAL_REG', registry),
              patch.object(previews, 'MONITOR_STORAGE_PATH', registry / 'monitor-storage.json')):
            async with contextlib.AsyncExitStack() as stack:
                sites = []
                for instance, known in ((instances.MAIN, MAIN_ROUTES),):
                    origin = await stack.enter_async_context(serve_instance(root, instance, known, snapshot))
                    sites.append({'instance': instance.name, 'origin': origin,
                                  'routes': [p for p in known if routes is None or p in routes]})
                yield sites


def fixture_snapshot(path):
    from ce_work import board

    now = time.time()
    doc = {'work': [], 'steps': [], 'releases': [], 'agents': [], 'build': [{'stale': False}]}
    queue = ce_priority.waiting_rows(
        {'eligible': [{'number': 968, 'title': TITLE, 'priority': 'now', 'position': 1,
                       'reason': 'waiting for slot'}], 'excluded': []},
        {'restartable': [], 'excluded': []},
    )
    priority = {'rows': queue, 'observed_at': now, 'omitted': 0}
    path.write_text(json.dumps({
        'schema': projection.SCHEMA, 'generated_at': now,
        'board': {**doc, 'priority_queue': priority},
        'now': board.now_page(doc, now),
        'tabs': {'agents': {'agents': [], 'build': {}, 'priority_queue': priority},
                 'usage': {'build': {}}},
    }), encoding='utf-8')


async def check_pages(snapshot, *, priority=False, routes=None, base_timeout=SERVED_PAGES_BASE_TIMEOUT, command=None):
    timeout, load_1m, cpus = scale_browser_timeout(base_timeout)
    async with local_site(snapshot, routes=routes) as sites:
        if priority:
            sites[0]['priorityLabel'] = f'#968 ({TITLE})'
        cmd = ['node', 'tests/ui/served.mjs', json.dumps(sites)] if command is None else list(command)
        tree_token = uuid.uuid4().hex
        started = time.monotonic()
        process = await asyncio.create_subprocess_exec(
            *subreaper_command(cmd), cwd=support.ROOT,
            env=dict(os.environ, **{_TREE_ENV_KEY: tree_token}),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        completed = False
        try:
            out, err = await asyncio.wait_for(process.communicate(), timeout)
            completed = True
        except TimeoutError:
            elapsed = time.monotonic() - started
            raise TimeoutError(
                f'tests/ui/served.mjs timed out after {elapsed:.1f}s '
                f'(deadline {timeout:.1f}s, {format_browser_timeout_context(load_1m, cpus)})'
            ) from None
        finally:
            if not completed or process.returncode is None:
                leader_alive = process.returncode is None
                kill_browser_process_tree(process.pid, tree_token, process.kill, leader_alive=leader_alive)
                if leader_alive:
                    await process.wait()
        return process.returncode, (out + err).decode()


class ServedPagesTimeoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_check_pages_scales_deadline_and_kills_detached_orphan_after_leader_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            snapshot = pathlib.Path(directory) / 'om.json'
            pid_file = pathlib.Path(directory) / 'orphan.pid'
            fixture_snapshot(snapshot)
            # Leader spawns a detached child with an empty environment (simulating overwritten
            # /proc/PID/environ) that inherits stdout, then exits immediately.
            launcher = (
                'import pathlib, subprocess, sys\n'
                'child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], '
                'start_new_session=True, env={})\n'
                f'pathlib.Path({str(pid_file)!r}).write_text(str(child.pid), encoding="utf-8")\n'
            )
            with patch.object(sys.modules[__name__], 'scale_browser_timeout', return_value=(1.5, 48.0, 24)) as scaler:
                with self.assertRaises(TimeoutError) as ctx:
                    await check_pages(
                        snapshot,
                        routes=('/',),
                        base_timeout=1.5,
                        command=[sys.executable, '-c', launcher],
                    )
            child_pid = int(pid_file.read_text(encoding='utf-8').strip())
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                stat = _proc_stat_entry(child_pid)
                if stat is None or stat[0] in (b'Z', b'X'):
                    break
                time.sleep(0.02)
            stat = _proc_stat_entry(child_pid)
            self.assertTrue(stat is None or stat[0] in (b'Z', b'X'), f'detached orphan {child_pid} survived timeout')
        scaler.assert_called_once_with(1.5)
        message = str(ctx.exception)
        self.assertIn('tests/ui/served.mjs timed out after ', message)
        self.assertRegex(message, r'timed out after \d+\.\ds \(deadline 1\.5s, load_1m=48\.00, cpus=24\)')


@unittest.skipUnless(chromium_reason()[0] is not None, chromium_reason()[1] or '')
class ServedPagesTests(unittest.IsolatedAsyncioTestCase):
    async def test_served_renovated_pages(self):
        with tempfile.TemporaryDirectory() as directory:
            snapshot = pathlib.Path(directory) / 'om.json'
            fixture_snapshot(snapshot)
            status, diagnostics = await check_pages(snapshot, priority=True)
        self.assertEqual(status, 0, diagnostics)


async def preview(snapshot, *, serve, routes):
    if serve:
        async with local_site(snapshot, routes=routes) as sites:
            print(json.dumps(sites), flush=True)
            await asyncio.Event().wait()
    else:
        status, diagnostics = await check_pages(snapshot, routes=routes)
        print(diagnostics, end='')
        return status


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--snapshot', type=pathlib.Path, required=True,
                        help='Private copy of the published Workboard snapshot')
    parser.add_argument('--serve', action='store_true', help='Keep the read-only loopback sites open for a scout')
    parser.add_argument('--route', action='append', help='Check or list only this route, repeatable')
    args = parser.parse_args()
    if args.route and (unknown := set(args.route) - set(MAIN_ROUTES)):
        parser.error(f'unknown renovated routes: {", ".join(sorted(unknown))}')
    if projection.read_published(args.snapshot) is None:
        parser.error('snapshot is missing or invalid')
    raise SystemExit(asyncio.run(preview(args.snapshot, serve=args.serve, routes=args.route)))
