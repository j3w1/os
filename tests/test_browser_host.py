"""OM Browser on the host (om_browser and the kit/templates/om-browser* files), mocked.

The units and their properties are read from the templates this release ships; setup, status and
the lifecycle run against a temporary folder with systemctl, systemd-creds and the package database
recorded, never this machine's. What must hold: the units are staged inactive and only setup enables
them; setup never wipes, replaces or re-seeds a profile and is idempotent; the slice is sized from the
host's memory by a written rule; the browser's sandbox is not switched off by the unit.
"""
import contextlib
import dataclasses
import functools
import io
import json
import os
import pathlib
import sqlite3
import stat
import tempfile
import unittest
from xml.dom import minidom
from unittest.mock import patch

import support  # noqa: F401  (kit/lib on the path; owner guard)
from support import ROOT
import om_browser as B
import om_browser_download_cap as CAP
import om_browser_instances as I
import om_browser_launch as L
import om_machine_update
from omctl import model

TEMPLATES = ROOT / 'kit/templates'
OWN = (os.getuid(), os.getgid())


def main_template(name):
    return I.render((TEMPLATES / name).read_text(), I.MAIN)


def unit(name):
    """{key: [values]} of a unit file, every section together (keys repeat: BindPaths, ExecCondition)."""
    out = {}
    for line in main_template(name).splitlines():
        if '=' in line and not line.startswith(('#', '[')):
            key, value = line.split('=', 1)
            out.setdefault(key, []).append(value)
    return out


def one(props, key):
    values = props.get(key, [])
    return values[0] if len(values) == 1 else values


class TemplateTests(unittest.TestCase):
    SERVICES = {'om-browser-display.service': 'display', 'om-browser-session.service': 'session',
                'om-browser.service': 'browser'}

    def test_the_release_stages_every_om_browser_template_and_nothing_else(self):
        docs = B.documents(TEMPLATES, 62.8)
        self.assertEqual(set(docs), {'/etc/systemd/system/om-browser.slice', '/etc/systemd/system/om-browser.service',
                                     '/etc/systemd/system/om-browser-display.service',
                                     '/etc/systemd/system/om-browser-session.service',
                                     '/etc/systemd/system/om-browser-controller.service',
                                     '/etc/systemd/system/om-browser-controller.socket',
                                     '/etc/systemd/system/om-browser-ui.socket',
                                     '/etc/systemd/system/om-browser-ui-tls.socket',
                                     '/etc/systemd/system/om-browser-tls.socket',
                                     '/etc/systemd/system/om-browser-tls.service',
                                     '/etc/systemd/system/om-browser-tls-renew.service',
                                     '/etc/systemd/system/om-browser-tls-renew.timer',
                                     '/etc/systemd/system/om-browser-cert-window.service',
                                     '/etc/systemd/system/' + CAP.MOUNT_UNIT,
                                     str(CAP.UDEV_RULE_PATH),
                                     '/etc/sysusers.d/om-browser.conf', '/etc/tmpfiles.d/om-browser.conf',
                                     '/etc/systemd/system/om-browser-controller.service.d/om-phone.conf'})
        self.assertNotIn('@MEMORY_', docs['/etc/systemd/system/om-browser.slice'])

    def test_a_template_another_part_adds_is_staged_and_enabled_with_no_change_here(self):
        with tempfile.TemporaryDirectory() as d:
            folder = pathlib.Path(d)
            for path in TEMPLATES.glob('om-browser*'):
                (folder / path.name).write_text(path.read_text())
            (folder / 'om-browser-controller.service').write_text('[Service]\nExecStart=/bin/true\n[Install]\n'
                                                                  'WantedBy=multi-user.target\n')
            (folder / 'om-browser-api.tmpfiles').write_text('d /run/om-browser-api 0755 root root -\n')
            (folder / 'om-browser-helper.service').write_text('[Service]\nExecStart=/bin/true\n')
            # C3's socket is owned by the UI transport worker. This fixture proves setup's generic policy
            # independently of that worker's implementation; the integrated template is checked below.
            (folder / 'om-browser-ui-tls.socket').write_text('[Socket]\nListenStream=/run/om-browser-api/ui-tls.sock\n'
                                                           '[Install]\nWantedBy=sockets.target\n')
            docs = B.documents(folder, 62.8)
            self.assertIn('/etc/systemd/system/om-browser-controller.service', docs)
            self.assertIn('/etc/tmpfiles.d/om-browser-api.conf', docs)
            self.assertEqual(B.unit_names(folder)[:3], ['om-browser-display.service', 'om-browser-session.service',
                                                        'om-browser.service'])
            self.assertIn('om-browser-controller.service', B.installable(folder))
            self.assertNotIn('om-browser-helper.service', B.installable(folder), 'no [Install], nothing to enable')
            self.assertIn('om-browser-ui-tls.socket', B.installable(folder))
            for name in B.VIEWER_UNITS:
                self.assertIn('/etc/systemd/system/' + name, docs, 'staged even though not enabled')
                self.assertNotIn(name, B.installable(folder))
                self.assertNotIn(name, B.unit_names(folder))
                self.assertNotIn(name, B.unit_names(folder, B.UNIT_SUFFIXES))

    def test_the_private_ui_socket_is_roots_and_reaches_the_controller_by_name(self):
        ui = unit('om-browser-ui.socket')
        for key, value in (('ListenStream', '/run/om-browser-api/ui.sock'), ('SocketUser', 'root'),
                           ('SocketGroup', 'root'), ('SocketMode', '0600'), ('DirectoryMode', '0755'), ('Accept', 'no'),
                           ('Service', 'om-browser-controller.service'), ('FileDescriptorName', 'ui'),
                           ('WantedBy', 'sockets.target')):
            self.assertEqual(ui.get(key), [value], key)
        api = unit('om-browser-controller.socket')
        self.assertEqual(api['FileDescriptorName'], ['control'])
        self.assertEqual(api['ListenStream'], ['/run/om-browser-api/control.sock'])
        service = unit('om-browser-controller.service')
        # Sockets= passes all three descriptors and wants the sockets (systemd.service(5)); the UI socket is never
        # required: the controller serves control.sock without it.
        self.assertEqual(service['Sockets'], ['om-browser-controller.socket om-browser-ui.socket om-browser-ui-tls.socket'])
        self.assertIn('om-browser-ui.socket', service['After'][0].split())
        self.assertIn('om-browser-ui-tls.socket', service['After'][0].split())
        self.assertEqual(service['Requires'], ['om-browser-controller.socket'])
        self.assertNotIn(CAP.MOUNT_UNIT, service['After'][0].split(),
                         'mount dependency is enforced via committed drop-ins, not unconditionally in the base unit')
        self.assertEqual(one(service, 'RequiresMountsFor'), '/home')
        self.assertIn('+/usr/bin/python3 -I /usr/local/lib/om/bin/om-browser-launch download-mount-check',
                      service.get('ExecStartPre', []))
        self.assertNotIn('BindsTo', service)
        self.assertEqual(one(service, 'ProtectSystem'), 'strict', '/etc/om/browser-ui.json stays readable')
        self.assertIn('/home/j3w1/Downloads/om-browser', ' '.join(service['BindPaths']).split(),
                      'uploads are written into the mandatory capped downloads mount')
        self.assertNotIn('-/home/j3w1/Downloads/om-browser', ' '.join(service['BindPaths']).split())
        self.assertIn('om-browser-ui.socket', B.installable(TEMPLATES))
        self.assertIn('om-browser-ui-tls.socket', B.installable(TEMPLATES))
        for name in B.VIEWER_UNITS:
            self.assertNotIn(name, B.installable(TEMPLATES))
        self.assertIn('d /run/om-browser-api 0755 root root -', main_template('om-browser.tmpfiles'))

    def test_the_tls_listener_is_socket_activated_privileged_loopback_and_hardened(self):
        import om_core, om_browser_tls
        props = unit('om-browser-tls.socket')
        self.assertEqual(one(props, 'ListenStream'), '%s:%s' % om_core.VIEWER_TLS_ADDRESS)
        for key, value in (('Accept', 'no'), ('NoDelay', 'yes'), ('WantedBy', 'sockets.target')):
            self.assertEqual(one(props, key), value)
        props = unit('om-browser-tls.service')
        for key, value in (('Type', 'notify'), ('NotifyAccess', 'main'), ('User', 'root'), ('Group', 'root'),
                           ('CapabilityBoundingSet', ''), ('AmbientCapabilities', ''), ('NoNewPrivileges', 'yes'),
                           ('ProtectSystem', 'strict'), ('ProtectHome', 'yes'), ('PrivateTmp', 'yes'),
                           ('PrivateDevices', 'yes'), ('IPAddressAllow', 'localhost'), ('IPAddressDeny', 'any'),
                           ('RestrictAddressFamilies', 'AF_UNIX AF_NETLINK'),
                           ('SystemCallFilter', '@system-service'), ('ProtectProc', 'invisible'), ('ProcSubset', 'pid'),
                           ('SystemCallArchitectures', 'native'), ('LockPersonality', 'yes'), ('UMask', '0077'),
                           ('Restart', 'on-failure'), ('Sockets', 'om-browser-tls.socket'),
                           ('ExecStart', '/usr/bin/python3 -I /usr/local/lib/om/bin/om-browser-tls')):
            self.assertEqual(one(props, key), value, key)
        self.assertEqual(one(props, 'RestartPreventExitStatus'),
                         str(om_browser_tls.NOT_ROOT) + ' ' + str(om_browser_tls.NO_SOCKET))
        for key in ('PrivateNetwork', 'ReadWritePaths'):
            self.assertNotIn(key, props, 'sock_diag needs the host network namespace; the service writes no files')
        hidden = one(props, 'InaccessiblePaths').split()
        for path in ('/run/dbus', '/run/user', '/run/systemd/private', '/run/tailscale', '/var/lib/tailscale',
                     '/etc/ssh', '/etc/shadow'):
            self.assertIn('-' + path, hidden)
        self.assertNotIn('WantedBy', props, 'only the name-mode socket activates it')

    def test_viewer_file_limits_cover_the_production_cap_and_controller_work(self):
        import om_browser_tls
        for name, per_connection in (('om-browser-tls.service', 2), ('om-browser-controller.service', 2)):
            with self.subTest(unit=name):
                value = one(unit(name), 'LimitNOFILE')
                self.assertIsInstance(value, str, 'set an explicit soft and hard descriptor budget')
                limits = [int(part) for part in value.split(':')]
                soft, hard = (limits * 2)[:2] if len(limits) == 1 else limits
                # TLS: device + UI. Controller: UI + optional VNC, plus control peers/pidfds,
                # engine, listeners, event loop and transient files, with at least 512 spare.
                self.assertGreaterEqual(soft, om_browser_tls.CONNECTION_LIMIT * per_connection + 512)
                self.assertGreaterEqual(hard, soft)

    def test_renewal_is_daily_persistent_and_has_time_for_dns01(self):
        props = unit('om-browser-tls-renew.service')
        self.assertEqual(one(props, 'Type'), 'oneshot')
        self.assertEqual(one(props, 'User'), 'root')
        self.assertEqual(one(props, 'ExecStart'),
                         '/usr/local/lib/om/bin/omctl host browser viewer renew apply')
        self.assertEqual(one(props, 'TimeoutStartSec'), '2h10min')
        props = unit('om-browser-tls-renew.timer')
        for key, value in (('OnCalendar', '*-*-* 13:00:00'), ('RandomizedDelaySec', '1h'),
                           ('Persistent', 'true'), ('WantedBy', 'timers.target')):
            self.assertEqual(one(props, key), value)

    def test_a_connection_to_the_controller_never_starts_a_stopped_browser(self):
        """HOST-1: both sockets start the controller on any connection (an agent's MCP adapter, Hermes, the relay,
        the UI, host status). Nothing the controller or a socket pulls in may be the browser, its display or its key
        store, or a stopped browser comes back without the owner. Ordering after the browser stays."""
        starts = ('Wants', 'Requires', 'Requisite', 'BindsTo', 'Upholds', 'PropagatesStopTo')
        held = {'om-browser.service', 'om-browser-display.service', 'om-browser-session.service'}
        for name in ('om-browser-controller.service', 'om-browser-controller.socket', 'om-browser-ui.socket'):
            with self.subTest(name):
                u = unit(name)
                pulled = {w for key in starts for value in u.get(key, []) for w in value.split()}
                self.assertFalse(pulled & held, name + ' starts ' + ', '.join(sorted(pulled & held)))
                self.assertIn(one(u, 'Service') if 'Service' in u else 'om-browser-controller.service',
                              ('om-browser-controller.service',))
        self.assertIn('om-browser.service', unit('om-browser-controller.service')['After'][0].split())
        # Only the browser's own [Install] (boot) and `host browser start` start it; no other unit wants it.
        for path in TEMPLATES.glob('om-browser*'):
            if path.name.endswith(('.service', '.socket', '.slice')) and path.name != 'om-browser.service':
                u = unit(path.name)
                self.assertNotIn('om-browser.service', {w for key in starts for v in u.get(key, []) for w in v.split()},
                                 path.name)

    def test_the_slice_is_left_out_when_the_hosts_memory_is_unknown(self):
        self.assertNotIn('/etc/systemd/system/om-browser.slice', B.documents(TEMPLATES))

    def test_main_and_second_browser_get_different_limits_at_62_8_gib(self):
        second = dataclasses.replace(I.MAIN, name='second', unit_prefix='om-browser-second')
        with patch.dict(I.INSTANCES, {second.name: second}):
            for instance, high, hard in ((I.MAIN, 8, 9), (second, 6, 7)):
                with self.subTest(instance=instance.name):
                    docs = B.documents(TEMPLATES, 62.8, instance=instance)
                    text = docs['/etc/systemd/system/' + instance.slice]
                    self.assertIn(f'MemoryHigh={high}G', text.splitlines())
                    self.assertIn(f'MemoryMax={hard}G', text.splitlines())

    def test_main_browser_limits_on_smaller_hosts(self):
        for visible_gib, expected_hard in ((8, 4), (32, 4), (48, 7)):
            with self.subTest(visible_gib=visible_gib):
                high, hard = B.memory_budget(visible_gib)
                self.assertEqual(hard, expected_hard)
                self.assertLess(high, hard)

    def test_the_main_slice_rule_is_15_percent_of_visible_memory_between_4_and_16_gib(self):
        self.assertEqual(B.memory_budget(62.8), (8, 9))
        self.assertEqual(B.memory_budget(78.0), (10, 11))
        self.assertEqual(B.memory_budget(8.0), (3, 4))
        self.assertEqual(B.memory_budget(500.0), (15, 16))
        text = B.documents(TEMPLATES, 62.8)['/etc/systemd/system/om-browser.slice']
        for line in ('MemoryAccounting=yes', 'TasksAccounting=yes', 'MemoryHigh=8G', 'MemoryMax=9G'):
            self.assertIn(line, text)
        self.assertIn('15% of visible memory for the main browser and one eighth for other instances',
                      text, 'the rule is written where the slice is')

    def test_every_unit_runs_as_the_owner_in_the_browser_slice_without_new_privileges(self):
        refusals = ' '.join(str(c) for c in sorted(L.REFUSALS))
        for name, role in self.SERVICES.items():
            with self.subTest(name):
                u = unit(name)
                for key, value in (('User', 'j3w1'), ('Group', 'j3w1'), ('SupplementaryGroups', 'om-browser'),
                                   ('Slice', 'om-browser.slice'), ('NoNewPrivileges', 'yes'), ('Type', 'notify'),
                                   ('NotifyAccess', 'main'), ('ProtectSystem', 'strict'), ('ProtectHome', 'tmpfs'),
                                   ('PrivateTmp', 'yes'), ('Restart', 'on-failure'), ('UMask', '0077'),
                                   ('LimitCORE', '0'), ('CapabilityBoundingSet', ''), ('ReadWritePaths', '/run/om-browser'),
                                   ('RestartPreventExitStatus', refusals), ('WantedBy', 'multi-user.target'),
                                   ('ExecStart', '/usr/bin/python3 -I /usr/local/lib/om/bin/om-browser-launch ' + role)):
                    self.assertEqual(one(u, key), value, key)
                binds = ' '.join(u.get('BindPaths', []) + u.get('BindReadOnlyPaths', []))
                self.assertNotIn('.ssh', binds)
                self.assertNotIn('/run/user', binds)
                self.assertIn('-/run/dbus', u['InaccessiblePaths'][0], 'no system bus')

    def test_the_x_socket_folder_is_shared_through_the_private_runtime_folder(self):
        for name in ('om-browser-display.service', 'om-browser.service'):
            self.assertIn('/run/om-browser/X11:/tmp/.X11-unix', unit(name)['BindPaths'])

    def test_the_browser_unit_keeps_chromiums_sandbox_working(self):
        u = unit('om-browser.service')
        for key in ('RestrictNamespaces', 'SystemCallFilter', 'MemoryDenyWriteExecute', 'PrivateDevices',
                    'PrivateUsers', 'PrivateIPC', 'PrivateNetwork'):
            self.assertNotIn(key, u, key + ' would break or weaken Chromium\'s own sandbox')
        self.assertNotIn('no-sandbox', main_template('om-browser.service'))
        self.assertEqual(one(u, 'KillMode'), 'mixed', 'SIGTERM reaches the launcher, which closes Chromium')
        self.assertEqual(one(u, 'OOMPolicy'), 'continue')
        self.assertEqual(one(u, 'Requires'), 'om-browser-display.service om-browser-session.service')
        self.assertIn('om-browser-display.service om-browser-session.service', one(u, 'After'))
        self.assertNotIn(CAP.MOUNT_UNIT, one(u, 'After'))
        self.assertEqual(one(u, 'RequiresMountsFor'), '/home')
        self.assertIn('+/usr/bin/python3 -I /usr/local/lib/om/bin/om-browser-launch download-mount-check',
                      u.get('ExecStartPre', []))
        self.assertIn('-/home/j3w1/dev -/home/j3w1/worktrees', u['BindReadOnlyPaths'])
        self.assertIn('-/home/j3w1/.local/share/om-browser /home/j3w1/Downloads/om-browser', u['BindPaths'])
        self.assertEqual(one(u, 'RestrictSUIDSGID'), 'yes', 'browser unit keeps RestrictSUIDSGID=yes (#420)')

    def test_chromium_env_prepends_icns_gtk_theme_without_replacing_xdg_dirs(self):
        env = L.chromium_env()
        base = L.gtk_theme_root()
        overlay = base / 'data/icons/browser-minimal/16x16/status'
        self.assertEqual(env['XDG_CONFIG_DIRS'], f'{base / "config"}:/etc/xdg')
        self.assertEqual(env['XDG_DATA_DIRS'], f'{base / "data"}:/usr/local/share:/usr/share')
        for size in ('16x16', '24x24', '32x32', '48x48'):
            self.assertIn(f'/org/gtk/libgtk/icons/{size}/status={overlay}', env['G_RESOURCE_OVERLAYS'])
        with tempfile.TemporaryDirectory() as tmp:
            staged = L.ensure_gtk_icns_theme(pathlib.Path(tmp) / 'gtk')
            for rel in ('config/gtk-3.0/settings.ini', 'data/icons/browser-minimal/index.theme',
                        'data/icons/browser-minimal/16x16/status/image-missing.png',
                        'data/icons/browser-minimal/16x16/places/folder.png',
                        'data/icons/browser-minimal/16x16/places/user-home.png',
                        'data/icons/browser-minimal/16x16/mimetypes/text-x-generic.png'):
                path = staged / rel
                self.assertTrue(path.is_file(), rel)
                if rel.endswith('.png'):
                    self.assertEqual(path.read_bytes()[:4], b'icns', rel + ' must be ICNS format')

    def test_the_display_and_session_have_no_network_and_the_session_gets_the_credential(self):
        for name in ('om-browser-display.service', 'om-browser-session.service'):
            u = unit(name)
            self.assertEqual(one(u, 'PrivateNetwork'), 'yes')
            self.assertEqual(one(u, 'RestrictNamespaces'), 'yes')
        u = unit('om-browser-session.service')
        self.assertEqual(one(u, 'LoadCredentialEncrypted'), 'keyring:/etc/om/browser/keyring.cred')
        self.assertEqual(one(u, 'RestrictAddressFamilies'), 'AF_UNIX')
        self.assertNotIn('EnvironmentFile', u)
        self.assertEqual(u['Environment'], ['LANG=C.UTF-8'], 'no secret in the environment')

    def test_the_group_has_no_members_and_the_folders_are_closed_to_others(self):
        sysusers = main_template('om-browser.sysusers')
        self.assertIn('\ng om-browser -\n', sysusers)
        self.assertFalse([ln for ln in sysusers.splitlines() if ln.startswith(('m ', 'u '))])
        lines = {ln.split()[1]: ln.split()[2:5] for ln in main_template('om-browser.tmpfiles').splitlines()
                 if ln.startswith('d ')}
        self.assertEqual(lines['/run/om-browser'], ['2770', 'root', 'om-browser'])
        self.assertEqual(lines['/run/om-browser/X11'], ['1770', 'root', 'om-browser'])
        self.assertEqual(lines['/run/om-browser-api'], ['0755', 'root', 'root'])
        self.assertEqual(lines['/etc/om/browser'], ['0700', 'root', 'root'])

    def test_the_session_bus_activates_nothing(self):
        text = main_template('om-browser-bus.conf')
        doc = minidom.parseString(text)
        self.assertEqual([n.firstChild.data for n in doc.getElementsByTagName('listen')], ['unix:path=/run/om-browser/bus'])
        self.assertEqual([n.firstChild.data for n in doc.getElementsByTagName('auth')], ['EXTERNAL'])
        for tag in ('servicedir', 'standard_session_servicedirs', 'include', 'includedir'):
            self.assertFalse(doc.getElementsByTagName(tag), tag)
        self.assertEqual(L.BUS_CONFIG, L.KIT / 'templates/om-browser-bus.conf')

    def test_the_window_manager_maximizes_chromium_and_offers_nothing_to_launch(self):
        doc = minidom.parseString(main_template('om-browser-openbox.xml'))
        self.assertFalse(doc.getElementsByTagName('keybind'))
        self.assertNotIn('Root', [c.getAttribute('name') for c in doc.getElementsByTagName('context')])
        rules = {(a.getAttribute('class'), a.getAttribute('type')): a for a in doc.getElementsByTagName('application')}
        chromium = rules[('Chromium', 'normal')]
        self.assertEqual(chromium.getElementsByTagName('maximized')[0].firstChild.data, 'yes')
        self.assertIn(('', 'dialog'), rules)
        self.assertEqual(L.OPENBOX_CONFIG, L.KIT / 'templates/om-browser-openbox.xml')


class Home:
    """The launcher's persistent and runtime paths in a temporary folder, with the owner patched to us."""

    def __enter__(self):
        self.t = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.t.name)
        names = dict(HOME=self.root / 'home', DATA=self.root / 'home/.local/share/om-browser',
                     PROFILE=self.root / 'home/.local/share/om-browser/profiles/j3w1',
                     SESSION=self.root / 'home/.local/share/om-browser/session', STATE=self.root / 'home/.local/state/om-browser',
                     DOWNLOADS=self.root / 'home/Downloads/om-browser', SETTINGS=self.root / 'etc/browser.json',
                     CHROMIUM=self.root / 'bin/chromium', XVNC=self.root / 'bin/Xvnc', OPENBOX=self.root / 'bin/openbox',
                     DBUS_DAEMON=self.root / 'bin/dbus-daemon', KEYRING_DAEMON=self.root / 'bin/gnome-keyring-daemon',
                     BUSCTL=self.root / 'bin/busctl', PROC=self.root / 'proc')
        self.stack = contextlib.ExitStack()
        e = self.stack.enter_context
        for name, value in names.items():
            e(patch.object(L, name, value))
        e(patch.object(B, 'PROGRAMS', tuple(names[k] for k in ('CHROMIUM', 'XVNC', 'OPENBOX', 'DBUS_DAEMON',
                                                                'KEYRING_DAEMON', 'BUSCTL'))))
        e(patch.object(B, 'CREDENTIAL_FILE', self.root / 'etc/browser/keyring.cred'))
        e(patch.object(B, 'OSCRYPT_OBSERVED', self.root / 'home/.local/state/om-browser/oscrypt.json'))
        # The controller and the agents' own files are this machine's: never read here.
        e(patch.object(B, 'CONTROL_SOCKET', self.root / 'run/control.sock'))
        e(patch.object(B, 'CONTROLLER_STATUS', self.root / 'home/.local/state/om-browser/status.json'))
        self.agents = {'claude-code': 'registered', 'codex': 'registered', 'agy': 'registered', 'hermes': 'managed'}
        e(patch.object(B, 'agents_status', side_effect=lambda: dict(self.agents)))
        e(patch.object(B, 'register_agents', side_effect=AssertionError('agents registered outside setup apply')))
        e(patch.object(B, 'uidgid', return_value=OWN))
        e(patch.object(om_machine_update, 'uidgid', return_value=OWN))
        # Download cap reads host mountinfo/sysfs and root-owned /home/.om-browser-downloads: never live host state.
        e(patch.object(CAP, 'status_summary', return_value={'ok': True, 'state': 'ok', 'detail': 'mocked 2 GB mount',
                                                            'mountpoint': str(names['DOWNLOADS']),
                                                            'image_path': str(CAP.IMAGE_PATH),
                                                            'limit_bytes': CAP.LIMIT_BYTES}))
        e(patch.object(CAP, 'plan_migration', return_value={'state': 'fresh', 'detail': 'mocked fresh image',
                                                            'existing_files': 0, 'existing_bytes': 0}))
        e(patch.object(CAP, 'ensure_migrated', return_value={'state': 'prepared', 'detail': 'mocked prepared',
                                                             'mutated': True, 'files': 0, 'bytes': 0}))
        # Root owns the real settings file; here the test user does.
        e(patch.object(L, 'read_settings', functools.partial(L.read_settings, trusted_uid=os.getuid())))
        (self.root / 'home').mkdir()
        (self.root / 'etc').mkdir()
        (self.root / 'proc').mkdir()
        (self.root / 'proc/self').symlink_to('/proc/self')   # the observer's own procfs: a complete view
        return self

    def programs(self):
        (self.root / 'bin').mkdir(exist_ok=True)
        for path in B.PROGRAMS:
            pathlib.Path(path).write_text('')

    def __exit__(self, *exc):
        self.stack.close()
        self.t.cleanup()


class ProfileTests(unittest.TestCase):
    def test_the_seed_names_the_profile_and_sets_the_reviewed_preferences(self):
        docs = {k: json.loads(v) for k, v in B.seed_documents().items()}
        cache = docs['Local State']['profile']
        self.assertEqual(cache['info_cache']['Default']['name'], 'j3w1')
        self.assertIs(cache['info_cache']['Default']['is_using_default_name'], False)
        self.assertEqual((cache['last_used'], cache['profiles_order']), ('Default', ['Default']))
        prefs = docs['Default/Preferences']
        self.assertIs(prefs['extensions']['ui']['developer_mode'], True)
        self.assertEqual(prefs['download'], {'default_directory': '/home/j3w1/Downloads/om-browser',
                                             'prompt_for_download': False, 'directory_upgrade': True})
        self.assertEqual(prefs['savefile']['default_directory'], '/home/j3w1/Downloads/om-browser')
        self.assertEqual(prefs['session']['restore_on_startup'], 1, 'continue where you left off')
        self.assertIs(prefs['credentials_enable_service'], False)
        self.assertIs(prefs['credentials_enable_autosignin'], False)

    def test_profile_states(self):
        with Home():
            self.assertEqual(B.profile_state(), 'absent')
            L.PROFILE.mkdir(parents=True)
            self.assertEqual(B.profile_state(), 'empty')
            (L.PROFILE / 'Cookies').write_text('')
            self.assertEqual(B.profile_state(), 'foreign')
            (L.PROFILE / L.MARKER).write_text(json.dumps({'schema': 1, 'kind': 'ce-browser-profile', 'profile': 'j3w1'}))
            self.assertEqual(B.profile_state(), 'ce')
        with Home() as h:
            (h.root / 'elsewhere').mkdir()
            L.PROFILE.parent.mkdir(parents=True)
            L.PROFILE.symlink_to(h.root / 'elsewhere')
            self.assertEqual(B.profile_state(), 'foreign')

    def test_an_empty_profile_is_seeded_private_with_the_marker_written_last(self):
        with Home():
            B.make_owner_folders()
            for path, mode in B.owner_folders():
                if mode is not None:
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode, path)
            order, real = [], B._write_new
            with patch.object(B, '_write_new', side_effect=lambda fd, name, *a: order.append(name) or real(fd, name, *a)):
                written = B.seed_profile()
            self.assertEqual(written[-1], L.MARKER)
            self.assertEqual(order[-1], L.MARKER, 'the marker is written after every seeded file')
            self.assertEqual(sorted(order), sorted(['Local State', 'Preferences', L.MARKER]))
            for rel in written:
                self.assertEqual(stat.S_IMODE((L.PROFILE / rel).stat().st_mode), 0o600, rel)
            self.assertEqual(B.profile_state(), 'ce')
            self.assertIsNotNone(L.read_marker())
            self.assertEqual(set(B.seeded_prefs().values()), {'kept'})

    def test_a_profile_is_never_seeded_twice_or_over_something_else(self):
        with Home():
            B.make_owner_folders()
            B.seed_profile()
            before = {p.name: p.stat().st_mtime_ns for p in L.PROFILE.rglob('*')}
            with self.assertRaisesRegex(ValueError, 'only an empty one'):
                B.seed_profile()
            self.assertEqual({p.name: p.stat().st_mtime_ns for p in L.PROFILE.rglob('*')}, before)
        with Home() as h:
            L.PROFILE.mkdir(parents=True)
            (L.PROFILE / 'Local State').symlink_to(h.root / 'victim')
            with self.assertRaisesRegex(ValueError, 'foreign'):
                B.seed_profile()
            self.assertFalse((h.root / 'victim').exists())

    def test_files_are_never_created_through_a_link_or_over_a_file(self):
        with tempfile.TemporaryDirectory() as d:
            folder = pathlib.Path(d)
            (folder / 'victim').write_text('keep')
            (folder / 'name').symlink_to(folder / 'victim')
            fd = B._open_dir(folder)
            try:
                with self.assertRaises(FileExistsError):
                    B._write_new(fd, 'name', 'x', OWN)
            finally:
                os.close(fd)
            self.assertEqual((folder / 'victim').read_text(), 'keep')
            (folder / 'real').mkdir()
            (folder / 'link').symlink_to(folder / 'real')
            with self.assertRaises(OSError):
                B._open_dir(folder / 'link')

    def test_what_chromium_did_with_each_seeded_setting(self):
        with Home():
            B.make_owner_folders()
            B.seed_profile()
            prefs = json.loads((L.PROFILE / 'Default/Preferences').read_text())
            prefs['session']['restore_on_startup'] = 5
            del prefs['credentials_enable_service']
            (L.PROFILE / 'Default/Preferences').write_text(json.dumps(prefs))
            got = B.seeded_prefs()
            self.assertEqual(got['continue where you left off'], 'changed')
            self.assertEqual(got['built-in password saving off'], 'missing')
            self.assertEqual(got['profile name (Local State)'], 'kept')
            (L.PROFILE / 'Local State').write_text('{')
            self.assertEqual(B.seeded_prefs()['profile name (Local State)'], 'unreadable')


class CredentialTests(unittest.TestCase):
    def test_failed_promotion_retains_only_encrypted_temporary_output_in_private_parent(self):
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / 'browser/keyring.cred'
            temporary = path.with_name('.' + path.name + '.new')
            encrypted = []
            def creds(argv, **kw):
                temporary.write_text('synthetic sealed output')
                temporary.chmod(0o600)
                encrypted.append(True)
                return type('P', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()
            def check(*args):
                self.assertEqual(encrypted, [True])
                self.assertTrue(temporary.exists())
                raise ValueError('synthetic promotion Stop')
            with patch('subprocess.run', creds), patch.object(B.os, 'replace', side_effect=check), \
                    self.assertRaisesRegex(ValueError, 'promotion Stop'):
                B.create_credential(path)
            self.assertFalse(path.exists())
            self.assertEqual(temporary.read_text(), 'synthetic sealed output')
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(temporary.stat().st_mode), 0o600)

    def test_existing_credential_is_kept_without_child_or_promotion(self):
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / 'keyring.cred'
            path.write_text('synthetic existing ciphertext')
            path.chmod(0o600)
            with patch('subprocess.run', side_effect=AssertionError('existing credential re-encrypted')), \
                    patch.object(B.os, 'replace', side_effect=AssertionError('existing credential replaced')):
                self.assertFalse(B.create_credential(path))
            self.assertEqual(path.read_text(), 'synthetic existing ciphertext')

    def test_the_password_goes_to_systemd_creds_on_stdin_and_an_existing_credential_is_kept(self):
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / 'browser/keyring.cred'
            calls = []

            def creds(argv, **kw):
                calls.append((argv, kw))
                pathlib.Path(argv[-1]).write_text('sealed')
                return type('P', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()
            with patch('subprocess.run', creds):
                self.assertTrue(B.create_credential(path))
                self.assertFalse(B.create_credential(path), 'kept: replacing it would lock the keyring')
            self.assertEqual(len(calls), 1)
            argv, kw = calls[0]
            self.assertEqual(argv[:5], ['systemd-creds', 'encrypt', '--with-key=host', '--name=keyring', '-'])
            self.assertGreaterEqual(len(kw['input']), 48)
            self.assertNotIn(kw['input'], ' '.join(argv))
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)

    def test_a_failed_encryption_leaves_nothing_behind(self):
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / 'browser/keyring.cred'

            def fail(argv, **kw):
                pathlib.Path(argv[-1]).write_text('partial')
                return type('P', (), {'returncode': 1, 'stdout': '', 'stderr': 'No TPM2 device\n'})()
            with patch('subprocess.run', fail):
                with self.assertRaisesRegex(ValueError, 'No TPM2 device'):
                    B.create_credential(path)
            self.assertEqual(list(path.parent.iterdir()), [])

    def test_an_open_credential_folder_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            folder = pathlib.Path(d) / 'browser'
            folder.mkdir(mode=0o755)
            folder.chmod(0o755)
            with self.assertRaisesRegex(ValueError, 'alone'):
                B.create_credential(folder / 'keyring.cred')


class SetupTests(unittest.TestCase):
    def setup_run(self, home, members=(), apply=True):
        # Lists the test keeps: a refused setup raises, and what it did before that must still be seen.
        calls, writes = self.calls, self.writes = [], []
        self.registered, self.echoed = [], []
        rows = [{'agent': 'claude-code', 'before': 'absent', 'action': 'added', 'after': 'registered', 'detail': ''},
                {'agent': 'codex', 'before': 'absent', 'action': 'failed', 'after': 'absent',
                 'detail': 'the codex command is not installed'}]
        with patch.object(B, 'run', side_effect=lambda argv, **kw: calls.append(list(argv))), \
             patch.object(B, 'register_agents', side_effect=lambda: self.registered.append(1) or rows), \
             patch('om_manage.managed_write', side_effect=lambda path, text, *a, **k: writes.append(path)), \
             patch('om_manage.managed_diff', return_value='new'), \
             patch.object(B, 'group_members', side_effect=members if callable(members) else lambda: list(members)), \
             patch.object(B, 'visible_memory_gib', return_value=62.8), \
             patch.object(B, 'create_credential', side_effect=lambda: not B.CREDENTIAL_FILE.exists()
                          and (B.CREDENTIAL_FILE.parent.mkdir(parents=True, exist_ok=True)
                               or B.CREDENTIAL_FILE.write_text('sealed') or True)), \
             patch.object(B, 'echo', side_effect=lambda *a, **k: self.echoed.append(' '.join(map(str, a)))):
            code = B.setup(apply)
        return code, calls, writes

    def test_the_plan_changes_nothing(self):
        with Home() as h:
            h.programs()
            code, calls, writes = self.setup_run(h, apply=False)
            self.assertEqual((code, calls, writes, self.registered), (0, [], [], []))
            self.assertFalse(L.DATA.exists())
            self.assertIn('Agents (MCP)', '\n'.join(self.echoed), 'the plan, read inside the patches')

    def test_a_failed_registration_is_reported_and_setup_still_succeeds(self):
        with Home() as h:
            h.programs()
            code, calls, writes = self.setup_run(h)
            self.assertEqual(code, 0)
            text = '\n'.join(self.echoed)
            self.assertIn('claude-code  added', text)
            self.assertIn('codex        failed (the codex command is not installed)', text)

    def test_setup_writes_creates_seeds_and_enables_but_starts_nothing(self):
        with Home() as h:
            h.programs()
            code, calls, writes = self.setup_run(h)
            self.assertEqual(code, 0)
            self.assertEqual(set(writes), set(B.documents(TEMPLATES, 62.8)))
            self.assertIn(['systemd-sysusers', '/etc/sysusers.d/om-browser.conf'], calls)
            self.assertIn(['systemd-tmpfiles', '--create', '/etc/tmpfiles.d/om-browser.conf'], calls)
            self.assertIn(['udevadm', 'control', '--reload-rules'], calls)
            self.assertEqual(calls[-1], ['systemctl', 'enable', 'om-browser-display.service',
                                         'om-browser-session.service', 'om-browser.service',
                                         'om-browser-cert-window.service', 'om-browser-controller.service',
                                         'om-browser-controller.socket', 'om-browser-ui-tls.socket',
                                         'om-browser-ui.socket', CAP.MOUNT_UNIT])
            self.assertEqual(self.registered, [1], 'setup registers the MCP server with the agents once')
            for argv in calls:
                self.assertNotIn('--now', argv)
                self.assertNotIn('start', argv)
            self.assertEqual(B.profile_state(), 'ce')
            self.assertEqual(json.loads(L.SETTINGS.read_text()), B.SHIPPED_SETTINGS)
            self.assertEqual(stat.S_IMODE(L.SETTINGS.stat().st_mode), 0o644)
            self.assertTrue(B.CREDENTIAL_FILE.exists())

    def test_setup_twice_changes_nothing_the_first_made(self):
        with Home() as h:
            h.programs()
            self.setup_run(h)
            before = {str(p): p.stat().st_mtime_ns for p in L.DATA.rglob('*')}
            settings = L.SETTINGS.stat().st_mtime_ns
            with patch.object(B, 'seed_profile', side_effect=AssertionError('re-seeded')):
                code, calls, _ = self.setup_run(h)
            self.assertEqual(code, 0)
            self.assertEqual({str(p): p.stat().st_mtime_ns for p in L.DATA.rglob('*')}, before)
            self.assertEqual(L.SETTINGS.stat().st_mtime_ns, settings)

    def test_a_foreign_profile_is_refused_before_anything_changes(self):
        with Home() as h:
            h.programs()
            L.PROFILE.mkdir(parents=True)
            (L.PROFILE / 'Default').mkdir()
            with self.assertRaisesRegex(model.Refused, 'never adopts, wipes or re-seeds'):
                self.setup_run(h)
            self.assertEqual((self.calls, self.writes, self.registered), ([], [], []), 'no unit, command or agent')
            self.assertEqual([p.name for p in L.PROFILE.iterdir()], ['Default'])
            self.assertFalse(L.SETTINGS.exists())
            self.assertFalse(B.CREDENTIAL_FILE.exists())

    def test_missing_programs_are_refused_before_anything_changes(self):
        with Home() as h:
            with self.assertRaisesRegex(model.Refused, 'update apply --missing'):
                self.setup_run(h)
            self.assertEqual((self.calls, self.writes, self.registered), ([], [], []), 'no unit, command or agent')
            self.assertFalse(L.DATA.exists())

    def test_a_group_that_already_has_members_is_refused_before_anything_changes(self):
        """DELTAB-12: a refusal (exit 3) means nothing changed, so it comes before the unit writes, daemon-reload,
        systemd-sysusers and systemd-tmpfiles."""
        with Home() as h:
            h.programs()
            with self.assertRaisesRegex(model.Refused, 'only the OM Browser units.*Nothing was changed'):
                self.setup_run(h, members=['j3w1'])
            self.assertEqual((self.writes, self.calls, self.registered), ([], [], []))
            self.assertFalse(L.PROFILE.exists())
            self.assertFalse(L.SETTINGS.exists())

    def test_the_plan_names_the_members_apply_refuses(self):
        """DELTAB-12 review: the plan shows the members that make apply refuse, never "(no members)" over them."""
        for members, line in ((['j3w1'], 'Group om-browser   present (members: j3w1; apply refuses until they are '
                                         'removed)'), ([], 'Group om-browser   present (no members)')):
            with self.subTest(members=members), Home() as h:
                h.programs()
                code, calls, writes = self.setup_run(h, members=members, apply=False)
                self.assertEqual((code, calls, writes), (0, [], []))
                self.assertIn(line, '\n'.join(self.echoed))

    def test_members_that_appear_while_setup_runs_are_an_error_after_the_writes(self):
        """DELTAB-12: members found only after systemd-sysusers ran are an operation error (exit 2): the units are
        written by then, and nothing is enabled or seeded."""
        with Home() as h:
            h.programs()
            after = lambda: ['intruder'] if ['systemd-sysusers', '/etc/sysusers.d/om-browser.conf'] in self.calls else []
            with self.assertRaises(ValueError) as e:
                self.setup_run(h, members=after)
            self.assertNotIsInstance(e.exception, model.Refused)
            self.assertIn('The unit files were written, nothing was enabled', str(e.exception))
            self.assertTrue(self.writes)
            self.assertFalse([argv for argv in self.calls if argv[:2] == ['systemctl', 'enable']], 'nothing enabled')
            self.assertFalse(L.PROFILE.exists())

    def test_invalid_settings_are_refused_not_replaced(self):
        with Home() as h:
            h.programs()
            L.SETTINGS.write_text(json.dumps({'schema': 1, 'flags': ['--no-sandbox']}))
            with self.assertRaisesRegex(ValueError, 'schema 1'):
                self.setup_run(h)
            self.assertIn('flags', L.SETTINGS.read_text())

    def test_apply_needs_root_on_dev(self):
        with patch.object(B, 'require_host', side_effect=ValueError('Run this command with sudo.')) as rh:
            with self.assertRaisesRegex(ValueError, 'sudo'):
                B.main(['setup', 'apply'])
        rh.assert_called_once_with('forge', root=True)


class LifecycleTests(unittest.TestCase):
    def run_action(self, action, apply=True, state='ce', facts=None):
        calls = []
        facts = facts or {n: {'active': 'active', 'last_exit': None} for n in B.unit_names()}
        def record(argv, **kw):
            calls.append(list(argv))
            return B.subprocess.CompletedProcess(argv, 0, stdout="")
        with patch.object(B, 'run', side_effect=record), \
             patch.object(L, '_require_manager_process_view'), \
             patch.object(CAP, 'check_startup_mount', return_value={'ok': True, 'enforced': True, 'state': 'ok', 'detail': 'ok'}), \
             patch.object(B, 'require_host'), patch.object(B, 'profile_state', return_value=state), \
             patch.object(B, 'unit_facts', side_effect=lambda names: {n: facts[n] for n in names}), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            code = getattr(B, action)(apply)
        return code, calls, out.getvalue()

    def test_plans_change_nothing(self):
        for action in ('start', 'stop', 'restart'):
            with self.subTest(action):
                code, calls, out = self.run_action(action, apply=False)
                self.assertEqual((code, calls), (0, []))
                self.assertIn('Would:', out)

    def test_start_starts_every_unit_and_says_why_one_did_not(self):
        facts = {n: {'active': 'active', 'last_exit': None} for n in B.unit_names()}
        facts['om-browser.service'] = {'active': 'failed', 'last_exit': L.EXIT_DOWNGRADE}
        code, calls, out = self.run_action('start', facts=facts)
        self.assertEqual(calls, [['systemctl', 'start', *B.unit_names()]])
        self.assertEqual(code, 1)
        self.assertIn('exit 14: downgrade', out)

    def test_start_refuses_before_setup(self):
        with self.assertRaisesRegex(model.Refused, 'not set up'):
            self.run_action('start', state='absent')

    def test_stop_and_restart_touch_only_the_browser(self):
        self.assertEqual(self.run_action('stop')[1], [['systemctl', 'stop', 'om-browser.service']])
        self.assertEqual(self.run_action('restart')[1],
                         [L.profile_check_argv(pre_stop=True), ['systemctl', 'restart', 'om-browser.service']])

    def restart_controller(self, apply):
        calls = []
        with patch.object(B, 'run', side_effect=lambda argv, **kw: calls.append(list(argv))), \
             patch.object(CAP, 'check_startup_mount', return_value={'ok': True, 'enforced': True, 'state': 'ok', 'detail': 'ok'}), \
             patch.object(B, 'unit_facts', side_effect=lambda names: {n: {'active': 'active', 'last_exit': None}
                                                                      for n in names}), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            code = B.restart(apply, controller=True)
        return code, calls, out.getvalue()

    def test_the_supported_controller_restart_plans_then_restarts_only_the_controller(self):
        """#335 recovery: the controller is restarted on its own; its sockets, the browser and the display stay."""
        code, calls, out = self.restart_controller(False)
        self.assertEqual((code, calls), (0, []))
        self.assertIn('Would: restart om-browser-controller.service', out)
        for words in ('agents\' sessions and the viewer reconnect', 'control returns to agents',
                      'the clipboard is emptied', 'Chromium, its pages and the display keep running'):
            self.assertIn(words, out)
        code, calls, out = self.restart_controller(True)
        self.assertEqual((code, calls), (0, [['systemctl', 'restart', 'om-browser-controller.service']]))
        self.assertIn('✓ om-browser-controller.service active', out)

    def test_main_controller_restart_refuses_stopped_mode(self):
        import om_release

        status = {'source': 'socket', 'controller': {'pid': 101}, 'control': {'mode': 'stopped'}}
        with patch.object(CAP, 'check_startup_mount', return_value={'ok': True}), \
                patch.object(B, 'controller_status', return_value=status):
            self.assertEqual(om_release._controller_deferral(I.MAIN, {'main_pid': 101}), 'the controller is busy')

    def test_controller_is_an_argument_of_restart_only(self):
        with patch.object(B, 'require_host'), patch.object(B, 'restart', return_value=0) as restart:
            self.assertEqual(B.main(['restart', '--controller', 'apply']), 0)
        restart.assert_called_once_with(True, controller=True)
        with patch.object(B, 'require_host'), patch.object(B, 'restart', return_value=0) as restart:
            B.main(['restart'])
        restart.assert_called_once_with(False, controller=False)
        for argv in (['start', '--controller'], ['status', '--controller'], ['stop', '--controller', 'apply']):
            with self.subTest(argv), self.assertRaisesRegex(ValueError, '--controller is for restart'):
                B.main(argv)

class StatusTests(unittest.TestCase):
    def test_control_request_count_renders_pending_counts_and_unknown_distinctly(self):
        with Home() as h:
            self.ready(h)
            m = self.model(h)
            for count, label in ((None, 'unknown'), (0, '0 pending'), (2, '2 pending')):
                with self.subTest(count=count):
                    m['controller']['control_requests'] = count
                    self.assertIn('  Control requests     ' + label, B.render_status(m).splitlines())

    def test_unknown_control_does_not_claim_no_takeover_or_resume(self):
        summary = B.controller_summary({'source': None})
        self.assertIsNone(summary['takeover_waiting'])
        self.assertIsNone(summary['resuming'])
        self.assertIsNone(summary['control_requests'])
        summary = B.controller_summary({'source': 'socket', 'control': {'mode': 'agents', 'requests': [
            {'state': 'pending'}, {'state': 'granted'}]}})
        self.assertEqual(summary['control_requests'], 1)

    def test_controller_restart_status_names_main_and_exposes_the_quiet_check(self):
        """#434: installed inputs newer than the controller stay actionable in ordinary host status."""
        import om_release
        with Home() as h:
            self.ready(h)
            installed = h.root / 'installed'
            for name in ('bin/om-browser-controller', 'lib/om_browser_ctl/server.py', 'browser/engine/engine.js'):
                path = installed / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('synthetic')
                os.utime(path, (200, 200))
            policy = h.root / 'installed-browser-policy.json'
            policy.write_text('{}')
            os.utime(policy, (200, 200))
            units = {name: dict(facts, started_at_unix=100) for name, facts in self.UNITS.items()}
            reply = dict(self.CONTROLLER, control={'epoch': 7, 'mode': 'agents', 'lease': None,
                                                   'credential_flow': None})
            self.serve_status(h, {'v': 1, 'ok': True, 'status': reply})
            with patch.multiple(om_release.inst, DEST=installed, BROWSER_POLICY=policy):
                m = self.model(h, units=units)
            c = m['controller']
            self.assertEqual((c['source'], c['mode'], c['lease'], c['credential_flow'],
                              c['takeover_waiting'], c['resuming']),
                             ('socket', 'agents', None, False, False, False))
            for i in I.INSTANCES.values():
                self.assertEqual(m['controller_restarts'][i.name]['state'], 'pending')
                self.assertIn(i.title + ' controller restart PENDING', B.render_status(m))
                self.assertIn(i.command('restart --controller'), B.render_status(m))
                self.assertIn(i.command('restart --controller'), '\n'.join(m['attention']))
            rows = {r['check']: r for r in B.doctor_rows(m)}
            self.assertEqual(rows['browser-controller-restart-main']['level'], 'INFO')

    def test_unit_facts_reads_the_controller_process_start_in_unix_seconds(self):
        for value, expected in (('@100.25', 100.25), ('', None), ('@broken', None)):
            with self.subTest(value=value), patch.object(B, 'capture', return_value=(0,
                    'ActiveState=active\nExecMainStartTimestamp=' + value)) as capture:
                facts = B.unit_facts([B.CONTROLLER_UNIT])[B.CONTROLLER_UNIT]
                self.assertEqual(facts['started_at_unix'], expected)
                self.assertIn('--timestamp=unix', capture.call_args.args[0])
                self.assertIn('ExecMainStartTimestamp', ' '.join(capture.call_args.args[0]))

    def test_unknown_controller_restart_state_and_missing_credential_flow_are_explicit(self):
        with Home() as h:
            self.ready(h)
            m = self.model(h)
            self.assertIsNone(m['controller']['credential_flow'])
            for i in I.INSTANCES.values():
                self.assertEqual(m['controller_restarts'][i.name]['state'], 'unknown')
                self.assertIn(i.title + ' controller restart UNKNOWN', B.render_status(m))
                self.assertIn(i.command('restart --controller'), B.render_status(m))

    UNITS = {n: {'load': 'loaded', 'active': 'active', 'sub': 'running', 'enabled': 'enabled', 'restarts': 0,
                 'result': 'success', 'main_pid': 1, 'last_exit': 0} for n in
             ('om-browser-display.service', 'om-browser-session.service', 'om-browser.service',
              'om-browser-cert-window.service', 'om-browser-controller.service')}

    def model(self, home, units=None, chromium='154.0.8037.97-1', keystore=('unlocked', 'login'), members=()):
        with patch.object(B, 'unit_facts', return_value=units or self.UNITS), \
             patch.object(B, 'package_versions', return_value={'chromium': chromium}), \
             patch.object(B, 'group_members', side_effect=members if callable(members) else lambda: list(members)), \
             patch.object(B, 'keystore_check', return_value=keystore), \
             patch.object(B, 'du_bytes', return_value=1024), \
             patch.object(B, 'slice_facts', return_value={'MemoryCurrent': '1048576', 'MemoryMax': '7516192768'}):
            return B.status_model()

    def ready(self, home):
        home.programs()
        B.make_owner_folders()
        B.seed_profile()
        L.SETTINGS.write_text(json.dumps(L.DEFAULT_SETTINGS))
        os.chmod(L.SETTINGS, 0o644)

    def test_a_set_up_running_browser_needs_no_attention_and_its_json_is_complete(self):
        with Home() as h:
            self.ready(h)
            (L.PROFILE / 'Last Version').write_text('154.0.8037.97')
            m = self.model(h)
            self.assertEqual(m['attention'], [])
            self.assertEqual(m['profile']['name'], 'j3w1')
            self.assertEqual((m['profile']['installed_chromium'], m['profile']['last_version']),
                             ('154.0.8037.97', '154.0.8037.97'))
            self.assertEqual(set(m['profile']['seeded'].values()), {'kept'})
            self.assertEqual(m['display']['display'], ':47')
            self.assertIn('PrivateNetwork=yes', m['display']['tcp'])
            json.dumps(m)
            for key in ('setup', 'units', 'display', 'keystore', 'profile', 'disk', 'slice', 'restarts', 'attention'):
                self.assertIn(key, m)
            self.assertIn('Nothing needs attention', B.render_status(m))

    def test_attention_names_each_problem(self):
        with Home() as h:
            self.ready(h)
            (L.PROFILE / 'Last Version').write_text('155.0.0.1')
            units = dict(self.UNITS)
            units['om-browser.service'] = dict(units['om-browser.service'], active='failed', last_exit=L.EXIT_DOWNGRADE)
            m = self.model(h, units=units, members=['j3w1'])
            text = '\n'.join(m['attention'])
            self.assertIn('older than the profile', text)
            self.assertIn('exit 14: downgrade', text)
            self.assertIn('group has members', text)
            self.assertTrue(m['profile']['downgrade'])
            rows = {r['check']: r['level'] for r in B.doctor_rows(m)}
            self.assertEqual(rows['browser-version'], 'FAIL')
            self.assertEqual(rows['browser-group'], 'FAIL')
            self.assertEqual(rows['browser-unit-om-browser'], 'FAIL')

    def test_a_machine_without_setup_is_described_not_failed(self):
        with Home() as h:
            m = self.model(h, units={n: dict(u, active='inactive', enabled='disabled') for n, u in self.UNITS.items()},
                           chromium=None, keystore=('not-inspectable', 'run with sudo'))
            self.assertEqual(m['setup']['profile'], 'absent')
            self.assertTrue(any('setup apply' in a for a in m['attention']))
            rows = {r['check']: r['level'] for r in B.doctor_rows(m)}
            self.assertEqual(rows['browser-profile'], 'INFO')
            self.assertEqual(rows['browser-keystore'], 'NOT_TESTED')

    def test_cookies_on_chromiums_fixed_key_are_flagged(self):
        with Home() as h:
            self.ready(h)
            con = sqlite3.connect(str(L.PROFILE / 'Default/Cookies'))
            con.execute('CREATE TABLE cookies (name TEXT, encrypted_value BLOB)')
            con.executemany('INSERT INTO cookies VALUES (?, ?)', [('a', b'v10abc'), ('b', b'v10def'), ('c', b'')])
            con.commit()
            con.close()
            self.assertEqual(B.cookie_prefixes(), {'v10': 2})
            m = self.model(h)
            self.assertIn('fixed v10 key', ' '.join(m['attention']))
            con = sqlite3.connect(str(L.PROFILE / 'Default/Cookies'))
            con.execute("INSERT INTO cookies VALUES ('d', ?)", (b'v11xyz',))
            con.commit()
            con.close()
            self.assertEqual(B.cookie_prefixes(), {'v10': 2, 'v11': 1})

    CONTROLLER = {'engine': {'state': 'connected', 'detail': '', 'browser_version': '154.0.8037.97',
                             'engine_version': '0.1.0', 'playwright_mcp': '0.0.83', 'restarts': 0, 'blocking_pages': []},
                  'key_store': {'backend': 'secret-service'},
                  'control': {'epoch': 7, 'mode': 'agents',
                              'lease': {'principal': 'orca_agent', 'label': 'codex term_1', 'purpose': 'browser_click',
                                        'since': '2026-10-14T12:00:00+00:00', 'session': 's3'}},
                  'auth_waits': [{'state': 'pending'}, {'state': 'delivered'}], 'downloads': {'in_progress': 1},
                  'sessions': [{}, {}]}

    def serve_status(self, home, reply):
        import socket
        import threading
        folder = home.root / 'run'
        folder.mkdir(exist_ok=True)
        # Through the folder's descriptor: a long TMPDIR would push the real path past sun_path's 107 bytes.
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        home.stack.callback(os.close, fd)
        path = '/proc/self/fd/%d/control.sock' % fd
        home.stack.enter_context(patch.object(B, 'CONTROL_SOCKET', pathlib.Path(path)))
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)                     # an earlier server's, in the same test
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        srv.listen(1)
        seen = []

        def answer():
            conn, _ = srv.accept()
            seen.append(conn.makefile('rb').readline())
            conn.sendall((json.dumps(reply) + '\n').encode())
            conn.close()
            srv.close()
        threading.Thread(target=answer, daemon=True).start()
        return seen

    def test_the_controller_answers_status_live_or_from_its_last_file(self):
        with Home() as h:
            self.ready(h)
            m = self.model(h)
            self.assertEqual((m['controller']['source'], m['controller']['engine']), (None, None))
            rows = {r['check']: r['level'] for r in B.doctor_rows(m)}
            self.assertEqual(rows['browser-controller'], 'NOT_TESTED')
            seen = self.serve_status(h, {'v': 1, 'ok': True, 'status': self.CONTROLLER})
            m = self.model(h)
            self.assertEqual(json.loads(seen[0]), {'v': 1, 'op': 'status'})
            c = m['controller']
            self.assertEqual((c['source'], c['engine'], c['epoch'], c['mode'], c['auth_waits'], c['sessions']),
                             ('socket', 'connected', 7, 'agents', 1, 2))
            self.assertEqual(c['lease'], {'principal': 'orca_agent', 'label': 'codex term_1', 'purpose': 'browser_click',
                                          'since': '2026-10-14T12:00:00+00:00'})
            self.assertEqual(m['attention'], [])
            text = B.render_status(m)
            self.assertIn('held by orca_agent codex term_1', text)
            self.assertIn('Claude Code registered, Codex registered, Antigravity registered, OM Hermes managed', text)
            rows = {r['check']: r['level'] for r in B.doctor_rows(m)}
            self.assertEqual((rows['browser-controller'], rows['browser-oscrypt-observed'], rows['browser-mcp-codex'],
                              rows['browser-mcp-agy']),
                             ('PASS', 'PASS', 'PASS', 'PASS'))
            B.CONTROLLER_STATUS.write_text(json.dumps({**self.CONTROLLER, 'written_at': '2026-10-14T12:01:00+00:00'}))
            m = self.model(h)
            self.assertEqual((m['controller']['source'], m['controller']['written_at']), ('file', '2026-10-14T12:01:00+00:00'))
            self.assertIn('did not answer', m['controller']['unreachable'])

    def test_a_blocked_engine_a_fallback_key_store_and_unregistered_agents_need_attention(self):
        with Home() as h:
            self.ready(h)
            h.agents['codex'] = 'absent'
            blocked = dict(self.CONTROLLER, engine=dict(self.CONTROLLER['engine'], state='blocked',
                                                        blocking_pages=[{'target_id': 'T9', 'url': 'https://x.test/'}]),
                           key_store={'backend': 'fallback'})
            self.serve_status(h, {'v': 1, 'ok': True, 'status': blocked})
            m = self.model(h)
            text = '\n'.join(m['attention'])
            self.assertIn('a JavaScript dialog blocks the browser engine: close it in the viewer (https://x.test/)', text)
            self.assertIn('Chromium reports the fallback key store', text)
            self.assertIn('the om-browser MCP server is absent for codex (sudo omctl host browser setup apply)', text)
            rows = {r['check']: r['level'] for r in B.doctor_rows(m)}
            self.assertEqual((rows['browser-controller'], rows['browser-oscrypt-observed'], rows['browser-mcp-codex']),
                             ('WARN', 'FAIL', 'INFO'))

    def test_a_browser_running_another_chromium_than_the_installed_one_needs_a_restart(self):
        """HOST-3: after `host update apply --system` upgrades Chromium, the running browser keeps the old version until
        it restarts. Only the controller's live answer says what runs; its last status file may be older."""
        with Home() as h:
            self.ready(h)
            (L.PROFILE / 'Last Version').write_text('153.0.7000.1')
            older = dict(self.CONTROLLER, engine=dict(self.CONTROLLER['engine'], browser_version='153.0.7000.1'))
            self.serve_status(h, {'v': 1, 'ok': True, 'status': older})
            m = self.model(h)
            self.assertEqual((m['profile']['running_chromium'], m['profile']['restart_needed']), ('153.0.7000.1', True))
            self.assertIn('the browser runs Chromium 153.0.7000.1, but 154.0.8037.97 is installed: it takes effect when '
                          'the browser restarts (sudo omctl host browser restart apply)', m['attention'])
            self.assertIn('running 153.0.7000.1 — RESTART', B.render_status(m))
            rows = {r['check']: r for r in B.doctor_rows(m)}
            self.assertEqual(rows['browser-running-version']['level'], 'INFO', 'the owner decides; host check stays green')
            self.assertIn('sudo omctl host browser restart apply', rows['browser-running-version']['detail'])
            self.serve_status(h, {'v': 1, 'ok': True, 'status': self.CONTROLLER})
            m = self.model(h)
            self.assertEqual((m['profile']['running_chromium'], m['profile']['restart_needed'], m['attention']),
                             ('154.0.8037.97', False, []))
            self.assertEqual({r['check']: r['level'] for r in B.doctor_rows(m)}['browser-running-version'], 'PASS')
            B.CONTROLLER_STATUS.write_text(json.dumps(older))
            m = self.model(h)
            self.assertEqual(m['controller']['source'], 'file')
            self.assertEqual((m['profile']['running_chromium'], m['profile']['restart_needed']), (None, False),
                             'a status file is not what runs now')
            self.assertNotIn('browser-running-version', {r['check'] for r in B.doctor_rows(m)})

    def test_a_key_store_that_does_not_answer_fails_only_while_its_unit_runs(self):
        """REL-4: before setup, or while OM Browser is stopped on purpose, its bus is absent and busctl cannot reach it;
        that is not a fault. Locked always is, and so is no answer while om-browser-session.service runs."""
        cases = {('unreachable', 'inactive', 'disabled'): 'INFO', ('absent', 'inactive', 'disabled'): 'INFO',
                 ('unreachable', 'inactive', 'enabled'): 'NOT_TESTED', ('absent', 'failed', 'enabled'): 'NOT_TESTED',
                 ('unreachable', 'active', 'enabled'): 'FAIL', ('absent', 'active', 'enabled'): 'FAIL',
                 ('locked', 'inactive', 'enabled'): 'FAIL', ('locked', 'active', 'enabled'): 'FAIL',
                 ('unlocked', 'active', 'enabled'): 'PASS', ('not-inspectable', 'active', 'enabled'): 'NOT_TESTED'}
        with Home() as h:
            self.ready(h)
            for (state, active, enabled), level in cases.items():
                with self.subTest(state=state, active=active, enabled=enabled):
                    units = dict(self.UNITS)
                    units[B.SESSION_UNIT] = dict(units[B.SESSION_UNIT], active=active, enabled=enabled)
                    m = self.model(h, units=units, keystore=(state, 'detail'))
                    row = {r['check']: r for r in B.doctor_rows(m)}['browser-keystore']
                    self.assertEqual(row['level'], level, row['detail'])

    def test_host_check_as_root_on_a_machine_without_setup_has_no_fault(self):
        """REL-4: a release writes the om-browser group, so root's key store check reaches busctl, which finds no bus.
        An optional component the owner has not set up must not turn host check red (exit 2)."""
        with Home() as h:
            h.programs()
            idle = {n: dict(u, active='inactive', sub='dead', enabled='disabled', restarts=0, last_exit=None)
                    for n, u in self.UNITS.items()}
            no_bus = ('unreachable', 'the OM Browser session bus does not answer (Failed to connect to bus: No such '
                                     'file or directory)')
            # As root, status also reads root's backup records: never this machine's here.
            with patch.object(B.os, 'geteuid', return_value=0), \
                    patch('om_browser_preserve.preservation_status', return_value={'upgrade_rollback': None,
                                                                                   'restore_rollbacks': [],
                                                                                   'last_backup': None,
                                                                                   'transport_key': 'none'}):
                m = self.model(h, units=idle, keystore=no_bus)
            self.assertEqual(m['setup']['profile'], 'absent')
            rows = B.doctor_rows(m)
            self.assertEqual([r for r in rows if r['level'] == 'FAIL'], [])
            self.assertEqual({r['check']: r['level'] for r in rows}['browser-keystore'], 'INFO')
            with patch.object(B, 'status_model', return_value=m), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(B.main(['doctor']), 0)

    DESKTOP_OK = {'clipboard_cleared': True, 'clipboard_clear': {'state': 'ok', 'attempts': 1}, 'reachable': True}

    def controller(self, desktop):
        return {'source': 'socket', 'engine': {'state': 'connected'}, 'control': {'epoch': 3, 'mode': 'agents'},
                'desktop': desktop}

    def test_doctor_fails_an_unreachable_display_and_warns_a_failed_clear_with_the_supported_restart(self):
        """#335 L2: the controller's display link and its clipboard clearing, read from its status."""
        with Home() as h:
            self.ready(h)
            with patch.object(B, 'controller_status', return_value=self.controller(self.DESKTOP_OK)):
                rows = {r['check']: r for r in B.doctor_rows(self.model(h))}
            self.assertEqual(rows['browser-display-link']['level'], 'PASS')
            self.assertEqual(rows['browser-clipboard-clear']['level'], 'PASS')
            broken = {'clipboard_cleared': False, 'not_cleared': 'clipboard (desktop_failed)', 'reachable': False,
                      'unreachable_reason': 'x11_folder_missing',
                      'clipboard_clear': {'state': 'failed', 'attempts': 4, 'reason': 'clipboard (desktop_failed)'}}
            with patch.object(B, 'controller_status', return_value=self.controller(broken)):
                m = self.model(h)
            rows = {r['check']: r for r in B.doctor_rows(m)}
            link, clear = rows['browser-display-link'], rows['browser-clipboard-clear']
            self.assertEqual((link['level'], clear['level']), ('FAIL', 'WARN'))
            self.assertIn('x11_folder_missing', link['detail'])
            self.assertIn('clipboard (desktop_failed) could not be emptied after 4 attempts; agents continue', clear['detail'])
            for row in (link, clear):
                self.assertIn('sudo omctl host browser restart --controller apply', row['detail'])
            self.assertEqual(m['controller']['display_reachable'], False)
            with patch.object(B, 'status_model', return_value=m), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(B.main(['doctor']), 1, 'a FAIL row fails the doctor')
            with patch.object(B, 'controller_status', return_value={'source': None, 'unreachable': 'no answer'}):
                rows = {r['check']: r['level'] for r in B.doctor_rows(self.model(h))}
            self.assertEqual(rows['browser-display-link'], 'NOT_TESTED')
            self.assertNotIn('browser-clipboard-clear', rows)

    def test_doctor_warns_if_glycin_claims_icns_or_icns_fallback_breaks(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf_dir = pathlib.Path(tmp) / 'conf.d'
            conf_dir.mkdir()
            (conf_dir / 'glycin-image-rs.conf').write_text('[loader:image/png]\n[loader:image/x-icns]\n')
            claimed = B.file_dialog_icon_loader_status(glycin_conf_dir=conf_dir)
            self.assertEqual((claimed['ok'], claimed['state']), (False, 'glycin-claims-icns'))
            self.assertIn('do not use Save as / Open file', claimed['detail'])

            empty_conf = pathlib.Path(tmp) / 'empty-conf'
            empty_conf.mkdir()
            missing = B.file_dialog_icon_loader_status(icon_path=pathlib.Path(tmp) / 'absent.png', glycin_conf_dir=empty_conf)
            self.assertEqual((missing['ok'], missing['state']), (False, 'missing-icon'))
            self.assertIn('do not use Save as / Open file', missing['detail'])

            # Running browser with missing or altered staged files must warn.
            missing_staged = B.file_dialog_icon_loader_status(
                glycin_conf_dir=empty_conf, running=True, staged_root=pathlib.Path(tmp) / 'no-gtk')
            self.assertEqual((missing_staged['ok'], missing_staged['state']), (False, 'missing-staged'))
            self.assertIn('do not use Save as / Open file', missing_staged['detail'])

            staged = L.ensure_gtk_icns_theme(pathlib.Path(tmp) / 'staged-gtk')
            icon_file = staged / 'data/icons/browser-minimal/16x16/status/image-missing.png'
            icon_file.write_bytes(b'tampered')
            altered = B.file_dialog_icon_loader_status(
                glycin_conf_dir=empty_conf, running=True, staged_root=staged)
            self.assertEqual((altered['ok'], altered['state']), (False, 'missing-staged'))
            self.assertIn('do not use Save as / Open file', altered['detail'])

            # Regression (a1.1): intermediate directory symlink inside staged_root must be refused.
            L.ensure_gtk_icns_theme(staged)
            outside = pathlib.Path(tmp) / 'outside-gtk-3.0'
            outside.mkdir()
            (outside / 'settings.ini').write_bytes(
                L.gtk_staged_files(staged)[staged / 'config/gtk-3.0/settings.ini'])
            import shutil
            shutil.rmtree(staged / 'config/gtk-3.0')
            (staged / 'config/gtk-3.0').symlink_to(outside)
            symlinked = B.file_dialog_icon_loader_status(
                glycin_conf_dir=empty_conf, running=True, staged_root=staged)
            self.assertEqual((symlinked['ok'], symlinked['state']), (False, 'missing-staged'))
            self.assertIn('do not use Save as / Open file', symlinked['detail'])

            # Regression (a1.1): a browser-planted FIFO at a staged path must fail immediately without blocking.
            (staged / 'config/gtk-3.0').unlink()
            L.ensure_gtk_icns_theme(staged)
            icon_file.unlink()
            os.mkfifo(icon_file)
            fifo_res = B.file_dialog_icon_loader_status(
                glycin_conf_dir=empty_conf, running=True, staged_root=staged)
            self.assertEqual((fifo_res['ok'], fifo_res['state']), (False, 'missing-staged'))
            self.assertIn('do not use Save as / Open file', fifo_res['detail'])
            icon_file.unlink()

            # Valid staged files pass the staged check and reach the pixbuf check.
            L.ensure_gtk_icns_theme(staged)
            with patch('ctypes.CDLL', side_effect=OSError('no pixbuf in test')):
                ok_staged = B.file_dialog_icon_loader_status(
                    glycin_conf_dir=empty_conf, running=True, staged_root=staged)
            self.assertEqual(ok_staged['state'], 'not-inspectable')

        # Staging failure in run_browser must warn and continue, never block browser startup.
        import asyncio
        logs = []
        stop = asyncio.Event()
        with patch.object(L, 'read_settings', return_value=L.DEFAULT_SETTINGS), \
                patch.object(L, 'preflight', return_value={'installed': '1.0'}), \
                patch.object(L, 'wait_for_closed_window', side_effect=lambda _s: asyncio.sleep(0)), \
                patch.object(L, 'remove_socket'), \
                patch.object(L, 'labs_experiments', return_value=[]), \
                patch.object(L, 'ensure_gtk_icns_theme', side_effect=OSError('No space left on device')), \
                patch.object(L, 'log', logs.append), \
                patch.object(L, 'spawn', side_effect=RuntimeError('reached-spawn')):
            with self.assertRaisesRegex(RuntimeError, 'reached-spawn'):
                asyncio.run(L.run_browser(stop))
        self.assertTrue(any('Could not stage GTK file-dialog icons' in m for m in logs), logs)

        with Home() as h:
            self.ready(h)
            m = self.model(h)
            m['file_dialog_icons'] = claimed
            rows = {r['check']: r for r in B.doctor_rows(m)}
            self.assertEqual(rows['browser-file-dialog-icons']['level'], 'WARN')
            self.assertIn('do not use Save as / Open file', rows['browser-file-dialog-icons']['detail'])

    def x_bind_rows(self, h, root=True, present=('om-browser.service',)):
        units = {n: dict(u, main_pid=100 + i) for i, (n, u) in enumerate(self.UNITS.items())}
        for name in present:
            (L.PROC / str(units[name]['main_pid']) / 'root/tmp/.X11-unix').mkdir(parents=True)
        preserved = {'upgrade_rollback': None, 'restore_rollbacks': [], 'last_backup': None, 'transport_key': 'none'}
        with patch.object(B.os, 'geteuid', return_value=0 if root else 1000), \
                patch('om_browser_preserve.preservation_status', return_value=preserved), \
                patch.object(B, 'controller_status', return_value=self.controller(self.DESKTOP_OK)):
            m = self.model(h, units=units)
        return {r['check']: r for r in B.doctor_rows(m) if r['check'].startswith('browser-x-bind-')}

    def test_doctor_reads_each_x_units_bind_as_root_controller_fail_others_warn(self):
        """#335 detection: /proc/PID/root/tmp/.X11-unix of the browser, display and controller units (read-only, one
        stat each). The controller starts new X clients, so a missing bind is FAIL; the others hold their
        connections, so WARN, never an urgent restart."""
        with Home() as h:
            self.ready(h)
            rows = self.x_bind_rows(h)
            self.assertEqual(sorted(rows), ['browser-x-bind-om-browser', 'browser-x-bind-om-browser-controller',
                                            'browser-x-bind-om-browser-display'])
            self.assertEqual(rows['browser-x-bind-om-browser']['level'], 'PASS')
            controller = rows['browser-x-bind-om-browser-controller']
            self.assertEqual(controller['level'], 'FAIL')
            self.assertIn('sudo omctl host browser restart --controller apply', controller['detail'])
            display = rows['browser-x-bind-om-browser-display']
            self.assertEqual(display['level'], 'WARN')
            self.assertIn('harmless while running; a restart at a QUIET moment remakes the bind; checkpoint any agent '
                          'browser work first', display['detail'])
            self.assertNotIn('restart apply', display['detail'], 'never an urgent Chromium or display restart')
        with Home() as h:
            self.ready(h)
            rows = self.x_bind_rows(h, root=False, present=())
            self.assertEqual({r['level'] for r in rows.values()}, {'NOT_TESTED'})
        with Home() as h:
            self.ready(h)
            rows = self.x_bind_rows(h, present=('om-browser.service', 'om-browser-display.service',
                                                'om-browser-controller.service'))
            self.assertEqual({r['level'] for r in rows.values()}, {'PASS'})

    def test_main_prints_json_for_status_doctor_and_version(self):
        with Home() as h:
            self.ready(h)
            for argv in (['status', '--json'], ['doctor', '--json'], ['version', '--json']):
                with self.subTest(argv), patch.object(B, 'status_model', return_value=self.model(h)), \
                        patch.object(B, 'package_versions', return_value={'chromium': '154.0.8037.97-1'}), \
                        patch('om_kit.installed_release', return_value={'version': '4.3.37'}), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    B.main(argv)
                json.loads(out.getvalue())

    def test_arguments_belong_to_their_action(self):
        with self.assertRaisesRegex(ValueError, 'for status, doctor and version'):
            B.main(['setup', '--json'])
        for argv in (['status', 'apply'], ['doctor', 'apply'], ['version', 'apply'], ['viewer', 'status', 'apply'],
                     ['viewer', 'apply']):
            with self.subTest(argv), self.assertRaisesRegex(model.Refused, 'takes no apply'):
                B.main(argv)

    def test_the_key_store_check_needs_root_and_then_uses_the_units_credentials(self):
        with patch('os.geteuid', return_value=1000):
            self.assertEqual(B.keystore_check()[0], 'not-inspectable')
        seen = {}
        with patch('os.geteuid', return_value=0), patch.object(B, 'uidgid', return_value=(1000, 1000)), \
             patch('grp.getgrnam', return_value=type('G', (), {'gr_gid': 977, 'gr_mem': []})()), \
             patch.object(L, 'keystore_state', side_effect=lambda **kw: seen.update(kw) or ('unlocked', 'login')):
            self.assertEqual(B.keystore_check()[0], 'unlocked')
        self.assertEqual(seen['prefix'][:4], ['setpriv', '--reuid=1000', '--regid=1000', '--groups=977'])
        self.assertIn('--no-new-privs', seen['prefix'])


class OSCryptTests(unittest.TestCase):
    """Classified from Browser.getHistograms, with the values qualification observed on Chromium 154."""

    def histograms(self, **values):
        return [{'name': 'OSCrypt.' + k.replace('__', '.'), 'buckets': [{'low': v, 'high': v + 1, 'count': 1}]}
                for k, v in values.items()]

    def test_basic_fallback_secret_service_and_unknown(self):
        basic = self.histograms(EncryptorKeyCount=2, EncryptorKeyCount__TemporarilyUnavailable=0,
                                FreedesktopSecretKeyProvider__InitStatus=11)
        fallback = self.histograms(EncryptorKeyCount=3, EncryptorKeyCount__TemporarilyUnavailable=1,
                                   FreedesktopSecretKeyProvider__InitStatus=6, SecretPortalKeyProvider__InitStatus=1)
        working = self.histograms(EncryptorKeyCount=3, FreedesktopSecretKeyProvider__InitStatus=0)
        # What 4.4.1 observed on dev with a working Secret Service and every cookie v11: the one key temporarily
        # unavailable is the Secret Portal's (no xdg-desktop-portal in the session); 4.4.0/4.4.1 called it a fallback.
        installed = self.histograms(EncryptorKeyCount=3, EncryptorKeyCount__Available=2,
                                    EncryptorKeyCount__TemporarilyUnavailable=1,
                                    EncryptorKeyCount__PermanentlyUnavailable=0,
                                    FreedesktopSecretKeyProvider__InitStatus=0, SecretPortalKeyProvider__InitStatus=1)
        # 9 is Chromium's kSessionFailure (10 the unlock failure): any status but 0 and 11 is a fallback.
        session_failure = self.histograms(EncryptorKeyCount=3, FreedesktopSecretKeyProvider__InitStatus=9)
        self.assertEqual(B.oscrypt_backend(basic)['backend'], 'basic')
        self.assertEqual(B.oscrypt_backend(fallback)['backend'], 'fallback')
        self.assertEqual(B.oscrypt_backend(session_failure)['backend'], 'fallback')
        self.assertEqual(B.oscrypt_backend(working)['backend'], 'secret-service')
        self.assertEqual(B.oscrypt_backend(installed)['backend'], 'secret-service')
        self.assertEqual(B.oscrypt_backend([])['backend'], 'unknown')


class RestartEveryHolderTests(unittest.TestCase):
    """Real holder/lock walks over synthetic kernel files; every service call is recorded."""

    def test_mid_walk_process_exit_is_skipped_only_when_proved_gone(self):
        original = pathlib.Path.iterdir
        for gone in (True, False):
            listings = []
            def walk(path):
                entries = list(original(path))
                if path.name == 'proc':
                    listings.append(path)
                    if len(listings) == 3:
                        process = path / '200'
                        if gone:
                            for fact in original(process):
                                fact.unlink()
                            process.rmdir()
                        else:
                            (process / 'cgroup').unlink()
                return iter(entries)
            with self.subTest(gone=gone), patch.object(pathlib.Path, 'iterdir', walk):
                code, calls, out = self.restart('unrelated')
            self.assertEqual(len(listings), 3)
            self.assertEqual(code, 0 if gone else 1)
            self.assertEqual(calls, [L.profile_check_argv(pre_stop=True)] +
                             ([['systemctl', 'restart', I.MAIN.unit()]] if gone else []))
            if gone:
                self.assertEqual(out, '')
            else:
                self.assertIn('profile-unknown, exit 255', out)
                self.assertIn('the browser was not stopped', out)

    def test_vanished_lock_pids_get_only_one_refresh_and_must_disappear(self):
        original = pathlib.Path.read_text
        for remains in (False, True):
            with self.subTest(remains=remains), tempfile.TemporaryDirectory() as temporary:
                root = pathlib.Path(temporary)
                proc, profile = root / 'proc', root / 'profile'
                proc.mkdir()
                profile.mkdir()
                database = profile / 'LOCK'
                database.touch()
                info = database.stat()
                key = '%x:%x:%d' % (os.major(info.st_dev), os.minor(info.st_dev), info.st_ino)
                lines = ''.join('%d: POSIX ADVISORY READ %d %s 0 EOF\n' % (pid, pid, key)
                                for pid in (200, 300))
                reads = []
                def read(path, *args, **kwargs):
                    if path == proc / 'locks':
                        reads.append(path)
                        return lines if len(reads) == 1 or remains else ''
                    return original(path, *args, **kwargs)
                with patch.object(L, 'PROC', proc), \
                        patch.object(L, 'paths', return_value=type('Paths', (), {'PROFILE': profile})()), \
                        patch.object(pathlib.Path, 'read_text', read):
                    if remains:
                        with self.assertRaises(FileNotFoundError):
                            L._pre_stop_holders()
                    else:
                        self.assertEqual(L._pre_stop_holders(), {'state': 'free'})
                self.assertEqual(len(reads), 2)

    def test_lock_refresh_uses_pid_and_file_identity_despite_ordinal_changes(self):
        original = pathlib.Path.read_text
        for changed in ('ordinal', 'metadata', 'pid', 'inode'):
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as temporary:
                root = pathlib.Path(temporary)
                proc, profile = root / 'proc', root / 'profile'
                proc.mkdir()
                profile.mkdir()
                database = profile / 'LOCK'
                database.touch()
                info = database.stat()
                key = '%x:%x:%d' % (os.major(info.st_dev), os.minor(info.st_dev), info.st_ino)
                before = '9: FLOCK ADVISORY WRITE 200 ' + key + ' 0 EOF\n'
                after = '8: FLOCK ADVISORY WRITE 200 ' + key + ' 0 EOF\n'
                if changed == 'metadata':
                    after = after.replace('WRITE', 'READ')
                elif changed == 'pid':
                    after = after.replace(' 200 ', ' 300 ')
                elif changed == 'inode':
                    after = after.replace(key, key.rsplit(':', 1)[0] + ':' + str(info.st_ino + 1))
                reads = []
                def read(path, *args, **kwargs):
                    if path == proc / 'locks':
                        reads.append(path)
                        return before if len(reads) == 1 else after
                    return original(path, *args, **kwargs)
                with patch.object(L, 'PROC', proc), \
                        patch.object(L, 'paths', return_value=type('Paths', (), {'PROFILE': profile})()), \
                        patch.object(L, 'lock_state', return_value={'state': 'free'}), \
                        patch.object(pathlib.Path, 'read_text', read):
                    if changed in ('ordinal', 'metadata', 'pid'):
                        with self.assertRaises(L.Refusal) as refused:
                            L._profile_lock_check(pre_stop=True)
                        self.assertEqual(refused.exception.code, L.EXIT_PROFILE_UNKNOWN)
                    else:
                        self.assertEqual(L._profile_lock_check(pre_stop=True), 0)
                self.assertEqual(len(reads), 2)

    def test_refresh_only_profile_locks_refuse_before_restart(self):
        original = pathlib.Path.read_text
        for instance in (I.MAIN,):
            for added in ('new-pid', 'new-file', 'unit-pid', 'unrelated', 'waiter'):
                with self.subTest(instance=instance.name, added=added), \
                        tempfile.TemporaryDirectory() as temporary, contextlib.ExitStack() as stack, \
                        I.selected(instance):
                    root = pathlib.Path(temporary)
                    proc, profile, cgroup = (root / name for name in ('proc', 'profile', 'cgroup'))
                    proc.mkdir()
                    profile.mkdir()
                    keys = []
                    for name in ('LOCK', 'other-database'):
                        database = profile / name
                        database.touch()
                        info = database.stat()
                        keys.append('%x:%x:%d' % (os.major(info.st_dev), os.minor(info.st_dev), info.st_ino))
                    before = '9: FLOCK ADVISORY WRITE 200 ' + keys[0] + ' 0 EOF\n'
                    pid, key = ('200', keys[1]) if added == 'new-file' else ('300', keys[0])
                    if added == 'unrelated':
                        key = key.rsplit(':', 1)[0] + ':0'
                    after = '8: ' + ('-> ' if added == 'waiter' else '') + \
                        'FLOCK ADVISORY WRITE ' + pid + ' ' + key + ' 0 EOF\n'
                    reads, calls = [], []
                    def read(path, *args, **kwargs):
                        if path == proc / 'locks':
                            reads.append(path)
                            if len(reads) == 2 and added == 'unit-pid':
                                group = '/om.slice/' + instance.slice + '/' + instance.unit()
                                (proc / pid).mkdir()
                                (proc / pid / 'cgroup').write_text('0::' + group + '\n')
                                unit = cgroup / group.lstrip('/')
                                unit.mkdir(parents=True)
                                (unit / 'cgroup.procs').write_text(pid + '\n')
                            return before if len(reads) == 1 else after
                        return original(path, *args, **kwargs)
                    stack.enter_context(patch.object(L, 'PROC', proc))
                    stack.enter_context(patch.object(L, 'CGROUP', cgroup))
                    stack.enter_context(patch.object(L, 'paths', return_value=type('Paths', (), {'PROFILE': profile})()))
                    stack.enter_context(patch.object(L, 'lock_state', return_value={'state': 'free'}))
                    stack.enter_context(patch.object(L, '_require_manager_process_view'))
                    stack.enter_context(patch.object(CAP, 'check_startup_mount', return_value={'ok': True, 'enforced': True, 'state': 'ok', 'detail': 'ok'}))
                    stack.enter_context(patch.object(B, '_report_active', return_value=0))
                    stack.enter_context(patch.object(pathlib.Path, 'read_text', read))
                    def run(argv, **kwargs):
                        calls.append(list(argv))
                        with contextlib.redirect_stderr(io.StringIO()) as err:
                            try:
                                code = L._profile_lock_check(pre_stop=True) if argv[0] == '/usr/bin/setpriv' else 0
                            except L.Refusal as error:
                                code = L.refused(error)
                        return B.subprocess.CompletedProcess(argv, code, stdout=err.getvalue())
                    stack.enter_context(patch.object(B, 'run', side_effect=run))
                    with contextlib.redirect_stdout(io.StringIO()) as out:
                        code = B.restart(True)
                    refused = added in ('new-pid', 'new-file', 'unit-pid')
                    self.assertEqual(code, 1 if refused else 0)
                    self.assertEqual(calls, [L.profile_check_argv(pre_stop=True)] +
                                     ([] if refused else [['systemctl', 'restart', instance.unit()]]))
                    if refused:
                        self.assertIn('profile-unknown, exit 255', out.getvalue())
                        self.assertIn('the browser was not stopped', out.getvalue())
                    self.assertEqual(len(reads), 2, 'the refresh stays bounded to one additional read')

    def test_unresolved_lock_pid_cannot_be_cleared_by_a_refresh(self):
        original = pathlib.Path.read_text
        for pid in (-1, 0, 200):
            with self.subTest(pid=pid), tempfile.TemporaryDirectory() as temporary:
                root = pathlib.Path(temporary)
                proc, profile = root / 'proc', root / 'profile'
                proc.mkdir()
                profile.mkdir()
                database = profile / 'LOCK'
                database.touch()
                info = database.stat()
                key = '%x:%x:%d' % (os.major(info.st_dev), os.minor(info.st_dev), info.st_ino)
                reads = []
                def read(path, *args, **kwargs):
                    if path == proc / 'locks':
                        reads.append(path)
                        if len(reads) == 1:
                            # A process appearing after the process walk is present, but its cgroup is unreadable.
                            if pid > 0:
                                (proc / str(pid)).mkdir()
                            return '1: FLOCK ADVISORY WRITE %d %s 0 EOF\n' % (pid, key)
                        return ''
                    return original(path, *args, **kwargs)
                with patch.object(L, 'PROC', proc), \
                        patch.object(L, 'paths', return_value=type('Paths', (), {'PROFILE': profile})()), \
                        patch.object(L, 'lock_state', return_value={'state': 'free'}), \
                        patch.object(pathlib.Path, 'read_text', read):
                    with self.assertRaises(L.Refusal) as refused:
                        L._profile_lock_check(pre_stop=True)
                    self.assertEqual(refused.exception.code, L.EXIT_PROFILE_UNKNOWN)
                self.assertEqual(len(reads), 1, 'only a proved-gone positive PID permits a lock refresh')

    def restart(self, scenario, instance=I.MAIN):
        with tempfile.TemporaryDirectory() as temporary, contextlib.ExitStack() as stack, I.selected(instance):
            root = pathlib.Path(temporary)
            proc, cgroup, profile = (root / name for name in ('proc', 'cgroup', 'profile'))
            profile.mkdir()
            database = profile / 'LOCK'
            database.write_bytes(b'synthetic profile contents')
            group = '/om.slice/' + instance.slice + '/' + instance.unit()
            unit = cgroup / group.lstrip('/')
            unit.mkdir(parents=True)
            members = [100, 200] if scenario == 'unit-only' else [100]
            (unit / 'cgroup.procs').write_text(''.join(str(pid) + '\n' for pid in members))
            for pid in (100, 200):
                process = proc / str(pid)
                process.mkdir(parents=True)
                (process / 'status').write_text('State:\tS (sleeping)\nNSpid:\t%d\n' % pid)
                (process / 'cgroup').write_text('0::' + (group if pid in members else '/foreign.slice/app.scope') + '\n')
                argv = b'/usr/bin/python3\0unrelated\0'
                if pid == 200 and scenario in ('unknown', 'foreign-live'):
                    argv = b'/opt/chrome/chrome\0--user-data-dir=/profile\0'
                (process / 'cmdline').write_bytes(argv)
                (process / 'exe').symlink_to('/usr/bin/python3')
                if scenario == 'foreign-live':
                    (process / 'root').symlink_to(root, target_is_directory=True)
            if scenario == 'unreadable-process':
                (proc / '200/status').unlink()
            info = database.stat()
            key = '%x:%x:%d' % (os.major(info.st_dev), os.minor(info.st_dev), info.st_ino)
            lines = ['1: POSIX ADVISORY READ 100 ' + key + ' 0 EOF\n']
            if scenario in ('foreign-lock', 'unknown-lock'):
                pid = '200' if scenario == 'foreign-lock' else '-1'
                lines.append('2: POSIX ADVISORY READ ' + pid + ' ' + key + ' 0 EOF\n')
            (proc / 'locks').write_text(''.join(lines))
            # Make the masking order explicit, independent of the temporary filesystem's ordering.
            original = pathlib.Path.iterdir
            def ordered(path):
                entries = original(path)
                return iter(sorted(entries, key=lambda p: p.name)) if path == proc else entries
            for name, value in (('PROC', proc), ('CGROUP', cgroup)):
                stack.enter_context(patch.object(L, name, value))
            def paths(selected=None):
                target = profile if I.resolve(selected) == instance else root / 'other-profile'
                return type('Paths', (), {'PROFILE': target})()
            stack.enter_context(patch.object(L, 'paths', side_effect=paths))
            stack.enter_context(patch.object(pathlib.Path, 'iterdir', ordered))
            stack.enter_context(patch.object(L, '_require_manager_process_view'))
            stack.enter_context(patch.object(CAP, 'check_startup_mount', return_value={'ok': True, 'enforced': True, 'state': 'ok', 'detail': 'ok'}))
            stack.enter_context(patch.object(B, '_report_active', return_value=0))
            calls = []
            def run(argv, **kwargs):
                calls.append(list(argv))
                if argv[0] == '/usr/bin/setpriv':
                    with contextlib.redirect_stderr(io.StringIO()) as err:
                        try:
                            code = L._profile_lock_check(pre_stop=True)
                        except L.Refusal as error:
                            code = L.refused(error)
                    return B.subprocess.CompletedProcess(argv, code, stdout=err.getvalue())
                return B.subprocess.CompletedProcess(argv, 0)
            stack.enter_context(patch.object(B, 'run', side_effect=run))
            self.assertEqual(L.profile_holder(profile)['host_pid'], 100)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = B.restart(True)
            self.assertEqual(database.read_bytes(), b'synthetic profile contents')
            return code, calls, out.getvalue()

    def test_in_unit_holder_first_cannot_mask_a_later_unknown_holder(self):
        for instance in (I.MAIN,):
            with self.subTest(instance=instance.name), I.selected(instance):
                code, calls, out = self.restart('unknown', instance)
                self.assertEqual(code, 1)
                self.assertEqual(calls, [L.profile_check_argv(pre_stop=True)])
                self.assertIn('profile-unknown, exit 255', out)
                self.assertIn('the browser was not stopped', out)
                self.assertNotIn('<3>', out)
                self.assertNotIn('retried', out)
                self.assertNotIn('keeps running', out)

    def test_only_in_unit_holders_restart_after_the_full_walk(self):
        for instance in (I.MAIN,):
            with self.subTest(instance=instance.name), I.selected(instance):
                code, calls, out = self.restart('unit-only', instance)
                self.assertEqual(code, 0)
                self.assertEqual(calls, [L.profile_check_argv(pre_stop=True), ['systemctl', 'restart', instance.unit()]])
                self.assertEqual(out, '')

    def test_in_unit_holder_first_cannot_mask_a_later_foreign_live_holder(self):
        code, calls, out = self.restart('foreign-live')
        self.assertEqual(code, 1)
        self.assertEqual(calls, [L.profile_check_argv(pre_stop=True)])
        self.assertIn('profile-in-use, exit 13', out)

    def test_in_unit_lock_first_cannot_mask_another_holder_of_the_same_file(self):
        for scenario, verdict in (('foreign-lock', 'profile-in-use, exit 13'),
                                  ('unknown-lock', 'profile-unknown, exit 255'),
                                  ('unreadable-process', 'profile-unknown, exit 255')):
            with self.subTest(scenario=scenario):
                code, calls, out = self.restart(scenario)
                self.assertEqual(code, 1)
                self.assertEqual(calls, [L.profile_check_argv(pre_stop=True)])
                self.assertIn(verdict, out)


class RestartPreStopTests(unittest.TestCase):
    """#408: observe refusal before any systemctl invocation, using only synthetic kernel roots."""

    def test_main_rendered_execcondition_line_is_byte_identical_to_858846e(self):
        expected = {
            'main': b'ExecCondition=+/usr/bin/python3 -I /usr/local/lib/om/bin/om-browser-launch profile-check\n',
        }
        template = (TEMPLATES / 'om-browser.service').read_text()
        for instance in (I.MAIN,):
            with self.subTest(instance=instance.name):
                rendered = I.render(template, instance).encode()
                self.assertEqual([line for line in rendered.splitlines(keepends=True)
                                  if line.startswith(b'ExecCondition=')], [expected[instance.name]])

    def run_restart(self, state, membership=None, missing=None, controller=False, apply=True):
        with tempfile.TemporaryDirectory() as temporary, contextlib.ExitStack() as stack:
            root = pathlib.Path(temporary)
            proc = root / 'proc'
            (proc / '431').mkdir(parents=True)
            instance = I.current()
            group = '/om.slice/' + instance.slice + '/' + instance.unit()
            (proc / '431/cgroup').write_text('0::' + (membership or group) + '\n')
            cgroup = root / 'cgroup'
            unit = cgroup / group.lstrip('/')
            unit.mkdir(parents=True)
            (unit / 'cgroup.procs').write_text('431\n')
            if missing == 'holder':
                (proc / '431/cgroup').unlink()
            elif missing == 'unit':
                (unit / 'cgroup.procs').unlink()
            profile = root / 'profile'
            profile.mkdir()
            (proc / 'locks').write_text('')
            stack.enter_context(patch.object(L, 'paths', return_value=type('Paths', (), {'PROFILE': profile})()))
            (profile / 'SingletonLock').symlink_to('synthetic-host-1')
            (profile / 'session').write_bytes(b'synthetic running browser session')
            def profile_snapshot():
                entries = {}
                for p in profile.iterdir():
                    st = p.lstat()
                    entries[p.name] = (st.st_ino, st.st_size, st.st_mode, st.st_mtime_ns, st.st_ctime_ns)
                return entries
            before = profile_snapshot()
            calls, events = [], []
            def run(argv, **kw):
                calls.append(list(argv))
                events.append('call')
                if argv[0] == '/usr/bin/setpriv':
                    self.assertEqual(argv, L.profile_check_argv(pre_stop=True))
                    self.assertEqual(kw, {'check': False, 'timeout': 180, 'env': {'PATH': '/usr/bin', 'LANG': 'C.UTF-8'},
                                         'stdin': B.subprocess.DEVNULL, 'stdout': B.subprocess.PIPE,
                                         'stderr': B.subprocess.STDOUT})
                    with contextlib.redirect_stderr(io.StringIO()) as err:
                        try:
                            result = L._profile_lock_check(pre_stop=True)
                        except L.Refusal as refusal:
                            result = L.refused(refusal)
                    return B.subprocess.CompletedProcess(argv, result, stdout=err.getvalue())
                self.assertEqual(argv, ['systemctl', 'restart', instance.unit('-controller' if controller else '')])
                return B.subprocess.CompletedProcess(argv, 0)
            stack.enter_context(patch.object(L, 'PROC', proc))
            stack.enter_context(patch.object(L, 'CGROUP', cgroup))
            stack.enter_context(patch.object(L, 'lock_state', return_value={'state': state, 'host_pid': 431}))
            proof = stack.enter_context(patch.object(L, '_require_manager_process_view',
                                                    side_effect=lambda: events.append('proof')))
            stack.enter_context(patch.object(CAP, 'check_startup_mount', return_value={'ok': True, 'enforced': True, 'state': 'ok', 'detail': 'ok'}))
            report = stack.enter_context(patch.object(B, '_report_active', return_value=0))
            stack.enter_context(patch.object(B, 'run', side_effect=run))
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = B.restart(apply, controller=controller)
            self.assertEqual(profile_snapshot(), before)
            self.assertEqual((profile / 'session').read_bytes(), b'synthetic running browser session')
            self.assertEqual(os.readlink(profile / 'SingletonLock'), 'synthetic-host-1')
            if controller or not apply:
                proof.assert_not_called()
            else:
                self.assertEqual(events[:2], ['proof', 'call'])
            if code or not apply:
                report.assert_not_called()
            else:
                report.assert_called_once_with([instance.unit('-controller' if controller else '')])
            return code, calls, out.getvalue()

    def test_unknown_refuses_before_every_systemctl_call_and_leaves_running_browser_untouched(self):
        for instance in (I.MAIN,):
            with self.subTest(instance=instance.name), I.selected(instance):
                code, calls, out = self.run_restart('unknown')
                self.assertEqual(code, 1)
                self.assertEqual(calls, [L.profile_check_argv(pre_stop=True)])
                self.assertIn('profile-unknown, exit 255', out)
                self.assertIn('host profile-check: SingletonLock unknown', out)
                self.assertIn('the browser was not stopped', out)

    def test_live_holder_in_its_own_unit_cgroup_restarts_after_the_check(self):
        for instance in (I.MAIN,):
            with self.subTest(instance=instance.name), I.selected(instance):
                code, calls, _ = self.run_restart('live')
                self.assertEqual(code, 0)
                self.assertEqual(calls, [L.profile_check_argv(pre_stop=True), ['systemctl', 'restart', instance.unit()]])

    def test_live_holder_in_another_cgroup_refuses_before_systemctl(self):
        code, calls, out = self.run_restart('live', membership='/foreign.slice/om-browser.service')
        self.assertEqual((code, len(calls)), (1, 1))
        self.assertIn('profile-in-use', out)
        self.assertIn('the browser was not stopped', out)

    def test_unreadable_cgroup_facts_refuse_before_systemctl(self):
        for missing in ('holder', 'unit'):
            with self.subTest(missing=missing):
                code, calls, out = self.run_restart('live', missing=missing)
                self.assertEqual((code, len(calls)), (1, 1))
                self.assertIn('profile-unknown', out)
                self.assertIn('the browser was not stopped', out)

    def test_controller_and_plans_never_call_the_pre_stop_entry(self):
        code, calls, _ = self.run_restart('unknown', controller=True)
        self.assertEqual((code, calls), (0, [['systemctl', 'restart', 'om-browser-controller.service']]))
        code, calls, out = self.run_restart('unknown', apply=False)
        self.assertEqual((code, calls), (0, []))
        self.assertIn('Would:', out)

    def test_failed_namespace_proof_and_failed_helper_never_reach_systemctl(self):
        for problem in (L.Refusal(L.EXIT_SETTINGS, 'synthetic namespace refusal'), OSError('synthetic exec denial'),
                        B.subprocess.TimeoutExpired('synthetic reader', 180)):
            with self.subTest(problem=problem), \
                    patch.object(L, '_require_manager_process_view', side_effect=problem), \
                    patch.object(B, 'run') as run, contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(B.restart(True), 1)
                run.assert_not_called()
                self.assertIn('profile-unknown', out.getvalue())
                self.assertIn('the browser was not stopped', out.getvalue())
        for problem in (OSError('synthetic missing setpriv'), B.subprocess.TimeoutExpired('synthetic reader', 180)):
            with self.subTest(problem=problem), patch.object(L, '_require_manager_process_view'), \
                    patch.object(B, 'run', side_effect=problem) as run, \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(B.restart(True), 1)
                self.assertEqual(run.call_count, 1)
                self.assertEqual(run.call_args.args[0], L.profile_check_argv(pre_stop=True))
                self.assertIn('the browser was not stopped', out.getvalue())

    def test_restart_refuses_before_stop_when_download_mount_is_missing_or_wrong(self):
        for state, detail in (('missing', 'not mounted'), ('wrong-mount', 'wrong fstype'), ('unsafe-state', 'corrupt state')):
            with self.subTest(state=state), \
                    patch.object(L, '_require_manager_process_view'), \
                    patch.object(CAP, 'check_startup_mount', return_value={'ok': False, 'enforced': True, 'state': state, 'detail': detail}), \
                    patch.object(B, 'run', return_value=B.subprocess.CompletedProcess([], 0, stdout='')) as run, \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(B.restart(True), 1)
                self.assertEqual(run.call_count, 1, 'never invokes systemctl restart when download mount fails')
                self.assertEqual(run.call_args.args[0], L.profile_check_argv(pre_stop=True))
                self.assertIn('download-mount: ' + detail, out.getvalue())
                self.assertIn('the browser was not stopped', out.getvalue())

    def test_restart_controller_refuses_before_stop_when_download_mount_is_missing_or_wrong(self):
        import om_release

        for state, detail in (('missing', 'not mounted'), ('wrong-mount', 'wrong fstype'), ('unsafe-state', 'corrupt state')):
            with self.subTest(state=state), \
                    patch.object(CAP, 'check_startup_mount', return_value={'ok': False, 'enforced': True, 'state': state, 'detail': detail}), \
                    patch.object(B, 'run') as run, \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(B.restart(True, controller=True), 1)
                run.assert_not_called()
                self.assertIn('download-mount: ' + detail, out.getvalue())
                self.assertIn('the controller was not stopped', out.getvalue())

    def test_unmigrated_main_browser_and_controller_restart_succeed_then_committed_missing_mount_refuses(self):
        uid, gid = os.getuid(), os.getgid()
        real_check = CAP.check_startup_mount
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            home = root / 'home'
            user_home = home / 'j3w1'
            downloads = user_home / 'Downloads'
            mp = downloads / 'om-browser'
            for folder in (home, user_home, downloads):
                folder.mkdir(parents=True, exist_ok=True)
                folder.chmod(0o755)
            mp.mkdir(mode=0o700)
            (mp / 'old.pdf').write_bytes(b'existing-uncapped-download')
            proc = root / 'proc'
            (proc / 'self').mkdir(parents=True)
            (proc / 'self/mountinfo').write_text(f'25 1 8:1 / {home} rw shared:1 - ext4 /dev/sda1 rw\n')
            img = home / '.om-browser-downloads/downloads.img'
            sp = root / 'etc/om/browser-download-cap.json'
            dps = (
                root / 'etc/systemd/system/om-browser.service.d/om-download-cap.conf',
                root / 'etc/systemd/system/om-browser-controller.service.d/om-download-cap.conf',
            )
            fake_paths = type('P', (), {'DOWNLOADS': mp})()

            def isolated_check(**kw):
                return real_check(
                    mountpoint=mp, image_path=img, state_path=sp, dropin_paths=dps,
                    proc=proc, trusted_uid=uid, owner_uid=uid, owner_gid=gid,
                    limit_bytes=64 * 1024, boundary=root,
                )

            # 1. Genuinely unmigrated: both main browser and controller restarts succeed on existing staging.
            calls = []
            def fake_run(argv, **kw):
                calls.append(list(argv))
                return B.subprocess.CompletedProcess(argv, 0, stdout='')

            with patch.object(L, 'paths', return_value=fake_paths), \
                    patch.object(L, '_require_manager_process_view'), \
                    patch.object(CAP, 'check_startup_mount', side_effect=isolated_check), \
                    patch.object(B, 'run', side_effect=fake_run), \
                    patch.object(B, '_report_active', return_value=0), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(B.restart(True), 0)
                self.assertEqual(B.restart(True, controller=True), 0)
            self.assertIn(['systemctl', 'restart', 'om-browser.service'], calls)
            self.assertIn(['systemctl', 'restart', 'om-browser-controller.service'], calls)
            self.assertEqual((mp / 'old.pdf').read_bytes(), b'existing-uncapped-download')

            # 2. Once committed with valid state + drop-ins, missing mount refuses pre-stop on both units!
            sp.parent.mkdir(parents=True, exist_ok=True)
            sp.write_text(json.dumps({
                'schema': 1, 'kind': 'om-browser-download-cap', 'state': 'active',
                'limit_bytes': 64 * 1024, 'mountpoint': str(mp), 'image_path': str(img),
                'mount_unit': CAP.MOUNT_UNIT, 'activated_at_unix': 1000.0,
            }) + '\n')
            sp.chmod(0o644)
            for dp in dps:
                dp.parent.mkdir(parents=True, exist_ok=True)
                dp.write_text(CAP.dropin_text(mountpoint=mp))
                dp.chmod(0o644)
            calls.clear()
            with patch.object(L, 'paths', return_value=fake_paths), \
                    patch.object(L, '_require_manager_process_view'), \
                    patch.object(CAP, 'check_startup_mount', side_effect=isolated_check), \
                    patch.object(B, 'run', side_effect=fake_run), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(B.restart(True), 1)
                self.assertEqual(B.restart(True, controller=True), 1)
            self.assertFalse(any(c[:2] == ['systemctl', 'restart'] for c in calls))
            self.assertIn('not mounted', out.getvalue())

            # 3. Corrupt activation state also refuses pre-stop on both units.
            sp.write_text('{corrupt')
            calls.clear()
            with patch.object(L, 'paths', return_value=fake_paths), \
                    patch.object(L, '_require_manager_process_view'), \
                    patch.object(CAP, 'check_startup_mount', side_effect=isolated_check), \
                    patch.object(B, 'run', side_effect=fake_run), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(B.restart(True), 1)
                self.assertEqual(B.restart(True, controller=True), 1)
            self.assertFalse(any(c[:2] == ['systemctl', 'restart'] for c in calls))
            self.assertIn('corrupt', out.getvalue())

    def test_fresh_setup_succeeds_with_real_download_cap_planner_when_downloads_is_absent(self):
        uid, gid = os.getuid(), os.getgid()
        real_plan_fn = CAP.plan_migration
        with Home() as h:
            h.programs()
            downloads = L.DOWNLOADS.parent
            self.assertFalse(downloads.exists(), 'fresh owner home has no ~/Downloads yet')
            (h.root / 'proc/self').unlink()
            (h.root / 'proc/self').mkdir(parents=True)
            (h.root / 'proc/self/mountinfo').write_text('')
            img_path = h.root / 'home/.om-browser-downloads/downloads.img'
            state_path = h.root / 'etc/om/browser-download-cap.json'
            dropins = (
                h.root / 'etc/systemd/system/om-browser.service.d/om-download-cap.conf',
                h.root / 'etc/systemd/system/om-browser-controller.service.d/om-download-cap.conf',
            )

            def isolated_plan(*, mountpoint=None, proc=None, **kw):
                return real_plan_fn(
                    mountpoint=mountpoint, image_path=img_path, state_path=state_path,
                    dropin_paths=dropins, home_mount=h.root / 'home',
                    proc=proc, run_cmd=lambda argv, timeout=120: (3, 'inactive\ninactive'),
                    trusted_uid=uid, owner_uid=uid, owner_gid=gid,
                    limit_bytes=64 * 1024, space_margin=0, min_headroom=4096, boundary=h.root,
                )

            with patch.object(CAP, 'plan_migration', side_effect=isolated_plan), \
                    patch.object(B, 'visible_memory_gib', return_value=64.0), \
                    patch.object(B, 'group_members', return_value=[]), \
                    patch('om_manage.managed_diff', return_value='new'), \
                    contextlib.redirect_stdout(io.StringIO()) as dry_out:
                self.assertEqual(B.setup(False), 0)
            self.assertIn('Download staging   fresh', dry_out.getvalue())
            self.assertFalse(downloads.exists(), 'dry-run setup must never create ~/Downloads')
            self.assertFalse(L.DOWNLOADS.exists())

            seen_ensure = []

            def fake_ensure(**kw):
                seen_ensure.append((kw, downloads.is_dir(), L.DOWNLOADS.is_dir()))
                return {'state': 'prepared', 'detail': 'ok', 'mutated': True, 'files': 0, 'bytes': 0}

            with patch.object(CAP, 'plan_migration', side_effect=isolated_plan), \
                    patch.object(CAP, 'ensure_migrated', side_effect=fake_ensure), \
                    patch.object(B, 'visible_memory_gib', return_value=64.0), \
                    patch.object(B, 'group_members', return_value=[]), \
                    patch('om_manage.managed_diff', return_value='new'), \
                    patch('om_manage.managed_write'), \
                    patch.object(B, 'run'), \
                    patch.object(B, 'write_settings', return_value=True), \
                    patch.object(B, 'create_credential', return_value=True), \
                    patch.object(B, 'register_agents', return_value=[]), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(B.setup(True), 0)
            self.assertEqual(len(seen_ensure), 1)
            kw, dl_exists, mp_exists = seen_ensure[0]
            self.assertFalse(kw['activate'])
            self.assertTrue(dl_exists and mp_exists, 'make_owner_folders creates ~/Downloads before ensure_migrated')

            # Existing profile doing quiet-point setup activates even when Downloads is empty.
            L.PROFILE.mkdir(parents=True, exist_ok=True)
            (L.PROFILE / L.MARKER).write_text(json.dumps({'schema': 1, 'kind': 'ce-browser-profile', 'profile': 'j3w1'}))
            seen_ensure.clear()
            with patch.object(CAP, 'plan_migration', side_effect=isolated_plan), \
                    patch.object(CAP, 'ensure_migrated', side_effect=fake_ensure), \
                    patch.object(B, 'visible_memory_gib', return_value=64.0), \
                    patch.object(B, 'group_members', return_value=[]), \
                    patch('om_manage.managed_diff', return_value='new'), \
                    patch('om_manage.managed_write'), \
                    patch.object(B, 'run'), \
                    patch.object(B, 'write_settings', return_value=True), \
                    patch.object(B, 'create_credential', return_value=True), \
                    patch.object(B, 'register_agents', return_value=[]), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(B.setup(True), 0)
            self.assertTrue(seen_ensure[0][0]['activate'])

            # A symlinked ~/Downloads must still be refused before any mutation.
            L.DOWNLOADS.rmdir()
            downloads.rmdir()
            target = h.root / 'symlink-target'
            target.mkdir()
            downloads.symlink_to(target)
            with patch.object(CAP, 'plan_migration', side_effect=isolated_plan), \
                    patch.object(B, 'visible_memory_gib', return_value=64.0), \
                    patch.object(B, 'group_members', return_value=[]), \
                    patch('om_manage.managed_diff', return_value='new'), \
                    patch('om_manage.managed_write') as write, \
                    patch.object(B, 'run') as run:
                with self.assertRaisesRegex(model.Refused, 'unsafe-path.*Nothing was changed'):
                    B.setup(True)
                write.assert_not_called()
                run.assert_not_called()

    def test_setup_refuses_before_writing_when_download_migration_is_blocked(self):
        with Home() as h:
            h.programs()
            with patch.object(CAP, 'plan_migration', return_value={
                'state': 'refused', 'reason': 'oversized', 'detail': 'exceeds 2 GB', 'existing_files': 1, 'existing_bytes': 2_100_000_000,
            }), patch.object(B, 'run') as run, patch('om_manage.managed_write') as write:
                with self.assertRaisesRegex(model.Refused, 'oversized.*Nothing was changed'):
                    B.setup(True)
                run.assert_not_called()
                write.assert_not_called()

    def test_doctor_and_status_distinguish_unmigrated_committed_missing_and_pre_migration_process(self):
        with Home() as h:
            h.programs()
            base_units = {n: {'active': 'inactive', 'sub': 'dead', 'enabled': 'disabled',
                              'restarts': 0, 'last_exit': None, 'started_at_unix': None}
                          for n in B.unit_names()}
            L.PROFILE.mkdir(parents=True)
            (L.PROFILE / L.MARKER).write_text(json.dumps({'schema': 1, 'kind': 'ce-browser-profile', 'profile': 'j3w1'}))

            def run_status(dc_summary, units=None):
                with patch.object(CAP, 'status_summary', return_value=dc_summary), \
                        patch.object(B, 'unit_facts', return_value=units or base_units), \
                        patch.object(B, 'keystore_check', return_value=('not-inspectable', 'sudo')), \
                        patch.object(B, 'controller_status', return_value={'source': None, 'unreachable': 'stopped'}), \
                        patch.object(B, 'slice_facts', return_value={}), \
                        patch.object(B, 'du_bytes', return_value=0), \
                        patch.object(B, 'package_versions', return_value={'chromium': '154.0.8037.97-1'}), \
                        patch.object(B, 'preservation', return_value={}), \
                        patch('om_release.browser_controller_restarts', return_value={}):
                    m = B.status_model()
                    rows = {r['check']: r for r in B.doctor_rows(m)}
                    return m, rows

            # 1. Genuinely unmigrated on existing set-up browser: download_cap.ok is False (scouts refuse),
            # doctor is INFO and attention stays quiet so ordinary browser use continues.
            unmigrated = {'ok': False, 'activated': False, 'state': 'unmigrated', 'detail': 'not migrated yet',
                          'mountpoint': str(L.DOWNLOADS), 'image_path': str(CAP.IMAGE_PATH), 'limit_bytes': CAP.LIMIT_BYTES}
            m_unmig, rows_unmig = run_status(unmigrated)
            self.assertFalse(m_unmig['download_cap']['ok'])
            self.assertEqual(rows_unmig['browser-download-cap']['level'], 'INFO')
            self.assertFalse(any('download staging cap' in a for a in m_unmig['attention']))

            # 2. Committed with missing mount: FAIL + attention.
            missing = {'ok': False, 'activated': True, 'state': 'missing', 'detail': 'not mounted',
                       'mountpoint': str(L.DOWNLOADS), 'image_path': str(CAP.IMAGE_PATH), 'limit_bytes': CAP.LIMIT_BYTES}
            m_miss, rows_miss = run_status(missing)
            self.assertEqual(rows_miss['browser-download-cap']['level'], 'FAIL')
            self.assertTrue(any('download staging cap (missing)' in a for a in m_miss['attention']))

            # 3. Committed with pre-migration active process or corrupt activation state: FAIL + attention.
            for bad_state in ('pre-migration-process', 'unsafe-state', 'interrupted-migration'):
                m_bad, rows_bad = run_status({
                    'ok': False, 'activated': True, 'state': bad_state, 'detail': bad_state,
                    'mountpoint': str(L.DOWNLOADS), 'image_path': str(CAP.IMAGE_PATH), 'limit_bytes': CAP.LIMIT_BYTES,
                })
                self.assertEqual(rows_bad['browser-download-cap']['level'], 'FAIL')
                self.assertTrue(any(f'download staging cap ({bad_state})' in a for a in m_bad['attention']))


if __name__ == '__main__':
    unittest.main()
