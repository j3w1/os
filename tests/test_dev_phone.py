"""Mocked lifecycle and derived-image checks for OS Phone."""
import support  # noqa: F401

import asyncio
import errno
import importlib.util
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

import ce_dev_phone as phone


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    'dev_phone_image', ROOT / 'kit/browser/dev-phone/prepare.py')
image = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(image)


class UnitTests(unittest.TestCase):
    def test_privileged_runtime_has_a_parent_device_allowlist(self):
        unit = (ROOT / 'kit/templates/ce-dev-phone.service').read_text().splitlines()
        self.assertIn('DevicePolicy=closed', unit)
        self.assertEqual({line for line in unit if line.startswith('DeviceAllow=')}, {
            'DeviceAllow=char-* m', 'DeviceAllow=block-* m',
            'DeviceAllow=/dev/char/10:237 rw', 'DeviceAllow=block-loop rw',
            'DeviceAllow=/dev/char/10:236 rw', 'DeviceAllow=block-device-mapper rw',
            'DeviceAllow=char-rust_binder rw', 'DeviceAllow=/dev/char/10:200 rw',
        })
        for key in ('Wants', 'After'):
            entries = {item for line in unit if line.startswith(key + '=') for item in line.split('=', 1)[1].split()}
            self.assertEqual(entries, {'network-online.target'} | {'modprobe@' + module + '.service' for module in (
                'loop', 'dm_mod', 'dm_verity', 'dm_bufio', 'reed_solomon', 'tun', 'overlay')})

    def test_podman_runtime_paths_are_kept_outside_the_service_runtime_directory(self):
        entries = (ROOT / 'kit/templates/ce-dev-phone.tmpfiles').read_text().splitlines()
        self.assertIn(f'd {phone.PODMAN_RUN} 0700 root root -', entries)
        self.assertFalse(phone.PODMAN_RUN.is_relative_to(phone.RUN))
        self.assertIn(f'--runroot={phone.PODMAN_RUN}/runroot', phone.PODMAN)
        self.assertIn(f'--tmpdir={phone.PODMAN_RUN}/tmp', phone.PODMAN)

    def test_only_unix_socket_activates_service_and_clears_failed_trigger(self):
        socket = (ROOT / 'kit/templates/ce-dev-phone.socket').read_text()
        service = (ROOT / 'kit/templates/ce-dev-phone.service').read_text()
        self.assertEqual([line for line in socket.splitlines() if line.startswith('Listen')],
                         ['ListenStream=/run/ce-dev-phone-api/adb.sock'])
        for rule in ('SocketUser=root', 'SocketGroup=ce-dev-phone-client', 'SocketMode=0660', 'DirectoryMode=0750',
                     'Accept=no', 'FlushPending=yes', 'WantedBy=sockets.target'):
            self.assertIn(rule, socket.splitlines())
        tmpfiles = (ROOT / 'kit/templates/ce-dev-phone.tmpfiles').read_text().splitlines()
        self.assertIn('d /run/ce-dev-phone-api 0750 root ce-dev-phone-client -', tmpfiles)
        self.assertIn('d /home/ce-dev-phone 0700 root root -', tmpfiles)
        self.assertIn('d /home/ce-dev-phone/data 0771 1000 1000 -', tmpfiles)
        self.assertIn('Restart=no', service.splitlines())
        self.assertIn('RuntimeDirectoryMode=0755', service.splitlines())
        self.assertNotIn('[Install]', service)
        self.assertNotIn('ExecStop', service)
        self.assertNotIn('sysctl', service)
        self.assertNotIn('docker', service.lower())
        self.assertNotIn('ExecStartPre=', service)

    def test_fresh_loop_control_provisions_only_an_unbound_minor_zero(self):
        device = Mock(st_mode=stat.S_IFCHR | 0o600, st_rdev=phone.os.makedev(10, 237))
        with tempfile.TemporaryDirectory() as root:
            control = Path(root) / 'loop-control'
            control.touch()
            for existing in (None, OSError(errno.EEXIST, 'fixture')):
                with (patch.object(phone.os, 'fstat', return_value=device),
                      patch.object(phone.fcntl, 'ioctl', side_effect=existing) as ioctl):
                    phone.provision_loop_zero(control)
                self.assertEqual(ioctl.call_args.args[1:], (phone.LOOP_CTL_ADD, 0))


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_create_cannot_run_before_recovery_and_publication_of_the_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = phone.Runtime(root, state=root)

            async def step(stage, argv):
                if stage == 'create Android container':
                    recovery.assert_awaited_once()
                    record = json.loads(runtime.receipt.read_text())
                    self.assertEqual(record, {'name': runtime.container_name, 'id': None, 'podman': list(phone.PODMAN)})
                    self.assertIn('--name', argv)
                    self.assertIn('--label=ce.dev.phone.invocation=' + record['name'], argv)
                    raise phone.PhoneError('interrupted create')

            async def start_child(name, argv):
                runtime.children[name] = Mock(pid=42)
                (runtime.private / 'pasta.pid').write_text('42\n')

            with (patch.object(phone, 'private_dir'), patch.object(phone, 'provision_loop_zero'),
                  patch.object(runtime, 'remove_invocation', new_callable=AsyncMock) as recovery,
                  patch.object(runtime, 'prepare_keys', return_value=root / 'adbkey.pub'),
                  patch.object(runtime, 'prepare_image', return_value='a' * 64),
                  patch.object(runtime, 'step', side_effect=step),
                  patch.object(runtime, 'start_child', side_effect=start_child)):
                with self.assertRaisesRegex(phone.PhoneError, 'interrupted create'):
                    await runtime.boot()

    async def test_recovery_finishes_exact_removal_before_clearing_the_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            previous = phone.Runtime(root / 'previous', state=root)
            previous.record_invocation(previous.container_name)
            invocation = json.loads(previous.receipt.read_text())
            self.assertEqual(invocation, {'name': previous.container_name, 'id': None, 'podman': list(phone.PODMAN)})
            self.assertEqual(stat.S_IMODE(previous.receipt.stat().st_mode), 0o600)
            runtime = phone.Runtime(root / 'current', state=root)
            android = 'a' * 64
            owned = f'{android} {previous.container_name} {previous.container_name}'.encode()
            with (patch.object(phone, 'read_private_file', side_effect=lambda path, _: path.read_bytes()),
                  patch.object(runtime, 'step', new_callable=AsyncMock,
                               side_effect=[(b'', 0), (owned, 0), (b'', 0), (b'', 0)]) as step):
                with self.assertRaisesRegex(phone.PhoneError, 'removal'):
                    await runtime.remove_invocation()
                self.assertTrue(previous.receipt.exists())
                self.assertEqual(json.loads(previous.receipt.read_text())['id'], android)
                self.assertEqual(step.await_args_list[2].args[1][-1], android)
                step.reset_mock(side_effect=True)
                step.side_effect = [(b'', 0), (owned, 0), (b'', 0), (b'', 1), (b'', 1), (b'[]', 0)]
                await runtime.remove_invocation()
                self.assertFalse(previous.receipt.exists())

    async def test_recovery_checks_cid_against_exact_name_and_label_before_removal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            previous = phone.Runtime(root / 'previous', state=root)
            previous.record_invocation(previous.container_name, 'a' * 64)
            runtime = phone.Runtime(root / 'current', state=root)
            name = previous.container_name
            for record in (f'{"b" * 64} {name} {name}', f'{"a" * 64} wrong-name {name}',
                           f'{"a" * 64} {name} wrong-label'):
                with (patch.object(phone, 'read_private_file', side_effect=lambda path, _: path.read_bytes()),
                      patch.object(runtime, 'step', new_callable=AsyncMock,
                                   side_effect=[(b'', 0), (record.encode(), 0)]) as step):
                    with self.assertRaises(phone.PhoneError):
                        await runtime.remove_invocation()
                    self.assertEqual(len(step.await_args_list), 2)
                    self.assertTrue(previous.receipt.exists())

    async def test_cleanup_targets_only_the_invocation_resources(self):
        with tempfile.TemporaryDirectory() as root:
            runtime = phone.Runtime(Path(root), state=Path(root))
            runtime.claim()
            runtime.namespace_created = True
            runtime.create_requested = True
            android = 'a' * 64
            name = runtime.container_name
            runtime.record_invocation(name, android)
            child = Mock()
            child.wait = AsyncMock(return_value=0)
            child.returncode = None
            runtime.children['Pasta'] = child
            with (patch.object(phone, 'read_private_file', side_effect=lambda path, _: path.read_bytes()),
                  patch.object(runtime, 'step', new_callable=AsyncMock, side_effect=[
                      (b'', 0), (f'{android} {name} {name}'.encode(), 0), (b'', 0),
                      (b'', 1), (b'', 1), (b'[]', 0), (b'', 0)]) as step):
                await runtime.cleanup()
            self.assertEqual([call.args for call in step.await_args_list], [
                ('check invocation container', phone.PODMAN + ('container', 'exists', '--external', name)),
                ('read invocation container', phone.PODMAN + (
                    'container', 'inspect', '--format={{.Id}} {{.Name}} {{index .Config.Labels "ce.dev.phone.invocation"}}',
                    name)),
                ('remove Android', phone.PODMAN + ('rm', '--force', '--ignore', '--time=15', android)),
                ('check invocation container', phone.PODMAN + ('container', 'exists', '--external', android)),
                ('check invocation container', phone.PODMAN + ('container', 'exists', '--external', name)),
                ('list invocation storage', phone.PODMAN + ('ps', '--all', '--external', '--no-trunc', '--format=json')),
                ('unmount network namespace', ('/usr/bin/umount', '--', str(runtime.netns))),
            ])
            child.terminate.assert_called_once_with()

    async def test_cleanup_refuses_container_selectors_and_preserves_the_receipt(self):
        with tempfile.TemporaryDirectory() as root:
            runtime = phone.Runtime(Path(root), state=Path(root))
            runtime.claim()
            runtime.create_requested = True
            runtime.record_invocation(runtime.container_name, '--all')
            original = runtime.receipt.read_bytes()
            with (patch.object(phone, 'read_private_file', side_effect=lambda path, _: path.read_bytes()),
                  patch.object(runtime, 'step', new_callable=AsyncMock) as step):
                with self.assertRaisesRegex(phone.PhoneError, 'container ID'):
                    await runtime.cleanup()
            step.assert_not_awaited()
            self.assertEqual(runtime.receipt.read_bytes(), original)

    async def test_refused_startup_leaves_another_invocation_alone(self):
        with tempfile.TemporaryDirectory() as root:
            previous = phone.Runtime(Path(root), state=Path(root))
            runtime = phone.Runtime(Path(root), state=Path(root))
            previous.claim()
            previous.record_invocation(previous.container_name, 'a' * 64)
            original = previous.receipt.read_bytes()
            previous.ready.touch()
            with self.assertRaises(FileExistsError):
                runtime.claim()
            with patch.object(runtime, 'step', new_callable=AsyncMock) as step:
                await runtime.cleanup()
            step.assert_not_awaited()
            self.assertEqual(previous.receipt.read_bytes(), original)
            self.assertTrue(previous.ready.exists())

    async def test_partial_create_recovers_own_full_id_from_exact_name_and_label(self):
        with tempfile.TemporaryDirectory() as root:
            runtime = phone.Runtime(Path(root), state=Path(root))
            runtime.claim()
            runtime.create_requested = True
            name = runtime.container_name
            android = 'b' * 64
            runtime.record_invocation(name)
            record = f'{android} {name} {name}'.encode()
            with (patch.object(phone, 'read_private_file', side_effect=lambda path, _: path.read_bytes()),
                  patch.object(runtime, 'step', new_callable=AsyncMock,
                               side_effect=[(b'', 0), (record, 0), (b'', 0), (b'', 1), (b'', 1), (b'[]', 0)]) as step):
                await runtime.cleanup()
            self.assertEqual([call.args[1][-1] for call in step.await_args_list],
                             [name, name, android, android, name, '--format=json'])

    async def test_restart_recovers_a_kill_before_libpod_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            previous = phone.Runtime(root / 'previous', state=root)
            name, android = previous.container_name, 'b' * 64
            previous.record_invocation(name)
            runtime = phone.Runtime(root / 'current', state=root)
            storage = json.dumps([
                {'Id': android, 'Names': [name], 'State': 'storage', 'Command': ['storage']},
                {'Id': 'c' * 64, 'Names': ['other'], 'State': 'storage', 'Command': ['storage']},
            ]).encode()
            with (patch.object(phone, 'read_private_file', side_effect=lambda path, _: path.read_bytes()),
                  patch.object(runtime, 'step', new_callable=AsyncMock,
                               side_effect=[(b'', 0), (b'', 125), (b'', 1), (storage, 0),
                                            (b'', 0), (b'', 1), (b'', 1), (b'[]', 0)]) as step):
                await runtime.remove_invocation()
            self.assertFalse(runtime.receipt.exists())
            self.assertEqual(step.await_args_list[2].args[1][-3:], ('container', 'exists', name))
            self.assertEqual([call.args[1][-1] for call in step.await_args_list if call.args[0] == 'remove Android'],
                             [android])

    async def test_partial_start_failure_still_cleans_up_and_never_retries(self):
        with tempfile.TemporaryDirectory() as root:
            runtime = phone.Runtime(Path(root))
            listener = Mock()
            with (patch.object(runtime, 'boot', new_callable=AsyncMock,
                               side_effect=phone.PhoneError('fixture failed')) as boot,
                  patch.object(runtime, 'relay', new_callable=AsyncMock) as relay,
                  patch.object(runtime, 'cleanup', new_callable=AsyncMock) as cleanup):
                with self.assertRaisesRegex(phone.PhoneError, 'fixture failed'):
                    await runtime.serve(listener)
            boot.assert_awaited_once()
            cleanup.assert_awaited_once()
            relay.assert_not_awaited()
            self.assertFalse(runtime.ready.exists())

    async def test_idle_uses_forwarded_client_bytes_and_expires_with_an_open_connection(self):
        now = Mock(return_value=0.0)
        runtime = phone.Runtime(Path('/fixtures'), clock=now)
        source = asyncio.StreamReader()
        target = Mock()
        target.drain = AsyncMock()
        forwarding = asyncio.create_task(runtime.copy(source, target, from_client=True))
        try:
            now.return_value = 10.0
            await asyncio.sleep(0)
            self.assertEqual(runtime.idle_remaining(), 1790)
            source.feed_data(b'000chost:version')
            await asyncio.sleep(0)
            self.assertEqual(runtime.idle_remaining(), 1800)
            now.return_value = 30.0
            server_source = asyncio.StreamReader()
            server_source.feed_data(b'OKAY00040029')
            server_source.feed_eof()
            await runtime.copy(server_source, target, from_client=False)
            self.assertEqual(runtime.idle_remaining(), 1780)
            now.return_value = 1810.0
            self.assertEqual(runtime.idle_remaining(), 0)
        finally:
            source.feed_eof()
            await forwarding

    async def test_idle_relay_aborts_open_streams_and_leaves_systemd_socket_owned(self):
        server = Mock(start_serving=AsyncMock(), wait_closed=AsyncMock())
        runtime = phone.Runtime(Path('/fixtures'))
        listener = Mock()
        with (patch.object(runtime, 'idle_remaining', return_value=0),
              patch.object(phone.asyncio, 'start_unix_server', new_callable=AsyncMock,
                           return_value=server) as start):
            await runtime.relay(listener)
        start.assert_awaited_once_with(runtime.client, sock=listener, cleanup_socket=False, start_serving=False)
        server.close.assert_called_once_with()
        server.abort_clients.assert_called_once_with()
        server.wait_closed.assert_awaited_once_with()

    async def test_stalled_upload_aborts_on_stop_and_on_the_hard_deadline(self):
        open_unix = asyncio.open_unix_connection
        for stop in (True, False):
            with self.subTest(stop=stop), tempfile.TemporaryDirectory() as directory:
                runtime = phone.Runtime(Path(directory))
                stalled, finished = asyncio.Event(), asyncio.Event()
                backend = Mock()

                async def drain():
                    stalled.set()
                    await asyncio.Future()

                backend.drain = drain

                async def forward(reader, writer):
                    try:
                        await runtime.client(reader, writer)
                    finally:
                        finished.set()

                path = Path(directory) / 'front.sock'
                async with await asyncio.start_unix_server(forward, path=path):
                    with (patch.object(phone, 'RELAY_SECONDS', 30 if stop else 0.1),
                          patch.object(phone.asyncio, 'open_unix_connection', new_callable=AsyncMock,
                                       return_value=(asyncio.StreamReader(), backend))):
                        _, client = await open_unix(path)
                        try:
                            client.write(b'fixture upload')
                            await asyncio.wait_for(stalled.wait(), 1)
                            if stop:
                                client.transport.abort()
                            await asyncio.wait_for(finished.wait(), 1)
                        finally:
                            client.close()
                backend.transport.abort.assert_called()
                self.assertFalse(runtime.clients)

    async def test_adb_readiness_checks_boot_completed_on_the_keyed_transport(self):
        path = Path('/fixture/adb.sock')
        reader = asyncio.StreamReader()
        reader.feed_data(b'OKAYOKAY1\n')
        reader.feed_eof()
        writer = Mock(drain=AsyncMock())
        with patch.object(phone.asyncio, 'open_unix_connection', new_callable=AsyncMock,
                          return_value=(reader, writer)) as connection:
            self.assertTrue(await phone.android_boot_completed(path))
        connection.assert_awaited_once_with(path)
        requests = [call.args[0][4:] for call in writer.write.call_args_list]
        self.assertEqual(requests, [b'host:transport:127.0.0.1:5555', b'shell:getprop sys.boot_completed'])

    async def test_validated_key_members_still_have_to_match(self):
        runtime = phone.Runtime(Path('/fixtures'))
        directory = Path('/fixtures/keys')
        key = directory / 'adbkey'
        with (patch.object(phone, 'private_dir'),
              patch.object(phone, 'private_key_file', side_effect=(b'fixture', b'A' * 699 + b'=\n')) as read,
              patch.object(runtime, 'step', new_callable=AsyncMock,
                           return_value=(b'B' * 699 + b'=', 0)) as derive):
            with self.assertRaisesRegex(phone.PhoneError, 'do not match'):
                await runtime.verify_keys(directory)
        self.assertEqual([call.args[0] for call in read.call_args_list], [key, key.with_suffix('.pub')])
        derive.assert_awaited_once_with('derive ADB public key', (phone.ADB, 'pubkey', str(key)))


class DerivedImageTests(unittest.TestCase):
    def test_kernel_log_descriptor_points_at_a_guest_sink(self):
        command = phone.Runtime(Path('/fixture')).android_command('a' * 64, Path('/fixture/public'))
        binds = [arg for arg in command if ':/dev/kmsg:' in arg]
        self.assertEqual(binds, ['--volume=/dev/null:/dev/kmsg:rw,rprivate'])

    def test_known_guest_debug_properties_are_hardened_and_drift_is_rejected(self):
        source = 'ro.secure=1\nro.debuggable=1\n'
        self.assertEqual(image.secure_guest_identity(source), 'ro.secure=1\nro.debuggable=0\n')
        for changed in ('ro.secure=0\nro.debuggable=1\n', 'ro.debuggable=1\n', source + 'ro.debuggable=0\n'):
            with self.assertRaisesRegex(ValueError, 'guest identity'):
                image.secure_guest_identity(changed)

    def test_stock_su_is_replaced_with_an_empty_non_executable_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root, overlay = Path(directory) / 'root', Path(directory) / 'overlay'
            upstream = root / 'system/xbin/su'
            upstream.parent.mkdir(parents=True)
            upstream.touch()
            stock = Mock(st_mode=stat.S_IFREG | 0o4750, st_uid=0, st_gid=2000, st_size=51224)
            original_lstat = Path.lstat
            with patch.object(Path, 'lstat', lambda path: stock if path == upstream else original_lstat(path)):
                image.suppress_su(root, overlay)
                stock.st_mode = stat.S_IFLNK | 0o777
                with self.assertRaisesRegex(ValueError, 'upstream su'):
                    image.suppress_su(root, overlay)
            disabled = overlay / 'system/xbin/su'
            self.assertEqual(disabled.stat().st_size, 0)
            self.assertEqual(stat.S_IMODE(disabled.stat().st_mode), 0)

    def test_overlay_keeps_stock_guest_permissions_under_the_service_umask(self):
        with tempfile.TemporaryDirectory() as directory:
            root, overlay = Path(directory) / 'root', Path(directory) / 'overlay'
            (root / 'system/etc/init').mkdir(parents=True)
            modes = {'.': 0o755, 'system': 0o755, 'system/etc': 0o751, 'system/etc/init': 0o755}
            for path, mode in modes.items():
                (root / path).chmod(mode)
            previous = os.umask(0o077)
            try:
                (overlay / 'system/etc/init').mkdir(parents=True)
            finally:
                os.umask(previous)
            self.assertEqual(stat.S_IMODE((overlay / 'system').stat().st_mode), 0o700)
            image.preserve_directories(root, overlay)
            self.assertEqual({path: stat.S_IMODE((overlay / path).stat().st_mode) for path in modes}, modes)

    def test_suppresses_global_mutations_and_preserves_binder_and_adbd(self):
        source = '''on early-init
    write /proc/sys/kernel/sysrq 0
    mount tracefs tracefs /sys/kernel/tracing gid=3012
    mount pstore pstore /sys/fs/pstore nodev noexec nosuid
    mount debugfs debugfs /sys/kernel/debug mode=755
    mount configfs none /config nodev noexec nosuid
    mount binder binder /dev/binderfs stats=global
    write /proc/sys/net/ipv4/fwmark_reflect 1
    write /proc/sys/net/core/rmem_max 262144
    chmod 0220 /proc/sysrq-trigger
    chmod 0664 /proc/pressure/memory
    exec -- /system/bin/extra_free_kbytes.sh ${sys.sysctl.extra_free_kbytes}
    write /sys/class/android_usb/android0/enable 1
    write /config/usb_gadget/g1/UDC controller
    write /data/local/tmp/fixture 1
    start adbd
service llkd /system/bin/llkd
    file /proc/sysrq-trigger w
'''
        expected = '''on early-init
    mount binder binder /dev/binderfs
    write /proc/sys/net/ipv4/fwmark_reflect 1
    write /data/local/tmp/fixture 1
    start adbd
service llkd /system/bin/llkd
'''
        self.assertEqual(image.suppress_host_writes(source), expected)
        self.assertIn('redroid/redroid@sha256:' + phone.BASE_DIGEST,
                      (ROOT / 'kit/browser/dev-phone/Containerfile').read_text())

    def test_auth_property_requires_the_known_upstream_value(self):
        self.assertEqual(image.secure_properties('ro.adb.secure=0\n'), 'ro.adb.secure=1\n')
        with self.assertRaisesRegex(ValueError, 'ADB property'):
            image.secure_properties('ro.adb.secure=1\n')

    def test_logd_keeps_android_logs_without_host_kernel_or_audit_channels(self):
        source = '''service logd /system/bin/logd
    socket logd stream 0666 logd logd
    file /proc/kmsg r
    file /dev/kmsg w
    capabilities SYSLOG AUDIT_CONTROL

# Limit SELinux denial generation
service logd-auditctl /system/bin/auditctl
    capabilities AUDIT_CONTROL

on fs
    chmod 0644 /dev/event-log-tags

on property:sys.boot_completed=1
    start logd-auditctl

on property:persist.logd.audit.rate=*
    start logd-auditctl
'''
        self.assertEqual(image.userspace_logd(image.suppress_host_writes(source)), '''service logd /system/bin/logd
    socket logd stream 0666 logd logd

on fs
    chmod 0644 /dev/event-log-tags
''')

    def test_pinned_vendor_bridge_settings_are_disabled(self):
        source = ('ro.enable.native.bridge.exec=1\nro.dalvik.vm.isa.arm64=x86_64\n'
                  'ro.dalvik.vm.native.bridge=libnb.so\n')
        self.assertEqual(image.native_x86_only(source),
                         'ro.enable.native.bridge.exec=0\nro.dalvik.vm.native.bridge=0\n')


if __name__ == '__main__':
    unittest.main()
