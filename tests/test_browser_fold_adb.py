"""phone ADB ownership and private pairing, using fake endpoints."""
import asyncio
from contextlib import asynccontextmanager
import errno
import json
from pathlib import Path
import os
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import ANY, AsyncMock, Mock, patch

import support  # noqa: F401

from ce_browser_ctl.fold_adb import FoldAdb
from ce_browser_ctl.control import Refused
from ce_browser_ctl.tailnet import TailnetDialTimeout, TailnetTargetRefused


class FoldAdbTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.config = SimpleNamespace(state=self.root, instance=SimpleNamespace(runtime=self.root))

    async def test_server_ack_and_exact_owned_stop_leave_the_key_directory(self):
        child = Mock(poll=Mock(return_value=None), wait=Mock(return_value=-9))

        def spawn(argv, **options):
            os.write(options['pass_fds'][0], b'OK\n')
            self.assertEqual(options['env']['ADB_USB'], '0')
            self.assertEqual(options['env']['ADB_EMU'], '0')
            self.assertEqual(options['env']['ADB_MDNS'], '0')
            self.assertEqual(options['env']['HOME'], str(self.root / 'phone-adb'))
            self.assertIn('--reply-fd', argv)
            self.assertIn('nodaemon', argv)
            return child

        adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock(), popen=spawn)
        adb.version = AsyncMock()
        await adb.start_server()
        self.assertTrue(adb.server_ready)
        self.assertEqual(adb.home.stat().st_mode & 0o777, 0o700)
        await adb.reset()
        child.kill.assert_called_once_with()
        child.wait.assert_called_once_with()
        self.assertTrue(adb.home.is_dir())
        self.assertFalse(adb.path.parent.exists())

    async def test_pairing_code_uses_only_the_private_smart_socket_then_restarts_adbd(self):
        adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock())
        adb.home.mkdir()
        adb.start_server = AsyncMock()
        adb.bridge = AsyncMock(return_value='127.0.0.1:12345')
        adb.host_reply = AsyncMock(return_value=b'Successfully paired to 127.0.0.1:12345')
        adb.select_device = AsyncMock(return_value=True)
        server = Mock()
        server.readexactly = AsyncMock(return_value=b'OKAY')
        server.readline = AsyncMock(return_value=b'restarting in TCP mode port: 5555\n')
        writer = Mock(drain=AsyncMock())

        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def channel():
            yield server, writer

        adb.channel = channel
        await adb.arm(23456, pair_port=34567, code='123456')
        adb.host_reply.assert_awaited_once_with('host:pair:123456:127.0.0.1:12345')
        adb.select_device.assert_awaited_once_with(23456, on_stage=ANY)
        self.assertTrue((adb.home / 'paired').is_file())
        self.assertEqual(writer.write.call_args.args, (b'000atcpip:5555',))

    async def test_no_wireless_listener_does_not_keep_an_adb_server(self):
        adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock(side_effect=OSError))
        adb.start_server = AsyncMock()
        adb.stop = Mock()
        self.assertFalse(await adb.connect())
        adb.dial.assert_awaited_once_with('198.51.100.33', 5555)
        adb.stop.assert_called_once_with()

    async def test_alternate_debugging_port_checks_tls_and_names_a_rejected_stored_key(self):
        for line, rejected in (
            (b'adb E tls_connection.cpp:290 Post-handshake SSL_peek failed [SSLV3_ALERT_BAD_CERTIFICATE]\n', True),
            (b'adb E tls_connection.cpp:290 Post-handshake SSL_peek failed [UNEXPECTED_EOF]\n', False),
            (b'', False),
        ):
            with self.subTest(certificate_rejected=rejected, native_log=bool(line)):
                adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock())

                async def start(*, observe_auth=False):
                    self.assertTrue(observe_auth)
                    adb.auth_fd, writer = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
                    try:
                        os.write(writer, line)
                    finally:
                        os.close(writer)

                adb.start_server = AsyncMock(side_effect=start)
                adb.bridge = AsyncMock(return_value='127.0.0.1:12345')
                adb.host_reply = AsyncMock(return_value=b'failed to connect to 127.0.0.1:12345')
                if rejected:
                    with self.assertRaises(Refused) as error:
                        await adb.connect(port=46387)
                    self.assertEqual(error.exception.details['reason'], 'authentication_failed')
                else:
                    self.assertFalse(await adb.connect(port=46387))
                    self.assertEqual(adb.connect_failure.details['reason'], 'transport_refused')
                adb.bridge.assert_awaited_once_with(46387, on_stage=ANY, require_tls=True)
                adb.host_reply.assert_awaited_once_with('host:connect:127.0.0.1:12345')
                self.assertIsNone(adb.auth_fd)

    async def test_local_tailscaled_socket_refused_is_distinct_from_fold_port_refused(self):
        adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock(
            side_effect=ConnectionRefusedError(errno.ECONNREFUSED, 'local socket fixture')))
        adb.start_server = AsyncMock()
        self.assertFalse(await adb.connect())
        self.assertEqual(adb.connect_failure.details, {
            'phase': 'connect_port', 'reason': 'local_connection_refused', 'errno': 'ECONNREFUSED',
        })

    async def test_daemon_connection_termination_is_logged_without_raw_stderr(self):
        adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock())

        async def start(*, observe_auth=False):
            adb.auth_fd, writer = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
            try:
                os.write(writer, b'adb I 11-21 21:52:44 42 42 transport.cpp:1170] '
                         b'127.0.0.1:12345: connection terminated: read failed\n'
                         b'adb E fixture.cpp:45] private stderr fixture\n')
            finally:
                os.close(writer)

        adb.start_server = AsyncMock(side_effect=start)
        adb.bridge = AsyncMock(return_value='127.0.0.1:12345')
        adb.host_reply = AsyncMock(return_value=b'failed to connect to 127.0.0.1:12345')
        self.assertFalse(await adb.connect(port=46387))
        self.assertEqual(adb.connect_failure.details, {
            'phase': 'adb_transport', 'reason': 'transport_closed', 'stderr': 'ADB connection terminated: read failed',
        })
        self.assertIsNone(adb.auth_fd)

    async def test_daemon_trace_ignores_the_suffix_of_an_oversized_or_unrelated_line(self):
        adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock())
        adb.auth_fd, writer = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
        self.addCleanup(os.close, writer)

        async def close_trace():
            adb.close_auth_trace()

        self.addAsyncCleanup(close_trace)
        valid = (b'adb I 11-21 21:52:44 42 42 transport.cpp:1170] '
                 b'127.0.0.1:5555: connection terminated: read failed\n')
        os.write(writer, b'x' * 600)
        adb.read_auth_trace()
        os.write(writer, valid + valid.replace(b'transport.cpp', b'not_transport.cpp'))
        adb.read_auth_trace()
        self.assertIsNone(adb.daemon_stderr)
        os.write(writer, valid)
        adb.read_auth_trace()
        self.assertEqual(adb.daemon_stderr, 'ADB connection terminated: read failed')

    async def test_smart_socket_offline_reply_is_a_named_transport_failure(self):
        adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock())
        adb.start_server = AsyncMock()
        adb.bridge = AsyncMock(return_value='127.0.0.1:12345')
        adb.host_reply = AsyncMock(return_value=b'connected to 127.0.0.1:12345')

        @asynccontextmanager
        async def channel():
            reader = asyncio.StreamReader()
            reader.feed_data(b'FAIL000edevice offline')
            reader.feed_eof()
            yield reader, Mock(drain=AsyncMock())

        adb.channel = channel
        self.assertFalse(await adb.connect(port=46387))
        self.assertEqual(adb.connect_failure.details['reason'], 'transport_offline')

    async def test_transport_selection_distinguishes_known_fail_from_invalid_status(self):
        for status, body, reason in (
            (b'JUNK', b'device offline', 'transport_refused'),
            (b'FAIL', b"device '127.0.0.1:12345' not found", 'transport_closed'),
            (b'FAIL', b"device '127.0.0.1:54321' not found", 'transport_refused'),
        ):
            with self.subTest(status=status, reason=reason):
                adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock())
                adb.start_server = AsyncMock()
                adb.bridge = AsyncMock(return_value='127.0.0.1:12345')
                adb.host_reply = AsyncMock(return_value=b'connected to 127.0.0.1:12345')

                @asynccontextmanager
                async def channel():
                    reader = asyncio.StreamReader()
                    reader.feed_data(status + f'{len(body):04x}'.encode() + body)
                    reader.feed_eof()
                    yield reader, Mock(drain=AsyncMock())

                adb.channel = channel
                self.assertFalse(await adb.connect(port=46387))
                self.assertEqual(adb.connect_failure.details['reason'], reason)

    async def test_invalid_transport_reply_stays_generic_with_valid_daemon_stderr(self):
        for reply in (b'JUNK000edevice offline', b'FA', b'FAIL000edevice'):
            with self.subTest(reply=reply):
                adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock())

                async def start(*, observe_auth=False):
                    adb.auth_fd, writer = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
                    try:
                        os.write(writer, b'adb I 11-21 21:52:44 42 42 transport.cpp:1170] '
                                 b'127.0.0.1:12345: connection terminated: read failed\n')
                    finally:
                        os.close(writer)

                @asynccontextmanager
                async def channel():
                    reader = asyncio.StreamReader()
                    reader.feed_data(reply)
                    reader.feed_eof()
                    yield reader, Mock(drain=AsyncMock())

                adb.start_server = start
                adb.bridge = AsyncMock(return_value='127.0.0.1:12345')
                adb.host_reply = AsyncMock(return_value=b'connected to 127.0.0.1:12345')
                adb.channel = channel
                self.assertFalse(await adb.connect(port=46387))
                self.assertEqual(adb.connect_failure.details, {
                    'phase': 'adb_transport', 'reason': 'transport_refused',
                    'stderr': 'ADB connection terminated: read failed',
                })

    async def test_rearm_fences_the_wire_after_transport_selection(self):
        adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock())
        writer = Mock(drain=AsyncMock())
        reader = asyncio.StreamReader()
        reader.feed_data(b'OKAY')
        reader.feed_eof()

        @asynccontextmanager
        async def channel():
            yield reader, writer

        def stale():
            expected = ('host:transport:' + adb.serial).encode()
            writer.write.assert_called_once_with(f'{len(expected):04x}'.encode() + expected)
            raise Refused('stale_view', 'Refresh the phone screen.')

        adb.channel = channel
        with self.assertRaises(Refused) as failure:
            await adb.switch_to_5555(before_dispatch=stale)
        self.assertEqual(failure.exception.code, 'stale_view')
        writes = [item.args[0] for item in writer.write.call_args_list]
        self.assertFalse(any(b'tcpip:' in entry for entry in writes))

    async def test_missing_private_key_invalidates_a_pair_marker_before_startup(self):
        adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock())
        adb.prepare_home()
        (adb.home / 'paired').touch(mode=0o600)
        adb.prepare_home()
        (adb.home / '.android' / 'adbkey').touch(mode=0o600)
        self.assertFalse(adb.paired())

    async def test_validated_port_is_private_and_survives_daemon_restart(self):
        adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock())
        adb.prepare_home()
        (adb.home / 'paired').touch(mode=0o600)
        (adb.home / '.android' / 'adbkey').touch(mode=0o600)
        adb.shell = AsyncMock(return_value=b'')
        await adb.remember_debugging_port(38247)
        restarted = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock())
        self.assertEqual(restarted.remembered_debugging_port(), 38247)
        self.assertEqual((adb.home / 'debugging-port.json').stat().st_mode & 0o777, 0o600)
        adb.shell.assert_awaited_once_with('getprop service.adb.tls.port', timeout=3, cap=32, before_dispatch=ANY)
        restarted.shell = AsyncMock(return_value=b'49123\n')
        await restarted.remember_debugging_port()
        self.assertEqual(adb.remembered_debugging_port(), 49123)

    async def test_unavailable_or_invalid_port_property_preserves_the_last_verified_port(self):
        adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock())
        adb.prepare_home()
        (adb.home / 'paired').touch(mode=0o600)
        key = adb.home / '.android' / 'adbkey'
        key.touch(mode=0o600)
        adb.shell = AsyncMock(return_value=b'')
        await adb.remember_debugging_port(38247)
        for invalid in (b'', b'-1', b'0', b'65536', b'5555', b'5900', b'38247\n49230', b'hostname'):
            with self.subTest(property_value=invalid):
                adb.shell.return_value = invalid
                await adb.remember_debugging_port()
                self.assertEqual(adb.remembered_debugging_port(), 38247)
        key.unlink()
        adb.prepare_home()
        self.assertIsNone(adb.remembered_debugging_port())

    async def test_cache_rejects_public_and_linked_state_and_ignores_fixed_temp_file(self):
        adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock())
        adb.prepare_home()
        (adb.home / 'paired').touch(mode=0o600)
        (adb.home / '.android/adbkey').touch(mode=0o600)
        old_temp = adb.home / '.debugging-port.json.new'
        old_temp.write_text('fixture')
        old_temp.chmod(0o644)
        adb.shell = AsyncMock(return_value=b'')
        await adb.remember_debugging_port(38247)
        self.assertEqual(old_temp.read_text(), 'fixture')
        self.assertEqual(adb.port_file.stat().st_mode & 0o777, 0o600)
        adb.port_file.chmod(0o644)
        self.assertIsNone(adb.remembered_debugging_port())
        adb.port_file.chmod(0o600)
        os.link(adb.port_file, adb.home / 'extra-link')
        self.assertIsNone(adb.remembered_debugging_port())

    async def test_cached_port_is_invalidated_by_key_marker_or_destination_replacement(self):
        adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock())
        adb.prepare_home()
        marker = adb.home / 'paired'
        key = adb.home / '.android/adbkey'
        for file in (marker, key):
            file.touch(mode=0o600)
        adb.shell = AsyncMock(return_value=b'')
        for replaced in (key, marker):
            with self.subTest(path=replaced.name):
                await adb.remember_debugging_port(38247)
                self.assertEqual(adb.remembered_debugging_port(), 38247)
                other = FoldAdb(self.config, '198.51.100.34', dial=AsyncMock())
                self.assertIsNone(other.remembered_debugging_port())
                replacement = replaced.with_name('replacement')
                replacement.touch(mode=0o600)
                replacement.replace(replaced)
                self.assertIsNone(adb.remembered_debugging_port())

    async def test_pairing_replacement_during_port_read_cannot_publish_the_old_connection(self):
        adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock())
        adb.prepare_home()
        marker = adb.home / 'paired'
        marker.touch(mode=0o600)
        (adb.home / '.android/adbkey').touch(mode=0o600)

        async def getprop(*args, **options):
            new_marker = marker.with_name('new-marker')
            new_marker.touch(mode=0o600)
            new_marker.replace(marker)
            return b''

        adb.shell = getprop
        with self.assertRaises(Refused) as rejected:
            await adb.remember_debugging_port(38247)
        self.assertEqual(rejected.exception.details['reason'], 'pairing_identity_changed')
        self.assertFalse(adb.port_file.exists())

    async def test_staged_port_is_discarded_if_pairing_or_daemon_changes_during_write(self):
        for changed in ('marker', 'daemon'):
            with self.subTest(changed=changed):
                adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock())
                adb.prepare_home()
                marker = adb.home / 'paired'
                marker.touch(mode=0o600)
                (adb.home / '.android/adbkey').touch(mode=0o600)
                adb.pairing_at_start = adb.pairing_identity()
                adb.process = Mock(poll=Mock(return_value=None))
                adb.ready_token = adb.token = object()
                adb.shell = AsyncMock(return_value=b'')
                dump = json.dump

                def stage(document, stream):
                    dump(document, stream)
                    if changed == 'marker':
                        replacement = marker.with_name('replacement')
                        replacement.touch(mode=0o600)
                        replacement.replace(marker)
                    else:
                        adb.process = Mock(poll=Mock(return_value=None))

                with patch('ce_browser_ctl.fold_adb.json.dump', side_effect=stage):
                    with self.assertRaises(Refused) as failure:
                        await adb.remember_debugging_port(38247)
                self.assertEqual(failure.exception.details['phase'], 'remember_port')
                self.assertFalse(adb.port_file.exists())
                self.assertEqual(list(adb.home.glob('.debugging-port-*')), [])

    async def test_normal_adb_connect_keeps_the_transport_phase_and_safe_cause(self):
        for fault, details in (
            (TailnetDialTimeout(), {'phase': 'connect_port', 'reason': 'target_timeout'}),
            (TimeoutError(), {'phase': 'connect_port', 'reason': 'deadline'}),
            (TailnetTargetRefused(errno.ECONNREFUSED, 'private fixture'),
             {'phase': 'connect_port', 'reason': 'connection_refused', 'errno': 'ECONNREFUSED'}),
        ):
            with self.subTest(fault=type(fault).__name__):
                adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock(side_effect=fault))
                adb.start_server = AsyncMock()
                adb.stop = Mock()
                self.assertFalse(await adb.connect())
                self.assertEqual(adb.connect_failure.details, details)
                self.assertNotIn('private fixture', str(adb.connect_failure))

    async def test_normal_adb_protocol_refusal_leaves_the_public_payload_unchanged(self):
        adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock())
        error = Refused('phone_adb', 'The phone ADB server returned an invalid reply.')
        adb.start_server = AsyncMock(side_effect=error)
        adb.stop = Mock()
        with self.assertRaises(Refused) as rejected:
            await adb.connect()
        self.assertIs(rejected.exception, error)
        self.assertEqual(error.payload(), {'refused': 'phone_adb', 'message': str(error)})
        self.assertEqual(adb.connect_failure.details, {'phase': 'adb_server', 'reason': 'adb_refused'})

    async def test_pairing_discovers_only_a_single_open_port_and_keeps_the_key_on_fallback(self):
        for index, (open_ports, tls_ok, expected) in enumerate((
            ({41993}, True, True), ({41993, 41994}, True, False), (set(), True, False), ({41993}, False, False),
        )):
            with self.subTest(open_ports=open_ports, tls_ok=tls_ok):
                state = self.root / str(index)
                state.mkdir()
                config = SimpleNamespace(state=state, instance=self.config.instance)
                discovered = Mock()

                async def dial(address, port):
                    self.assertEqual(address, '198.51.100.33')
                    if port not in open_ports:
                        raise ConnectionRefusedError()
                    return None, discovered

                adb = FoldAdb(config, '198.51.100.33', dial=AsyncMock(side_effect=dial))
                adb.prepare_home()
                (adb.home / '.android/adbkey').touch(mode=0o600)
                adb.start_server = AsyncMock()
                adb.bridge = AsyncMock(return_value='127.0.0.1:12345')
                adb.host_reply = AsyncMock(return_value=b'Successfully paired to 127.0.0.1:12345')
                adb.select_device = AsyncMock(return_value=tls_ok)
                reader = Mock(readexactly=AsyncMock(return_value=b'OKAY'),
                              readline=AsyncMock(return_value=b'restarting in TCP mode port: 5555\n'))
                writer = Mock(drain=AsyncMock())

                @asynccontextmanager
                async def channel():
                    yield reader, writer

                adb.channel = channel
                with patch('ce_browser_ctl.fold_adb.DISCOVERY_PORTS', (5900, 41992, 41993, 41994), create=True):
                    self.assertIs(await adb.arm(None, pair_port=37121, code='482915'), expected)
                self.assertTrue(adb.paired())
                self.assertNotIn(5900, [entry.args[1] for entry in adb.dial.await_args_list])
                self.assertEqual(discovered.transport.abort.call_count, len(open_ports))
                if len(open_ports) == 1:
                    adb.select_device.assert_awaited_once_with(41993, require_tls=True)
                else:
                    adb.select_device.assert_not_awaited()
                if expected:
                    self.assertEqual(writer.write.call_args.args, (b'000atcpip:5555',))
                else:
                    writer.write.assert_not_called()

    async def test_discovered_transport_requires_the_adb_tls_header(self):
        header = b'STLS\0\0\0\x01' + b'\0' * 12 + b'\xac\xab\xb3\xac'
        for prefix in (b'HTTP/1.1 200 OK\r\n\r\nwrong', header):
            with self.subTest(tls=prefix == header):
                reader = asyncio.StreamReader()
                reader.feed_data(prefix)
                reader.feed_eof()
                writer = Mock(drain=AsyncMock())
                if prefix == header:
                    await FoldAdb.pump(reader, writer, require_tls=True)
                    writer.write.assert_called_once_with(header)
                else:
                    with self.assertRaises(ConnectionAbortedError):
                        await FoldAdb.pump(reader, writer, require_tls=True)
                    writer.write.assert_not_called()

    async def test_setup_names_port_errors_and_a_rejected_exchange(self):
        for failure, stage, reason in (
            (ConnectionRefusedError(), 'pairing_port', 'connection_refused'),
            (TimeoutError(), 'pairing_port', 'timeout'),
            (TailnetDialTimeout(), 'pairing_port', 'target_timeout'),
            (b'Failed: Wrong password or connection was dropped.', 'pairing_exchange', 'code_rejected_or_disconnected'),
            (False, 'debugging_port', 'adb_refused'),
        ):
            with self.subTest(stage=stage, reason=reason):
                adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock())
                adb.home.mkdir(exist_ok=True)
                adb.start_server = AsyncMock()
                adb.bridge = AsyncMock(return_value='127.0.0.1:12345',
                                       side_effect=failure if isinstance(failure, OSError) else None)
                adb.host_reply = AsyncMock(return_value=(failure if isinstance(failure, bytes)
                                                         else b'Successfully paired to 127.0.0.1:12345'))
                adb.select_device = AsyncMock(return_value=False)
                with self.assertRaises(Refused) as failed:
                    await adb.arm(23456, pair_port=34567, code='123456')
                self.assertEqual(failed.exception.code, 'phone_pairing')
                self.assertEqual(failed.exception.details, {'stage': stage, 'reason': reason})
                self.assertNotIn('123456', str(failed.exception))

    async def test_local_adb_timeout_after_the_tcp_port_opened_is_not_a_fold_port_timeout(self):
        adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock())
        adb.start_server = AsyncMock()
        adb.bridge = AsyncMock(return_value='127.0.0.1:12345')

        async def withhold_reply(command):
            await asyncio.Future()

        adb.host_reply = AsyncMock(side_effect=withhold_reply)
        deadline = asyncio.timeout
        with patch('ce_browser_ctl.fold_adb.asyncio.timeout', side_effect=lambda _: deadline(0)), \
                self.assertRaises(Refused) as failed:
            await adb.arm(23456)
        adb.host_reply.assert_awaited_once_with('host:connect:127.0.0.1:12345')
        self.assertEqual(failed.exception.details, {'stage': 'adb_transport', 'reason': 'timeout'})

    async def test_local_bridge_failure_after_the_tcp_port_opened_names_the_bridge(self):
        writer = Mock()
        adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock(return_value=(None, writer)))
        adb.start_server = AsyncMock()
        with patch('ce_browser_ctl.fold_adb.asyncio.start_server', side_effect=OSError), \
                self.assertRaises(Refused) as failed:
            await adb.arm(23456)
        self.assertEqual(failed.exception.details, {'stage': 'local_bridge', 'reason': 'io_error'})
        writer.transport.abort.assert_called_once_with()

    async def test_fold_key_cannot_be_an_alias_to_another_key(self):
        spawn = Mock()
        adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock(), popen=spawn)
        keys = adb.home / '.android'
        adb.home.mkdir(mode=0o700)
        keys.mkdir(mode=0o700)
        other = self.root / 'other-key'
        other.touch(mode=0o600)
        (keys / 'adbkey').symlink_to(other)
        with self.assertRaisesRegex(Refused, "own private file"):
            await adb.start_server()
        spawn.assert_not_called()

    async def test_arm_detects_lost_pairing_on_debugging_port_and_clears_paired_state(self):
        adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock())
        adb.prepare_home()
        (adb.home / 'paired').touch(mode=0o600)
        (adb.home / '.android' / 'adbkey').touch(mode=0o600)
        adb.shell = AsyncMock(return_value=b'')
        await adb.remember_debugging_port(41993)
        self.assertTrue(adb.paired())
        self.assertEqual(adb.remembered_debugging_port(), 41993)

        async def start(*, observe_auth=False):
            self.assertTrue(observe_auth)
            adb.auth_fd, writer = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
            try:
                os.write(writer, b'adb E tls_connection.cpp:290 Post-handshake SSL_peek failed '
                                 b'[SSLV3_ALERT_BAD_CERTIFICATE]\n')
            finally:
                os.close(writer)

        adb.start_server = AsyncMock(side_effect=start)
        adb.bridge = AsyncMock(return_value='127.0.0.1:12345')
        adb.host_reply = AsyncMock(return_value=b'failed to connect to 127.0.0.1:12345')
        with self.assertRaises(Refused) as failed:
            await adb.arm(41993)
        self.assertEqual(failed.exception.code, 'phone_pairing')
        self.assertEqual(failed.exception.details, {'stage': 'adb_transport', 'reason': 'authentication_failed'})
        self.assertIn('pair again', str(failed.exception).lower())
        adb.bridge.assert_awaited_once_with(41993, on_stage=ANY, require_tls=True)
        self.assertFalse(adb.paired())
        self.assertIsNone(adb.remembered_debugging_port())

    async def test_select_device_detects_lost_pairing_on_post_connect_tls_and_5555(self):
        # TLS 1.3: host:connect reports connected, then transport fails after cert rejection is logged.
        adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock())

        async def start(*, observe_auth=False):
            adb.auth_fd, writer = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
            try:
                os.write(writer, b'adb E tls_connection.cpp:290 Post-handshake SSL_peek failed '
                                 b'[TLSV1_ALERT_UNKNOWN_CA]\n')
            finally:
                os.close(writer)

        @asynccontextmanager
        async def fail_channel(payload):
            reader = asyncio.StreamReader()
            reader.feed_data(b'FAIL' + f'{len(payload):04x}'.encode() + payload)
            reader.feed_eof()
            yield reader, Mock(drain=AsyncMock())

        adb.start_server = AsyncMock(side_effect=start)
        adb.bridge = AsyncMock(return_value='127.0.0.1:12345')
        adb.host_reply = AsyncMock(return_value=b'connected to 127.0.0.1:12345')
        adb.channel = lambda: fail_channel(b'device offline')
        with self.assertRaises(Refused) as failed:
            await adb.connect(port=41993)
        self.assertEqual(failed.exception.details['reason'], 'authentication_failed')

        # Port 5555: device unauthorized on host:transport.
        adb5555 = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock())
        adb5555.start_server = AsyncMock()
        adb5555.bridge = AsyncMock(return_value='127.0.0.1:12345')
        adb5555.host_reply = AsyncMock(return_value=b'connected to 127.0.0.1:12345')
        adb5555.channel = lambda: fail_channel(b'device unauthorized.')
        with self.assertRaises(Refused) as failed5555:
            await adb5555.connect()
        self.assertEqual(failed5555.exception.details['reason'], 'authentication_failed')

    async def test_reachable_pings_tailnet_and_fails_closed_when_phone_does_not_answer(self):
        ping = AsyncMock(return_value=None)
        adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock(), ping=ping)
        self.assertFalse(await adb.reachable())
        self.assertEqual(ping.await_count, 2)
        ping = AsyncMock(side_effect=[None, 24.5])
        adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock(), ping=ping)
        self.assertTrue(await adb.reachable())
        self.assertEqual(ping.await_count, 2)
        ping = AsyncMock(return_value=12.0)
        adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock(), ping=ping)
        self.assertTrue(await adb.reachable())
        self.assertEqual(ping.await_count, 1)

    async def test_connect_raises_auth_failed_when_tls_bridge_drops_after_select_with_auth_denied(self):
        adb = FoldAdb(self.config, '198.51.100.33', dial=AsyncMock())

        async def start(*, observe_auth=False):
            adb.auth_fd, writer = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
            try:
                os.write(writer, b'adb E tls_connection.cpp:290 Post-handshake SSL_peek failed '
                                 b'[SSLV3_ALERT_BAD_CERTIFICATE]\n')
            finally:
                os.close(writer)

        async def select(_port, *, on_stage=None, require_tls=False):
            self.assertTrue(require_tls)
            adb.token = None
            return True

        adb.start_server = AsyncMock(side_effect=start)
        adb.select_device = AsyncMock(side_effect=select)
        with self.assertRaises(Refused) as failed:
            await adb.connect(port=41993)
        self.assertEqual(failed.exception.code, 'phone_adb')
        self.assertEqual(failed.exception.details['reason'], 'authentication_failed')


if __name__ == '__main__':
    unittest.main()
