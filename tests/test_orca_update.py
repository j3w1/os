"""Mocked updater transactions and real temporary-file checks; no live host changes."""
import contextlib
import copy
import hashlib
from http.client import HTTPConnection, HTTPResponse
import io
import json
import os
import pathlib
import socket
import ssl
import struct
import stat
import tempfile
import threading
import unittest
from urllib.error import HTTPError, URLError
from urllib.request import Request
from unittest.mock import ANY, call, patch, Mock

import support  # noqa: F401  (kit/lib on the path; owner guard)
import ce_orca_update as u
import ce_orca
import ce_machine_update


_LOCK = None
_BOUNDARY = None


def setUpModule():
    # Accepted transactions and rollbacks write the machine lock's Orca entry (4.1.8): never this machine's here.
    global _LOCK, _BOUNDARY
    _BOUNDARY = contextlib.ExitStack()
    _BOUNDARY.enter_context(patch('ce_orca_window._service', return_value={'ActiveState': 'inactive', 'MainPID': '0', 'ControlGroup': ''}))
    _BOUNDARY.enter_context(patch('ce_orca_window._write_once'))
    _LOCK = patch.object(ce_machine_update, 'LOCK', pathlib.Path(tempfile.mkdtemp()) / 'absent/toolchain-lock.json')
    _LOCK.start()


def tearDownModule():
    _LOCK.stop()
    _BOUNDARY.close()


def metadata():
    return {'id': 10, 'tag_name': 'v1.4.205', 'draft': False, 'prerelease': False,
            'published_at': '2026-09-16T00:00:00Z', 'assets': [
                {'id': 20, 'name': 'orca-linux.AppImage', 'size': 3,
                 'browser_download_url': 'https://github.com/stablyai/orca/releases/download/v1.4.205/orca-linux.AppImage',
                 'digest': 'sha256:' + hashlib.sha256(b'abc').hexdigest()}]}


def _root_owned(st):
    """An os.stat_result reporting uid 0, so a temporary file can stand in for a root-owned record."""
    fields = list(st)
    fields[4] = 0
    return os.stat_result(fields)


class MetadataTests(unittest.TestCase):
    def test_official_asset_selected(self):
        selected = u.release_metadata(metadata())
        self.assertEqual(selected['version'], 'v1.4.205')
        self.assertEqual(selected['asset_id'], 20)

    def test_invalid_release_refused(self):
        for key, value in [('draft', True), ('prerelease', True), ('draft', None),
                           ('published_at', None), ('published_at', True), ('published_at', 'invalid'), ('id', None), ('tag_name', 'v1.4.205-rc1'),
                           ('tag_name', 'v01.4.205'), ('tag_name', '../v1.4.205'),
                           ('assets', None)]:
            with self.subTest(key=key, value=value):
                d = metadata(); d[key] = value
                with self.assertRaises(ValueError): u.release_metadata(d)

    def test_bad_or_missing_asset_refused(self):
        for key, value in [('digest', None), ('digest', 'md5:' + 'a'*32),
                           ('digest', 'sha256:' + 'z'*64), ('size', 0),
                           ('size', True), ('id', '20'),
                           ('browser_download_url', 'https://example.invalid/orca-linux.AppImage')]:
            with self.subTest(key=key):
                d = metadata(); d['assets'][0][key] = value
                with self.assertRaises(ValueError): u.release_metadata(d)
        d = metadata(); d['assets'] *= 2
        with self.assertRaises(ValueError): u.release_metadata(d)
        d['assets'] = []
        with self.assertRaises(ValueError): u.release_metadata(d)

    def test_network_failure_is_sanitized(self):
        with patch.object(u, 'response', side_effect=OSError('private response payload')):
            with self.assertRaises(ValueError) as exc: u.discover()
        self.assertNotIn('private response payload', str(exc.exception))

    def test_insecure_redirect_refused(self):
        with self.assertRaises(ValueError):
            u.HTTPSOnly().redirect_request(None, None, 302, '', {}, 'http://example.invalid/x')

    def test_download_digest_size_and_interruption(self):
        selected = u.release_metadata(metadata())
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / 'image'
            with patch.object(u, 'response', return_value=io.BytesIO(b'abc')), \
                    patch.object(u, 'digest_file', wraps=u.digest_file) as digest:
                u.download(selected, path)
            digest.assert_called_once_with(path)
            self.assertEqual(path.read_bytes(), b'abc')
            for payload, reason in ((b'ab', 'SHA-256'), (b'abd', 'SHA-256'), (b'abcd', 'limit')):
                path.unlink()
                with patch.object(u, 'response', return_value=io.BytesIO(payload)):
                    with self.subTest(payload=payload), self.assertRaisesRegex(ValueError, reason):
                        u.download(selected, path)
            path.unlink()
            r = Mock(); r.__enter__ = Mock(return_value=r); r.__exit__ = Mock(return_value=False)
            r.read.side_effect = [b'a', OSError('interrupted')]
            with patch.object(u, 'response', return_value=r):
                with self.assertRaises(OSError): u.download(selected, path)
            self.assertEqual(path.read_bytes(), b'a', 'partial evidence retained')

    def test_275_chunks_download_without_lifecycle_or_census_checks(self):
        import ce_orca_maintenance as maintenance
        import ce_orca_window as window

        clock = 0.0
        chunk_count = 275
        payload = b'x' * chunk_count
        selected = dict(u.release_metadata(metadata()), size=len(payload), sha256=hashlib.sha256(payload).hexdigest())
        source = Mock()
        source.__enter__ = Mock(return_value=source)
        source.__exit__ = Mock(return_value=False)

        def read(_size):
            nonlocal clock
            clock += 0.25
            return b'x' if source.read.call_count <= chunk_count else b''

        source.read.side_effect = read
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(u, 'time', Mock(monotonic=lambda: clock)),
            patch.object(u.urllib.request, 'build_opener') as opener,
            patch.object(u, '_effect_check') as effect,
            patch.object(window, 'lifecycle') as lifecycle,
            patch.object(window, 'lifecycle_check') as lifecycle_check,
            patch.object(window, 'step') as gate,
            patch.object(maintenance, 'inventory') as census,
            patch.object(maintenance, 'live') as live,
        ):
            dest = pathlib.Path(directory) / 'image'
            opener.return_value.open.return_value = source
            u.download(selected, dest)
            self.assertEqual(dest.read_bytes(), payload)
            self.assertEqual(opener.return_value.open.call_args.kwargs, {'timeout': 30})
            for check in (effect, lifecycle, lifecycle_check, gate, census, live):
                check.assert_not_called()
        self.assertEqual(source.read.call_count, chunk_count + 1)
        self.assertGreater(clock, u.IMAGE_STALL_SECONDS)

    def test_metadata_open_still_uses_the_pre_stop_probe_timeout(self):
        with patch('ce_orca_maintenance.probe_timeout', return_value=7) as timeout, \
                patch.object(u.urllib.request, 'build_opener') as opener:
            u.response(u.API)
        timeout.assert_called_once_with(30)
        self.assertEqual(opener.return_value.open.call_args.kwargs, {'timeout': 7})

    def test_blocked_http_body_read_is_interrupted(self):
        # A socket pair exercises a real blocked HTTP read without an upstream download.
        client, server = socket.socketpair()
        with client, server, tempfile.TemporaryDirectory() as directory:
            server.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\na')
            reply = HTTPResponse(client)
            reply.begin()
            client.close()  # urllib leaves the socket open through the response's buffered reader
            dest = pathlib.Path(directory) / 'image'
            with patch.object(u, 'IMAGE_STALL_SECONDS', 0.05), self.assertRaisesRegex(ValueError, 'received no bytes'):
                u.stream_image(reply, dest, 3)
            self.assertEqual(dest.read_bytes(), b'a')

    def test_slow_initial_and_redirect_headers_share_the_same_transfer_clocks(self):
        for vendor in (False, True):
            for total, delays, reason in ((300, [61], 'received no bytes'),
                                          (300, [29, 29, 3], 'received no bytes'),
                                          (45, [25, 21], 'deadline')):
                with self.subTest(vendor=vendor, delays=delays), tempfile.TemporaryDirectory() as directory:
                    selected = dict(u.release_metadata(metadata()), allow_vendor_fallback=True)
                    if vendor:
                        selected['url'] = u.VENDOR
                    now = 0
                    requests = []
                    host = 'downloads.orca.dev' if vendor else 'release-assets.githubusercontent.com'

                    def connect(*args):
                        index = len(requests)
                        requests.append(args)
                        body = (f'HTTP/1.1 302 Found\r\nLocation: https://{host}/hop-{index}\r\n'
                                'Content-Length: 0\r\n\r\n').encode() if index + 1 < len(delays) else (
                                    b'HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\nabc')

                        def headers(*_args):
                            nonlocal now
                            now += delays[index]
                            return io.BytesIO(body)

                        return Mock(makefile=headers)

                    dest = pathlib.Path(directory) / 'image'
                    with (patch.object(u, 'time', Mock(monotonic=lambda: now)),
                          patch.object(u, 'IMAGE_DEADLINE_SECONDS', total),
                          patch.object(u.urllib.request, 'getproxies', return_value={}),
                          patch.object(u, 'HTTPSConnection', side_effect=lambda *a, context, **kw: HTTPConnection(*a, **kw)),
                          patch.object(u._ImageHTTPSHandler, 'connect', side_effect=connect),
                          patch.object(u, 'require_unsquashfs'),
                          patch.object(u, 'appimage_version') as inspect,
                          self.assertRaisesRegex(ValueError, reason)):
                        u.download(selected, dest)
                    self.assertEqual(len(requests), len(delays))
                    self.assertTrue(all(request[1] == 30 for request in requests))
                    self.assertFalse(dest.exists())
                    inspect.assert_not_called()

    def test_watchdog_interrupts_http_open_with_incomplete_headers(self):
        client, server = socket.socketpair()
        with client, server, tempfile.TemporaryDirectory() as directory:
            server.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 3\r\n')
            # Keep the real socket and parser, with the resolver and TCP/TLS handshake mocked.
            sock = Mock(wraps=client)
            sock.__enter__ = Mock(return_value=sock)
            sock.__exit__ = Mock()
            sock.connect = Mock()
            sock.setsockopt = Mock()
            sock.settimeout = Mock(side_effect=lambda _: client.settimeout(2))
            sock.family, sock.type, sock.proto = client.family, client.type, client.proto
            real_socket = socket.socket

            def new_socket(*args, **kwargs):
                return real_socket(*args, **kwargs) if len(args) == 4 else sock

            dest = pathlib.Path(directory) / 'image'
            with (patch.object(u.urllib.request, 'getproxies', return_value={}),
                  patch.object(u, 'HTTPSConnection', side_effect=lambda *a, context, **kw: HTTPConnection(*a, **kw)),
                  patch.object(u.socket, 'getaddrinfo', return_value=[(socket.AF_INET, socket.SOCK_STREAM, 0, '', ('127.0.0.1', 443))]),
                  patch.object(u.socket, 'socket', side_effect=new_socket),
                  patch.object(u, 'IMAGE_STALL_SECONDS', 0.2),
                  self.assertRaisesRegex(ValueError, 'received no bytes')):
                u.download(u.release_metadata(metadata()), dest)
            sock.fileno.assert_called_once()
            self.assertFalse(dest.exists())

    def test_blocked_dns_cannot_dial_after_the_opening_limit(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()

        def resolve(*args):
            entered.set()
            try:
                release.wait(2)
                return [(socket.AF_INET, socket.SOCK_STREAM, 0, '', ('127.0.0.1', 443))]
            finally:
                finished.set()

        with (tempfile.TemporaryDirectory() as directory,
              patch.object(u.urllib.request, 'getproxies', return_value={}),
              patch.object(u.socket, 'getaddrinfo', side_effect=resolve),
              patch.object(u.socket, 'socket') as dial,
              patch.object(u, 'IMAGE_STALL_SECONDS', 0.2)):
            try:
                with self.assertRaisesRegex(ValueError, 'received no bytes'):
                    u.download(u.release_metadata(metadata()), pathlib.Path(directory) / 'image')
                self.assertTrue(entered.is_set())
                self.assertFalse(finished.is_set())
            finally:
                release.set()
                self.assertTrue(finished.wait(2))
            dial.assert_not_called()

    def test_header_time_counts_until_the_first_payload_and_toward_the_total(self):
        for ticks, reason in (([61], 'received no bytes'), ([55, 100, 145, 190, 235, 280, 300], 'deadline')):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as directory:
                now = 0
                reads = iter(ticks)

                class Reply(io.BytesIO):
                    def read(self, size=-1):
                        nonlocal now
                        now = next(reads)
                        return super().read(1)

                def open_response(*args, **kwargs):
                    nonlocal now
                    now = 50
                    return Reply(b'abcdef')

                selected = dict(u.release_metadata(metadata()), size=6, sha256=hashlib.sha256(b'abcdef').hexdigest())
                with (patch.object(u, 'time', Mock(monotonic=lambda: now)),
                      patch.object(u, 'response', side_effect=open_response),
                      self.assertRaisesRegex(ValueError, reason)):
                    u.download(selected, pathlib.Path(directory) / 'image')

    def test_transfer_rejects_late_eof_even_after_steady_progress(self):
        source = Mock()
        source.__enter__ = Mock(return_value=source)
        source.__exit__ = Mock(return_value=False)
        source.read.side_effect = [b'x'] * 6 + [b'']
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(u, 'time', Mock(monotonic=lambda: 45 * source.read.call_count)), \
                self.assertRaisesRegex(ValueError, 'deadline'):
            u.stream_image(source, pathlib.Path(directory) / 'image', 6)


class VendorSourceTests(unittest.TestCase):
    vendor = 'https://downloads.orca.dev/latest/orca-linux.AppImage'

    def unavailable(self, url):
        return HTTPError(url, 404, 'not found', None, io.BytesIO())

    def test_fallback_discovers_the_package_without_executing_it(self):
        payload = b'example AppImage'
        requested = []

        def response(url, *, image_timing=None):
            requested.append(url)
            if url == u.API:
                raise self.unavailable(url)
            return io.BytesIO(payload)

        with patch.object(u, 'response', side_effect=response), \
             patch.object(u, 'require_unsquashfs'), \
             patch.object(u, 'appimage_version', return_value='v1.4.263', create=True) as probe, \
             patch.object(u, 'checked_command') as run:
            observed = u.discover()
        self.assertEqual(requested, [u.API, self.vendor])
        self.assertEqual(observed['url'], self.vendor)
        self.assertEqual(observed['version'], 'v1.4.263')
        self.assertEqual(observed['size'], len(payload))
        self.assertEqual(observed['sha256'], hashlib.sha256(payload).hexdigest())
        probe.assert_called_once()
        run.assert_not_called()

    def test_available_github_with_bad_metadata_never_switches_sources(self):
        with patch.object(u, 'response', return_value=io.BytesIO(b'{}')) as request:
            with self.assertRaises(ValueError):
                u.discover()
        request.assert_called_once_with(u.API)

    def test_pinned_fallback_requires_all_three_reviewed_facts(self):
        expected = {'version': 'v1.4.263', 'size': 3, 'sha256': 'a' * 64, 'url': self.vendor}
        with patch.object(u, 'response', side_effect=self.unavailable(u.API)), \
             patch.object(u, 'vendor_latest', return_value=expected, create=True):
            self.assertEqual(u.pinned_release('v1.4.263', 'a' * 64, 3)['url'], self.vendor)
            for tag, digest, size in [('v1.4.261', 'a' * 64, 3), ('v1.4.263', 'b' * 64, 3),
                                      ('v1.4.263', 'a' * 64, 4)]:
                with self.subTest(tag=tag, digest=digest, size=size), self.assertRaises(ValueError) as refused:
                    u.pinned_release(tag, digest, size)
                self.assertIn('v1.4.263', str(refused.exception))
                self.assertIn('3 bytes', str(refused.exception))
                self.assertIn('a' * 64, str(refused.exception))
                if tag != expected['version']:
                    self.assertIn('pin move', str(refused.exception))

    def test_vendor_discovery_reports_a_moved_pin_without_allowing_an_update(self):
        selected = {'version': 'v9.0.0', 'size': 3, 'sha256': 'a' * 64, 'url': self.vendor}
        with patch.object(u, 'discover', return_value=selected), \
             patch.object(u, 'installed', return_value=None), patch.object(u, 'policy_snapshot'), \
             patch.object(u, 'public_state', return_value=None), patch.object(u, 'observed_versions', return_value={}):
            report = u.plan()
            with self.assertRaisesRegex(ValueError, 'pin move'):
                u.select('latest')
        self.assertEqual(report['latest']['version'], 'v9.0.0')
        self.assertEqual(report['action'], 'blocked')
        self.assertIn('pin move', report['detail'])

    def test_pins_inspection_can_read_the_vendor_but_cannot_publish_it_as_another_version(self):
        selected = {'version': 'v1.4.263', 'size': 3, 'sha256': 'a' * 64, 'url': self.vendor}
        with patch.object(u, 'response', side_effect=self.unavailable(u.API)), \
             patch.object(u, 'vendor_latest', return_value=selected), \
             patch.object(u, 'accepted_appimage', return_value=selected, create=True):
            self.assertEqual(u.published_release('v1.4.263'), selected)
            with self.assertRaisesRegex(ValueError, 'pin move'):
                u.published_release('v1.4.261')

    def test_pin_inspection_after_upgrade_requires_the_accepted_bytes_and_current_release(self):
        selected = u.release_metadata(metadata())
        tag = selected['version']
        vendor = dict(selected, url=self.vendor)
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory) / 'orca'
            release = root / 'releases' / tag
            release.mkdir(parents=True)
            (root / 'current').symlink_to(release)
            marker = root / 'VERSION'
            marker.write_text(tag + '\n')
            state = pathlib.Path(directory) / 'update-status.json'
            journal = {'id': 'a' * 32, 'selected': selected, 'previous': 'v1.4.204'}
            real_lstat = pathlib.Path.lstat
            real_stat = os.stat
            with patch.object(u, 'ROOT', root), patch.object(u, 'STATE', pathlib.Path(directory) / 'journal'), \
                 patch.object(u, 'PUBLIC_STATE', state), patch.object(u, 'boot_id', return_value='boot'), \
                 patch.object(u, 'process_stamp', return_value=1), patch.object(u, '_effect_check'), \
                 patch.object(u.os, 'stat', side_effect=lambda p, *a, **kw: _root_owned(real_stat(p, *a, **kw))), \
                 patch.object(pathlib.Path, 'lstat', autospec=True, side_effect=lambda p: _root_owned(real_lstat(p))), \
                 patch.object(u, 'response', side_effect=self.unavailable(u.API)), \
                 patch.object(u, 'vendor_latest', return_value=vendor) as upstream:
                u.save(journal, 'promoted')
                with self.assertRaisesRegex(ValueError, 'accepted'):
                    u.published_release(tag)
                u.save(journal, 'accepted')
                self.assertEqual(u.published_release(tag), vendor)
                for changed in (dict(vendor, size=4), dict(vendor, sha256='b' * 64)):
                    upstream.return_value = changed
                    with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, 'accepted'):
                        u.published_release(tag)
                upstream.return_value = vendor
                state_data = json.loads(state.read_text())
                for key, malformed in (('schema_version', 2), ('transaction_id', 'not-a-transaction')):
                    for invalid in (dict(state_data, **{key: malformed}), {k: v for k, v in state_data.items() if k != key}):
                        state.write_text(json.dumps(invalid))
                        with self.subTest(key=key, value=invalid.get(key)), self.assertRaisesRegex(ValueError, 'accepted'):
                            u.published_release(tag)
                del state_data['accepted_appimage']
                state.write_text(json.dumps(state_data))
                with self.assertRaisesRegex(ValueError, 'accepted'):
                    u.published_release(tag)
                u.save(journal, 'accepted')
                marker.write_text('v1.4.204\n')
                with self.assertRaisesRegex(ValueError, 'current'):
                    u.published_release(tag)

    def test_governed_vendor_observation_links_the_same_verified_bytes_without_rehashing(self):
        selected = dict(u.release_metadata(metadata()), url=self.vendor)

        def response(url, *, image_timing=None):
            if url != self.vendor:
                raise self.unavailable(url)
            return io.BytesIO(b'abc')

        with tempfile.TemporaryDirectory(dir='/var/tmp') as directory, \
             patch.object(u, 'response', side_effect=response) as request, \
             patch.object(u, 'require_unsquashfs'), patch.object(u, 'appimage_version', return_value=selected['version']), \
             patch.object(u, 'digest_file', wraps=u.digest_file) as digest, \
             patch.object(u, 'verify_pin', wraps=u.verify_pin) as verify:
            dest = pathlib.Path(directory) / 'image'
            with u.governed_vendor_source(lambda: None):
                pin = (selected['version'], selected['sha256'], selected['size'])
                first = u.pinned_release(*pin)
                last = u.pinned_release(*pin)
                self.assertEqual(first, last)
                u.download(last, dest)
                self.assertEqual(dest.read_bytes(), b'abc')
                self.assertEqual(verify.call_count, 3)
                with self.assertRaisesRegex(ValueError, 'not the reviewed'):
                    u.pinned_release(selected['version'], 'b' * 64, selected['size'])
                with u.vendor_artifact(ValueError('GitHub unavailable')) as (_, retained):
                    self.assertTrue(retained.samefile(dest))
                    digest.assert_called_once_with(retained)
            self.assertFalse(retained.exists())
            self.assertEqual(dest.read_bytes(), b'abc', 'the protected extraction link outlives the observation')
        self.assertEqual([arg.args[0] for arg in request.call_args_list].count(self.vendor), 1)
        tag_url = u.API.rsplit('/', 1)[0] + '/tags/' + selected['version']
        self.assertEqual([call.args[0] for call in request.call_args_list], [tag_url, self.vendor, tag_url, tag_url])

    def test_governed_vendor_cancel_is_checked_before_inspection_after_the_transfer(self):
        class Cancelled(RuntimeError):
            pass

        source = Mock(wraps=io.BytesIO(b''))
        source.__enter__ = Mock(return_value=source)
        source.__exit__ = Mock(return_value=False)
        source.read.side_effect = [b'a', b'b', b'']

        def check():
            if source.read.call_count >= 2:
                raise Cancelled()

        with patch.object(u, 'time', Mock(monotonic=lambda: 0.25 * source.read.call_count)), \
             patch.object(u, 'response', return_value=source), patch.object(u, 'require_unsquashfs'), \
             patch.object(u, 'appimage_version') as probe, u.governed_vendor_source(check):
            with self.assertRaises(Cancelled):
                u.vendor_latest(ValueError('GitHub unavailable'))
        self.assertEqual(source.read.call_count, 3)
        probe.assert_not_called()

    def test_governed_vendor_cancel_while_probing_refuses_the_observation(self):
        class Cancelled(RuntimeError):
            pass

        def probe(image):
            nonlocal cancelled
            cancelled = True
            return 'v1.4.263'

        cancelled = False

        def check():
            if cancelled:
                raise Cancelled()

        with patch.object(u, 'response', return_value=io.BytesIO(b'abc')), patch.object(u, 'require_unsquashfs'), \
             patch.object(u, 'appimage_version', side_effect=probe), u.governed_vendor_source(check):
            with self.assertRaises(Cancelled):
                u.vendor_latest(ValueError('GitHub unavailable'))

    def test_standalone_vendor_preparation_preserves_the_stage_d_hold(self):
        import ce_stage_d as stage_d

        selected = dict(u.release_metadata(metadata()), url=self.vendor)
        with (
            tempfile.TemporaryDirectory(dir='/var/tmp') as directory,
            patch.object(u, 'response', return_value=io.BytesIO(b'abc')) as request,
            patch.object(u, 'require_unsquashfs'),
            patch.object(stage_d, 'probe', return_value=stage_d.HoldState(False, 'held')),
            patch.object(u, 'digest_file') as digest,
            patch.object(u, 'appimage_version') as probe,
        ):
            dest = pathlib.Path(directory) / 'image'
            with self.assertRaises(stage_d.StageDHoldError) as failure:
                u.download(selected, dest)
            self.assertEqual(failure.exception.boundary, 'orca.lifecycle')
            self.assertFalse(dest.exists())
            request.assert_called_once_with(self.vendor, image_timing=ANY)
            digest.assert_not_called()
            probe.assert_not_called()

    def test_pinned_github_asset_unavailable_falls_back_and_downloads_verified_bytes(self):
        selected = u.release_metadata(metadata())
        requested = []

        def response(url, *, image_timing=None):
            requested.append(url)
            if url == selected['url']:
                raise self.unavailable(url)
            return io.BytesIO(b'abc')

        with tempfile.TemporaryDirectory(dir='/var/tmp') as directory, patch.object(u, 'response', side_effect=response), \
             patch.object(u, 'require_unsquashfs'), \
             patch.object(u, 'appimage_version', return_value=selected['version']):
            dest = pathlib.Path(directory) / 'image'
            u.download(dict(selected, allow_vendor_fallback=True), dest)
            self.assertEqual(dest.read_bytes(), b'abc')
        self.assertEqual(requested, [selected['url'], self.vendor])

    def test_vendor_redirect_is_limited_to_its_https_origin(self):
        redirect = u.HTTPSOnly().redirect_request
        request = Request(self.vendor)
        for url in ('http://downloads.orca.dev/other', 'https://example.invalid/orca-linux.AppImage',
                    'https://downloads.orca.dev@evil.invalid/image', 'https://downloads.orca.dev:444/image'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                redirect(request, None, 302, '', {}, url)
        dest = 'https://downloads.orca.dev/another.AppImage'
        self.assertEqual(redirect(request, None, 302, '', {}, dest).full_url, dest)

    def test_tls_failures_do_not_fall_back(self):
        handshake = ssl.SSLCertVerificationError(1, 'certificate failed')
        read_error = ssl.SSLError(1, 'TLS read failed')
        read_error.reason = 'BAD_RECORD_MAC'
        with patch.object(u, 'vendor_latest') as vendor:
            for error in (handshake, read_error, URLError(handshake)):
                with self.subTest(error=error), patch.object(u, 'response', side_effect=error), self.assertRaises(ValueError):
                    u.discover()
            vendor.assert_not_called()

    def test_bootstrap_uses_the_reviewed_descriptor_until_staging(self):
        with patch.object(u, 'response', side_effect=self.unavailable(u.API)) as request:
            selected = u.pinned_release('v1.4.263', 'c' * 64, 3, inspect_vendor=False)
        self.assertEqual(selected, {'version': 'v1.4.263', 'sha256': 'c' * 64, 'size': 3, 'url': self.vendor,
                                    'github_failure': 'Release v1.4.263 could not be fetched; no installed state changed (HTTP 404).'})
        self.assertEqual(request.call_count, 1)

    def test_bootstrap_fetches_vendor_bytes_only_inside_prepare(self):
        selected = u.release_metadata(metadata())
        events = []

        def response(url, *, image_timing=None):
            events.append('vendor' if url == self.vendor else 'tag')
            if url != self.vendor:
                raise self.unavailable(url)
            return io.BytesIO(b'abc')

        with tempfile.TemporaryDirectory(dir='/var/tmp') as directory:
            root = pathlib.Path(directory)

            def prepare(descriptor, transaction_id):
                events.append('prepare')
                u.download(descriptor, root / 'image')
                raise RuntimeError('staged fixture')

            with patch.object(u, 'ROOT', root), patch.object(u, 'response', side_effect=response), \
                 patch.object(u, 'prepare', side_effect=prepare), patch.object(u, 'require_unsquashfs'), \
                 patch.object(u, 'appimage_version', return_value=selected['version']):
                with self.assertRaisesRegex(RuntimeError, 'staged fixture'):
                    u.install_pinned_release(selected['version'], selected['sha256'], selected['size'])
            self.assertEqual(events, ['tag', 'prepare', 'vendor'])
            self.assertEqual((root / 'image').read_bytes(), b'abc')

    def test_only_rate_limited_403_can_fall_back_and_451_is_refused(self):
        for code, headers, fallback in ((403, {'X-RateLimit-Remaining': '0'}, True), (403, {}, False), (451, {}, False)):
            with self.subTest(code=code, headers=headers), \
                 patch.object(u, 'response', side_effect=HTTPError(u.API, code, 'refused', headers, io.BytesIO())), \
                 patch.object(u, 'vendor_latest', return_value={'url': self.vendor}) as vendor:
                if fallback:
                    self.assertEqual(u.discover()['url'], self.vendor)
                    vendor.assert_called_once()
                else:
                    with self.assertRaisesRegex(ValueError, f'HTTP {code}'):
                        u.discover()
                    vendor.assert_not_called()

    def test_only_pinned_fetches_switch_sources_and_wrong_bytes_never_reach_staging(self):
        selected = u.release_metadata(metadata())
        with tempfile.TemporaryDirectory() as directory:
            dest = pathlib.Path(directory) / 'image'
            with patch.object(u, 'response', side_effect=self.unavailable(selected['url'])) as request:
                with self.assertRaises(HTTPError):
                    u.download(selected, dest)
                request.assert_called_once_with(selected['url'], image_timing=ANY)
            with patch.object(u, 'response', return_value=io.BytesIO(b'abcd')) as request, \
                 patch.object(u, 'appimage_version', return_value='v1.4.264'), \
                 patch.object(u.os, 'access', return_value=True), self.assertRaisesRegex(ValueError, 'pin move') as refused:
                u.download(dict(selected, url=self.vendor), dest)
            request.assert_called_once_with(self.vendor, image_timing=ANY)
            self.assertIn('4 bytes', str(refused.exception))
            self.assertIn(hashlib.sha256(b'abcd').hexdigest(), str(refused.exception))
            self.assertFalse(dest.exists())

    def test_pinned_asset_falls_back_only_for_rate_limited_403_and_refuses_451(self):
        selected = dict(u.release_metadata(metadata()), allow_vendor_fallback=True)
        cases = ((403, {'X-RateLimit-Remaining': '0'}, True), (403, {}, False), (451, {}, False))
        for status, headers, fallback in cases:
            error = HTTPError(selected['url'], status, 'refused', headers, io.BytesIO())
            with (
                self.subTest(status=status, headers=headers),
                tempfile.TemporaryDirectory(dir='/var/tmp') as directory,
                patch.object(u, 'response', side_effect=[error, io.BytesIO(b'abc')]) as request,
                patch.object(u, 'require_unsquashfs'),
                patch.object(u, 'appimage_version', return_value=selected['version']),
            ):
                dest = pathlib.Path(directory) / 'image'
                if fallback:
                    u.download(selected, dest)
                    self.assertEqual(dest.read_bytes(), b'abc')
                    self.assertEqual([call.args[0] for call in request.call_args_list], [selected['url'], self.vendor])
                else:
                    with self.assertRaises(HTTPError) as refused:
                        u.download(selected, dest)
                    self.assertEqual(refused.exception.code, status)
                    request.assert_called_once_with(selected['url'], image_timing=ANY)
                    self.assertFalse(dest.exists())

    def test_missing_parser_does_not_fetch_the_vendor_image(self):
        with patch.object(u.os, 'access', return_value=False), patch.object(u, 'response') as request:
            with self.assertRaisesRegex(ValueError, 'squashfs-tools'):
                u.vendor_latest(ValueError('GitHub unavailable'))
        request.assert_not_called()

    def test_missing_parser_preserves_the_github_failure(self):
        selected = dict(u.release_metadata(metadata()), allow_vendor_fallback=True)

        def unavailable(url, *, image_timing=None):
            raise self.unavailable(url)

        with patch.object(u.os, 'access', return_value=False), \
             patch.object(u, 'response', side_effect=unavailable) as request:
            with self.assertRaisesRegex(ValueError, r'Latest stable discovery failed.*HTTP 404.*squashfs-tools'):
                u.discover()
            with self.assertRaisesRegex(ValueError, r'GitHub AppImage unavailable.*HTTP 404.*squashfs-tools'):
                u.download(selected, pathlib.Path('/unused'))
        self.assertEqual([call.args[0] for call in request.call_args_list], [u.API, selected['url']])

    def test_bootstrap_missing_parser_preserves_the_deferred_github_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)

            def prepare(descriptor, transaction_id):
                u.download(descriptor, root / 'image')

            with patch.object(u, 'ROOT', root), patch.object(u, 'response', side_effect=self.unavailable(u.API)) as request, \
                 patch.object(u, 'prepare', side_effect=prepare), patch.object(u.os, 'access', return_value=False):
                with self.assertRaisesRegex(ValueError, r'Release v1\.4\.263.*HTTP 404.*squashfs-tools'):
                    u.install_pinned_release('v1.4.263', 'c' * 64, 3)
            request.assert_called_once_with(u.API.rsplit('/', 1)[0] + '/tags/v1.4.263')
            self.assertFalse((root / 'image').exists())

    def test_root_gives_its_parser_read_only_access_to_vendor_bytes(self):
        def probe(image):
            self.assertEqual(stat.S_IMODE(image.stat().st_mode), 0o444)
            self.assertEqual(stat.S_IMODE(image.parent.stat().st_mode), 0o711)
            self.assertEqual(image.read_bytes(), b'fixture')
            return 'v1.4.263'

        with patch.object(u.os, 'geteuid', return_value=0), patch.object(u.os, 'access', return_value=True), \
             patch.object(u, 'response', return_value=io.BytesIO(b'fixture')), patch.object(u, 'appimage_version', side_effect=probe):
            self.assertEqual(u.vendor_latest(ValueError('GitHub unavailable'))['version'], 'v1.4.263')


class AppImageInspectionTests(unittest.TestCase):
    def image(self, path, offset=192):
        header = bytearray(offset + 4)
        header[:6] = b'\x7fELF\x02\x01'
        header[8:11] = b'AI\x02'
        header[18:20] = b'\x3e\x00'
        struct.pack_into('<Q10xHH', header, 40, 64, 64, 1)
        struct.pack_into('<QQ', header, 64 + 24, 128, offset - 128)
        header[offset:] = b'hsqs'
        path.write_bytes(header)
        return header

    def test_parse_uses_the_last_section_and_bounded_unprivileged_reader(self):
        package = b'{"version":"1.4.263"}'
        asar = b'{"files":{"package.json":{"size":21,"offset":"0"}}}'
        self.assertEqual(len(package), 21)
        output = struct.pack('<4I', 4, len(asar)+8, len(asar)+4, len(asar)) + asar + package
        def extract(argv, **kwargs):
            kwargs['stdout'].write(output)
            return Mock(returncode=0)

        with tempfile.TemporaryDirectory() as directory:
            image = pathlib.Path(directory) / 'image'
            self.image(image)
            with patch.object(u.os, 'access', return_value=True), \
                 patch.object(u, 'as_owner', side_effect=lambda argv: ['owner-boundary', *argv]) as owner, \
                 patch.object(u.subprocess, 'run', side_effect=extract) as run:
                self.assertEqual(u.appimage_version(image), 'v1.4.263')
            owner.assert_called_once_with(['/usr/bin/prlimit', '--fsize=67108864', '--', '/usr/bin/unsquashfs',
                                           '-processors', '1', '-offset', '192', '-cat', str(image), 'resources/app.asar'])
            self.assertEqual(run.call_args.args[0][0], 'owner-boundary')
            self.assertEqual(run.call_args.kwargs['timeout'], 60)

    def test_invalid_headers_never_call_the_extractor(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(u.subprocess, 'run') as run:
            image = pathlib.Path(directory) / 'image'
            valid = self.image(image)
            for index in (0, 5, 8, 18, 40, 58, 60, 192):
                with self.subTest(index=index):
                    altered = valid.copy()
                    altered[index] ^= 0xff
                    image.write_bytes(altered)
                    with self.assertRaises(ValueError):
                        u.appimage_version(image)
            run.assert_not_called()

    def test_failed_reader_or_malformed_asar_refuses_inspection(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(u.os, 'access', return_value=True), \
             patch.object(u, 'as_owner', side_effect=lambda argv: argv):
            image = pathlib.Path(directory) / 'image'
            self.image(image, offset=128)
            for code, diagnostic in ((1, 'Could not read'), (0, 'Invalid embedded')):
                with self.subTest(code=code), patch.object(u.subprocess, 'run', return_value=Mock(returncode=code)):
                    with self.assertRaisesRegex(ValueError, diagnostic):
                        u.appimage_version(image)


class ReleaseTests(unittest.TestCase):
    def make_release(self, root, tag='1.4.205'):
        (root / 'resources/bin').mkdir(parents=True)
        (root / 'resources/app.asar.unpacked/out/cli').mkdir(parents=True)
        (root / 'resources/app.asar.unpacked/out/cli/index.js').write_text('')
        (root / 'resources/bin/orca-ide').write_text('')
        (root / 'AppRun').write_text('')
        (root / 'orca-ide').write_bytes(b'\x7fELF\x02\x01' + bytes(12) + b'\x3e\x00')
        package = json.dumps({'version': tag}).encode()
        header = json.dumps({'files': {'package.json': {'size': len(package), 'offset': '0'}}}).encode()
        (root / 'resources/app.asar').write_bytes(struct.pack('<4I', 4, len(header)+8, len(header)+4, len(header)) + header + package)

    def test_layout_architecture_and_versions(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d); self.make_release(root)
            self.assertEqual(u.package_version(root), 'v1.4.205')
            with patch.object(u, 'cli_version', return_value='v1.4.205'):
                u.validate_release(root, 'v1.4.205')
            with patch.object(u, 'cli_version', return_value='v1.4.201'):
                with self.assertRaises(ValueError): u.validate_release(root, 'v1.4.205')
            (root / 'orca-ide').write_bytes(b'wrong architecture')
            with self.assertRaises(ValueError): u.validate_release(root, 'v1.4.205')

    def test_missing_and_escaping_layout_refused(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d); self.make_release(root)
            (root / 'AppRun').unlink()
            with self.assertRaises(ValueError): u.validate_release(root, 'v1.4.205')
            (root / 'AppRun').symlink_to('/etc/passwd')
            with self.assertRaises(ValueError): u.validate_release(root, 'v1.4.205')

    def test_probe_uses_explicit_staged_binary_and_empty_environment(self):
        with patch.object(u, 'as_owner', side_effect=lambda args: args), patch.object(u, 'capture', return_value=(0, '1.4.205')) as run:
            self.assertEqual(u.cli_version(pathlib.Path('/stage')), 'v1.4.205')
        args = run.call_args.args[0]
        self.assertEqual(args[:2], ['env', '-i'])
        self.assertIn('/stage/resources/bin/orca-ide', args)
        self.assertIn('HOME=/nonexistent/ce-dev-orca-version-probe', args)


class ProfileTests(unittest.TestCase):
    def test_symlinks_hardlinks_and_special_files_refused(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d); f = root / 'data'; f.write_text('sample profile')
            (root / 'link').symlink_to(f)
            with self.assertRaises(ValueError): u.inventory(root)
            (root / 'link').unlink(); os.link(f, root / 'hard')
            with self.assertRaises(ValueError): u.inventory(root)
            (root / 'hard').unlink(); os.mkfifo(root / 'fifo')
            with self.assertRaises(ValueError): u.inventory(root)

    def test_backup_restore_and_repeated_recovery(self):
        with tempfile.TemporaryDirectory() as d:
            home = pathlib.Path(d) / 'home'; home.mkdir()
            state = pathlib.Path(d) / 'state'; state.mkdir()
            profile = home / '.config/orca/profiles/personal'; profile.mkdir(parents=True)
            f = profile / 'orca-data.json'; f.write_text('{"settings":{"workspaceDir":"original"}}'); f.chmod(0o600)
            original = u.inventory(profile)
            j = {'id': 'a'*32, 'profiles': []}
            with patch.object(u, 'HOME', home), patch.object(u, 'STATE', state), patch.object(u, 'profile_paths', return_value=[profile]), patch.object(u, 'save'):
                u.backup_profiles(j)
                f.write_text('migrated')
                (profile / 'new-field').write_text('new')
                u.restore_profiles(j)
                self.assertEqual(u.inventory(profile), original)
                u.restore_profiles(j)
                self.assertEqual(u.inventory(profile), original)
                kept = home / u.FAILED_STATE / j['id']
                # The changed state is kept once, in CE's state folder; the second recovery found the backup's
                # state and kept nothing. Nothing lands beside the original.
                self.assertEqual([x.name.split('.failed-update-')[0] for x in kept.iterdir()], ['0-personal'])
                self.assertEqual(list(profile.parent.glob('.personal.failed-update-*')), [])

    def test_recovery_leaves_nothing_in_the_home_folder(self):
        # 2026-10-06 live: restoring ~/.orca renamed the failed copy beside it, into the home folder itself
        # (~/..orca.failed-update-*), and the workspace contract then refused every new worktree.
        with tempfile.TemporaryDirectory() as d:
            home = pathlib.Path(d) / 'home'; home.mkdir()
            state = pathlib.Path(d) / 'state'; state.mkdir()
            (home / '.local/state/ce-dev').mkdir(parents=True)      # as on every installed machine
            dot = home / '.orca'; (dot / 'agent-hooks').mkdir(parents=True)
            (dot / 'agent-hooks/hook.sh').write_text('#!/bin/sh\n')
            j = {'id': 'c'*32, 'profiles': []}
            with patch.object(u, 'HOME', home), patch.object(u, 'STATE', state), \
                    patch.object(u, 'profile_paths', return_value=[dot]), patch.object(u, 'save'):
                u.backup_profiles(j)
                before = sorted(x.name for x in home.iterdir())
                u.restore_profiles(j)                       # unchanged since the backup: nothing kept
                self.assertEqual(sorted(x.name for x in home.iterdir()), before)
                self.assertFalse((home / u.FAILED_STATE).exists())
                (dot / 'agent-hooks/hook.sh').write_text('changed by the failed runtime')
                u.restore_profiles(j)                       # changed: kept under CE's state, never in home
                self.assertEqual(sorted(x.name for x in home.iterdir()), before)
                kept = list((home / u.FAILED_STATE / j['id']).iterdir())
                self.assertEqual(len(kept), 1)
                self.assertEqual((kept[0] / 'agent-hooks/hook.sh').read_text(), 'changed by the failed runtime')
                self.assertEqual((dot / 'agent-hooks/hook.sh').read_text(), '#!/bin/sh\n')
                self.assertEqual(stat.S_IMODE((home / u.FAILED_STATE / j['id']).stat().st_mode), 0o700)

    def test_tampered_backup_refuses_before_replacing_profile(self):
        with tempfile.TemporaryDirectory() as d:
            home = pathlib.Path(d); profile = home / '.orca'; profile.mkdir(); (profile / 'state').write_text('before')
            state = home / 'protected'; state.mkdir(); j = {'id': 'b'*32}
            with patch.object(u, 'HOME', home), patch.object(u, 'STATE', state), patch.object(u, 'profile_paths', return_value=[profile]), patch.object(u, 'save'):
                u.backup_profiles(j)
                (state / j['id'] / '0/state').write_text('corrupt')
                with self.assertRaises(ValueError): u.restore_profiles(j)
                self.assertEqual((profile / 'state').read_text(), 'before')

    def test_a_rolled_back_release_folder_is_set_aside_for_the_retry(self):
        # 2026-10-06 live: the retry of v1.4.221 stopped on "Target release directory already exists".
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            (root / 'releases/v1').mkdir(parents=True); (root / 'releases/v2').mkdir()
            (root / 'current').symlink_to(root / 'releases/v1')
            last = {'id': 'e'*32, 'phase': 'rolled-back', 'selected': {'version': 'v2'}}
            with patch.object(u, 'ROOT', root):
                for other in ({**last, 'phase': 'accepted'}, {**last, 'selected': {'version': 'v3'}}, None):
                    self.assertIsNone(u.retire_rolled_back({'version': 'v2'}, other))
                self.assertTrue((root / 'releases/v2').is_dir())
                retired = u.retire_rolled_back({'version': 'v2'}, last)
                self.assertEqual(retired, str(root / 'releases' / ('.v2.rolled-back-' + 'e'*32)))
                self.assertFalse((root / 'releases/v2').exists())
                self.assertTrue(pathlib.Path(retired).is_dir())
                self.assertIsNone(u.retire_rolled_back({'version': 'v2'}, last))   # nothing left to set aside
                (root / 'releases/v2').mkdir()
                with self.assertRaises(ValueError):          # never overwrites an earlier set-aside copy
                    u.retire_rolled_back({'version': 'v2'}, last)
                (root / 'current').unlink(); (root / 'current').symlink_to(root / 'releases/v2')
                self.assertIsNone(u.retire_rolled_back({'version': 'v2'}, {**last, 'id': 'f'*32}))  # in use

    def test_bad_recovery_path_refused(self):
        with self.assertRaises(ValueError):
            u.restore_profiles({'id': 'a'*32, 'profiles': [{'path': '/unrelated', 'backup': '/x', 'inventory': {}}]})


class TransactionTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack(); self.addCleanup(self.stack.close)
        self.current = {'version': 'v1.4.204', 'runtime': {'invocation_id': 'old'}, 'service': 'active'}
        self.report = {'current': self.current, 'latest': u.release_metadata(metadata()), 'action': 'update'}
        self.calls = []
        self.journal = None
        def saved(j, phase):
            j['phase'] = phase; self.journal = copy.deepcopy(j); self.calls.append(phase)
        self.mocks = {}
        self.real_prepare = u.prepare
        self.real_start_and_validate = u.start_and_validate
        self.real_stop = u.stop
        self.real_promote = u.promote
        self.real_rollback = u.rollback
        self.real_prepare_policy = u._prepare_policy
        self.real_save = u.save
        self.real_read_journal = u.read_journal
        for name in ('owner_admin', 'read_journal', 'plan', 'policy_snapshot', 'health', 'prepare',
                     'confirm', 'installed', 'assert_policy', 'launchers', 'profile_paths', 'stop', 'backup_profiles',
                     'promote', 'start_and_validate', 'rollback', '_prepare_policy'):
            self.mocks[name] = self.stack.enter_context(patch.object(u, name))
        self.stack.enter_context(patch.object(u, 'lock', side_effect=lambda *a: contextlib.nullcontext()))
        # The owner's DRAINED becomes an Orca window (its own tests: test_orca_window); here it records nothing.
        self.owner = self.stack.enter_context(patch('ce_orca_window.owner_drained', return_value={'kind': 'owner_drained'}))
        self.window = self.stack.enter_context(patch('ce_orca_window.step', return_value=None))
        self.save_mock = self.stack.enter_context(patch.object(u, 'save', side_effect=saved))
        self.mocks['read_journal'].return_value = None
        self.mocks['plan'].return_value = self.report
        self.mocks['policy_snapshot'].return_value = {'unit': 'hash'}
        self.mocks['installed'].return_value = self.current
        self.mocks['launchers'].return_value = {}
        self.mocks['prepare'].return_value = pathlib.Path('/stage')
        self.mocks['start_and_validate'].return_value = {'server': 'PASS', 'client_reconnect': 'NOT_TESTED'}

    def forced_stop(self, forced):
        """Run the update with the real stop() and rollback(); `forced` names the stops systemd ends by force."""
        import ce_orca_window as window
        state = {'ActiveState': 'active', 'MainPID': '42', 'InvocationID': 'old', 'ControlGroup': '', 'Result': 'success'}
        effects = []

        def unit(action, *, runner, observe, timeout):
            runner(['systemctl', action, window.UNIT], timeout=timeout)
            return {'changed': True, 'window': None}

        def command(argv, **_kwargs):
            effects.append(argv[1])
            if argv[1] == 'reset-failed':
                state.update(ActiveState='inactive', Result='success')
            elif state['ActiveState'] == 'active':
                hung = effects.count('stop') in forced
                state.update(ActiveState='failed' if hung else 'inactive', MainPID='0',
                             Result='timeout' if hung else 'success')

        def start(j, version):
            effects.append('start ' + version)
            state.update(ActiveState='active', MainPID='43', Result='success')
            if version == self.report['latest']['version'] and 2 in forced:
                raise ValueError('The new Orca is not healthy.')
            return {'server': 'PASS'}

        self.mocks['stop'].side_effect = self.real_stop
        self.mocks['rollback'].side_effect = self.real_rollback
        self.mocks['start_and_validate'].side_effect = start
        with (patch.object(window, 'unit', side_effect=unit), patch.object(u, 'checked_command', side_effect=command),
              patch.object(u, 'service', side_effect=lambda: dict(state)), patch.object(u, '_live_processes', return_value=False),
              patch.object(u, '_no_stop_active', return_value=None), patch.object(u, 'restore_profiles'),
              patch.object(u, 'validate_release'), patch.object(u, 'replace_link'), patch.object(u, 'atomic'),
              patch.object(u, 'fsync_directory'), patch.object(u, '_note_lock'),
              patch.object(window, 'ready_owed'), patch.object(window, 'after_ready'),
              self.assertRaisesRegex(ValueError, 'previous release restored and validated')):
            u._transact(u.plan, Mock())
        return effects

    def test_an_orca_ended_by_force_is_no_clean_stop_and_the_running_release_comes_back_212(self):
        effects = self.forced_stop({1})
        self.mocks['backup_profiles'].assert_not_called()
        self.mocks['promote'].assert_not_called()
        self.assertEqual(effects[:3], ['stop', 'stop', 'reset-failed'], 'only the way back resets the state')
        self.assertEqual([e for e in effects if e.startswith('start')], ['start ' + self.current['version']])
        self.assertIn('did not stop in time', self.journal['update_error'])
        self.assertEqual(self.journal['phase'], 'rolled-back')

    def governed_forced_stop(self, *, drained):
        """A forced first stop in a governed update: real stop, unit port, command check and way back."""
        from ce_orca_maintenance import WaitBudget
        import ce_orca_window as window
        previous = self.current['version']
        group = '/system.slice/orca-serve.service'
        state = {'ActiveState': 'active', 'MainPID': '42', 'InvocationID': 'old', 'ControlGroup': group, 'Result': 'success'}
        effects, now = [], [0]
        budget = WaitBudget(60, lambda: now[0], Mock())
        grant = Mock(crossed=False, active=[], local_dispatch=True)
        grant.state.return_value = None
        grant.cross.side_effect = lambda handle: setattr(grant, 'crossed', True)
        grant.effect.side_effect = lambda name: patch.object(grant, 'active', [name])
        census = {'runtime': 'old-runtime', 'invocation': 'old', 'live_handles': []}
        handle = {'id': 'window', 'path': '/fixture/intent.json', 'invocation': 'old'}
        gate = Mock(drain=drained, lifecycle=grant, expected_snapshot=census if drained else None, return_value=handle)

        def systemctl(argv, *, timeout):
            effects.append((argv[1], list(grant.active)))
            if argv[1] == 'stop' and state['ActiveState'] == 'active':
                now[0] = 61
                state.update(ActiveState='failed', Result='timeout', MainPID='0', ControlGroup='')
            elif argv[1] == 'reset-failed':
                state.update(ActiveState='inactive', Result='success')
            return 0, ''

        def start(_j, version):
            effects.append(('start ' + version, list(grant.active)))
            state.update(ActiveState='active', MainPID='43', ControlGroup=group)
            return {'server': 'PASS'}

        self.mocks['stop'].side_effect = self.real_stop
        self.mocks['rollback'].side_effect = self.real_rollback
        self.mocks['start_and_validate'].side_effect = start
        with contextlib.ExitStack() as held:     # one `with` allows at most 20 of these
            held.enter_context(budget.scope())
            for target, name, how in (
                    (u, 'capture', {'side_effect': systemctl}), (u, 'service', {'side_effect': state.copy}),
                    (u, '_no_stop_active', {'return_value': None}), (u, 'restore_profiles', {}),
                    (u, 'validate_release', {}), (u, 'replace_link', {}), (u, 'atomic', {}),
                    (u, 'fsync_directory', {}), (u, '_note_lock', {}),
                    (window, '_service', {'side_effect': state.copy}), (window, '_processes', {'return_value': {}}),
                    (window, 'cgroup_pids', {'return_value': set()}), (window, '_write_once', {}),
                    (window, '_read', {'return_value': {'old_runtime': census['runtime'], 'invocation': 'old',
                                                        'live_handles': []}}),
                    (window, 'sealed', {'return_value': True}), (window, 'stopped', {'return_value': True}),
                    (window, 'after_ready', {}), (window, 'ready_owed', {})):
                held.enter_context(patch.object(target, name, **how))
            held.enter_context(patch('ce_orca_resume.load', return_value={'entries': []}))
            prune = held.enter_context(patch.object(window, 'prune_stopped_status'))
            with self.assertRaisesRegex(ValueError, 'previous release restored and validated'):
                u._transact(u.plan, Mock(), window=gate)
        self.assertTrue(grant.crossed)
        self.assertNotIn(call(handle), prune.mock_calls)
        self.mocks['promote'].assert_not_called()
        self.assertIn('did not stop in time', self.journal['update_error'])
        self.assertEqual(self.journal['phase'], 'rolled-back')
        self.assertEqual(effects[0], ('stop', []))
        self.assertEqual([e for e in effects if e[0] == 'reset-failed'], [('reset-failed', ['rollback'])])
        self.assertEqual(effects[-1], ('start ' + previous, ['prior-release-restore']))

    def test_a_governed_update_refuses_a_forced_stop_with_its_reason_212(self):
        self.governed_forced_stop(drained=False)

    def test_a_drained_update_refuses_a_forced_stop_with_its_reason_212(self):
        self.governed_forced_stop(drained=True)

    def test_the_way_back_accepts_a_hanging_new_release_212(self):
        effects = self.forced_stop({2})
        self.mocks['promote'].assert_called_once()
        self.assertEqual(effects, ['stop', 'start ' + self.report['latest']['version'], 'stop', 'reset-failed',
                                   'start ' + self.current['version']])
        self.assertIn('not healthy', self.journal['update_error'])
        self.assertEqual(self.journal['phase'], 'rolled-back')

    def test_crossed_drain_compensation_verifies_absence_without_another_stop(self):
        import ce_orca_window as window

        capture = Mock(drain=True, lifecycle=Mock(crossed=True))
        # The real stop port verifies the service and empty cgroup before returning to rollback.
        state = {'ActiveState': 'inactive', 'MainPID': '0', 'ControlGroup': ''}
        with (window.control(capture), patch.object(u, 'service', return_value=state) as observe,
              patch.object(window, 'unit') as unit):
            self.real_stop()
        self.assertEqual(observe.call_count, 3)
        capture.assert_not_called()
        unit.assert_not_called()

    def test_crossed_drain_rolls_back_a_failed_and_empty_replacement(self):
        from ce_orca_maintenance import WaitBudget
        import ce_orca_window as window

        previous = self.current['version']
        replacement = self.report['latest']['version']
        group = '/system.slice/orca-serve.service'
        state = {'ActiveState': 'active', 'MainPID': '42', 'InvocationID': 'old', 'ControlGroup': group}
        effects = []
        now = [0]
        budget = WaitBudget(60, lambda: now[0], Mock())
        grant = Mock(crossed=False, active=[])
        grant.state.return_value = None
        grant.cross.side_effect = lambda handle: setattr(grant, 'crossed', True)
        grant.effect.side_effect = lambda name: patch.object(grant, 'active', [name])
        census = {'runtime': 'old-runtime', 'invocation': 'old', 'live_handles': []}
        handle = {'id': 'window', 'path': '/fixture/intent.json', 'invocation': 'old'}
        drain = Mock(drain=True, lifecycle=grant, expected_snapshot=census, return_value=handle)

        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            old_release = root / 'releases' / previous
            old_release.mkdir(parents=True)
            current = root / 'current'
            current.symlink_to(old_release)
            marker = root / 'VERSION'
            marker.write_text(previous + '\n')

            def prepare(_selected, transaction_id):
                staged = old_release.parent / ('.update-' + transaction_id)
                staged.mkdir()
                return staged

            def systemctl(argv, *, timeout):
                action = argv[1]
                self.assertEqual(argv, ['systemctl', action, window.UNIT])
                running_version = current.resolve().name
                effects.append((action, running_version))
                if action == 'stop':
                    self.assertTrue(budget.stop_started)
                    now[0] = 61
                    state.update(ActiveState='inactive', MainPID='0', ControlGroup='', InvocationID='')
                elif action == 'reset-failed':
                    self.assertEqual(grant.active, ['rollback'])
                    self.assertEqual(state['ActiveState'], 'failed')
                    state.update(ActiveState='inactive', ControlGroup='')
                elif running_version == replacement:
                    state.update(ActiveState='failed', MainPID='0', ControlGroup=group, InvocationID='broken')
                    return 1, ''
                else:
                    self.assertEqual(state['ActiveState'], 'inactive')
                    state.update(ActiveState='active', MainPID='43', ControlGroup=group, InvocationID='restored')
                return 0, ''

            self.mocks['prepare'].side_effect = prepare
            self.mocks['stop'].side_effect = self.real_stop
            self.mocks['promote'].side_effect = self.real_promote
            self.mocks['start_and_validate'].side_effect = self.real_start_and_validate
            self.mocks['rollback'].side_effect = self.real_rollback
            self.mocks['health'].return_value = {'server': 'PASS'}
            with (budget.scope(), patch.object(u, 'ROOT', root), patch.object(u, 'validate_release'),
                  patch.object(u, 'authorize_start'), patch.object(u, 'revoke_start'),
                  patch.object(u, 'capture', side_effect=systemctl),
                  patch.object(u, 'service', side_effect=state.copy),
                  patch.object(window, '_service', side_effect=state.copy),
                  patch.object(window, '_processes', return_value={}),
                  patch.object(window, 'cgroup_pids', return_value=set()),
                  patch.object(window, '_read', return_value={'old_runtime': census['runtime'],
                                                             'invocation': 'old', 'live_handles': []}),
                  patch('ce_orca_resume.load', return_value={'entries': []}),
                  patch('ce_orca_resume.hold_owed'),
                  patch.object(window, 'sealed', return_value=True),
                  patch.object(window, 'stopped', return_value=True),
                  patch.object(window, 'after_ready'), patch.object(window, 'ready_owed'),
                  patch.object(window, 'prune_stopped_status') as prune,
                  patch.object(ce_orca, 'record_generation'),
                  self.assertRaisesRegex(ValueError, 'previous release restored and validated')):
                u._transact(u.plan, Mock(), window=drain)

            self.assertEqual(effects, [('stop', previous), ('start', replacement),
                                       ('reset-failed', replacement), ('start', previous)])
            self.assertEqual(current.resolve(), old_release)
            self.assertEqual(marker.read_text(), previous + '\n')
            self.assertEqual(state['InvocationID'], 'restored')
            self.assertEqual(self.journal['phase'], 'rolled-back')
            self.assertEqual(self.journal['rollback'], {'server': 'PASS'})
            self.mocks['health'].assert_called_with(previous, 'old')
            prune.assert_called_once_with(handle)

    def test_uncrossed_drain_deadline_blocks_native_stop_and_settles_journal(self):
        from ce_orca_maintenance import WaitBudget, WaitExpired
        import ce_orca_window as window

        now = [0]
        budget = WaitBudget(60, lambda: now[0], Mock())
        grant = Mock(crossed=False, local_dispatch=True)
        grant.state.return_value = None
        handle = {'id': 'window', 'path': '/fixture/intent.json', 'invocation': 'old'}
        snapshot = {'runtime': 'old-runtime', 'invocation': 'old', 'live_handles': []}
        drain = Mock(drain=True, lifecycle=grant, expected_snapshot=snapshot, return_value=handle)
        drain.stop_check = Mock(side_effect=lambda: now.__setitem__(0, 60))
        service = {'ActiveState': 'active', 'MainPID': '42', 'InvocationID': 'old'}
        self.mocks['stop'].side_effect = self.real_stop
        with (budget.scope(), patch.object(u, 'service', return_value=service),
              patch.object(u, 'capture') as capture, patch.object(u, '_write_journal') as settle,
              patch.object(window, '_read', return_value={'old_runtime': snapshot['runtime'],
                                                         'invocation': 'old', 'live_handles': []}),
              patch('ce_orca_resume.load', return_value={'entries': []}),
              patch.object(window, 'sealed', return_value=True),
              patch.object(window, 'stopped'),
              self.assertRaises(WaitExpired)):
            u._transact(u.plan, drain, window=drain)

        drain.stop_check.assert_called_once_with()
        grant.dispatch.assert_called_once_with(handle, 'stop')
        grant.cross.assert_not_called()
        self.assertFalse(budget.stop_started)
        capture.assert_not_called()
        self.mocks['rollback'].assert_not_called()
        settle.assert_called_once()
        self.assertEqual(settle.call_args.args[1], 'not-stopped')

    def test_pre_stop_drain_refusals_settle_journal_without_rollback_or_final_stop(self):
        from ce_admin_exec import StepError
        from ce_orca_maintenance import WaitBudget
        import ce_orca_window as window

        for code in ('drain_census_unreliable', 'drain_sessions_changed', 'drain_card', 'drain_window'):
            for point in ('gate_window', 'stop_check'):
                with self.subTest(code=code, point=point):
                    now = [0]
                    budget = WaitBudget(60, lambda: now[0], Mock())
                    grant = Mock(crossed=False, local_dispatch=True)
                    grant.state.return_value = None
                    handle = {'id': 'window', 'path': '/fixture/intent.json', 'invocation': 'old'}
                    snapshot = {'runtime': 'old-runtime', 'invocation': 'old', 'live_handles': []}
                    err = StepError(code, 'Orca session census could not be verified at the stop; ask for a new drain card.',
                                    definite=True)
                    if point == 'gate_window':
                        drain = Mock(drain=True, lifecycle=grant, expected_snapshot=snapshot, side_effect=err)
                    else:
                        drain = Mock(drain=True, lifecycle=grant, expected_snapshot=snapshot, return_value=handle)
                        drain.stop_check = Mock(side_effect=err)
                    drain.check = Mock(return_value=None)
                    service = {'ActiveState': 'active', 'MainPID': '42', 'InvocationID': 'old'}
                    self.mocks['stop'].side_effect = self.real_stop
                    self.mocks['rollback'].reset_mock()
                    with (budget.scope(),
                          patch.object(u, 'service', return_value=service),
                          patch.object(u, 'capture') as capture,
                          patch.object(u, '_write_journal') as settle,
                          patch.object(window, '_read', return_value={'old_runtime': snapshot['runtime'],
                                                                     'invocation': 'old', 'live_handles': []}),
                          patch('ce_orca_resume.load', return_value={'entries': []}),
                          patch('ce_orca_resume.hold_owed') as hold_owed,
                          patch.object(window, 'sealed', return_value=True),
                          patch.object(window, 'stopped'),
                          self.assertRaises(StepError) as raised):
                        u._transact(u.plan, drain, window=drain)
                    self.assertEqual(raised.exception.code, code)
                    self.assertTrue(raised.exception.definite)
                    self.assertFalse(budget.stop_started)
                    grant.cross.assert_not_called()
                    capture.assert_not_called()
                    self.mocks['rollback'].assert_not_called()
                    hold_owed.assert_not_called()
                    settle.assert_called_once()
                    self.assertEqual(settle.call_args.args[1], 'not-stopped')

    def test_no_stop_rollback_is_noop_when_old_invocation_still_active(self):
        import ce_orca_window as window

        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            prev_dir = root / 'releases' / 'v1.4.304'
            prev_dir.mkdir(parents=True)
            tx_id = 'a' * 32
            staged_dir = root / 'releases' / ('.update-' + tx_id)
            staged_dir.mkdir()
            (root / 'current').symlink_to(prev_dir)
            (root / 'VERSION').write_text('v1.4.304\n')
            launcher = root / 'orca'
            launcher.symlink_to(str(root / 'current/resources/bin/orca-ide'))
            j = {
                'schema_version': 1,
                'id': tx_id,
                'selected': {'version': 'v1.4.310'},
                'staged': str(staged_dir),
                'previous': 'v1.4.304',
                'old_invocation': 'inv-live-1',
                'policy': {'/etc/systemd/system/orca-serve.service': 'h'},
                'profiles': [],
                'allow_pending': True,
                'launchers': {str(launcher): str(root / 'current/resources/bin/orca-ide')},
                'phase': 'update-failed',
            }
            # Simulate an uncrossed LifecycleGrant (which previously failed rollback with lifecycle_window_unknown).
            grant = Mock(crossed=False, active=[])
            grant.check.side_effect = ValueError('lifecycle_window_unknown')
            grant.effect.side_effect = lambda name: self.fail('no-stop rollback must not claim lifecycle effect ' + name)
            capture_obj = Mock(drain=True, lifecycle=grant)
            svc = {'ActiveState': 'active', 'MainPID': '971', 'InvocationID': 'inv-live-1'}
            self.mocks['health'].return_value = {'server': 'PASS', 'runtime': {'invocation_id': 'inv-live-1'}}
            self.mocks['launchers'].return_value = {launcher: str(root / 'current/resources/bin/orca-ide')}
            with (window.control(capture_obj),
                  patch.object(u, 'ROOT', root),
                  patch.object(u, 'service', return_value=svc),
                  patch.object(u, '_effect_check'),
                  patch.object(u, 'restore_profiles') as restore_profiles,
                  patch('ce_orca_resume.hold_owed') as hold_owed):
                result = self.real_rollback(j)
            self.assertEqual(result['action'], 'no-stop-settled')
            self.assertEqual(result['version'], 'v1.4.304')
            self.assertEqual(j['phase'], 'not-stopped')
            self.assertEqual(j['rollback']['action'], 'no-stop-noop')
            self.assertFalse(staged_dir.exists())
            self.mocks['stop'].assert_not_called()
            self.mocks['start_and_validate'].assert_not_called()
            restore_profiles.assert_not_called()
            hold_owed.assert_not_called()

    def test_update_recover_settles_rollback_failed_journal_without_stopping_orca(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            prev_dir = root / 'releases' / 'v1.4.304'
            prev_dir.mkdir(parents=True)
            tx_id = 'eadc4366b0f8456d9d480b3406a27758'
            staged_dir = root / 'releases' / ('.update-' + tx_id)
            staged_dir.mkdir()
            (root / 'current').symlink_to(prev_dir)
            (root / 'VERSION').write_text('v1.4.304\n')
            launcher = root / 'orca-ide'
            launcher.symlink_to('/opt/orca/current/resources/bin/orca-ide')
            j = {
                'schema_version': 1,
                'id': tx_id,
                'selected': {'version': 'v1.4.310'},
                'staged': str(staged_dir),
                'previous': 'v1.4.304',
                'old_invocation': '16f9b2b4c272407d8056b78f378171c3',
                'policy': {'/etc/systemd/system/orca-serve.service': 'c14bb891'},
                'profiles': [],
                'allow_pending': True,
                'launchers': {str(launcher): '/opt/orca/current/resources/bin/orca-ide'},
                'retired_release': None,
                'phase': 'rollback-failed',
                'update_error': 'StepError: census failed',
                'rollback_error': 'ValueError: lifecycle_window_unknown',
            }
            svc = {'ActiveState': 'active', 'MainPID': '971', 'InvocationID': '16f9b2b4c272407d8056b78f378171c3'}
            self.mocks['read_journal'].return_value = j
            self.mocks['health'].return_value = {'server': 'PASS', 'runtime': {'invocation_id': svc['InvocationID']}}
            self.mocks['launchers'].return_value = {launcher: '/opt/orca/current/resources/bin/orca-ide'}
            with (patch.object(u, 'ROOT', root),
                  patch.object(u, 'service', return_value=svc)):
                result = u.recover()
            self.assertEqual(result['action'], 'no-stop-settled')
            self.assertEqual(result['version'], 'v1.4.304')
            self.assertEqual(j['phase'], 'not-stopped')
            self.assertFalse(staged_dir.exists())
            self.mocks['confirm'].assert_not_called()
            self.mocks['stop'].assert_not_called()
            self.mocks['rollback'].assert_not_called()
            self.mocks['start_and_validate'].assert_not_called()

    def test_no_stop_active_fails_closed_when_stopped_promoted_or_backed_up(self):
        import ce_orca_maintenance as om

        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            prev_dir = root / 'releases' / 'v1.4.304'
            prev_dir.mkdir(parents=True)
            (root / 'current').symlink_to(prev_dir)
            (root / 'VERSION').write_text('v1.4.304\n')
            launcher = root / 'orca'
            launcher.symlink_to('/opt/orca/current/resources/bin/orca-ide')
            base_j = {
                'schema_version': 1,
                'id': 'b' * 32,
                'selected': {'version': 'v1.4.310'},
                'previous': 'v1.4.304',
                'old_invocation': 'inv-1',
                'profiles': [],
                'launchers': {str(launcher): '/opt/orca/current/resources/bin/orca-ide'},
                'phase': 'rollback-failed',
            }
            svc = {'ActiveState': 'active', 'MainPID': '971', 'InvocationID': 'inv-1'}
            ok_health = {'server': 'PASS', 'runtime': {'invocation_id': 'inv-1'}}
            self.mocks['health'].return_value = ok_health
            self.mocks['launchers'].return_value = {launcher: '/opt/orca/current/resources/bin/orca-ide'}
            # Sanity: the complete matching state passes _no_stop_active.
            with patch.object(u, 'ROOT', root), patch.object(u, 'service', return_value=svc):
                self.assertEqual(u._no_stop_active(dict(base_j)), ok_health)
            cases = [
                ('invocation_changed', dict(base_j), dict(svc, InvocationID='inv-2'), None, ok_health),
                ('service_down', dict(base_j), {'ActiveState': 'inactive', 'MainPID': '0', 'InvocationID': ''}, None, ok_health),
                ('profiles_backed_up', dict(base_j, profiles=[{'path': '/x'}]), svc, None, ok_health),
                ('phase_stopping_ambiguous', dict(base_j, phase='stopping'), svc, None, ok_health),
                ('phase_promoting', dict(base_j, phase='promoting'), svc, None, ok_health),
                ('stop_attempted_persisted', dict(base_j, stop_attempted=True), svc, None, ok_health),
                ('health_failed', dict(base_j), svc, ValueError('unhealthy'), ok_health),
                ('health_wrong_invocation', dict(base_j), svc, None, {'server': 'PASS', 'runtime': {'invocation_id': 'inv-2'}}),
                ('schema_version_wrong', dict(base_j, schema_version=2), svc, None, ok_health),
                ('invalid_id', dict(base_j, id='not-hex'), svc, None, ok_health),
                ('missing_profiles', {k: v for k, v in base_j.items() if k != 'profiles'}, svc, None, ok_health),
                ('missing_selected_version', dict(base_j, selected={}), svc, None, ok_health),
                ('partial_launchers', dict(base_j, launchers={}), svc, None, ok_health),
            ]
            for label, journal, service_state, health_err, health_val in cases:
                with self.subTest(case=label):
                    self.mocks['health'].side_effect = health_err
                    self.mocks['health'].return_value = health_val
                    with patch.object(u, 'ROOT', root), patch.object(u, 'service', return_value=service_state):
                        self.assertIsNone(u._no_stop_active(journal))
            self.mocks['health'].side_effect = None
            self.mocks['health'].return_value = ok_health
            # Raw WaitBudget with stop_started=True (even though pre_stop_budget() returns None) fails closed.
            budget = om.WaitBudget(60, lambda: 100.0, lambda **_kw: None)
            budget.stop_started = True
            self.assertIsNone(om.pre_stop_budget())
            with budget.scope(), patch.object(u, 'ROOT', root), patch.object(u, 'service', return_value=svc):
                self.assertIsNone(om.pre_stop_budget())
                self.assertIsNone(u._no_stop_active(dict(base_j)))
            # In-process _STOP_ATTEMPT marked attempted fails closed even if journal copy lacks the flag.
            token = u._STOP_ATTEMPT.set({'journal': base_j, 'attempted': True, 'previous': None})
            try:
                with patch.object(u, 'ROOT', root), patch.object(u, 'service', return_value=svc):
                    self.assertIsNone(u._no_stop_active(dict(base_j)))
            finally:
                u._STOP_ATTEMPT.reset(token)
            # Invocation changing between pre-health and post-health service check fails closed.
            svc_seq = iter([svc, dict(svc, InvocationID='inv-2')])
            with patch.object(u, 'ROOT', root), patch.object(u, 'service', side_effect=lambda: next(svc_seq)):
                self.assertIsNone(u._no_stop_active(dict(base_j)))
            # Promoted target release directory on disk must also fail closed.
            (root / 'releases' / 'v1.4.310').mkdir()
            with patch.object(u, 'ROOT', root), patch.object(u, 'service', return_value=svc):
                self.assertIsNone(u._no_stop_active(base_j))

    def test_stop_timeout_on_active_old_invocation_blocks_no_stop_settlement_in_rollback_and_recover(self):
        import ce_orca_maintenance as om
        import ce_orca_window as window

        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory) / 'orca'
            state_dir = pathlib.Path(directory) / 'journal'
            public_state = pathlib.Path(directory) / 'update-status.json'
            prev_dir = root / 'releases' / 'v1.4.304'
            prev_dir.mkdir(parents=True)
            (root / 'current').symlink_to(prev_dir)
            (root / 'VERSION').write_text('v1.4.304\n')
            launcher = root / 'orca'
            launcher.symlink_to(str(root / 'current/resources/bin/orca-ide'))
            staged_dir = root / 'releases' / '.update-staged'
            staged_dir.mkdir()
            svc = {'ActiveState': 'active', 'MainPID': '971', 'InvocationID': 'inv-live-1',
                   'ControlGroup': '/system.slice/orca-serve.service'}
            ok_health = {'server': 'PASS', 'runtime': {'invocation_id': 'inv-live-1'}}
            budget = om.WaitBudget(60, lambda: 100.0, lambda **_kw: None)
            grant = Mock(crossed=False, local_dispatch=True, wait_budget=budget)
            grant.state.return_value = None
            handle = {'id': 'window', 'path': '/fixture/intent.json', 'invocation': 'inv-live-1'}
            snapshot = {'runtime': 'rt-1', 'invocation': 'inv-live-1', 'live_handles': []}
            drain = Mock(drain=True, lifecycle=grant, expected_snapshot=snapshot, return_value=handle)
            drain.check = Mock(return_value=None)
            events = []
            drain.stop_check = Mock(side_effect=lambda: events.append('stop_check'))
            real_lstat = pathlib.Path.lstat
            real_stat = os.stat
            real_write_journal = u._write_journal

            def spy_write_journal(*args, **kwargs):
                events.append('write_journal')
                return real_write_journal(*args, **kwargs)

            def timeout_stop(argv, timeout=60):
                if argv == ['systemctl', 'stop', 'orca-serve.service']:
                    events.append('systemctl_stop')
                    raise subprocess.TimeoutExpired(argv, timeout)
                return 0, ''

            self.mocks['prepare'].return_value = staged_dir
            self.mocks['installed'].return_value = {
                'version': 'v1.4.304', 'runtime': {'invocation_id': 'inv-live-1'},
                'release': str(prev_dir), 'service': 'active',
            }
            self.mocks['plan'].return_value = {
                'current': self.mocks['installed'].return_value,
                'latest': {'version': 'v1.4.310', 'size': 3, 'sha256': 'a' * 64, 'url': 'https://example.invalid/a'},
                'action': 'update',
            }
            self.mocks['launchers'].return_value = {launcher: str(root / 'current/resources/bin/orca-ide')}
            self.mocks['health'].return_value = ok_health
            with contextlib.ExitStack() as stack:
                for ctx in (
                    budget.scope(),
                    patch.object(u, 'ROOT', root),
                    patch.object(u, 'STATE', state_dir),
                    patch.object(u, 'PUBLIC_STATE', public_state),
                    patch.object(u, 'save', side_effect=self.real_save),
                    patch.object(u, '_write_journal', side_effect=spy_write_journal),
                    patch.object(u, 'read_journal', side_effect=self.real_read_journal),
                    patch.object(u, 'stop', side_effect=self.real_stop),
                    patch.object(u, 'rollback', side_effect=self.real_rollback),
                    patch.object(u, 'boot_id', return_value='boot'),
                    patch.object(u, 'process_stamp', return_value=1),
                    patch.object(u, 'service', return_value=svc),
                    patch.object(u, '_probe_capture', side_effect=timeout_stop),
                    patch.object(u.os, 'stat', side_effect=lambda p, *a, **kw: _root_owned(real_stat(p, *a, **kw))),
                    patch.object(pathlib.Path, 'lstat', autospec=True, side_effect=lambda p: _root_owned(real_lstat(p))),
                    patch.object(window, '_read', return_value={'old_runtime': 'rt-1', 'invocation': 'inv-live-1', 'live_handles': []}),
                    patch('ce_orca_resume.load', return_value={'entries': []}),
                    patch('ce_orca_resume.hold_owed'),
                    patch.object(window, 'sealed', return_value=True),
                    patch.object(window, 'stopped'),
                    patch.object(window, 'lifecycle_check'),
                ):
                    stack.enter_context(ctx)
                settle_spy = stack.enter_context(patch.object(u, '_settle_no_stop', wraps=u._settle_no_stop))
                with self.assertRaisesRegex(ValueError, 'Update and rollback failed'):
                    u._transact(u.plan, drain, window=drain)
                settle_spy.assert_not_called()
                # No journal disk writes may happen between the final stop_check and systemctl stop.
                first_check = events.index('stop_check')
                first_stop = events.index('systemctl_stop')
                self.assertNotIn('write_journal', events[first_check:first_stop])
                self.assertTrue(budget.stop_started)
                self.assertTrue(staged_dir.exists())
                persisted = u.read_journal()
                self.assertIsNotNone(persisted)
                self.assertTrue(persisted.get('stop_attempted'))
                self.assertEqual(persisted.get('phase'), 'rollback-failed')
                # A later recovery pass must ALSO refuse no-stop settlement on the persisted journal.
                self.assertIsNone(u._no_stop_active(persisted))

    def test_cancel_during_stop_timeout_persists_stop_attempted_and_blocks_no_stop_recovery(self):
        import ce_orca_maintenance as om
        import ce_orca_window as window

        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory) / 'orca'
            state_dir = pathlib.Path(directory) / 'journal'
            public_state = pathlib.Path(directory) / 'update-status.json'
            prev_dir = root / 'releases' / 'v1.4.304'
            prev_dir.mkdir(parents=True)
            (root / 'current').symlink_to(prev_dir)
            (root / 'VERSION').write_text('v1.4.304\n')
            launcher = root / 'orca'
            launcher.symlink_to(str(root / 'current/resources/bin/orca-ide'))
            staged_dir = root / 'releases' / '.update-staged'
            staged_dir.mkdir()
            svc = {'ActiveState': 'active', 'MainPID': '971', 'InvocationID': 'inv-live-1',
                   'ControlGroup': '/system.slice/orca-serve.service'}
            ok_health = {'server': 'PASS', 'runtime': {'invocation_id': 'inv-live-1'}}
            budget = om.WaitBudget(60, lambda: 100.0, lambda **_kw: None)
            grant = Mock(crossed=False, local_dispatch=True, wait_budget=budget)
            grant.state.return_value = None
            handle = {'id': 'window', 'path': '/fixture/intent.json', 'invocation': 'inv-live-1'}
            snapshot = {'runtime': 'rt-1', 'invocation': 'inv-live-1', 'live_handles': []}
            drain = Mock(drain=True, lifecycle=grant, expected_snapshot=snapshot, return_value=handle)
            drain.check = Mock(return_value=None)
            events = []
            drain.stop_check = Mock(side_effect=lambda: events.append('stop_check'))
            cancelled = [False]
            real_lstat = pathlib.Path.lstat
            real_stat = os.stat
            real_write_journal = u._write_journal

            def spy_write_journal(*args, **kwargs):
                events.append('write_journal')
                return real_write_journal(*args, **kwargs)

            def lifecycle_check(*, mutating=False):
                if cancelled[0]:
                    raise ValueError('lifecycle_source_changed')

            def timeout_and_cancel(argv, timeout=60):
                if argv == ['systemctl', 'stop', 'orca-serve.service']:
                    events.append('systemctl_stop')
                    cancelled[0] = True
                    raise subprocess.TimeoutExpired(argv, timeout)
                return 0, ''

            self.mocks['prepare'].return_value = staged_dir
            self.mocks['installed'].return_value = {
                'version': 'v1.4.304', 'runtime': {'invocation_id': 'inv-live-1'},
                'release': str(prev_dir), 'service': 'active',
            }
            self.mocks['plan'].return_value = {
                'current': self.mocks['installed'].return_value,
                'latest': {'version': 'v1.4.310', 'size': 3, 'sha256': 'a' * 64, 'url': 'https://example.invalid/a'},
                'action': 'update',
            }
            self.mocks['launchers'].return_value = {launcher: str(root / 'current/resources/bin/orca-ide')}
            self.mocks['health'].return_value = ok_health
            with contextlib.ExitStack() as stack:
                for ctx in (
                    budget.scope(),
                    patch.object(u, 'ROOT', root),
                    patch.object(u, 'STATE', state_dir),
                    patch.object(u, 'PUBLIC_STATE', public_state),
                    patch.object(u, 'save', side_effect=self.real_save),
                    patch.object(u, '_write_journal', side_effect=spy_write_journal),
                    patch.object(u, 'read_journal', side_effect=self.real_read_journal),
                    patch.object(u, 'stop', side_effect=self.real_stop),
                    patch.object(u, 'rollback', side_effect=self.real_rollback),
                    patch.object(u, 'boot_id', return_value='boot'),
                    patch.object(u, 'process_stamp', return_value=1),
                    patch.object(u, 'service', return_value=svc),
                    patch.object(u, '_probe_capture', side_effect=timeout_and_cancel),
                    patch.object(u.os, 'stat', side_effect=lambda p, *a, **kw: _root_owned(real_stat(p, *a, **kw))),
                    patch.object(pathlib.Path, 'lstat', autospec=True, side_effect=lambda p: _root_owned(real_lstat(p))),
                    patch.object(window, '_read', return_value={'old_runtime': 'rt-1', 'invocation': 'inv-live-1', 'live_handles': []}),
                    patch('ce_orca_resume.load', return_value={'entries': []}),
                    patch('ce_orca_resume.hold_owed'),
                    patch.object(window, 'sealed', return_value=True),
                    patch.object(window, 'stopped'),
                    patch.object(window, 'lifecycle_check', side_effect=lifecycle_check),
                ):
                    stack.enter_context(ctx)
                settle_spy = stack.enter_context(patch.object(u, '_settle_no_stop', wraps=u._settle_no_stop))
                with self.assertRaisesRegex(ValueError, 'Update and rollback failed'):
                    u._transact(u.plan, drain, window=drain)
                settle_spy.assert_not_called()
                first_check = events.index('stop_check')
                first_stop = events.index('systemctl_stop')
                self.assertNotIn('write_journal', events[first_check:first_stop])
                persisted = u.read_journal()
                self.assertIsNotNone(persisted)
                self.assertTrue(persisted.get('stop_attempted'))
                self.assertEqual(persisted.get('phase'), 'rollback-failed')
                # Even on a fresh recovery pass with healthy old invocation, no-stop settlement stays blocked.
                self.assertIsNone(u._no_stop_active(persisted))

    def test_bare_stopping_journal_preserves_stop_ambiguity_across_failed_recovery_retry(self):
        import ce_orca_window as window

        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory) / 'orca'
            state_dir = pathlib.Path(directory) / 'journal'
            public_state = pathlib.Path(directory) / 'update-status.json'
            prev_dir = root / 'releases' / 'v1.4.304'
            prev_dir.mkdir(parents=True)
            (root / 'current').symlink_to(prev_dir)
            (root / 'VERSION').write_text('v1.4.304\n')
            launcher = root / 'orca'
            launcher.symlink_to(str(root / 'current/resources/bin/orca-ide'))
            tx_id = 'e' * 32
            staged_dir = root / 'releases' / ('.update-' + tx_id)
            staged_dir.mkdir()
            svc = {'ActiveState': 'active', 'MainPID': '971', 'InvocationID': 'inv-live-1',
                   'ControlGroup': '/system.slice/orca-serve.service'}
            ok_health = {'server': 'PASS', 'runtime': {'invocation_id': 'inv-live-1'}}
            bare_stopping = {
                'schema_version': 1,
                'id': tx_id,
                'selected': {'version': 'v1.4.310'},
                'staged': str(staged_dir),
                'previous': 'v1.4.304',
                'old_invocation': 'inv-live-1',
                'policy': {},
                'profiles': [],
                'allow_pending': True,
                'launchers': {str(launcher): str(root / 'current/resources/bin/orca-ide')},
            }
            real_lstat = pathlib.Path.lstat
            real_stat = os.stat
            self.mocks['health'].return_value = ok_health
            self.mocks['launchers'].return_value = {launcher: str(root / 'current/resources/bin/orca-ide')}
            with contextlib.ExitStack() as stack:
                for ctx in (
                    patch.object(u, 'ROOT', root),
                    patch.object(u, 'STATE', state_dir),
                    patch.object(u, 'PUBLIC_STATE', public_state),
                    patch.object(u, 'save', side_effect=self.real_save),
                    patch.object(u, 'read_journal', side_effect=self.real_read_journal),
                    patch.object(u, 'stop', side_effect=self.real_stop),
                    patch.object(u, 'rollback', side_effect=self.real_rollback),
                    patch.object(u, 'boot_id', return_value='boot'),
                    patch.object(u, 'process_stamp', return_value=1),
                    patch.object(u, 'service', return_value=svc),
                    patch.object(u, '_effect_check'),
                    patch.object(u.os, 'stat', side_effect=lambda p, *a, **kw: _root_owned(real_stat(p, *a, **kw))),
                    patch.object(pathlib.Path, 'lstat', autospec=True, side_effect=lambda p: _root_owned(real_lstat(p))),
                    patch.object(window, 'service_state', return_value=('up', svc)),
                    patch.object(window, 'lifecycle_check'),
                    patch('ce_orca_resume.hold_owed'),
                    patch('ce_stage_d.assert_no_hold'),
                ):
                    stack.enter_context(ctx)
                # 1. Forward update left a bare 'stopping' journal (e.g. interrupted at native stop).
                u.save(bare_stopping, 'stopping')
                self.assertIsNone(u._no_stop_active(u.read_journal()))
                # 2. First recovery fails before stopping (no sealed manifest) and writes 'rollback-failed'.
                with self.assertRaisesRegex(ValueError, 'Recovery failed'):
                    u.recover()
                after_first = u.read_journal()
                self.assertEqual(after_first['phase'], 'rollback-failed')
                self.assertTrue(after_first.get('stop_ambiguous'))
                # 3. A second recovery MUST still refuse no-stop settlement on that same healthy invocation.
                self.assertIsNone(u._no_stop_active(after_first))
                self.assertTrue(staged_dir.exists())

    def test_recover_governed_busy_at_first_gate_on_stop_attempted_journal_does_not_final_stop(self):
        import ce_orca_maintenance as om
        import ce_orca_window as window

        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory) / 'orca'
            prev_dir = root / 'releases' / 'v1.4.304'
            prev_dir.mkdir(parents=True)
            (root / 'current').symlink_to(prev_dir)
            (root / 'VERSION').write_text('v1.4.304\n')
            launcher = root / 'orca'
            launcher.symlink_to(str(root / 'current/resources/bin/orca-ide'))
            prior_journal = {
                'schema_version': 1,
                'id': 'f' * 32,
                'selected': {'version': 'v1.4.310'},
                'previous': 'v1.4.304',
                'old_invocation': 'inv-live-1',
                'policy': {'/etc/systemd/system/orca-serve.service': 'h'},
                'profiles': [],
                'allow_pending': True,
                'launchers': {str(launcher): str(root / 'current/resources/bin/orca-ide')},
                'phase': 'rollback-failed',
                'stop_attempted': True,
            }
            svc = {'ActiveState': 'active', 'MainPID': '971', 'InvocationID': 'inv-live-1',
                   'ControlGroup': '/system.slice/orca-serve.service'}
            budget = om.WaitBudget(60, lambda: 100.0, lambda **_kw: None)
            grant = Mock(crossed=False, wait_budget=budget)
            effects = []
            grant.effect.side_effect = lambda name: (effects.append(name), contextlib.nullcontext())[1]
            gate = Mock(drain=False, lifecycle=grant, side_effect=om.Busy('new work at first gate'))
            gate.check = Mock(return_value=None)
            gate.stop_check = Mock(return_value=None)
            self.mocks['read_journal'].return_value = prior_journal
            self.mocks['launchers'].return_value = {launcher: str(root / 'current/resources/bin/orca-ide')}
            self.mocks['health'].return_value = {'server': 'PASS', 'runtime': {'invocation_id': 'inv-live-1'}}
            with contextlib.ExitStack() as stack:
                for ctx in (
                    budget.scope(),
                    patch.object(u, 'governed_admin'),
                    patch.object(u, 'ROOT', root),
                    patch.object(u, 'service', return_value=svc),
                    patch.object(u, 'stop', side_effect=self.real_stop),
                    patch.object(u, 'rollback', side_effect=self.real_rollback),
                    patch.object(window, 'lifecycle_check'),
                    patch.object(window, 'service_state', return_value=('up', svc)),
                ):
                    stack.enter_context(ctx)
                native_calls = stack.enter_context(patch.object(u, '_probe_capture', return_value=(0, '')))
                hold_owed = stack.enter_context(patch('ce_orca_resume.hold_owed'))
                with self.assertRaises(om.Busy):
                    u.recover_governed(gate)
                self.assertEqual(native_calls.call_args_list, [])
                self.assertNotIn('final-stop', effects)
                hold_owed.assert_not_called()

    def test_no_stop_recovery_restores_prior_accepted_appimage_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory) / 'orca'
            state_dir = pathlib.Path(directory) / 'journal'
            public_state = pathlib.Path(directory) / 'update-status.json'
            prev_dir = root / 'releases' / 'v1.4.304'
            prev_dir.mkdir(parents=True)
            (root / 'current').symlink_to(prev_dir)
            (root / 'VERSION').write_text('v1.4.304\n')
            launcher = root / 'orca'
            launcher.symlink_to(str(root / 'current/resources/bin/orca-ide'))
            prev_selected = {'version': 'v1.4.304', 'size': 12345, 'sha256': 'c' * 64}
            prev_journal = {
                'schema_version': 1,
                'id': '1' * 32,
                'selected': prev_selected,
                'previous': 'v1.4.299',
                'old_invocation': 'inv-older',
                'profiles': [],
                'launchers': {str(launcher): str(root / 'current/resources/bin/orca-ide')},
            }
            svc = {'ActiveState': 'active', 'MainPID': '971', 'InvocationID': 'inv-live-1'}
            ok_health = {'server': 'PASS', 'runtime': {'invocation_id': 'inv-live-1'}}
            real_lstat = pathlib.Path.lstat
            real_stat = os.stat
            self.mocks['health'].return_value = ok_health
            self.mocks['launchers'].return_value = {launcher: str(root / 'current/resources/bin/orca-ide')}
            with contextlib.ExitStack() as stack:
                for ctx in (
                    patch.object(u, 'ROOT', root),
                    patch.object(u, 'STATE', state_dir),
                    patch.object(u, 'PUBLIC_STATE', public_state),
                    patch.object(u, 'save', side_effect=self.real_save),
                    patch.object(u, 'read_journal', side_effect=self.real_read_journal),
                    patch.object(u, 'rollback', side_effect=self.real_rollback),
                    patch.object(u, 'boot_id', return_value='boot'),
                    patch.object(u, 'process_stamp', return_value=1),
                    patch.object(u, 'service', return_value=svc),
                    patch.object(u, '_effect_check'),
                    patch.object(u, 'native_path'),
                    patch.object(u.os, 'stat', side_effect=lambda p, *a, **kw: _root_owned(real_stat(p, *a, **kw))),
                    patch.object(pathlib.Path, 'lstat', autospec=True, side_effect=lambda p: _root_owned(real_lstat(p))),
                ):
                    stack.enter_context(ctx)
                # 1. Persist prior accepted release and verify accepted_appimage succeeds.
                u.save(prev_journal, 'accepted')
                self.assertEqual(u.accepted_appimage('v1.4.304'), prev_selected)
                # 2. Simulate an interrupted second update that bound previous_journal and never stopped Orca.
                tx2_id = '2' * 32
                staged_dir = root / 'releases' / ('.update-' + tx2_id)
                staged_dir.mkdir()
                tx2 = {
                    'schema_version': 1,
                    'id': tx2_id,
                    'selected': {'version': 'v1.4.310', 'size': 23456, 'sha256': 'd' * 64},
                    'staged': str(staged_dir),
                    'previous': 'v1.4.304',
                    'old_invocation': 'inv-live-1',
                    'policy': {},
                    'profiles': [],
                    'launchers': {str(launcher): str(root / 'current/resources/bin/orca-ide')},
                    'previous_journal': u._bind_previous_journal(prev_journal),
                }
                self.assertIsNotNone(tx2['previous_journal'])
                u.save(tx2, 'rollback-failed')
                with self.assertRaisesRegex(ValueError, 'No accepted AppImage receipt'):
                    u.accepted_appimage('v1.4.304')
                # 3. Recover without stopping Orca -> settles tx2 AND restores prior accepted_appimage receipt!
                result = u.recover()
                self.assertEqual(result['action'], 'no-stop-settled')
                self.assertEqual(result['version'], 'v1.4.304')
                self.assertFalse(staged_dir.exists())
                self.mocks['stop'].assert_not_called()
                self.assertEqual(json.loads((state_dir / (tx2_id + '.json')).read_text())['phase'], 'not-stopped')
                self.assertEqual(u.read_journal()['id'], prev_journal['id'])
                self.assertEqual(u.accepted_appimage('v1.4.304'), prev_selected)

    def test_retention_runs_after_acceptance_and_cannot_roll_back_on_failure(self):
        import ce_retention
        for failed in (False, True):
            with self.subTest(failed=failed):
                def prune():
                    self.assertEqual(self.journal['phase'], 'accepted')
                    self.assertGreater(u._MANAGEMENT_DEPTH, 0)
                    self.assertTrue(u._UPDATING)
                    if failed:
                        raise OSError('prune failed')
                    return {'kept': [], 'removed': [], 'would_remove': [], 'blocked': [], 'bytes_removed': 4096}
                with patch.object(ce_retention, 'prune_orca_after_update', side_effect=prune), \
                     patch.object(u, '_note_lock'):
                    result = u.apply()
                self.assertEqual(result['action'], 'updated')
                self.assertEqual(bool(result['retention']['blocked']), failed)
                self.mocks['rollback'].assert_not_called()

    def test_retention_report_write_failure_cannot_fail_accepted_update(self):
        import ce_retention
        saved = self.save_mock.side_effect
        def save(j, phase):
            if 'retention' in j:
                raise OSError('full disk writing prune report')
            saved(j, phase)
        with patch.object(ce_retention, 'prune_orca_after_update', return_value={
                'kept': [], 'removed': [], 'would_remove': [], 'blocked': [], 'bytes_removed': 0}), \
             patch.object(u, 'save', side_effect=save), patch.object(u, '_note_lock'):
            result = u.apply()
        self.assertEqual(result['action'], 'updated')
        self.assertTrue(result['retention']['blocked'])
        self.mocks['rollback'].assert_not_called()

    def test_unverified_and_noop_updates_never_call_retention(self):
        import ce_retention
        with patch.object(ce_retention, 'prune_orca_after_update') as prune:
            self.report['action'] = 'current'
            u.apply()
            prune.assert_not_called()
            self.report['action'] = 'update'
            self.mocks['start_and_validate'].side_effect = ValueError('unhealthy')
            with self.assertRaises(ValueError):
                u.apply()
            prune.assert_not_called()

    def test_an_accepted_update_records_orca_in_the_machine_lock(self):
        # 2026-10-06 live: Hermes's Orca update left the lock at v1.4.219 while v1.4.221 ran.
        with patch.object(u, '_note_lock') as note:
            u.apply()
        note.assert_called_once_with(self.report['latest']['version'])
        self.mocks['start_and_validate'].side_effect = ValueError('new runtime')
        with patch.object(u, '_note_lock') as note, self.assertRaises(ValueError):
            u.apply()                                     # the rollback itself is mocked here: nothing recorded
        note.assert_not_called()

    def test_success_and_separate_client_verdict(self):
        result = u.apply()
        self.assertEqual(result['action'], 'updated')
        self.assertEqual(result['client_reconnect'], 'NOT_TESTED')
        self.assertEqual(self.journal['phase'], 'accepted')
        self.mocks['rollback'].assert_not_called()
        self.mocks['confirm'].assert_called_once()

    def test_pin_inspection_offers_the_accepted_upgrade_bytes_when_github_disappears(self):
        import ce_retention
        import ce_toolchain

        selected = self.report['latest']
        tag = selected['version']
        old_tag = self.current['version']
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory) / 'orca'
            release, previous = (root / 'releases' / version for version in (tag, old_tag))
            release.mkdir(parents=True)
            previous.mkdir()
            current, marker = root / 'current', root / 'VERSION'
            current.symlink_to(previous)
            marker.write_text(old_tag + '\n')
            staged = root / 'image'

            def prepare(descriptor, transaction_id):
                u.download(descriptor, staged)
                return staged

            def promote(journal):
                current.unlink()
                current.symlink_to(release)
                marker.write_text(journal['selected']['version'] + '\n')

            self.mocks['prepare'].side_effect = prepare
            self.mocks['promote'].side_effect = promote
            real_lstat, real_stat = pathlib.Path.lstat, os.stat
            doc = {'orca': old_tag, 'orca_size': 1, 'orca_sha256': '0' * 64}
            newer = [{'path': ['orca'], 'candidate': tag}]
            with (
                patch.object(u, 'ROOT', root),
                patch.object(u, 'STATE', root / 'journal'),
                patch.object(u, 'PUBLIC_STATE', root / 'update-status.json'),
                patch.object(u, 'boot_id', return_value='fixture'),
                patch.object(u, 'process_stamp', return_value=1),
                patch.object(u.os, 'stat', side_effect=lambda p, *a, **kw: _root_owned(real_stat(p, *a, **kw))),
                patch.object(pathlib.Path, 'lstat', autospec=True, side_effect=lambda p: _root_owned(real_lstat(p))),
                patch.object(u, 'save', side_effect=self.real_save),
                patch.object(u, '_note_lock'),
                patch.object(ce_retention, 'prune_orca_after_update', return_value={}),
                patch.object(u, 'require_unsquashfs'),
                patch.object(u, 'appimage_version', return_value=tag),
            ):
                with patch.object(u, 'response', return_value=io.BytesIO(b'abc')) as request:
                    self.assertEqual(u.apply()['action'], 'updated')
                request.assert_called_once_with(selected['url'], image_timing=ANY)
                self.assertEqual(staged.read_bytes(), b'abc')

                tag_url = u.API.rsplit('/', 1)[0] + '/tags/' + tag
                for payload in (b'abc', b'abd'):
                    unavailable = HTTPError(tag_url, 404, 'not found', None, io.BytesIO())
                    with patch.object(u, 'response', side_effect=[unavailable, io.BytesIO(payload)]) as request:
                        offered, errors = ce_toolchain.derived_pins(doc, newer)
                    self.assertEqual([call.args[0] for call in request.call_args_list], [tag_url, u.VENDOR])
                    if payload == b'abc':
                        self.assertEqual(errors, [])
                        self.assertEqual({pin['path'][0]: pin['candidate'] for pin in offered},
                                         {'orca_size': 3, 'orca_sha256': hashlib.sha256(payload).hexdigest()})
                    else:
                        self.assertEqual(offered, [])
                        self.assertIn('differs from the accepted install', errors[0])

    def test_true_noop_does_not_prepare_confirm_or_write(self):
        self.report['action'] = 'current'
        self.assertEqual(u.apply()['action'], 'current')
        for name in ('prepare', 'confirm', 'stop', 'backup_profiles', 'promote'):
            self.mocks[name].assert_not_called()
        self.assertIsNone(self.journal)

    def test_prepare_checks_authority_without_a_census_then_calls_the_pre_stop_gate_once(self):
        import ce_orca_maintenance as maintenance

        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory) / 'orca'
            (root / 'releases').mkdir(parents=True)
            release_checks = []

            def extract(args, **kwargs):
                release = pathlib.Path(args[-2]) / 'squashfs-root'
                release.mkdir()
                ReleaseTests.make_release(self, release)
                for index in range(300):
                    (release / f'fixture-{index}').touch(mode=0o600)

            def chown(path, uid, gid):
                if path.is_relative_to(root / 'releases'):
                    self.assertEqual((uid, gid), (0, 0))
                    release_checks.append(authority.call_count)

            def gate_check():
                census.assert_not_called()
                drain_census.assert_not_called()
                self.window.assert_not_called()
                full_check.assert_not_called()
                self.mocks['stop'].assert_not_called()
                self.assertGreater(len(release_checks), 300)
                self.assertEqual(len(set(release_checks)), 1)
                self.assertGreater(release_checks[0], 0)
                self.assertGreater(authority.call_count, release_checks[0])

            gate = Mock(side_effect=gate_check)
            with (
                patch.object(u, 'ROOT', root),
                patch.object(u, 'STAGING', root / 'staging'),
                patch.object(u, 'uidgid', return_value=(os.getuid(), os.getgid())),
                patch.object(u, 'response', return_value=io.BytesIO(b'abc')),
                patch.object(u, '_run_checked', side_effect=extract),
                patch.object(u, 'as_owner', side_effect=lambda args: args),
                patch.object(u, 'cli_version', return_value=self.report['latest']['version']),
                patch.object(u.os, 'chown', side_effect=chown),
                patch.object(u, '_preparation_check', wraps=u._preparation_check) as authority,
                patch.object(u, '_effect_check', wraps=u._effect_check) as full_check,
                patch.object(maintenance, 'inventory') as census,
                patch.object(maintenance, 'drain_census') as drain_census,
                patch.object(u, 'governed_admin'),
                patch.object(u, 'select', return_value=self.report['latest']),
            ):
                self.mocks['prepare'].side_effect = self.real_prepare
                self.assertEqual(u.apply_governed('latest', gate)['action'], 'updated')
            gate.assert_called_once_with()
            self.mocks['stop'].assert_called_once_with()
            staged = self.mocks['prepare'].call_args.args[1]
            self.assertEqual(stat.S_IMODE((root / 'releases' / ('.update-' + staged)).stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE((root / 'releases' / ('.update-' + staged) / 'fixture-0').stat().st_mode), 0o644)

    def test_incomplete_transaction_blocks_new_update(self):
        self.mocks['read_journal'].return_value = {'phase': 'promoting'}
        with self.assertRaises(ValueError): u.apply()
        self.mocks['prepare'].assert_not_called()

    def test_prepare_or_drain_refusal_never_stops(self):
        for name in ('prepare', 'confirm'):
            with self.subTest(name=name):
                self.mocks[name].side_effect = ValueError('refused')
                with self.assertRaises(ValueError): u.apply()
                self.mocks['stop'].assert_not_called()
                self.mocks[name].side_effect = None

    def test_governed_deadline_at_the_native_stop_gate_leaves_the_old_receipt(self):
        import ce_orca_maintenance as maintenance
        import ce_orca_window

        now = [1000]
        budget = maintenance.WaitBudget(60, lambda: now[0], lambda **_fields: None)
        previous = {'id': 'a' * 32, 'phase': 'accepted'}
        self.mocks['read_journal'].return_value = previous
        service = {'ActiveState': 'active', 'InvocationID': 'old', 'MainPID': '42'}

        def gate():
            now[0] = 1060
            budget.remaining()

        gate.check = lambda: None
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(u, 'governed_admin'),
            patch.object(u, 'select'),
            patch.object(u, 'service', return_value=service),
            patch.object(u, 'checked_command') as command,
            patch.object(u, '_write_journal', side_effect=self.settle_no_stop),
            patch.object(ce_orca_window, 'lifecycle_check'),
            budget.scope(),
        ):
            staged = pathlib.Path(directory) / 'staged'
            staged.mkdir()
            self.mocks['prepare'].return_value = staged
            self.mocks['stop'].side_effect = self.real_stop
            with self.assertRaises(maintenance.WaitExpired):
                u.apply_governed('latest', gate)
            self.assertFalse(staged.exists())
        self.assertEqual(self.calls, ['stopping', 'not-stopped', 'accepted'])
        self.assertEqual(self.journal, previous)
        command.assert_not_called()
        self.mocks['rollback'].assert_not_called()

    def settle_no_stop(self, j, phase, *, write, previous):
        self.assertIs(write, u._native_atomic)
        self.save_mock(j, phase)
        self.save_mock(previous, previous['phase'])

    def test_governed_stop_can_finish_after_the_wait_deadline(self):
        import ce_orca_maintenance as maintenance
        import ce_orca_window

        now = [1000]
        budget = maintenance.WaitBudget(60, lambda: now[0], lambda **_fields: None)

        def native(argv, timeout):
            self.assertEqual(argv, ['systemctl', 'stop', 'orca-serve.service'])
            self.assertEqual(timeout, 90)
            now[0] = 1065
            return 0, ''

        def start(*_args):
            u._effect_check()
            return {'server': 'PASS'}

        self.mocks['stop'].side_effect = lambda: u.checked_command(
            ['systemctl', 'stop', 'orca-serve.service'], timeout=90)
        self.mocks['start_and_validate'].side_effect = start
        with (
            patch.object(u, 'governed_admin'),
            patch.object(u, 'select'),
            patch.object(u, 'capture', side_effect=native),
            patch.object(ce_orca_window, 'lifecycle_check'),
            patch('ce_retention.prune_orca_after_update', return_value={}),
            patch.object(u, '_note_lock'),
            budget.scope(),
        ):
            result = u.apply_governed('latest', lambda: None)
        self.assertEqual(result['action'], 'updated')
        self.assertEqual(self.journal['phase'], 'accepted')
        self.mocks['rollback'].assert_not_called()

    def test_policy_drift_refuses_before_the_first_stop(self):
        self.mocks['_prepare_policy'].side_effect = self.real_prepare_policy
        self.mocks['start_and_validate'].side_effect = self.real_start_and_validate
        with patch.object(ce_orca, 'reconcile', side_effect=ValueError('policy_drift')) as policy:
            with self.assertRaises(ValueError):
                u.apply()
        policy.assert_called_once()
        self.mocks['stop'].assert_not_called()

    def test_post_stop_policy_mismatch_routes_to_existing_rollback_without_rewrite(self):
        self.mocks['start_and_validate'].side_effect = self.real_start_and_validate
        def verify(*args, **kwargs):
            if self.mocks['stop'].called:
                raise ValueError('policy changed after the stop')
        self.mocks['assert_policy'].side_effect = verify
        with patch.object(ce_orca, 'reconcile') as write, \
                self.assertRaisesRegex(ValueError, 'previous release restored'):
            u.apply()
        self.mocks['_prepare_policy'].assert_called_once()
        self.mocks['stop'].assert_called_once()
        self.mocks['rollback'].assert_called_once()
        write.assert_not_called()

    def test_changed_runtime_refuses_before_stop(self):
        self.mocks['installed'].return_value = {'version': 'different'}
        with self.assertRaises(ValueError): u.apply()
        self.mocks['stop'].assert_not_called()

    def test_failure_and_interrupt_at_each_mutating_step_rolls_back(self):
        for name in ('stop', 'backup_profiles', 'promote', 'start_and_validate'):
            for error in (ValueError('failure'), KeyboardInterrupt()):
                with self.subTest(name=name, error=type(error).__name__):
                    self.mocks[name].side_effect = error
                    with self.assertRaisesRegex(ValueError, 'previous release restored'): u.apply()
                    self.assertIn('update-failed', self.calls)
                    self.mocks['rollback'].assert_called()
                    self.mocks[name].side_effect = None

    def test_failed_rollback_reports_both_and_attempts_stop(self):
        self.mocks['start_and_validate'].side_effect = ValueError('new runtime')
        self.mocks['rollback'].side_effect = ValueError('old runtime')
        with self.assertRaisesRegex(ValueError, 'Update and rollback failed'): u.apply()
        self.assertEqual(self.journal['phase'], 'rollback-failed')
        self.assertIn('update_error', self.journal)
        self.assertIn('rollback_error', self.journal)
        self.assertGreaterEqual(self.mocks['stop'].call_count, 2)

    def test_failed_failure_journal_does_not_skip_rollback(self):
        self.mocks['start_and_validate'].side_effect = ValueError('new runtime failed')
        self.save_mock.side_effect = [None, OSError('full filesystem')]
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaisesRegex(ValueError, 'previous release restored'):
            u.apply()
        self.mocks['rollback'].assert_called_once()

    def test_recovery_requires_confirmation_and_no_network(self):
        self.mocks['read_journal'].return_value = {'phase': 'promoting', 'policy': {'unit': 'hash'}}
        u.recover()
        self.mocks['confirm'].assert_called_once()
        self.mocks['rollback'].assert_called_once()
        self.mocks['plan'].assert_not_called()


class PlanAndGuardTests(unittest.TestCase):
    def setUp(self):
        p = patch.object(u, 'observed_versions', return_value={})
        p.start(); self.addCleanup(p.stop)
        p = patch.object(u, 'public_state', return_value=None)
        p.start(); self.addCleanup(p.stop)

    def test_plan_downgrade_and_uninspectable_state(self):
        with patch.object(u, 'discover', return_value=u.release_metadata(metadata())), patch.object(u, 'installed', return_value={'version': 'v9.0.0', 'runtime': {}}), patch.object(u, 'policy_snapshot'):
            self.assertEqual(u.plan()['action'], 'blocked')
        with patch.object(u, 'discover', return_value=u.release_metadata(metadata())), patch.object(u, 'installed', side_effect=PermissionError()), patch.object(u, 'save') as save:
            result = u.plan()
            self.assertIsNone(result['current']); self.assertEqual(result['action'], 'blocked')
            save.assert_not_called()

    def test_lifecycle_guard_and_reentrant_management(self):
        with patch.object(u, 'read_journal', return_value={'phase': 'promoted'}):
            with self.assertRaises(ValueError): u.lifecycle_guard()
            with u.transaction_access(): u.lifecycle_guard()
            with self.assertRaises(ValueError): u.lifecycle_guard()
        with patch.object(u, 'lock', side_effect=lambda *a: contextlib.nullcontext()) as lock:
            with u.management():
                with u.management(): pass
            lock.assert_called_once()

    def test_own_cgroup_and_nnp_refused(self):
        for ctx in ({'no_new_privileges': 1}, {'no_new_privileges': 0, 'cgroup': '0::/orca-serve.service'}, {}):
            with patch.object(u, 'require_host'), patch('ce_context.inspect', return_value=ctx):
                with self.assertRaises(ValueError): u.owner_admin()

    def test_cli_rejects_target_and_dispatches_json_plan(self):
        with patch.object(ce_orca, 'require_host'), patch.object(u, 'dispatch', return_value=0) as dispatch:
            self.assertEqual(ce_orca.main(['update', '--json']), 0)
            dispatch.assert_called_once_with('update', False, True)
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                ce_orca.main(['update', 'v1.2.3'])

    def test_staged_policy_blocks_the_update_but_not_a_plan_that_activates_it(self):
        """`update apply --orca|--all` activates staged policy before the updater runs, so
        its lookup must pass; the updater itself still refuses beside staged policy."""
        class Reached(Exception):
            pass
        import ce_core
        with patch.object(ce_orca, 'pending', return_value={'generation': 'g2'}), \
             patch.object(ce_orca, 'status', return_value={'inspected': True, 'errors': [],
                                                           'service': {'ActiveState': 'active', 'InvocationID': 'inv1'},
                                                           'context': {'no_new_privileges': 0}}), \
             patch.object(ce_orca, 'policy_state', return_value={'state': 'PENDING_ACTIVATION',
                                                                 'disk': 'g2', 'expected': 'g2', 'active': True,
                                                                 'running': {'generation': 'g1', 'active': True,
                                                                             'invocation_id': 'inv1'}}), \
             patch.object(ce_core, 'config', side_effect=Reached):
            with self.assertRaisesRegex(ValueError, 'pending OS policy'):
                u.policy_snapshot()
            with self.assertRaises(Reached):
                u.policy_snapshot(allow_pending=True)      # past the pending check, into the rest

    def test_plan_forwards_allow_pending_to_the_policy_check(self):
        for allow in (False, True):
            with self.subTest(allow), \
                 patch.object(u, 'discover', return_value=u.release_metadata(metadata())), \
                 patch.object(u, 'installed', return_value=None), \
                 patch.object(u, 'policy_snapshot') as snapshot:
                u.plan(allow_pending=allow)
            snapshot.assert_called_once_with(allow)

    def test_policy_drift_is_refused(self):
        with patch.object(u, 'policy_snapshot', return_value={'unit': 'changed'}):
            with self.assertRaises(ValueError): u.assert_policy({'unit': 'before'})


class StalePendingMarkerTests(unittest.TestCase):
    """Mocked issue #704 tests: read-only stale proof on plan, retirement under held lock on managed apply."""

    def setUp(self):
        import ce_core, ce_policy, syslog
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = pathlib.Path(self.tmp.name)
        self.home, self.drop = root / 'home', root / 'orca-serve.service.d'
        self.home.mkdir(); self.drop.mkdir()
        self.pending, self.lock_file, self.unit = root / 'orca-pending.json', str(root / 'orca.lock'), root / 'orca-serve.service'
        cfg = {'repos': ['demo'], 'writable_profiles': ['.cache']}
        self.unit.write_text((support.ROOT / 'kit/templates/orca-serve.service').read_text())
        dropins = ce_policy.orca_dropins(cfg, self.home)
        for name, text in dropins.items():
            (self.drop / name).write_text(text)
        self.gen = 'c14bb8916127d723'
        self.inv = 'inv1'
        self.good_status = {'inspected': True, 'errors': [],
                            'service': {'ActiveState': 'active', 'InvocationID': self.inv},
                            'context': {'no_new_privileges': 0},
                            'namespace_init': None, 'namespace_problem': None}
        self.good_policy = {'state': 'CURRENT', 'disk': self.gen, 'expected': self.gen,
                            'active': True,
                            'running': {'generation': self.gen, 'active': True, 'invocation_id': self.inv}}
        current = {'version': 'v1.4.204', 'marker': 'v1.4.204', 'cli_version': 'v1.4.204',
                   'release': '/opt/orca/releases/v1.4.204',
                   'runtime': {'pid': 123, 'invocation_id': self.inv, 'version': 'v1.4.204'}, 'service': 'active'}
        stack = contextlib.ExitStack(); self.addCleanup(stack.close)
        for mod, attr, val in ((ce_orca, 'PENDING', self.pending), (ce_orca, 'UNIT', self.unit),
                               (ce_orca, 'DROP', self.drop), (u, 'HOME', self.home), (u, 'LOCK', self.lock_file)):
            stack.enter_context(patch.object(mod, attr, val))
        self.latest = u.release_metadata(metadata())
        for mod, attr, rv in ((ce_core, 'config', cfg),
                              (u, 'public_state', None), (u, 'observed_versions', {'cli': 'v1.4.204'}),
                              (u, 'discover', self.latest), (u, 'installed', current)):
            stack.enter_context(patch.object(mod, attr, return_value=rv))
        self.expected_dropins = ' '.join(str(self.drop / n) for n in dropins)
        self.capture = stack.enter_context(patch.object(u, 'capture', return_value=(0, self.expected_dropins)))
        self.real_policy_state = ce_orca.policy_state
        self.status = stack.enter_context(patch.object(ce_orca, 'status', return_value=self.good_status))
        self.policy = stack.enter_context(patch.object(ce_orca, 'policy_state', return_value=self.good_policy))
        self.lock_spy = stack.enter_context(patch.object(u, 'lock', wraps=u.lock))
        stack.enter_context(patch.object(syslog, 'openlog'))
        self.log = stack.enter_context(patch.object(syslog, 'syslog'))
        real_lstat = pathlib.Path.lstat
        stack.enter_context(patch.object(
            pathlib.Path, 'lstat', autospec=True,
            side_effect=lambda p: _root_owned(real_lstat(p)) if (p == self.unit or p.parent == self.drop) else real_lstat(p)))

    def write_marker(self, generation=None):
        gen = self.gen if generation is None else generation
        self.pending.write_text(json.dumps({'schema_version': 1, 'staged_at': '2026-11-28T08:59:11', 'generation': gen}))

    def test_stale_plan_is_read_only_and_managed_paths_retire_under_lock(self):
        self.write_marker()
        report = u.plan()
        self.assertEqual((report['action'], report['detail']), ('update', None), report)
        self.assertTrue(self.pending.exists(), 'read-only plan must leave marker untouched')
        self.lock_spy.assert_not_called()
        self.log.assert_not_called()
        with self.assertRaisesRegex(ValueError, 'management lock'):
            ce_orca.retire_stale_pending()

        for allow_pending in (False, True):
            with self.subTest(allow_pending=allow_pending):
                self.write_marker(); self.lock_spy.reset_mock(); self.log.reset_mock()
                with patch.object(u, 'read_journal', return_value=None), patch.object(u, 'health'), \
                     patch('ce_stage_d.assert_no_hold'):
                    res = u._transaction(lambda: u.plan(allow_pending=allow_pending, selected=dict(self.latest, version='v1.4.204')),
                                         lambda: None, allow_pending, {'windows': []})
                self.assertEqual(res['action'], 'current')
                self.assertFalse(self.pending.exists())
                self.lock_spy.assert_called_once_with(self.lock_file)
                self.log.assert_called_once()
                self.assertIn(self.gen, self.log.call_args.args[1])

        # Governed allow_pending=True still preserves a genuinely staged marker for coordinated activation.
        self.write_marker(); self.log.reset_mock()
        self.policy.return_value = dict(self.good_policy, state='PENDING_ACTIVATION')
        with u.management(), u.transaction_access():
            snap = u.policy_snapshot(allow_pending=True)
        self.assertIn(str(self.unit), snap)
        self.assertTrue(self.pending.exists())
        self.log.assert_not_called()

        # Unlink errors on the managed path propagate rather than turning into a pending bypass.
        self.policy.return_value = self.good_policy
        with patch.object(pathlib.Path, 'unlink', side_effect=PermissionError('ro')):
            with u.management(), u.transaction_access(), self.assertRaises(PermissionError):
                u.policy_snapshot()
        self.assertTrue(self.pending.exists())
        self.log.assert_not_called()

    def test_non_stale_mismatched_unknown_and_unreadable_markers_refuse(self):
        import ce_orca_window
        cases = [
            ('pending-activation', json.dumps({'generation': self.gen}), self.good_status, dict(self.good_policy, state='PENDING_ACTIVATION'), ValueError),
            ('generation-mismatch', json.dumps({'generation': 'different-gen'}), self.good_status, self.good_policy, ValueError),
            ('disk-mismatch', json.dumps({'generation': self.gen}), self.good_status, dict(self.good_policy, disk='other'), ValueError),
            ('expected-mismatch', json.dumps({'generation': self.gen}), self.good_status, dict(self.good_policy, expected='other'), ValueError),
            ('missing-running-gen', json.dumps({'generation': self.gen}), self.good_status, {'state': 'CURRENT'}, ValueError),
            ('nnp-confined', json.dumps({'generation': self.gen}), dict(self.good_status, context={'no_new_privileges': 1}), self.good_policy, ValueError),
            ('context-error', json.dumps({'generation': self.gen}), dict(self.good_status, context={'error': 'EACCES'}), self.good_policy, ValueError),
            ('unverified-server', json.dumps({'generation': self.gen}), dict(self.good_status, namespace_init='unknown', namespace_problem='no Orca child'), self.good_policy, ValueError),
            ('invocation-switch', json.dumps({'generation': self.gen}), self.good_status, dict(self.good_policy, running={'generation': self.gen, 'active': True, 'invocation_id': 'inv2'}), ValueError),
            ('empty-invocation', json.dumps({'generation': self.gen}), dict(self.good_status, service={'ActiveState': 'active', 'InvocationID': ''}), dict(self.good_policy, running={'generation': self.gen, 'active': True, 'invocation_id': ''}), ValueError),
            ('inactive-service', json.dumps({'generation': self.gen}), dict(self.good_status, service={'ActiveState': 'inactive', 'InvocationID': self.inv}), self.good_policy, ValueError),
            ('unverified-policy', json.dumps({'generation': self.gen}), self.good_status, dict(self.good_policy, state='NOT_TESTED'), ValueError),
            ('malformed-marker', '{"generation":', self.good_status, self.good_policy, ce_orca_window.Unknown),
            ('no-generation-marker', '{}', self.good_status, self.good_policy, ce_orca_window.Unknown),
        ]
        for label, raw, st, pol, exc in cases:
            with self.subTest(label):
                self.pending.write_text(raw); self.status.return_value = st; self.policy.return_value = pol
                self.lock_spy.reset_mock(); self.log.reset_mock()
                with self.assertRaises(exc):
                    u.policy_snapshot()
                self.assertEqual(u.plan()['action'], 'blocked')
                self.assertTrue(self.pending.exists(), label + ' must leave marker untouched')
                self.lock_spy.assert_not_called(); self.log.assert_not_called()

        # Loaded override drop-in or policy drift must fail BEFORE unlinking even on managed apply.
        self.write_marker(); self.status.return_value = self.good_status; self.policy.return_value = self.good_policy
        self.capture.return_value = (0, '/etc/systemd/system/orca-serve.service.d/99-override.conf')
        self.log.reset_mock()
        with u.management(), u.transaction_access(), self.assertRaisesRegex(ValueError, 'Unexpected or unreadable Orca service drop-ins'):
            u.policy_snapshot()
        self.assertEqual(u.plan()['action'], 'blocked')
        self.assertTrue(self.pending.exists(), 'loaded override must not unlink marker')
        self.log.assert_not_called()

        # Refusal priority for true pending is preserved even when an extra drop-in or unit drift exists.
        self.policy.return_value = dict(self.good_policy, state='PENDING_ACTIVATION')
        with u.management(), u.transaction_access(), self.assertRaisesRegex(ValueError, 'pending OS policy'):
            u.policy_snapshot()
        self.assertTrue(self.pending.exists())
        self.log.assert_not_called()

        # Drifted unit fails before unlink on managed apply.
        self.capture.return_value = (0, self.expected_dropins)
        self.policy.return_value = self.good_policy
        original_unit = self.unit.read_text()
        try:
            self.unit.write_text(original_unit + '# drift\n')
            with u.management(), u.transaction_access(), self.assertRaisesRegex(ValueError, 'policy drift'):
                u.policy_snapshot()
            self.assertTrue(self.pending.exists(), 'unit drift must not unlink marker')
            self.log.assert_not_called()
        finally:
            self.unit.write_text(original_unit)

        # A marker replaced by a concurrent stage before managed apply is re-read fresh and refused.
        self.write_marker('newer-staged-gen'); self.status.return_value = self.good_status; self.policy.return_value = self.good_policy
        with u.management(), u.transaction_access(), self.assertRaisesRegex(ValueError, 'pending OS policy'):
            u.policy_snapshot()
        self.assertEqual(json.loads(self.pending.read_text())['generation'], 'newer-staged-gen')
        self.log.assert_not_called()

        # Unreadable marker (EACCES) refuses for both allow_pending=False and allow_pending=True.
        self.write_marker(); self.lock_spy.reset_mock(); real_read = pathlib.Path.read_text
        deny = lambda p, *a, **kw: (_ for _ in ()).throw(PermissionError(13, 'EACCES', str(p))) if p == self.pending else real_read(p, *a, **kw)
        with patch.object(pathlib.Path, 'read_text', autospec=True, side_effect=deny):
            for allow in (False, True):
                with self.assertRaises(ce_orca_window.Unknown):
                    u.policy_snapshot(allow_pending=allow)
        self.assertTrue(self.pending.exists())
        self.lock_spy.assert_not_called(); self.log.assert_not_called()

        # Malformed non-object generation record falls back without AttributeError and refuses when unproven.
        gen_file = pathlib.Path(self.tmp.name) / 'orca-generation.json'
        self.write_marker(ce_orca.expected_generation({'repos': ['demo'], 'writable_profiles': ['.cache']}))
        with patch.object(ce_orca, 'policy_state', self.real_policy_state), \
             patch.object(ce_orca, 'config', return_value={'repos': ['demo'], 'writable_profiles': ['.cache']}), \
             patch.object(ce_orca, 'HOME', self.home):
            for raw in ('[]', '"bad"', '123', 'true'):
                with self.subTest(malformed_generation=raw):
                    gen_file.write_text(raw)
                    facts = {'InvocationID': self.inv, 'ActiveState': 'active', 'MainPID': '123',
                             'ActiveEnterTimestampMonotonic': '1000000'}
                    with patch.object(ce_orca, 'GENERATION', gen_file), \
                         patch.object(ce_orca, '_service_facts', return_value=facts), \
                         patch.object(ce_orca, '_policy_mtime_monotonic', return_value=999.0):
                        with self.assertRaisesRegex(ValueError, 'pending OS policy'):
                            u.policy_snapshot()
                    self.assertTrue(self.pending.exists())


class StartupAndHealthTests(unittest.TestCase):
    def setUp(self):
        # R4332-03: runtime_identity reads processes through u.PROC; a stand-in main process keeps every test here
        # off this machine's /proc.
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        proc = pathlib.Path(folder.name)
        (proc / '123').mkdir()
        (proc / '123/exe').symlink_to('/opt/orca/releases/v1/orca-ide')
        patcher = patch.object(u, 'PROC', proc)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_interrupted_and_rebooted_updates_block_startup(self):
        active = {'phase': 'promoted', 'expected_version': 'v1.4.205', 'boot_id': 'old', 'transaction_id': 'a' * 32,
                  'controller_pid': 99, 'controller_start': '10'}
        with patch.object(u, 'public_state', return_value=active), patch.object(u, 'boot_id', return_value='new'), \
                patch.object(u, 'start_authorized', return_value=False):
            with self.assertRaisesRegex(ValueError, 'Interrupted'): u.startup_guard()

    def test_the_guard_never_reads_the_controller_pid(self):
        """orca-serve has its own PID namespace: a live controller is invisible there, so the guard must
        not depend on /proc; it accepts the controller's own unexpired start authorization instead."""
        status = {'phase': 'promoted', 'expected_version': 'v1.4.205', 'boot_id': 'b', 'transaction_id': 'a' * 32,
                  'controller_pid': 4242424, 'controller_start': '10'}
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d); release = root / 'releases/v1.4.205'; release.mkdir(parents=True)
            (root / 'current').symlink_to(release); (root / 'VERSION').write_text('v1.4.205\n')
            auth = root / 'auth.json'
            with patch.object(u, 'ROOT', root), patch.object(u, 'START_AUTHORIZATION', auth), \
                    patch.object(u, 'public_state', return_value=status), patch.object(u, 'boot_id', return_value='b'), \
                    patch.object(u, '_boottime', return_value=100.0), \
                    patch.object(u, 'process_stamp', side_effect=AssertionError('the guard read /proc')), \
                    patch.object(u, 'atomic', side_effect=lambda path, text, mode: (path.write_text(text), path.chmod(mode))), \
                    patch.object(pathlib.Path, 'lstat', autospec=True,
                                 side_effect=lambda self: _root_owned(os.stat(self, follow_symlinks=False))):
                with self.assertRaisesRegex(ValueError, 'Interrupted'): u.startup_guard()   # no authorization
                u.authorize_start({'id': 'a' * 32})
                u.startup_guard()                                                              # the controller's own start
                with patch.object(u, '_boottime', return_value=100.0 + u.START_WINDOW + 1):
                    with self.assertRaisesRegex(ValueError, 'Interrupted'): u.startup_guard()  # expired
                with patch.object(u, 'public_state', return_value=dict(status, transaction_id='b' * 32)):
                    with self.assertRaisesRegex(ValueError, 'Interrupted'): u.startup_guard()  # another transaction
                with patch.object(u, 'boot_id', return_value='rebooted'):
                    with self.assertRaisesRegex(ValueError, 'Interrupted'): u.startup_guard()  # another boot
                auth.chmod(0o666)
                with self.assertRaisesRegex(ValueError, 'Interrupted'): u.startup_guard()      # writable by others
                auth.chmod(0o644)
                u.revoke_start()
                self.assertFalse(auth.exists())
                with self.assertRaisesRegex(ValueError, 'Interrupted'): u.startup_guard()

    def test_a_start_is_authorized_only_while_the_controller_starts_it(self):
        j = {'id': 'a' * 32, 'policy': {}, 'old_invocation': 'old'}
        events = []
        with patch.object(u, 'assert_policy'), patch.object(ce_orca, 'reconcile'), \
                patch.object(u, 'authorize_start', side_effect=lambda j: events.append('authorize')), \
                patch.object(u, 'revoke_start', side_effect=lambda: events.append('revoke')), \
                patch.object(u, 'checked_command', side_effect=lambda argv, **k: events.append(argv[1])), \
                patch.object(ce_orca, 'record_generation', side_effect=lambda action: events.append('record ' + action)), \
                patch.object(u, 'health', return_value={'server': 'PASS'}):
            u.start_and_validate(j, 'v1.4.205')
        self.assertEqual(events, ['authorize', 'start', 'record update', 'revoke'],
                         'the start that loaded the policy is recorded as its running generation')
        events.clear()
        with patch.object(u, 'assert_policy'), patch.object(ce_orca, 'reconcile'), \
                patch.object(u, 'authorize_start', side_effect=lambda j: events.append('authorize')), \
                patch.object(u, 'revoke_start', side_effect=lambda: events.append('revoke')), \
                patch.object(u, 'checked_command', side_effect=ValueError('start failed')):
            with self.assertRaisesRegex(ValueError, 'start failed'): u.start_and_validate(j, 'v1.4.205')
        self.assertEqual(events, ['authorize', 'revoke'], 'a failed start never leaves a start authorized')

    def test_startup_requires_matching_pointers_even_after_acceptance(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d); release = root / 'releases/v1.4.205'; release.mkdir(parents=True)
            (root / 'current').symlink_to(release); (root / 'VERSION').write_text('v1.4.204\n')
            with patch.object(u, 'ROOT', root), patch.object(u, 'public_state', return_value={'phase': 'accepted', 'expected_version': 'v1.4.205'}):
                with self.assertRaisesRegex(ValueError, 'inconsistent'): u.startup_guard()
                (root / 'VERSION').write_text('v1.4.205\n'); u.startup_guard()

    def test_unreadable_transaction_state_is_not_treated_as_absent(self):
        with patch.object(pathlib.Path, 'lstat', side_effect=PermissionError('refused')):
            with self.assertRaises(PermissionError): u.public_state()
            with self.assertRaises(PermissionError): u.read_journal()

    def test_never_updated_machine_can_boot(self):
        with patch.object(u, 'public_state', return_value=None): u.startup_guard()

    def test_running_wrong_executable_refused(self):
        with patch.object(pathlib.Path, 'resolve', side_effect=[pathlib.Path('/old/orca-ide'), pathlib.Path('/new/orca-ide')]):
            with self.assertRaisesRegex(ValueError, 'inode'):
                u.runtime_identity(pathlib.Path('/new'), {'MainPID': '123', 'ActiveState': 'active', 'InvocationID': 'new'})

    def test_the_server_is_found_under_the_namespace_init(self):
        # 4.3.32: orca-serve-start runs Orca under catatonit, the unit's main process. The release is bound to the
        # init's first-started orca-ide child running `serve`: never to the init (even after a package upgrade
        # replaced its file, R4332-01), never to an adopted orphan, and never to an orphaned live CLI (R4332-02).
        with tempfile.TemporaryDirectory() as d:
            proc = pathlib.Path(d)

            def process(pid, exe, children=(), started=100, argv=('orca-ide',)):
                (proc / str(pid) / 'task' / str(pid)).mkdir(parents=True, exist_ok=True)
                if exe:
                    (proc / str(pid) / 'exe').symlink_to(exe)
                (proc / str(pid) / 'task' / str(pid) / 'children').write_text(' '.join(map(str, children)))
                fields = ['S', '1'] + ['0'] * 17 + [str(started)]          # field 22 is the start time
                (proc / str(pid) / 'stat').write_text(str(pid) + ' (' + pathlib.Path(exe or 'z').name + ') '
                                                      + ' '.join(fields))
                (proc / str(pid) / 'cmdline').write_bytes(b'\0'.join(a.encode() for a in argv) + b'\0')
            server_argv = ('/opt/orca/releases/v1/orca-ide', 'serve', '--json')
            process(10, '/usr/bin/catatonit', (11, 12, 13, 14))
            process(11, '/opt/orca/releases/v1/orca-ide', started=100, argv=server_argv)
            process(12, '/usr/bin/sleep', started=150)
            process(13, None)                                   # a zombie: no executable
            process(14, '/opt/orca/releases/v1/orca-ide', started=900, argv=('orca-ide', 'terminal', 'wait'))
            process(20, '/opt/orca/releases/v1/orca-ide', argv=server_argv)
            process(30, '/usr/bin/catatonit (deleted)', (31,))   # its package was upgraded under it
            process(31, '/opt/orca/releases/v1/orca-ide', argv=server_argv)
            with patch.object(u, 'PROC', proc):
                self.assertEqual(u.server_pid(10), 11, 'the first-started server, not the CLI orphan')
                self.assertEqual(u.server_pid(20), 20, 'Orca run directly is its own server')
                self.assertEqual(u.server_pid(30), 31, 'a replaced init file changes nothing')
                (proc / '10/task/10/children').write_text('12 13')
                with self.assertRaisesRegex(ValueError, 'no Orca child'):
                    u.server_pid(10)
                (proc / '10/task/10/children').write_text('14')
                with self.assertRaisesRegex(ValueError, 'not its server'):
                    u.server_pid(10)

    def test_orca_runs_under_the_namespace_init_when_it_is_installed(self):
        # stablyai/orca#28147: Orca as its namespace's PID 1 never reaps orphans. The wrapper puts catatonit there.
        text = (pathlib.Path(__file__).resolve().parents[1] / 'kit/bin/orca-serve-start').read_text()
        self.assertIn("[[ -x /usr/bin/catatonit ]] && init=(/usr/bin/catatonit --)", text)
        self.assertIn('exec "${init[@]}" /opt/orca/current/AppRun "${args[@]}"', text)
        self.assertEqual(text.count('exec '), 1, 'one exec: the init or Orca itself, never a shell in between')
        import ce_inventory
        self.assertIn('catatonit', ce_inventory.PACKAGES[ce_inventory.DEV])
        unit = (pathlib.Path(__file__).resolve().parents[1] / 'kit/templates/orca-serve.service').read_text()
        self.assertIn('SuccessExitStatus=129 130 141 143', unit, 'a stop signal through catatonit stays a clean stop')

    def test_runtime_version_mismatch_and_old_invocation_fail(self):
        current = {'version': 'v1.4.204', 'runtime': {'invocation_id': 'old'}}
        with patch.object(u, 'installed', return_value=current):
            with self.assertRaisesRegex(ValueError, 'version'): u.health('v1.4.205')
            with self.assertRaisesRegex(ValueError, 'new invocation'): u.health('v1.4.204', 'old')

    def test_start_failure_and_readiness_timeout_are_diagnosable(self):
        j = {'id': 'a' * 32, 'policy': {}, 'old_invocation': 'old'}
        quiet = (patch.object(u, 'authorize_start'), patch.object(u, 'revoke_start'))
        with quiet[0], quiet[1], patch.object(u, 'assert_policy'), patch.object(ce_orca, 'reconcile'), patch.object(u, 'checked_command', side_effect=ValueError('start failed')):
            with self.assertRaisesRegex(ValueError, 'start failed'): u.start_and_validate(j, 'v1.4.205')
        with patch.object(u, 'authorize_start'), patch.object(u, 'revoke_start'), patch.object(u, 'assert_policy'), patch.object(ce_orca, 'reconcile'), patch.object(u, 'checked_command'), patch.object(u, 'health', side_effect=ValueError('IPC unavailable')), patch.object(u.time, 'monotonic', side_effect=[0, 61]):
            with self.assertRaisesRegex(ValueError, 'IPC unavailable'): u.start_and_validate(j, 'v1.4.205')

    def test_a_failed_start_leaves_a_failed_but_empty_unit_that_stop_resets(self):
        # 2026-10-06 live: after the start guard refused, Orca read 'failed' with no process, and the rollback
        # stopped on "Orca did not stop cleanly" for good.
        states = iter([{'ActiveState': 'failed', 'MainPID': '0', 'InvocationID': 'x', 'ControlGroup': ''},
                       {'ActiveState': 'failed', 'MainPID': '0', 'InvocationID': 'x', 'ControlGroup': ''},
                       {'ActiveState': 'inactive', 'MainPID': '0', 'InvocationID': 'x', 'ControlGroup': ''}])
        calls = []
        with patch.object(u, 'checked_command', side_effect=lambda argv, **kw: calls.append(argv)), \
                patch.object(u, 'service', side_effect=lambda: next(states)):
            u.stop()
        self.assertEqual(calls, [['systemctl', 'stop', 'orca-serve.service'],
                                 ['systemctl', 'reset-failed', 'orca-serve.service']])
        # A failed unit with a process still in it is not stopped, and is never reset.
        busy = {'ActiveState': 'failed', 'MainPID': '42', 'InvocationID': 'x', 'ControlGroup': ''}
        calls.clear()
        with patch.object(u, 'checked_command', side_effect=lambda argv, **kw: calls.append(argv)), \
                patch.object(u, 'service', return_value=busy), self.assertRaises(ValueError):
            u.stop()
        self.assertEqual(calls, [], 'a failed unit with live processes cannot skip the sealed-window requirement')

    def test_failed_stop_never_allows_promotion(self):
        with patch.object(u, 'service', return_value={'ActiveState': 'deactivating', 'MainPID': '123'}):
            with self.assertRaises(ValueError): u.stopped()

    def test_update_guard_blocks_policy_writes_before_changes(self):
        with patch.object(ce_orca, 'management', side_effect=lambda: contextlib.nullcontext()), patch.object(ce_orca, 'lifecycle_guard', side_effect=ValueError('incomplete')), patch.object(ce_orca, '_write_policy') as write:
            with self.assertRaises(ValueError): ce_orca.write_policy()
            write.assert_not_called()


class PromotionRecoveryTests(unittest.TestCase):
    def test_real_pointer_restoration_after_each_interrupted_promotion_step(self):
        # Kill-like interruptions propagate past the normal Exception rollback path.
        # A later recovery must still restore the previous pointers from the journal.
        for fail_after in range(1, 4):
            with self.subTest(fail_after=fail_after), tempfile.TemporaryDirectory() as d:
                root = pathlib.Path(d); old = root / 'releases/v1.4.204'; old.mkdir(parents=True)
                tid = 'c'*32; stage = root / 'releases' / ('.update-' + tid); stage.mkdir()
                (root / 'current').symlink_to(old); (root / 'VERSION').write_text('v1.4.204\n')
                link = root / 'launcher'; link.symlink_to(old / 'resources/bin/orca-ide')
                j = {'id': tid, 'selected': {'version': 'v1.4.205'}, 'previous': 'v1.4.204',
                     'staged': str(stage), 'launchers': {str(link): os.readlink(link)},
                     'profiles': [], 'policy': {}, 'old_invocation': 'old'}
                real_link = u.replace_link; real_atomic = u.atomic; writes = []
                def failing_link(path, target):
                    real_link(path, target); writes.append(str(path))
                    if len(writes) == fail_after: raise SystemExit('power loss')
                def failing_atomic(path, text, *args):
                    real_atomic(path, text, *args); writes.append(str(path))
                    if len(writes) == fail_after: raise SystemExit('power loss')
                with patch.object(u, 'ROOT', root), patch.object(u, 'save', side_effect=lambda j, phase: j.update(phase=phase)), patch.object(u, 'launchers', return_value={link: str(root / 'current/resources/bin/orca-ide')}), patch.object(u, 'validate_release'):
                    with patch.object(u, 'replace_link', side_effect=failing_link), patch.object(u, 'atomic', side_effect=failing_atomic):
                        with self.assertRaises(SystemExit): u.promote(j)
                    with patch.object(u, 'stop'), patch.object(u, 'restore_profiles'), patch.object(u, 'start_and_validate', return_value={'server': 'PASS'}):
                        u.rollback(j)
                    self.assertEqual((root / 'current').resolve(), old)
                    self.assertEqual((root / 'VERSION').read_text(), 'v1.4.204\n')
                    self.assertEqual(os.readlink(link), j['launchers'][str(link)])
                    self.assertEqual(j['phase'], 'rolled-back')
                    self.assertTrue((root / 'releases/v1.4.205').exists(), 'failed release retained')

    def test_a_rollback_records_the_previous_orca_in_the_machine_lock(self):
        j = {'id': 'a' * 32, 'previous': 'v1.4.204', 'launchers': {}, 'profiles': []}
        with tempfile.TemporaryDirectory() as d, patch.object(u, 'ROOT', pathlib.Path(d)), \
                patch.object(u, 'save'), patch.object(u, 'stop'), patch.object(u, 'restore_profiles'), \
                patch.object(u, 'validate_release'), patch.object(u, 'replace_link'), patch.object(u, 'atomic'), \
                patch.object(u, 'launchers', return_value={}), patch.object(u, 'fsync_directory'), \
                patch.object(u, 'start_and_validate', return_value={'server': 'PASS'}), \
                patch.object(u, '_note_lock') as note:
            u.rollback(j)
        note.assert_called_once_with('v1.4.204')

class LockAndOutputTests(unittest.TestCase):
    def test_busy_management_lock_refuses_without_host_paths(self):
        import ce_core
        with tempfile.TemporaryDirectory() as d:
            path = str(pathlib.Path(d) / 'management.lock')
            with ce_core.lock(path), patch.object(u, 'lock', side_effect=lambda _: ce_core.lock(path, timeout=0.01)):
                with self.assertRaisesRegex(ValueError, 'Another operation'):
                    with u.management(): pass

    def test_json_apply_keeps_progress_off_stdout(self):
        def apply():
            print('progress only')
            return {'action': 'updated', 'version': 'v1.4.205'}
        out, err = io.StringIO(), io.StringIO()
        with patch.object(u, 'apply', side_effect=apply), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            u.dispatch('update', True, True)
        self.assertEqual(json.loads(out.getvalue())['action'], 'updated')
        self.assertIn('progress only', err.getvalue())


class PreparationTests(unittest.TestCase):
    make_release = ReleaseTests.make_release

    def test_prepare_extracts_verified_input_after_old_staging_path_is_replaced(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d) / 'orca'
            (root / 'releases').mkdir(parents=True)
            store = pathlib.Path(d) / 'installers'
            selected = u.release_metadata(metadata())
            verified = []
            download = u.download

            def replace_old_input_after_verification(selection, image):
                self.assertEqual(stat.S_IMODE(image.parent.stat().st_mode), 0o700)
                download(selection, image)
                verified.append(image)
                old_input = next(store.iterdir()) / image.name
                replacement = old_input.with_suffix('.replacement')
                replacement.write_bytes(b'xyz')
                replacement.replace(old_input)

            def extract(args, **kwargs):
                stage, image = map(pathlib.Path, args[-2:])
                self.assertEqual(image.read_bytes(), b'abc')
                self.assertEqual(image, verified[0])
                self.assertFalse(image.is_relative_to(store))
                self.assertEqual(stat.S_IMODE(image.parent.stat().st_mode), 0o711)
                self.assertEqual(stat.S_IMODE(image.stat().st_mode), 0o555)
                self.assertEqual((stage / image.name).read_bytes(), b'xyz')
                release = stage / 'squashfs-root'
                release.mkdir()
                self.make_release(release)

            with patch.object(u, 'ROOT', root), patch.object(u, 'STAGING', store), \
                    patch.object(u, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                    patch.object(u.os, 'chown'), patch.object(u, 'response', return_value=io.BytesIO(b'abc')), \
                    patch.object(u, 'download', side_effect=replace_old_input_after_verification), \
                    patch.object(u, '_run_checked', side_effect=extract), \
                    patch.object(u, 'as_owner', side_effect=lambda args: args), \
                    patch.object(u, 'cli_version', return_value=selected['version']):
                u.prepare(selected, 'e' * 32)
            self.assertFalse(verified[0].parent.exists())

    def test_prepare_is_additive_and_executes_only_as_owner(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d) / 'orca'; (root / 'releases').mkdir(parents=True)
            store = pathlib.Path(d) / 'installers'; tid = 'd'*32
            selected = u.release_metadata(metadata())
            commands = []
            def extract(args, **kwargs):
                commands.append(args)
                stage = pathlib.Path(args[-2])
                release = stage / 'squashfs-root'; release.mkdir()
                self.make_release(release)
            with patch.object(u, 'ROOT', root), patch.object(u, 'STAGING', store), patch.object(u, 'uidgid', return_value=(os.getuid(), os.getgid())), patch.object(u.os, 'chown'), patch.object(u, 'download', side_effect=lambda _, p: p.write_bytes(b'abc')), patch.object(u, '_run_checked', side_effect=extract), patch.object(u, 'as_owner', side_effect=lambda args: ['owner-wrapper', *args]), patch.object(u, 'cli_version', return_value='v1.4.205'):
                staged = u.prepare(selected, tid)
            self.assertEqual(staged, root / 'releases' / ('.update-' + tid))
            self.assertTrue(staged.is_dir())
            self.assertFalse((root / 'current').exists())
            self.assertFalse((root / 'releases/v1.4.205').exists())
            self.assertEqual(commands[0][:3], ['owner-wrapper', 'env', '-i'])
            self.assertTrue(any(arg.startswith('HOME=') and '/home' in arg for arg in commands[0]))


class HealthEvidenceTests(unittest.TestCase):
    def test_real_distinct_inodes_refuse_even_when_canonical_names_agree(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            selected, running = root / 'orca-ide', root / 'running-orca'
            selected.write_bytes(b'same executable bytes')
            running.write_bytes(selected.read_bytes())
            self.assertFalse(os.path.samestat(selected.stat(), running.stat()))
            stat_path = pathlib.Path.stat
            def process_stat(path, *args, **kwargs):
                return running.stat() if str(path) == '/proc/321/exe' else stat_path(path, *args, **kwargs)
            with patch.object(u, 'server_pid', return_value=321), \
                    patch.object(pathlib.Path, 'resolve', return_value=selected), \
                    patch.object(pathlib.Path, 'stat', process_stat), \
                    patch.object(u, 'service') as service:
                with self.assertRaisesRegex(ValueError, 'selected release inode'):
                    u.runtime_identity(root, {'MainPID': '321', 'ActiveState': 'active', 'InvocationID': 'new'})
                service.assert_not_called()

    def test_ipc_listener_and_invocation_are_all_required(self):
        identity = {'version': 'v1.4.205', 'invocation_id': 'new', 'pid': 321}
        current = {'version': 'v1.4.205', 'runtime': identity, 'release': '/release'}
        with patch.object(u, 'installed', return_value=current), patch.object(ce_orca, 'latest_ready', return_value={'runtimeId': 'runtime'}), patch.object(u, 'policy_snapshot'), patch.object(u, 'as_owner', side_effect=lambda args: args), patch.object(u, 'service', return_value={'ControlGroup': '/orca-serve.service'}), patch.object(u, 'runtime_identity', return_value=identity), patch.object(pathlib.Path, 'read_text', return_value='0::/orca-serve.service\n'):
            with patch.object(u, 'capture', side_effect=[RotatedReadinessTests.status(runtime='runtime', meta='runtime'), (0, 'users:(("orca-ide",pid=321,fd=24))')]):
                self.assertEqual(u.health('v1.4.205', 'old')['server'], 'PASS')
            with patch.object(u, 'capture', return_value=(0, 'unstructured')):
                with self.assertRaisesRegex(ValueError, 'structured'): u.health('v1.4.205')
            with patch.object(u, 'capture', side_effect=[RotatedReadinessTests.status(runtime='runtime', meta='runtime'), (0, '')]):
                with self.assertRaisesRegex(ValueError, 'listener'): u.health('v1.4.205')
            with patch.object(u, 'capture', side_effect=[RotatedReadinessTests.status(runtime='runtime', meta='runtime'), (0, 'pid=321')]), patch.object(pathlib.Path, 'read_text', return_value='0::/unrelated.service\n'):
                with self.assertRaisesRegex(ValueError, 'owned by Orca'): u.health('v1.4.205')


class RotatedReadinessTests(unittest.TestCase):
    """#354: journald rotated the running invocation's orca_server_ready record away. Only the pre-stop proof of the
    RUNNING release may stand on live facts (IPC runtime identity, the 6768 listener, the cgroup); a new invocation
    after the start still needs its own readiness record."""

    LISTENER = (0, 'users:(("orca-ide",pid=321,fd=24))')

    def setUp(self):
        self.identity = {'version': 'v1.4.205', 'invocation_id': 'inv', 'pid': 321}
        current = {'version': 'v1.4.205', 'runtime': self.identity, 'release': '/release'}
        self.stack = contextlib.ExitStack(); self.addCleanup(self.stack.close)
        for name, value in (('installed', current), ('policy_snapshot', None), ('service', {'ControlGroup': '/orca-serve.service'}),
                            ('runtime_identity', self.identity)):
            self.stack.enter_context(patch.object(u, name, return_value=value))
        self.stack.enter_context(patch.object(u, 'as_owner', side_effect=lambda args: args))
        self.cgroup = self.stack.enter_context(patch.object(pathlib.Path, 'read_text', return_value='0::/orca-serve.service\n'))
        # The real ce_orca.latest_ready over a journal that no longer holds the startup record.
        self.journal = self.stack.enter_context(patch.object(ce_orca, 'capture', side_effect=lambda argv, **_: (
            (0, 'inv\n') if argv[0] == 'systemctl' else (0, 'unrelated later log line\n'))))

    @staticmethod
    def status(version='1.4.205', meta='rt-1', runtime='rt-1', reachable=True, ok=True):
        return (0, json.dumps({'ok': ok, 'result': {'runtime': {'runtimeId': runtime, 'appVersion': version, 'reachable': reachable}},
                               '_meta': {'runtimeId': meta}}))

    def test_running_release_is_proved_from_live_facts_when_its_record_rotated(self):
        with patch.object(u, 'capture', side_effect=[self.status(), self.LISTENER]):
            result = u.health('v1.4.205', running=True)
        self.assertEqual(result['server'], 'PASS')
        self.assertEqual(result['runtime'], self.identity)

    def test_running_with_previous_invocation_still_requires_the_journal(self):
        for unreadable in (False, True):
            with self.subTest(unreadable=unreadable), patch.object(u, 'capture') as live:
                self.journal.side_effect = lambda argv, **_: ((0, 'inv\n') if argv[0] == 'systemctl'
                                                            else (1 if unreadable else 0, ''))
                with self.assertRaisesRegex(ValueError, 'startup journal' if unreadable else 'No readiness record'):
                    u.health('v1.4.205', 'old', running=True)
                live.assert_not_called()
        with patch.object(ce_orca, 'latest_ready', return_value={'runtimeId': 'rt-1'}), \
                patch.object(u, 'capture', side_effect=[self.status(), self.LISTENER]):
            self.assertEqual(u.health('v1.4.205', 'old', running=True)['server'], 'PASS')

    def test_post_start_readiness_and_live_runtime_must_agree(self):
        for running in (False, True):
            for runtime in ('rt-2', None):
                with self.subTest(running=running, runtime=runtime), \
                        patch.object(ce_orca, 'latest_ready', return_value={'runtimeId': 'rt-1'}), \
                        patch.object(u, 'capture', side_effect=[self.status(runtime=runtime, meta=runtime), self.LISTENER]):
                    with self.assertRaisesRegex(ValueError, 'readiness.*live IPC runtime'):
                        u.health('v1.4.205', 'old', running=running)

    def test_post_start_runtime_must_be_a_bounded_string_and_match_the_envelope(self):
        for runtime, meta in ((7, 7), (True, True), (['rt-1'], ['rt-1']),
                              ({'id': 'rt-1'}, {'id': 'rt-1'}), ('r' * 121, 'r' * 121), ('rt-1', 'rt-2')):
            with self.subTest(runtime=runtime, meta=meta), \
                    patch.object(ce_orca, 'latest_ready', return_value={'runtimeId': runtime}), \
                    patch.object(u, 'capture', side_effect=[self.status(runtime=runtime, meta=meta), self.LISTENER]):
                with self.assertRaisesRegex(ValueError, 'readiness.*live IPC runtime'):
                    u.health('v1.4.205', 'old')

    def test_disagreeing_or_unreadable_live_facts_still_refuse(self):
        rotated = 'rotated away'
        cases = {'other version': ([self.status(version='1.4.204')], rotated), 'no runtime': ([self.status(runtime=None, meta=None)], rotated),
                 'two runtimes': ([self.status(meta='rt-2')], rotated), 'unreachable': ([self.status(reachable=False)], rotated),
                 'bare ok': ([(0, '{"ok":true}')], rotated), 'unstructured': ([(0, 'unstructured')], 'structured'),
                 'ipc failed': ([(1, '{"ok":false}')], 'not healthy'), 'no listener': ([self.status(), (0, '')], 'listener')}
        for name, (replies, reason) in cases.items():
            with self.subTest(name), patch.object(u, 'capture', side_effect=replies + [self.LISTENER]):
                with self.assertRaisesRegex(ValueError, reason): u.health('v1.4.205', running=True)
        self.cgroup.return_value = '0::/unrelated.service\n'
        with patch.object(u, 'capture', side_effect=[self.status(), self.LISTENER]):
            with self.assertRaisesRegex(ValueError, 'owned by Orca'): u.health('v1.4.205', running=True)

    def test_a_runtime_identity_that_is_not_a_bounded_string_refuses(self):
        # Codex review of #354: a truthy integer, boolean or object equal on both sides proved nothing.
        for runtime in (7, True, [1], {'id': 'rt-1'}, 'r' * 121, ''):
            with self.subTest(runtime=runtime), patch.object(u, 'capture', side_effect=[self.status(runtime=runtime, meta=runtime), self.LISTENER]):
                with self.assertRaisesRegex(ValueError, 'rotated away'): u.health('v1.4.205', running=True)
        with patch.object(u, 'capture', side_effect=[self.status(runtime='r' * 120, meta='r' * 120), self.LISTENER]):
            self.assertEqual(u.health('v1.4.205', running=True)['server'], 'PASS')

    def test_an_unreadable_journal_is_not_a_rotated_record(self):
        self.journal.side_effect = lambda argv, **_: (0, 'inv\n') if argv[0] == 'systemctl' else (1, '')
        with patch.object(u, 'capture', side_effect=[self.status(), self.LISTENER]), \
                patch.object(ce_orca, 'latest_ready', wraps=ce_orca.latest_ready) as ready:
            self.assertEqual(u.health('v1.4.205', running=True)['server'], 'PASS')
            ready.assert_not_called()

    def test_new_invocation_refuses_when_its_journal_is_unreadable(self):
        self.journal.side_effect = lambda argv, **_: (0, 'inv\n') if argv[0] == 'systemctl' else (1, '')
        with patch.object(u, 'capture') as live:
            with self.assertRaisesRegex(ValueError, 'startup journal'):
                u.health('v1.4.205', 'old', running=False)
            live.assert_not_called()

    def test_running_release_requires_live_identity_even_with_a_ready_record(self):
        cases = [self.status(runtime=None, meta=None), self.status(meta='other'),
                 self.status(version=None), self.status(version='1.4.204'),
                 (0, '{"ok":true}'), (1, ''), (0, 'unstructured')]
        for reply, reason in zip(cases, ['Live IPC'] * 5 + ['structured', 'structured']):
            with self.subTest(reply=reply), \
                    patch.object(ce_orca, 'latest_ready', return_value={'runtimeId': 'rt-1'}) as ready, \
                    patch.object(u, 'capture', side_effect=[reply, self.LISTENER]):
                with self.assertRaisesRegex(ValueError, reason):
                    u.health('v1.4.205', running=True)
                ready.assert_not_called()

    def test_unreadable_or_mismatched_listener_and_cgroup_refuse_live_proof(self):
        for listener in ((1, ''), (0, ''), (0, 'listener without process identity')):
            with self.subTest(listener=listener), patch.object(u, 'capture', side_effect=[self.status(), listener]):
                with self.assertRaisesRegex(ValueError, 'listener'):
                    u.health('v1.4.205', running=True)
        with patch.object(u, 'capture', side_effect=[self.status(), self.LISTENER]), \
                patch.object(pathlib.Path, 'read_text', side_effect=PermissionError('cgroup unreadable')):
            with self.assertRaisesRegex(PermissionError, 'cgroup unreadable'):
                u.health('v1.4.205', running=True)
        with patch.object(u, 'capture', side_effect=[self.status(), self.LISTENER]), \
                patch.object(pathlib.Path, 'read_text', return_value='0::/other.service\n'):
            with self.assertRaisesRegex(ValueError, 'owned by Orca'):
                u.health('v1.4.205', running=True)
        for result in (PermissionError('process unreadable'), {**self.identity, 'invocation_id': 'other'}):
            kwargs = {'side_effect': result} if isinstance(result, Exception) else {'return_value': result}
            with self.subTest(result=result), patch.object(u, 'capture', side_effect=[self.status(), self.LISTENER]), \
                    patch.object(u, 'runtime_identity', **kwargs):
                with self.assertRaisesRegex(PermissionError if isinstance(result, Exception) else ValueError,
                                            'process unreadable' if isinstance(result, Exception) else 'Runtime changed'):
                    u.health('v1.4.205', running=True)

    def test_a_new_invocation_after_the_start_still_needs_its_readiness_record(self):
        for args in ((('v1.4.205', 'old'), {}), (('v1.4.205',), {})):
            with self.subTest(args=args), patch.object(u, 'capture', side_effect=[self.status(), self.LISTENER]):
                with self.assertRaisesRegex(ValueError, 'No readiness record'): u.health(*args[0], **args[1])

    def test_only_the_pre_stop_proofs_of_the_running_release_accept_live_facts(self):
        with patch.object(u, 'health') as health:
            for name in ('owner_admin', 'read_journal', 'plan', 'prepare', 'confirm', 'assert_policy', 'launchers', 'stop',
                         'backup_profiles', 'promote', '_prepare_policy', 'save', '_note_lock', 'profile_paths', 'authorize_start',
                         'revoke_start', 'retire_rolled_back'):
                self.stack.enter_context(patch.object(u, name))
            self.stack.enter_context(patch.object(u, 'lock', side_effect=lambda *a: contextlib.nullcontext()))
            self.stack.enter_context(patch('ce_orca_window.owner_drained', return_value={'kind': 'owner_drained'}))
            self.stack.enter_context(patch('ce_orca_window.step', return_value=None))
            self.stack.enter_context(patch('ce_orca_window.unit'))
            self.stack.enter_context(patch.object(ce_orca, 'record_generation'))
            current = u.installed.return_value
            u.read_journal.return_value = None
            u.launchers.return_value = {}
            u.prepare.return_value = pathlib.Path('/stage')
            u.plan.return_value = {'current': current, 'latest': u.release_metadata(metadata()), 'action': 'update'}
            health.return_value = {'server': 'PASS', 'client_reconnect': 'NOT_TESTED'}
            u.apply()
            self.assertEqual(health.call_args_list[0], unittest.mock.call('v1.4.205', running=True))
            self.assertEqual(health.call_args_list[-1], unittest.mock.call('v1.4.205', 'inv'))
            health.reset_mock()
            u.plan.return_value = {**u.plan.return_value, 'action': 'current'}
            u.apply()
            health.assert_called_once_with('v1.4.205', running=True)



class StagingCase(unittest.TestCase):
    """#322/#323 A12-10: every real staging or retirement mutation re-checks the current authority first."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = pathlib.Path(tmp.name)
        self.root, self.staging = base / 'orca', base / 'staging'
        (self.root / 'releases' / 'v1.4.219').mkdir(parents=True)
        (self.root / 'releases' / 'v1.4.221').mkdir()
        (self.root / 'current').symlink_to(self.root / 'releases' / 'v1.4.219')
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        for name, value in (('ROOT', self.root), ('STAGING', self.staging)):
            stack.enter_context(patch.object(u, name, value))
        stack.enter_context(patch.object(u, 'uidgid', return_value=(os.getuid(), os.getgid())))
        stack.enter_context(patch.object(u, 'fsync_directory'))
        stack.enter_context(patch.object(u, 'fsync_tree'))
        self.revoked = {'on': False}
        self.checks = []
        self.preparation_checks = []

        def check(*, mutating=False):
            self.checks.append(mutating)
            if self.revoked['on']:
                raise ValueError('lifecycle_source_changed')
        stack.enter_context(patch.object(u, '_effect_check', side_effect=check))

        def check_preparation():
            self.preparation_checks.append(True)
            if self.revoked['on']:
                raise ValueError('operation_cancelled')

        stack.enter_context(patch.object(u, '_preparation_check', side_effect=check_preparation))


class StagingRecheckTests(StagingCase):
    def test_a_withdrawn_authority_never_retires_a_rolled_back_release(self):
        previous = {'phase': 'rolled-back', 'selected': {'version': 'v1.4.221'}, 'id': 'tx1'}
        self.revoked['on'] = True
        with self.assertRaises(ValueError):
            u.retire_rolled_back({'version': 'v1.4.221'}, previous)
        self.assertTrue((self.root / 'releases' / 'v1.4.221').is_dir(), 'nothing renamed')
        self.revoked['on'] = False
        retired = u.retire_rolled_back({'version': 'v1.4.221'}, previous)
        self.assertTrue(retired and pathlib.Path(retired).is_dir())
        self.assertTrue(self.checks and all(self.checks))

    def test_a_withdrawn_authority_stages_nothing(self):
        self.revoked['on'] = True
        with patch.object(u, 'download') as download, self.assertRaises(ValueError):
            u.prepare({'version': 'v1.4.222'}, 'tx2')
        download.assert_not_called()
        self.assertFalse(self.staging.exists(), 'no staging folder on withdrawn authority')

    def test_a_withdrawal_during_the_download_stops_every_later_staging_effect(self):
        inputs = []

        def download(selected, dest):
            inputs.append(dest.parent)
            dest.write_bytes(b'appimage')
            self.revoked['on'] = True         # the owner withdrew while the download waited
        with patch.object(u, 'download', side_effect=download), patch.object(u, '_run_checked') as command, \
                patch.object(u, 'validate_release'), patch.object(u.shutil, 'copytree') as copy_tree, \
                patch.object(pathlib.Path, 'chmod', autospec=True, side_effect=pathlib.Path.chmod) as chmod, \
                self.assertRaises(ValueError):
            u.prepare({'version': 'v1.4.222'}, 'tx3')
        command.assert_not_called()
        copy_tree.assert_not_called()
        stage = next(self.staging.iterdir())
        self.assertFalse((stage / 'home').exists())
        self.assertFalse(inputs[0].exists(), 'private input directory is removed after withdrawal')
        input_chmods = [call for call in chmod.call_args_list if call.args[0].is_relative_to(inputs[0])]
        self.assertEqual(input_chmods, [], 'neither the input file nor its directory gains permissions after withdrawal')


class StagingWaitRecheckTests(StagingCase):
    """Withdrawals during bounded private work are checked before the next staging phase."""

    def test_withdrawals_during_the_transfer_refuse_before_extraction(self):
        for withdraw_at in ('connect', 'read'):
            with self.subTest(withdraw_at=withdraw_at):
                self.revoked['on'] = False
                selected = u.release_metadata(metadata())
                test = self

                class Reply(io.BytesIO):
                    def read(self, size=-1):
                        if withdraw_at == 'read':
                            test.revoked['on'] = True
                        return super().read(size)

                def response(url, *, image_timing=None):
                    if withdraw_at == 'connect':
                        self.revoked['on'] = True
                    return Reply(b'abc')

                download = u.download
                written = []

                def download_and_record(selection, image):
                    download(selection, image)
                    written.append(image.read_bytes())

                with patch.object(u, 'response', side_effect=response), \
                        patch.object(u, 'download', side_effect=download_and_record), \
                        patch.object(u, '_run_checked') as extract, \
                        self.assertRaisesRegex(ValueError, 'operation_cancelled'):
                    u.prepare(selected, 'tx3-' + withdraw_at)
                self.assertEqual(written, [b'abc'])
                extract.assert_not_called()

    def test_a_withdrawal_during_the_tree_walk_refuses_before_validating_the_copy(self):
        tree = self.staging / 'extracted'
        (tree / 'sub').mkdir(parents=True)
        for name in ('one', 'two', 'sub/three'):
            (tree / name).write_text(name)
        changed = []
        real_chown = os.chown
        def real_copy(source, destination, symlinks=True):    # a plain copy of the fixture tree (no recursion hook)
            destination.mkdir()
            for path in sorted(source.rglob('*')):
                target = destination / path.relative_to(source)
                target.mkdir() if path.is_dir() else target.write_bytes(path.read_bytes())
        def chown(path, uid, gid, **kwargs):
            if '.update-tx4' in str(path):
                changed.append(str(path))
                self.revoked['on'] = True           # withdrawn after the first change inside the walked tree
            return real_chown(path, os.getuid(), os.getgid(), **kwargs)
        with patch.object(u, 'download', side_effect=lambda selected, dest: dest.write_bytes(b'x')), \
                patch.object(u, '_run_checked'), patch.object(u, 'validate_release') as validate, \
                patch.object(u.shutil, 'copytree', side_effect=lambda src, dst, symlinks=True: real_copy(tree, dst)), \
                patch.object(u.os, 'chown', side_effect=chown), self.assertRaises(ValueError):
            u.prepare({'version': 'v1.4.223'}, 'tx4')
        self.assertEqual(len(changed), 5, 'the bounded walk finishes before the next authority check')
        validate.assert_called_once()
        self.assertEqual(validate.call_args.args[0].name, 'squashfs-root')


class StagingMutationLedgerTests(StagingCase):
    """Withdraw authority at each staging boundary and verify the next phase cannot start."""

    def mutations(self, stop_at=None):
        ledger, real = [], {'chown': os.chown, 'chmod': pathlib.Path.chmod, 'mkdir': pathlib.Path.mkdir,
                            'mkdtemp': u.tempfile.mkdtemp}
        protected_input = None
        tree = self.staging.parent / 'extracted'
        if not tree.exists():
            (tree / 'sub').mkdir(parents=True)
            for name in ('one', 'sub/two'):
                (tree / name).write_text(name)

        def record(kind, target):
            target = pathlib.Path(target)
            if (not target.is_relative_to(self.staging)
                    and not target.is_relative_to(self.root / 'releases')
                    and not (protected_input and target.is_relative_to(protected_input))):
                return False                          # fixture setup outside the staged release
            copied_tree = self.root / 'releases' / '.update-tx5'
            if kind in ('chmod', 'chown') and target.is_relative_to(copied_tree):
                if ledger[-1][0] == 'permission walk':
                    return False
                kind, target = 'permission walk', copied_tree
            ledger.append((kind, str(target), len(self.preparation_checks)))
            if stop_at is not None and len(ledger) == stop_at:
                self.revoked['on'] = True             # withdrawn during this mutation
            return True

        def chown(path, uid, gid, **kwargs):
            record('chown', path)
            return real['chown'](path, os.getuid(), os.getgid(), **kwargs)

        def chmod(path, mode, **kwargs):
            record('chmod', path)
            return real['chmod'](path, mode, **kwargs)

        def mkdir(path, *args, **kwargs):
            record('mkdir', path)
            return real['mkdir'](path, *args, **kwargs)

        def mkdtemp(*args, **kwargs):
            nonlocal protected_input
            value = real['mkdtemp'](*args, **kwargs)
            if kwargs.get('dir') == '/var/tmp':
                protected_input = pathlib.Path(value)
            record('mkdtemp', value)
            return value

        def download(selected, dest):
            # The already-guarded private input directory and transfer form one staging phase.
            dest.write_bytes(b'x')

        def copytree(src, dst, symlinks=True):
            record('copytree', dst)
            real['mkdir'](dst)
            for path in sorted(tree.rglob('*')):
                target = dst / path.relative_to(tree)
                real['mkdir'](target) if path.is_dir() else target.write_bytes(path.read_bytes())

        with patch.object(u.os, 'chown', side_effect=chown), patch.object(pathlib.Path, 'chmod', chmod), \
                patch.object(pathlib.Path, 'mkdir', mkdir), patch.object(u.tempfile, 'mkdtemp', side_effect=mkdtemp), \
                patch.object(u, 'download', side_effect=download), patch.object(u.shutil, 'copytree', side_effect=copytree), \
                patch.object(u, '_run_checked'), patch.object(u, 'validate_release'):
            try:
                u.prepare({'version': 'v1.4.224'}, 'tx5')
            except ValueError:
                pass
        return ledger

    def test_every_staging_phase_is_preceded_by_a_durable_check(self):
        baseline = self.mutations()
        self.assertGreater(len(baseline), 8, 'the ledger observed the whole staging sequence')
        phases = [phase for _, _, phase in baseline]
        self.assertGreater(len(set(phases)), 3)
        self.assertGreater(min(phases), 0)
        for stop_at, phase in enumerate(phases, 1):
            with self.subTest(stop_at=stop_at):
                self.doCleanups()
                self.setUp()
                ledger = self.mutations(stop_at)
                self.assertEqual([(kind, seen) for kind, _, seen in ledger],
                                 [(kind, seen) for kind, _, seen in baseline if seen <= phase])


class StageDOrcaUpdateFenceTests(unittest.TestCase):
    def test_startup_lifecycle_apply_recover_and_orca_serve_start_refuse_when_held(self):
        import ce_stage_d as stage_d

        hold = stage_d.HOLD_ROOT / 'var/lib/ce-dev-stage-d/hold'
        for label, create in (
            ('present', lambda: hold.write_text('{"hold":1}\n')),
            ('empty', lambda: hold.write_bytes(b'')),
            ('symlink', lambda: hold.symlink_to(hold.parent / 'missing')),
        ):
            with self.subTest(case=label):
                if os.path.lexists(hold):
                    hold.unlink()
                create()
                # startup_guard refuses even when public_state is None (no prior update).
                with patch.object(u, 'public_state', return_value=None):
                    with self.assertRaises(stage_d.StageDHoldError):
                        u.startup_guard()
                # lifecycle_guard refuses even when _UPDATING is True.
                with u.transaction_access():
                    with self.assertRaises(stage_d.StageDHoldError):
                        u.lifecycle_guard()

        # apply() and recover() refuse before management lock or DRAINED.
        with patch.object(u, 'owner_admin'), patch.object(u, 'management') as mgmt, \
                patch.object(u, 'confirm') as conf:
            with self.assertRaises(stage_d.StageDHoldError):
                u.apply()
            with self.assertRaises(stage_d.StageDHoldError):
                u.recover()
        mgmt.assert_not_called()
        conf.assert_not_called()

        # Installed orca-serve-start uses isolated python3 -I with installed lib imports:
        # early guard runs startup_guard(), final guard before exec AppRun probes Stage D only.
        text = (pathlib.Path(__file__).resolve().parents[1] / 'kit/bin/orca-serve-start').read_text()
        self.assertNotIn('PYTHONPATH=', text)
        self.assertEqual(text.count('/usr/bin/python3 -I -c'), 2)
        self.assertEqual(text.count('sys.path.insert(0, "/usr/local/lib/ce-dev/lib")'), 2)
        self.assertEqual(text.count('from ce_orca_update import startup_guard; startup_guard()'), 1)
        self.assertEqual(text.count('from ce_stage_d import assert_no_hold; assert_no_hold("orca.start")'), 1)
        self.assertEqual(text.count('exec '), 1)
        exec_pos = text.index('exec "${init[@]}" /opt/orca/current/AppRun "${args[@]}"')
        second_guard = text.index('from ce_stage_d import assert_no_hold; assert_no_hold("orca.start")')
        self.assertGreater(second_guard, text.index('tailscale ip -4'))
        self.assertLess(second_guard, exec_pos)

        # Execute a disposable copy of orca-serve-start with fake python3/tailscale/AppRun to prove exit 3
        # when held initially AND when hold appears during the Tailscale wait (zero AppRun execs), and
        # verify python3 -I ignores a cwd shadowing module.
        import subprocess as sp
        import sys
        with tempfile.TemporaryDirectory() as tmp:
            td = pathlib.Path(tmp)
            kit_lib = pathlib.Path(__file__).resolve().parents[1] / 'kit/lib'
            shadow_cwd = td / 'cwd'
            shadow_cwd.mkdir()
            (shadow_cwd / 'ce_stage_d.py').write_text(
                'def assert_no_hold(*_a, **_kw):\n    raise RuntimeError("shadow-imported")\n'
            )
            iso_check = sp.run(
                [sys.executable, '-I', '-c',
                 f'import sys; sys.path.insert(0, {str(kit_lib)!r}); import ce_stage_d; print(ce_stage_d.__file__)'],
                cwd=shadow_cwd, capture_output=True, text=True,
                env={'PATH': '/usr/bin:/bin', 'PYTHONPATH': str(shadow_cwd)},
            )
            self.assertEqual(iso_check.returncode, 0, iso_check.stderr)
            self.assertEqual(pathlib.Path(iso_check.stdout.strip()).resolve(), (kit_lib / 'ce_stage_d.py').resolve())

            app_log = td / 'apprun.log'
            py_log = td / 'py.log'
            script = td / 'orca-serve-start'
            fake_bin = td / 'bin'
            fake_bin.mkdir()
            (fake_bin / 'tailscale').write_text('#!/usr/bin/env bash\necho 100.64.0.10\n')
            (fake_bin / 'tailscale').chmod(0o755)
            fake_apprun = td / 'AppRun'
            fake_apprun.write_text(f'#!/usr/bin/env bash\necho ran >> "{app_log}"\n')
            fake_apprun.chmod(0o755)
            py_wrap = fake_bin / 'python3'
            py_wrap.write_text(
                f'#!/usr/bin/env bash\n'
                f'printf "%s\\n" "$*" >> "{py_log}"\n'
                f'code="${{@: -1}}"\n'
                f'exec "{sys.executable}" -I -c "import os, pathlib, sys; '
                f'sys.path.insert(0, {str(kit_lib)!r}); '
                f'import ce_stage_d as s, ce_orca_update as u; '
                f's.HOLD_ROOT = pathlib.Path({str(stage_d.HOLD_ROOT)!r}); '
                f's.CUSTODY_UID = os.geteuid(); '
                f'u.PUBLIC_STATE = pathlib.Path({str(td / "no-pub.json")!r}); '
                f'exec(sys.argv[1], {{}})" "$code"\n'
            )
            py_wrap.chmod(0o755)
            patched = (text
                       .replace('/usr/bin/python3', str(py_wrap))
                       .replace('/usr/local/lib/ce-dev/lib', str(kit_lib))
                       .replace('/opt/orca/current/AppRun', str(fake_apprun)))
            script.write_text(patched)
            script.chmod(0o755)

            env = dict(os.environ, PATH=f'{fake_bin}:/usr/bin:/bin')

            # 1. Held initially -> exits 3 before tailscale or AppRun.
            res = sp.run([str(script)], cwd=shadow_cwd, env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 3, res.stderr)
            self.assertFalse(app_log.exists())

            # 2. Hold appears during tailscale wait -> second guard (Stage D only) exits 3 before AppRun.
            py_log.unlink()
            hold.unlink()
            (fake_bin / 'tailscale').write_text(f'#!/usr/bin/env bash\ntouch "{hold}"\necho 100.64.0.10\n')
            res2 = sp.run([str(script)], cwd=shadow_cwd, env=env, capture_output=True, text=True)
            self.assertEqual(res2.returncode, 3, res2.stderr)
            self.assertFalse(app_log.exists())
            calls = py_log.read_text().splitlines()
            self.assertEqual(len(calls), 2)
            self.assertIn('startup_guard()', calls[0])
            self.assertIn('assert_no_hold("orca.start")', calls[1])
            self.assertNotIn('startup_guard', calls[1])


if __name__ == '__main__':
    unittest.main()
