"""Settings table, generated example file, fail-closed loader, standalone check and om_core binding."""
import copy
import importlib
import io
import os
import pathlib
import sys
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import support  # noqa: F401
import om_core
import om_settings as s


def _example_data() -> dict:
    return tomllib.loads(s.render_example())


def _step1_guard():
    """Exercise the shipped guard even when the alternate-profile runner lifted it at startup."""
    with patch.dict(sys.modules):
        del sys.modules[s.__name__]
        original = importlib.import_module(s.__name__)
    return patch.object(s, '_check_step1_compatibility', original._check_step1_compatibility)


def _write_toml(folder: pathlib.Path, name: str, data: dict, mode: int = 0o644) -> pathlib.Path:
    lines: list[str] = []
    for k, v in data.items():
        if not isinstance(v, dict):
            lines.append(f'{k} = {s._toml_value(v)}')
    for k, v in data.items():
        if isinstance(v, dict):
            lines.append(f'\n[{k}]')
            for sk, sv in v.items():
                lines.append(f'{sk} = {s._toml_value(sv)}')
    path = folder / name
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    os.chmod(path, mode)
    return path


class ExampleFileTests(unittest.TestCase):
    def test_example_matches_generated_table(self):
        self.assertTrue(s.EXAMPLE_PATH.is_file(), 'settings.example.toml must exist at repository root')
        text = s.EXAMPLE_PATH.read_text(encoding='utf-8')
        self.assertEqual(text, s.render_example())
        self.assertIn('schema sample', text)
        self.assertIn('built-in core values', text)
        self.assertIn('--machine --strict-perms', text)

    def test_example_has_comment_above_every_setting_line(self):
        lines = s.EXAMPLE_PATH.read_text(encoding='utf-8').splitlines()
        seen = 0
        for idx, line in enumerate(lines):
            if '=' in line and not line.lstrip().startswith('#'):
                seen += 1
                self.assertGreater(idx, 0)
                self.assertTrue(lines[idx - 1].startswith('# '), f'missing comment above {line!r}')
        self.assertEqual(seen, len(s.SETTINGS))

    def test_example_loads_with_invented_names(self):
        loaded = s.load(s.EXAMPLE_PATH, allow_missing=False, owner_uid=None, check_mode=False)
        self.assertEqual(loaded['owner_name'], 'alex')
        self.assertEqual(loaded['linux_user'], 'alex')
        self.assertEqual(loaded['home'], '/home/alex')
        self.assertEqual(loaded['machine_name'], 'forge')
        self.assertEqual(loaded['domain'], 'example.com')
        self.assertEqual(loaded['web_address'], 'dev.example.com')
        self.assertFalse(loaded['gateway']['enabled'])

    def test_render_cli_check_passes_and_detects_drift(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(s.main(['render', '--check', str(s.EXAMPLE_PATH)]), 0)
        with tempfile.TemporaryDirectory() as tmp:
            drifted = pathlib.Path(tmp) / 'settings.example.toml'
            drifted.write_text('# drifted\n', encoding='utf-8')
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(s.main(['render', '--check', str(drifted)]), 1)


class FileSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_file_falls_back_only_when_allowed(self):
        missing = self.dir / 'missing.toml'
        self.assertEqual(s.load(missing, allow_missing=True), s.fallback_values())
        with self.assertRaisesRegex(s.SettingsError, 'file not found'):
            s.load(missing, allow_missing=False)

    def test_symlink_refused_without_fallback(self):
        real = _write_toml(self.dir, 'real.toml', _example_data())
        link = self.dir / 'link.toml'
        link.symlink_to(real)
        dangling = self.dir / 'dangling.toml'
        dangling.symlink_to(self.dir / 'nope.toml')
        for target in (link, dangling):
            with self.assertRaisesRegex(s.SettingsError, 'must not be a symlink'):
                s.load(target, allow_missing=True, owner_uid=os.getuid())

    def test_directory_refused_without_fallback(self):
        sub = self.dir / 'settings.toml'
        sub.mkdir()
        with self.assertRaisesRegex(s.SettingsError, 'must be a regular file'):
            s.load(sub, allow_missing=True, owner_uid=os.getuid())

    def test_unreadable_file_refused_without_fallback(self):
        path = _write_toml(self.dir, 'unreadable.toml', _example_data())
        with patch('om_settings.os.open', side_effect=PermissionError(13, 'Permission denied')):
            with self.assertRaisesRegex(s.SettingsError, 'cannot be read'):
                s.load(path, allow_missing=True, owner_uid=os.getuid())

    def test_oversized_file_refused_without_fallback(self):
        path = self.dir / 'big.toml'
        path.write_text('#' * (s.MAX_BYTES + 10), encoding='utf-8')
        os.chmod(path, 0o644)
        with self.assertRaisesRegex(s.SettingsError, 'exceeds maximum size'):
            s.load(path, allow_missing=True, owner_uid=os.getuid())

    def test_invalid_utf8_refused_without_fallback(self):
        path = self.dir / 'bad-utf8.toml'
        path.write_bytes(b'\xff\xfe\xfd')
        os.chmod(path, 0o644)
        with self.assertRaisesRegex(s.SettingsError, 'invalid UTF-8'):
            s.load(path, allow_missing=True, owner_uid=os.getuid())

    def test_broken_toml_and_parser_limits_refused_without_fallback(self):
        for name, body in (
            ('broken.toml', 'owner_name = [unterminated\n'),
            ('huge-int.toml', 'dev_vcpu = ' + '9' * 5000 + '\n'),
            ('deep.toml', 'projects = ' + '[' * 2000 + ']' * 2000 + '\n'),
        ):
            path = self.dir / name
            path.write_text(body, encoding='utf-8')
            os.chmod(path, 0o644)
            with self.subTest(name=name):
                with self.assertRaisesRegex(s.SettingsError, 'invalid TOML'):
                    s.load(path, allow_missing=True, owner_uid=os.getuid())

    def test_non_root_owner_refused_without_fallback(self):
        path = _write_toml(self.dir, 'user-owned.toml', _example_data(), mode=0o644)
        fake_uid = 1000 if os.getuid() == 0 else os.getuid()
        real_fstat = os.fstat

        def fake_fstat(fd):
            st = real_fstat(fd)
            return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, fake_uid, st.st_gid,
                                   st.st_size, st.st_atime, st.st_mtime, st.st_ctime))

        with patch('om_settings.os.fstat', side_effect=fake_fstat):
            with self.assertRaisesRegex(s.SettingsError, 'must be owned by root'):
                s.load(path, allow_missing=True, owner_uid=0)

    def test_group_and_world_writable_and_non_world_readable_refused_without_fallback(self):
        for mode in (0o664, 0o646, 0o666):
            path = _write_toml(self.dir, f'mode-{mode:o}.toml', _example_data(), mode=mode)
            with self.assertRaisesRegex(s.SettingsError, 'must not be writable by group or others'):
                s.load(path, allow_missing=True, owner_uid=os.getuid(), check_mode=True)
        for mode in (0o600, 0o640):
            path = _write_toml(self.dir, f'mode-{mode:o}.toml', _example_data(), mode=mode)
            with self.assertRaisesRegex(s.SettingsError, 'must be readable by owner, group and others'):
                s.load(path, allow_missing=True, owner_uid=os.getuid(), check_mode=True)

    def test_no_env_var_redirects_load_core(self):
        alt = _write_toml(self.dir, 'alt.toml', _example_data())
        with patch.dict(os.environ, {'CE_SETTINGS': str(alt), 'OM_SETTINGS_PATH': str(alt), 'OM_SETTINGS': str(alt)}):
            with patch.object(s, 'SETTINGS_PATH', self.dir / 'nonexistent.toml'):
                self.assertEqual(s.load_core(), s.fallback_values())


class ValidationTests(unittest.TestCase):
    def test_digest_ids_and_provider_login(self):
        data = _example_data()
        data['tailscale']['login'] = 'alex@github'
        for key in ('digest_job', 'previous_digest_job'):
            self.assertEqual(data['telegram'][key], '')
            for value in ('', 'abcdef012345'):
                data['telegram'][key] = value
                self.assertEqual(s.validate(data)['telegram'][key], value)
            for value in ('a' * 11, 'a' * 13, 'A' * 12, 'g' * 12, 123):
                data['telegram'][key] = value
                with self.subTest(key=key, value=value), self.assertRaisesRegex(s.SettingsError, f'telegram.{key}'):
                    s.validate(data)
            data['telegram'][key] = ''

    def test_invented_values_in_scalar_section_and_list(self):
        data = {'machine_name': 'anvil', 'workstations': ['desk-1'], 'tailscale': {'login': 'alex@github'}}
        s.check_not_invented(data)
        for value in s.INVENTED_VALUES:
            with self.subTest(value=value), self.assertRaisesRegex(s.SettingsError, 'workstations'):
                s.check_not_invented(dict(data, workstations=['desk-1', value]))
        with self.assertRaisesRegex(s.SettingsError, 'machine_name'):
            s.check_not_invented(dict(data, machine_name='forge'))
        with self.assertRaisesRegex(s.SettingsError, 'tailscale.login'):
            s.check_not_invented(dict(data, tailscale={'login': 'alex@example.com'}))

    def test_unknown_top_level_key(self):
        data = _example_data()
        data['extra_setting'] = 'nope'
        with self.assertRaisesRegex(s.SettingsError, 'Unknown settings: extra_setting'):
            s.validate(data)

    def test_unknown_section_and_unknown_section_key(self):
        data = _example_data()
        data['mystery'] = {'x': 1}
        with self.assertRaisesRegex(s.SettingsError, 'Unknown settings: mystery'):
            s.validate(data)
        data = _example_data()
        data['gateway']['extra'] = 'x'
        with self.assertRaisesRegex(s.SettingsError, r'Unknown settings in \[gateway\]: extra'):
            s.validate(data)

    def test_missing_top_level_key_section_and_section_key(self):
        data = _example_data()
        del data['machine_name']
        with self.assertRaisesRegex(s.SettingsError, 'Missing setting: machine_name'):
            s.validate(data)
        data = _example_data()
        del data['gateway']
        with self.assertRaisesRegex(s.SettingsError, r'Missing section: \[gateway\]'):
            s.validate(data)
        data = _example_data()
        del data['gateway']['host']
        with self.assertRaisesRegex(s.SettingsError, 'Missing setting: gateway.host'):
            s.validate(data)

    def test_wrong_types_rejected(self):
        cases = [
            (('dev_vcpu',), True, 'expected integer'),
            (('gateway', 'enabled'), 1, 'expected boolean'),
            (('projects',), 'demo', 'expected list of strings'),
            (('projects',), [123], 'expected list of strings'),
            (('machine_name',), 42, 'expected string'),
            (('gateway',), 'off', 'expected a table'),
        ]
        for keys, bad, msg in cases:
            data = _example_data()
            cur = data
            for k in keys[:-1]:
                cur = cur[k]
            cur[keys[-1]] = bad
            with self.subTest(keys=keys, bad=bad):
                with self.assertRaisesRegex(s.SettingsError, msg):
                    s.validate(data)

    def test_wrong_forms_rejected(self):
        cases = [
            (('linux_user',), 'Root!', 'invalid form'),
            (('linux_user',), 'root', 'must not be root'),
            (('home',), '/root', 'must not be /root'),
            (('home',), 'home/alex', 'absolute path'),
            (('home',), '/home/../root', 'absolute path'),
            (('machine_name',), 'Bad_Host', 'invalid form'),
            (('time_zone',), 'Mars/Olympus', 'unknown IANA time zone'),
            (('locale',), 'english', 'invalid form'),
            (('domain',), 'not a domain', 'invalid form'),
            (('domain',), ('a' * 60 + '.') * 5 + 'com', 'exceeds 253'),
            (('dev_lan',), '999.0.0.1', 'valid IPv4'),
            (('tailscale', 'login'), 'not-an-email', 'invalid form'),
            (('preview', 'address'), '', 'must not be empty'),
            (('preview', 'address'), 'not a domain', 'invalid form'),
            (('preview', 'address'), ('a' * 60 + '.') * 3 + 'a' * 3 + '.com', 'max 189 characters'),
            (('gateway', 'ssh_host_key'), 'ssh-rsa AAAA', 'invalid form'),
            (('telegram', 'owner_id'), '0123', 'invalid form'),
            (('backups', 'repo'), 'just-a-repo', 'invalid form'),
            (('backups', 'branch'), 'HEAD', 'invalid git branch'),
            (('backups', 'branch'), 'main..bad', 'invalid git branch'),
            (('backups', 'branch'), 'release/.next', 'invalid git branch'),
            (('backups', 'branch'), 'release.lock', 'invalid git branch'),
            (('backups', 'branch'), 'a/b.lock/c', 'invalid git branch'),
            (('backups', 'branch'), 'a//b', 'invalid git branch'),
            (('backups', 'branch'), 'a./b', 'invalid git branch'),
            (('backups', 'age_recipient'), 'age1short', 'invalid form'),
            (('passwords', 'environment'), 'invalid', 'must be one of'),
            (('disk', 'swap'), True, 'requires swap to be false'),
            (('projects',), ['app', 'app'], 'duplicate entries'),
            (('workstations',), ['bad host'], 'invalid entry'),
        ]
        for keys, bad, msg in cases:
            data = _example_data()
            cur = data
            for k in keys[:-1]:
                cur = cur[k]
            cur[keys[-1]] = bad
            with self.subTest(keys=keys, bad=bad):
                with self.assertRaisesRegex(s.SettingsError, msg):
                    s.validate(data)

    def test_cross_field_rules(self):
        data = _example_data()
        data['gateway']['enabled'] = True
        data['gateway']['host'] = ''
        with self.assertRaisesRegex(s.SettingsError, 'gateway.host: required'):
            s.validate(data)

    def test_inactive_settings_allow_empty_values_but_validate_supplied_formats(self):
        data = _example_data()
        data['telegram'].update(enabled=True, owner_id='')
        data['backups'].update(enabled=True, repo='', age_recipient='')
        validated = s.validate(data)
        for section, key, bad in (('telegram', 'owner_id', '0123'), ('backups', 'repo', 'just-a-repo'),
                                  ('backups', 'age_recipient', 'age1short')):
            with self.subTest(section=section, key=key):
                self.assertEqual(validated[section][key], '')
                with patch.dict(data[section], {key: bad}):
                    with self.assertRaisesRegex(s.SettingsError, f'{section}.{key}: invalid form'):
                        s.validate(data)

    def test_multiple_errors_reported_together(self):
        data = _example_data()
        data['unknown_x'] = 1
        data['dev_lan'] = 'bad'
        with self.assertRaises(s.SettingsError) as ctx:
            s.validate(data)
        self.assertGreaterEqual(len(ctx.exception.errors), 2)


class DigestSettingsTests(unittest.TestCase):
    def test_broker_ignores_empty_and_invented_job_ids(self):
        import om_hermes_broker as broker

        for value in ('', '000000000001', '000000000002', 'abcdef012345'):
            for key in ('digest_job', 'previous_digest_job'):
                with self.subTest(key=key, value=value), patch.dict(om_core._DEPLOY['telegram'], {key: value}):
                    self.assertEqual(broker._digest_id(key), value if value == 'abcdef012345' else '')
        with patch.object(broker, 'OM_DIGEST_JOB', ''), patch.object(broker, '_read_om_digest_jobs') as read:
            self.assertEqual(broker.om_digest_slot([], 0), ('disabled', None))
            self.assertEqual(broker.read_om_digest_job(1000, 0), ('disabled', None))
            self.assertIsNone(broker.read_next_om_digest(1000, 0))
            read.assert_not_called()


class MachineCheckAndCliTests(unittest.TestCase):
    def _machine(self, **overrides):
        base = {
            'user_info': lambda u: (1000, '/home/j3w1') if u == 'j3w1' else None,
            'is_dir': lambda p: p == '/home/j3w1',
            'is_block': lambda p: p == '/dev/sdb',
            'active_swaps': lambda: [],
        }
        base.update(overrides)
        return base

    def test_machine_check_passes_and_catches_each_mismatch(self):
        data = s.fallback_values()
        data['disk']['home_device'] = '/dev/sdb'
        self.assertEqual(s.validate(data, check_machine=True, machine=self._machine())['linux_user'], 'j3w1')

        with self.assertRaisesRegex(s.SettingsError, 'does not exist on this machine'):
            s.validate(data, check_machine=True, machine=self._machine(user_info=lambda _: None))

        with self.assertRaisesRegex(s.SettingsError, 'UID 0'):
            s.validate(data, check_machine=True, machine=self._machine(user_info=lambda _: (0, '/home/j3w1')))

        with self.assertRaisesRegex(s.SettingsError, 'does not match'):
            s.validate(data, check_machine=True, machine=self._machine(user_info=lambda _: (1000, '/home/other')))

        with self.assertRaisesRegex(s.SettingsError, 'directory .* does not exist'):
            s.validate(data, check_machine=True, machine=self._machine(is_dir=lambda _: False))

        with self.assertRaisesRegex(s.SettingsError, 'is not a block device'):
            s.validate(data, check_machine=True, machine=self._machine(is_block=lambda _: False))

        with self.assertRaisesRegex(s.SettingsError, 'active swap exists'):
            s.validate(data, check_machine=True, machine=self._machine(active_swaps=lambda: ['/dev/sda2']))

        with self.assertRaisesRegex(s.SettingsError, 'cannot read /proc/swaps'):
            s.validate(data, check_machine=True, machine=self._machine(active_swaps=lambda: None))

    def test_machine_check_requires_the_catalog_to_match_the_configured_domain_set(self):
        data = s.fallback_values()
        data['secrets']['main_project'] = 'team-vault'
        names = s.vault_domains(data)
        machine = self._machine(catalog_domains=s._catalog_domains)
        with tempfile.TemporaryDirectory() as tmp, patch.object(s, '_default_machine', return_value=machine):
            folder = pathlib.Path(tmp)
            configured = _write_toml(folder, 'configured.toml', data)
            legacy = _write_toml(folder, 'legacy.toml', {k: v for k, v in data.items() if k != 'secrets'})
            catalog = {'domains': dict.fromkeys(names)}
            with patch.object(s, 'protected_json_file', return_value=catalog), redirect_stdout(io.StringIO()):
                self.assertEqual(s.main(['check', str(configured), '--machine']), 0)
                err = io.StringIO()
                with redirect_stderr(err):
                    self.assertEqual(s.main(['check', str(legacy), '--machine']), 1)
                self.assertIn('secrets.main_project: configured domains do not match the secrets catalog.', err.getvalue())
                self.assertNotIn('team-vault', err.getvalue())
            for changed_names in ((*names, 'extra'), names[:-1]):
                with self.subTest(names=changed_names), \
                        patch.object(s, 'protected_json_file', return_value={'domains': dict.fromkeys(changed_names)}), \
                        redirect_stderr(io.StringIO()):
                    self.assertEqual(s.main(['check', str(configured), '--machine']), 1)
            with patch.object(s, 'protected_json_file', side_effect=PermissionError):
                err = io.StringIO()
                with redirect_stderr(err):
                    self.assertEqual(s.main(['check', str(configured), '--machine']), 1)
                self.assertIn('secrets.main_project: catalog domains not checked', err.getvalue())

    def test_main_vault_project_must_be_a_distinct_lowercase_label(self):
        data = s.fallback_values()
        for name in ('owner-recovery', 'password-manager', 'providers', 'j3w1', 'Upper', 'two.labels', 'a' * 64):
            with self.subTest(name=name):
                data['secrets']['main_project'] = name
                with self.assertRaisesRegex(s.SettingsError, 'secrets.main_project'):
                    s.validate(data)

    def test_standalone_cli_check_passes_and_fails(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(s.main(['check', str(s.EXAMPLE_PATH)]), 0)
        self.assertIn('PASS settings:', out.getvalue())

        with tempfile.TemporaryDirectory() as tmp:
            bad = _write_toml(pathlib.Path(tmp), 'bad.toml', {'owner_name': 'alex'})
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(s.main(['check', str(bad)]), 1)
            self.assertIn('FAIL settings:', err.getvalue())


class CoreIntegrationTests(unittest.TestCase):
    def _root_fstat(self):
        real_fstat = os.fstat

        def fake_fstat(fd):
            st = real_fstat(fd)
            return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, 0, 0,
                                   st.st_size, st.st_atime, st.st_mtime, st.st_ctime))

        return fake_fstat

    def _machine_for(self, user: str, home: str, uid: int = 1000):
        return {
            'user_info': lambda u: (uid, home) if u == user else None,
            'is_dir': lambda p: p == home,
            'is_block': lambda _: True,
            'active_swaps': lambda: [],
        }

    def _restore_core(self, orig_local_reg: pathlib.Path, absent: pathlib.Path):
        with patch.object(s, 'SETTINGS_PATH', absent):
            importlib.reload(om_core)
        om_core.LOCAL_REG = orig_local_reg
        support.restore_edge_preview_lock(om_core)

    def test_load_core_enforces_account_checks_and_allows_confined_services(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = s.fallback_values()
            data['disk']['home_device'] = '/dev/sdb'
            path = _write_toml(pathlib.Path(tmp), 'settings.toml', data, mode=0o644)
            with patch.object(s, 'SETTINGS_PATH', path), patch('om_settings.os.fstat', side_effect=self._root_fstat()):
                with patch.object(s, '_default_machine', return_value=self._machine_for('other', '/home/other')):
                    with self.assertRaisesRegex(s.SettingsError, 'does not exist on this machine'):
                        s.load_core()
                with patch.object(s, '_default_machine', return_value=self._machine_for('j3w1', '/home/j3w1', uid=0)):
                    with self.assertRaisesRegex(s.SettingsError, 'UID 0'):
                        s.load_core()
                # Confined services (ProtectHome=yes, PrivateDevices=yes, ProcSubset=pid) still start when passwd matches.
                confined = {
                    'user_info': lambda u: (1000, '/home/j3w1') if u == 'j3w1' else None,
                    'is_dir': lambda _: False,
                    'is_block': lambda _: False,
                    'active_swaps': lambda: None,
                }
                with patch.object(s, '_default_machine', return_value=confined):
                    self.assertEqual(s.load_core()['linux_user'], 'j3w1')
                # A service that cannot read settings.toml must stop with the reason, never fall back.
                with patch('om_settings.os.open', side_effect=PermissionError(13, 'Permission denied')):
                    with self.assertRaisesRegex(s.SettingsError, 'cannot be read'):
                        s.load_core()

    def test_installed_core_requires_settings(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(s, 'SETTINGS_PATH', pathlib.Path(tmp) / 'absent.toml'):
            with patch.object(s, '_is_installed', return_value=True):
                with self.assertRaisesRegex(s.SettingsError, 'file not found'):
                    s.load_core()
            with patch.object(s, '_is_installed', return_value=False):
                self.assertEqual(s.load_core(), s.fallback_values())

    def test_core_and_machine_check_accept_host_changes_and_guard_owner(self):
        self.enterContext(_step1_guard())
        data = s.fallback_values()
        data.update(machine_name='anvil', domain='other.test', web_address='ui.other.test',
                    workstations=['desk-1'], dev_vcpu=16, dev_lan='192.0.2.10',
                    esxi_lan='192.0.2.11', public_ipv4='198.51.100.20')
        data['preview']['address'] = 'dev.other.test'
        data['gateway'].update(host='edge-2', lan='192.0.2.12')
        data['tailscale']['login'] = 'alex@github'
        data['telegram'].update(digest_job='abcdef012345', previous_digest_job='123456789abc')
        with tempfile.TemporaryDirectory() as tmp, patch('om_settings.os.fstat', side_effect=self._root_fstat()):
            path = _write_toml(pathlib.Path(tmp), 'settings.toml', data)
            machine = self._machine_for(data['linux_user'], data['home'])
            with patch.object(s, 'SETTINGS_PATH', path), patch.object(s, '_default_machine', return_value=machine):
                self.assertEqual(s.load_core(), data)
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(s.main(['check', str(path), '--machine']), 0)
            for key in ('owner_name', 'linux_user', 'home', 'github_user'):
                changed = dict(data, **{key: '/home/alex' if key == 'home' else 'alex'})
                _write_toml(path.parent, path.name, changed)
                machine = self._machine_for(changed['linux_user'], changed['home'])
                expected = f'{key} differs from the built-in value; this version cannot use it yet.'
                with self.subTest(key=key), patch.object(s, 'SETTINGS_PATH', path), \
                        patch.object(s, '_default_machine', return_value=machine):
                    with self.assertRaises(s.SettingsError) as failure:
                        s.load_core()
                    self.assertIn(expected, failure.exception.errors)
                    err = io.StringIO()
                    with redirect_stderr(err):
                        self.assertEqual(s.main(['check', str(path), '--machine']), 1)
                    self.assertIn(expected, err.getvalue())

    def test_om_core_fallback_keeps_existing_values_when_file_missing(self):
        orig_local_reg = om_core.LOCAL_REG
        with tempfile.TemporaryDirectory() as tmp:
            absent = pathlib.Path(tmp) / 'absent.toml'
            try:
                with patch.object(s, 'SETTINGS_PATH', absent):
                    importlib.reload(om_core)
                self.assertEqual(om_core.OWNER, 'j3w1')
                self.assertEqual(om_core.HOME, pathlib.Path('/home/j3w1'))
                self.assertEqual(om_core.DEV_HOST, 'forge')
                self.assertEqual(om_core.EDGE_HOST, 'ce-edge')
                self.assertEqual(om_core.DOMAIN, 'example.com')
                self.assertEqual(om_core.VIEWER_NAME, 'dev.example.com')
                self.assertEqual(om_core.WORKSTATIONS, ('laptop-1', 'laptop-2'))
                self.assertEqual(om_core.DEV_LAN, '192.0.2.66')
                self.assertEqual(om_core.EDGE_LAN, '192.0.2.63')
                self.assertEqual(om_core.ESXI_LAN, '192.0.2.65')
                self.assertEqual(om_core.PUBLIC_IPV4, '198.51.100.53')
                self.assertEqual(om_core.TAILSCALE_UDP, 41641)
                self.assertEqual(om_core.PREVIEW_PORTS, (20000, 20999))
                self.assertEqual(om_core.PREVIEW_MAX_TTL, 10080)
                self.assertEqual(om_core.DEV_VCPU, 24)
            finally:
                self._restore_core(orig_local_reg, absent)

    def test_om_core_loads_two_different_settings_files_with_and_without_gateway(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = pathlib.Path(tmp)
            absent = folder / 'absent.toml'
            first = copy.deepcopy(_example_data())
            first['gateway']['enabled'] = False
            first['web_address'] = ''
            p1 = _write_toml(folder, 'one.toml', first, mode=0o644)

            second = copy.deepcopy(_example_data())
            second['owner_name'] = 'sam'
            second['linux_user'] = 'sam'
            second['home'] = '/home/sam'
            second['machine_name'] = 'anvil'
            second['domain'] = 'other.test'
            second['web_address'] = 'viewer.other.test'
            second['github_user'] = 'sam'
            second['workstations'] = ['desk-1']
            second['dev_vcpu'] = 16
            second['dev_lan'] = '192.0.2.10'
            second['esxi_lan'] = '192.0.2.11'
            second['public_ipv4'] = '198.51.100.20'
            second['preview']['address'] = 'dev.other.test'
            second['gateway']['enabled'] = True
            second['gateway']['host'] = 'edge-2'
            second['gateway']['lan'] = '192.0.2.12'
            p2 = _write_toml(folder, 'two.toml', second, mode=0o644)

            orig_local_reg = om_core.LOCAL_REG
            try:
                # load() without the step-1 host guard reads both files cleanly (with and without a gateway).
                loaded_one = s.load(p1, owner_uid=os.getuid())
                loaded_two = s.load(p2, owner_uid=os.getuid())
                self.assertFalse(loaded_one['gateway']['enabled'])
                self.assertTrue(loaded_two['gateway']['enabled'])

                with patch.object(s, 'load_core', return_value=loaded_one):
                    importlib.reload(om_core)
                self.assertEqual(om_core.OWNER, 'alex')
                self.assertEqual(om_core.HOME, pathlib.Path('/home/alex'))
                self.assertEqual(om_core.DEV_HOST, 'forge')
                self.assertTrue(om_core.HOST.fullmatch('demo.dev.example.com'))
                self.assertEqual(om_core.VIEWER_NAME, '')
                with self.assertRaisesRegex(ValueError, 'Invalid name'):
                    om_core.close_preview(self.fail, om_core.VIEWER_NAME)

                with patch.object(s, 'load_core', return_value=loaded_two):
                    importlib.reload(om_core)
                support.restore_edge_preview_lock(om_core)
                self.assertEqual(om_core.OWNER, 'sam')
                self.assertEqual(om_core.HOME, pathlib.Path('/home/sam'))
                self.assertEqual(om_core.DEV_HOST, 'anvil')
                self.assertEqual(om_core.EDGE_HOST, 'edge-2')
                self.assertEqual(om_core.DOMAIN, 'other.test')
                self.assertEqual(om_core.VIEWER_NAME, 'viewer.other.test')
                self.assertEqual(om_core.WORKSTATIONS, ('desk-1',))
                self.assertEqual(om_core.DEV_LAN, '192.0.2.10')
                self.assertEqual(om_core.EDGE_LAN, '192.0.2.12')
                self.assertEqual(om_core.ESXI_LAN, '192.0.2.11')
                self.assertEqual(om_core.PUBLIC_IPV4, '198.51.100.20')
                self.assertEqual(om_core.TAILSCALE_UDP, 41641)
                self.assertEqual(om_core.PREVIEW_PORTS, (20000, 20999))
                self.assertEqual(om_core.PREVIEW_MAX_TTL, 10080)
                self.assertEqual(om_core.DEV_VCPU, 16)
                self.assertEqual(om_core.PROFILE['dev']['hostname'], 'anvil')
                self.assertTrue(om_core.HOST.fullmatch('demo.dev.other.test'))
                self.assertIsNone(om_core.HOST.fullmatch('demo.dev.example.com'))

                # A live preview written under the previous preview.address can still be closed by exact name.
                old_row = {
                    'id': 'demo.dev.example.com', 'hostname': 'demo.dev.example.com',
                    'target': '192.0.2.10:20001', 'owner': 'sam', 'health_path': '/health',
                    'kind': 'preview', 'visibility': 'public', 'expires_at': 2000000000,
                    'certificate': 'dev.example.com', 'dns': {'mode': 'external'},
                }
                closed = False

                def gateway_call(op, params, *, check=False):
                    nonlocal closed
                    if op == 'route.list':
                        return {'routes': [] if closed else [old_row],
                                'last_verified': {} if closed else {'demo.dev.example.com': 1700000000}}
                    if op == 'route.preview.close' and check:
                        return {'operation': 'route.preview.close', 'undo': 'route.undo', 'before': old_row, 'after': None}
                    if op == 'route.preview.close' and not check:
                        closed = True
                        return {'changed': 'demo.dev.example.com', 'tested': ['nginx', 'gateway'],
                                'undo': 'route.undo', 'after': None}
                    raise AssertionError(f'unexpected gateway op {op}')

                self.assertTrue(om_core.close_preview(gateway_call, 'demo.dev.example.com'))
                self.assertTrue(closed)
                with self.assertRaisesRegex(ValueError, 'Invalid name'):
                    om_core.close_preview(gateway_call, om_core.VIEWER_NAME)
            finally:
                self._restore_core(orig_local_reg, absent)

    def test_govx_sandbox_binds_only_settings_file_and_tracks_om_settings_digest(self):
        import om_admin
        import om_admin_capabilities as caps

        cap = caps.get('github.issue.comment')
        props = om_admin.govx_props('op_deadbeef1234', 1, cap, args={})
        self.assertIn(
            'InaccessiblePaths=-/run/dbus -/run/systemd/private -/run/user -/root -/var/lib/om',
            props,
        )
        self.assertNotIn('/etc/om', next(p for p in props if p.startswith('InaccessiblePaths=')))
        self.assertIn('TemporaryFileSystem=/etc/om:ro', props)
        binds = [p for p in props if p.startswith('BindReadOnlyPaths=') or p.startswith('BindPaths=')]
        self.assertEqual(binds, ['BindReadOnlyPaths=-/etc/om/settings.toml'])
        for fence in ('DynamicUser=yes', 'NoNewPrivileges=yes', 'ProtectSystem=strict', 'ProtectHome=yes',
                      'PrivateDevices=yes', 'ProcSubset=pid', 'CapabilityBoundingSet=', 'AmbientCapabilities='):
            self.assertIn(fence, props)
        self.assertIn('lib/om_settings.py', om_admin.EXECUTOR_FILES)

    def test_host_checks_use_dev_host_constant(self):
        import om_kit
        import om_orca_update
        import om_preview

        with patch.object(om_preview, 'DEV_HOST', 'anvil'), \
                patch.object(om_preview, 'require_host', side_effect=RuntimeError('checked')) as req:
            with self.assertRaisesRegex(RuntimeError, 'checked'):
                om_preview.local_main(['list'])
            req.assert_called_once_with('anvil')

        with patch.object(om_orca_update, 'DEV_HOST', 'anvil'), \
                patch.object(om_orca_update, 'require_host', side_effect=RuntimeError('checked')) as req:
            with self.assertRaisesRegex(RuntimeError, 'checked'):
                om_orca_update.owner_admin()
            req.assert_called_once_with('anvil')
            req.reset_mock()
            with self.assertRaisesRegex(RuntimeError, 'checked'):
                om_orca_update.governed_admin()
            req.assert_called_once_with('anvil')

        import omctl.cli as cli
        import om_hold
        with patch.object(cli, 'detect_role', return_value='dev'), \
                patch.object(om_hold, 'assert_no_hold'), patch('om_install.settings_preflight'), \
                patch.object(om_core, 'DEV_HOST', 'anvil'), \
                patch.object(om_core, 'require_host', side_effect=RuntimeError('checked')) as req:
            with self.assertRaisesRegex(RuntimeError, 'checked'):
                om_kit.update_main(['apply', '--only', 'codex'], here=om_kit.INSTALLED)
            req.assert_called_once_with('anvil')

    def test_om_core_uses_configured_viewer_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = pathlib.Path(tmp)
            absent = folder / 'absent.toml'
            split = s.fallback_values()
            split['web_address'] = 'dev.other.test'
            p_split = _write_toml(folder, 'split.toml', split, mode=0o644)

            orig_local_reg = om_core.LOCAL_REG
            try:
                with patch.object(s, 'SETTINGS_PATH', p_split), \
                        patch('om_settings.os.fstat', side_effect=self._root_fstat()), \
                        patch.object(s, '_default_machine', return_value=self._machine_for('j3w1', '/home/j3w1')):
                    importlib.reload(om_core)
                    self.assertEqual(om_core.VIEWER_NAME, 'dev.other.test')
                    self.assertEqual(om_core.PREVIEW_DOMAIN, 'dev.example.com')
            finally:
                self._restore_core(orig_local_reg, absent)


class SettingsIssue324Tests(unittest.TestCase):
    """Red-first regression tests for os#324 (preview.address change guard and missing disk.home_device)."""

    @staticmethod
    def _root_fstat():
        real_fstat = os.fstat

        def fake_fstat(fd):
            st = real_fstat(fd)
            return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, 0, 0,
                                   st.st_size, st.st_atime, st.st_mtime, st.st_ctime))

        return fake_fstat

    @staticmethod
    def _non_invented_settings(preview_address: str = 'new-previews.north.test') -> dict:
        data = s.fallback_values()
        data.update(
            machine_name='anvil',
            domain='north.test',
            web_address='ui.north.test',
            dev_lan='192.0.2.20',
            esxi_lan='192.0.2.10',
            public_ipv4='198.51.100.20',
            workstations=['desk-a'],
        )
        data['preview']['address'] = preview_address
        data['gateway'].update(enabled=True, host='gate-1', lan='192.0.2.21')
        data['tailscale']['login'] = 'owner@north.test'
        data['secrets']['main_project'] = 'vault-north'
        data['accounts']['doctl_context'] = 'north-ops'
        return data

    def test_preview_address_change_refused_while_old_previews_open_and_accepted_after_close(self):
        import json
        import om_install

        data = self._non_invented_settings('new-previews.north.test')
        with tempfile.TemporaryDirectory() as tmp:
            folder = pathlib.Path(tmp)
            reg = folder / 'previews'
            reg.mkdir()
            old_rec = reg / 'demo.json'
            old_rec.write_text(json.dumps({'id': 'demo', 'hostname': 'demo.old-previews.north.test'}), encoding='utf-8')
            path = _write_toml(folder, 'settings.toml', data, mode=0o644)

            orig_default_machine = s._default_machine

            def _host_machine():
                base = orig_default_machine()
                base.update(
                    user_info=lambda u: (1000, data['home']) if u == data['linux_user'] else None,
                    is_dir=lambda p: p == data['home'],
                    home_stat=lambda p: os.stat_result((0o040700, 0, 0, 1, 1000, 1000, 0, 0, 0, 0))
                    if p == data['home'] else None,
                    is_block=lambda _: True,
                    active_swaps=lambda: [],
                    catalog_domains=lambda: frozenset(s.vault_domains(data)),
                )
                return base

            with patch.object(s, 'PREVIEW_REG_PATH', reg, create=True), \
                    patch.object(s, 'SETTINGS_PATH', path), \
                    patch('om_settings.os.fstat', side_effect=self._root_fstat()), \
                    patch.object(s, '_default_machine', side_effect=_host_machine):
                # 1. Machine check (install / update / settings check) refuses while old-address preview is open.
                with self.assertRaises(s.SettingsError) as exc:
                    s.load(path, allow_missing=False, owner_uid=0, check_mode=True, check_machine=True)
                msg = str(exc.exception)
                self.assertIn('preview.address', msg)
                self.assertIn('demo.old-previews.north.test', msg)
                self.assertIn('put the old', msg.lower())
                self.assertIn('close', msg.lower())

                with self.assertRaises(s.SettingsError) as preflight_exc:
                    om_install.settings_preflight(path)
                self.assertIn('preview.address', str(preflight_exc.exception))
                self.assertIn('demo.old-previews.north.test', str(preflight_exc.exception))

                err = io.StringIO()
                with redirect_stderr(err):
                    self.assertEqual(s.main(['check', str(path), '--machine']), 1)
                self.assertIn('preview.address', err.getvalue())
                self.assertIn('demo.old-previews.north.test', err.getvalue())

                # 2. Read-only runtime load_core() still works so status/inspection can diagnose what is wrong.
                self.assertEqual(s.load_core()['preview']['address'], 'new-previews.north.test')

                # 3. Unreadable / corrupt / duplicate-key / nonstandard-JSON / symlink preview records count as unknown.
                old_rec.write_text('{not-json', encoding='utf-8')
                with self.assertRaises(s.SettingsError) as corrupt_exc:
                    s.load(path, allow_missing=False, owner_uid=0, check_mode=True, check_machine=True)
                self.assertIn('preview.address', str(corrupt_exc.exception))
                self.assertIn('unknown', str(corrupt_exc.exception).lower())

                old_rec.write_text(
                    '{"hostname":"demo.old-previews.north.test","hostname":"demo.new-previews.north.test"}',
                    encoding='utf-8',
                )
                with self.assertRaises(s.SettingsError) as dup_exc:
                    s.load(path, allow_missing=False, owner_uid=0, check_mode=True, check_machine=True)
                self.assertIn('preview.address', str(dup_exc.exception))
                self.assertIn('unknown', str(dup_exc.exception).lower())

                for bad_const in ('NaN', 'Infinity', '-Infinity'):
                    old_rec.write_text(
                        f'{{"hostname":"demo.new-previews.north.test","port":{bad_const}}}',
                        encoding='utf-8',
                    )
                    with self.subTest(bad_const=bad_const), self.assertRaises(s.SettingsError) as const_exc:
                        s.load(path, allow_missing=False, owner_uid=0, check_mode=True, check_machine=True)
                    self.assertIn('preview.address', str(const_exc.exception))
                    self.assertIn('unknown', str(const_exc.exception).lower())

                old_rec.unlink()
                target = folder / 'outside.json'
                target.write_text(json.dumps({'id': 'demo', 'hostname': 'demo.new-previews.north.test'}), encoding='utf-8')
                (reg / 'linked.json').symlink_to(target)
                with self.assertRaises(s.SettingsError) as link_exc:
                    s.load(path, allow_missing=False, owner_uid=0, check_mode=True, check_machine=True)
                self.assertIn('preview.address', str(link_exc.exception))
                self.assertIn('unknown', str(link_exc.exception).lower())
                (reg / 'linked.json').unlink()

                # 4. A populated registry whose open preview already matches the configured preview.address is accepted.
                matching_rec = reg / 'matching.json'
                matching_rec.write_text(
                    json.dumps({'id': 'matching', 'hostname': 'matching.new-previews.north.test'}),
                    encoding='utf-8',
                )
                loaded_matching = s.load(path, allow_missing=False, owner_uid=0, check_mode=True, check_machine=True)
                self.assertEqual(loaded_matching['preview']['address'], 'new-previews.north.test')
                matching_rec.unlink()

                # 5. After closing the open previews, the preview.address change is accepted.
                loaded = s.load(path, allow_missing=False, owner_uid=0, check_mode=True, check_machine=True)
                self.assertEqual(loaded['preview']['address'], 'new-previews.north.test')
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertEqual(s.main(['check', str(path), '--machine']), 0)

    def test_missing_home_device_after_hand_edit_refused_by_machine_check_without_halting_runtime_start(self):
        import om_install

        data = self._non_invented_settings('new-previews.north.test')
        data['disk']['home_device'] = '/dev/om-missing-test-device'
        with tempfile.TemporaryDirectory() as tmp:
            folder = pathlib.Path(tmp)
            reg = folder / 'previews'
            reg.mkdir()
            path = _write_toml(folder, 'settings.toml', data, mode=0o644)
            machine_missing = {
                'user_info': lambda u: (1000, data['home']) if u == data['linux_user'] else None,
                'is_dir': lambda p: p == data['home'],
                'home_stat': lambda p: os.stat_result((0o040700, 0, 0, 1, 1000, 1000, 0, 0, 0, 0))
                if p == data['home'] else None,
                'is_block': lambda _: False,
                'active_swaps': lambda: [],
                'catalog_domains': lambda: frozenset(s.vault_domains(data)),
                'open_previews': lambda: [],
            }
            machine_present = dict(machine_missing, is_block=lambda p: p == '/dev/om-missing-test-device')
            with patch.object(s, 'PREVIEW_REG_PATH', reg), \
                    patch.object(s, 'SETTINGS_PATH', path), \
                    patch('om_settings.os.fstat', side_effect=self._root_fstat()):
                # Taking a hand-edited file into use (check --machine / install / update preflight) refuses
                # a missing disk.home_device and names the setting.
                with patch.object(s, '_default_machine', return_value=machine_missing):
                    err = io.StringIO()
                    with redirect_stderr(err):
                        self.assertEqual(s.main(['check', str(path), '--machine']), 1)
                    self.assertIn('disk.home_device', err.getvalue())
                    with self.assertRaisesRegex(s.SettingsError, 'disk\\.home_device'):
                        om_install.settings_preflight(path)
                    # Runtime program startup (load_core) does not stop when disk.home_device is absent,
                    # because no runtime program reads it and shifted /dev/sdX names must not halt omctl/Watch/Telegram.
                    self.assertEqual(s.load_core()['disk']['home_device'], '/dev/om-missing-test-device')
                # When the configured block device exists, check --machine and settings_preflight accept it.
                with patch.object(s, '_default_machine', return_value=machine_present):
                    out = io.StringIO()
                    with redirect_stdout(out):
                        self.assertEqual(s.main(['check', str(path), '--machine']), 0)
                    om_install.settings_preflight(path)
                # Real is_block probe handles missing paths cleanly without raising OSError.
                self.assertFalse(s._default_machine()['is_block']('/dev/om-definitely-missing-block-device'))


if __name__ == '__main__':
    unittest.main()
