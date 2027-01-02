"""Foundation, generated configuration, the owner shell and the manifest self-heal."""
import contextlib
import copy
import hashlib
import io
import json
import os
import pathlib
import re
import runpy
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import support
from support import ROOT, git
import test_claude_link as links
import om_browser_instances as instances
import om_core as c
import om_install as inst
import om_policy as p
import om_protected_tree as pt


class RecoveryBootstrapTests(unittest.TestCase):
    def test_reviewed_recovery_uses_its_own_runner_from_an_old_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            base = pathlib.Path(directory)
            reviewed = base / 'reviewed'
            old = base / 'older'
            old.mkdir()
            (old / 'om_release.py').write_text('raise AssertionError("older runner executed")\n')
            (reviewed / 'kit/lib').mkdir(parents=True)
            (reviewed / 'tools').mkdir()
            shutil.copyfile(ROOT / 'install.sh', reviewed / 'install.sh')
            (reviewed / 'tools/verify-release.py').write_text('print("reviewed manifest")\n')
            (reviewed / 'kit/lib/om_release.py').write_text(
                'import sys\ndef recovery_main():\n    print("reviewed recovery", *sys.argv[1:])\n    return 0\n')
            reply = subprocess.run(['bash', str(reviewed / 'install.sh'), 'dev', 'recovery', '--yes'],
                                   cwd=old, env={**os.environ, 'OM_KIT_SOURCE': str(old), 'PYTHONPATH': str(old)},
                                   text=True, capture_output=True, check=True)
            self.assertEqual(reply.stdout.splitlines(), ['reviewed manifest', 'reviewed recovery dev --yes'])


class RemovedCapacityServiceTests(unittest.TestCase):
    def test_managed_codex_disables_startup_updates_and_preserves_user_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / 'config.toml'
            table = '[profile]\ncheck_for_update_on_startup = true\n'
            for original in (table, 'check_for_update_on_startup = true # owner note\n' + table,
                             'check_for_update_on_startup = false\n' + table):
                with self.subTest(original=original), patch.object(inst, 'uidgid', return_value=(os.getuid(), os.getgid())):
                    path.write_text(original)
                    inst.configure_codex_updates(path)
                    updated = path.read_text()
                    self.assertTrue(updated.startswith('check_for_update_on_startup = false'))
                    self.assertTrue(updated.endswith(table))
                    inst.configure_codex_updates(path)
                    self.assertEqual(path.read_text(), updated)
            source = r'"check\u005ffor_update_on_startup" = true' + '\nnumber = nan\n'
            self.assertEqual(inst.codex_updates_disabled(source), source.replace('= true', '= false'))
            crlf = 'check_for_update_on_startup = true\r\n' + table.replace('\n', '\r\n')
            self.assertEqual(inst.codex_updates_disabled(crlf),
                             'check_for_update_on_startup = false\r\n' + table.replace('\n', '\r\n'))

    def test_codex_config_refuses_to_write_more_than_it_can_read_back(self):
        from om_manage import MAX_MANAGED_BYTES
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / 'config.toml'
            prefix = b'check_for_update_on_startup = true\n#'
            source = prefix + b'x' * (MAX_MANAGED_BYTES - len(prefix))
            path.write_bytes(source)
            with self.assertRaisesRegex(ValueError, 'exceeds maximum inspectable size'):
                inst.configure_codex_updates(path)
            self.assertEqual(path.read_bytes(), source)

    def test_codex_config_refuses_symlink_and_preserves_a_concurrent_save(self):
        import om_manage
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            path, other = root / 'config.toml', root / 'outside.toml'
            other.write_text('check_for_update_on_startup = true\n')
            path.symlink_to(other)
            with self.assertRaisesRegex(ValueError, 'symlink'):
                inst.configure_codex_updates(path)
            self.assertTrue(path.is_symlink())
            self.assertEqual(other.read_text(), 'check_for_update_on_startup = true\n')
            path.unlink()
            path.write_text(other.read_text())
            exchange = om_manage._renameat2_exchange
            save = '# concurrent owner edit\n'

            def save_at_commit(*args):
                other.write_text(save)
                other.replace(path)
                exchange(*args)

            with patch('om_manage._renameat2_exchange', side_effect=save_at_commit), \
                    patch.object(inst, 'uidgid', return_value=(os.getuid(), os.getgid())):
                with self.assertRaisesRegex(ValueError, 'changed during reconciliation'):
                    inst.configure_codex_updates(path)
            displaced, = root.glob('.config.toml.om-*')
            self.assertEqual(displaced.read_text(), save)

    def test_agy_home_layout_and_retired_version_profile(self):
        self.assertIn('.gemini', inst.PROFILES)
        self.assertIn('.gemini', inst.ENTRIES)
        self.assertIn('.local/share/agy', inst.RETIRED_PROFILES)
        self.assertNotIn('.local/share/agy', inst.PROFILES)
        self.assertIn('.local/state/ce-devbox/reports', inst.RETIRED_PROFILES)
        self.assertNotIn('.local/state/ce-devbox/reports', inst.PROFILES)

    def test_no_release_document_stages_the_removed_capacity_service(self):
        import om_release
        self.assertNotIn('/etc/systemd/system/om-runtime-dispatch.service',
                         set(inst.admin_documents(ROOT / 'kit/templates')))
        with patch.object(om_release, 'visible_memory_gib', return_value=64):
            self.assertNotIn('/etc/systemd/system/om-runtime-dispatch.service', om_release.generated_documents('dev'))


class MonitorProjectionInstallTests(unittest.TestCase):
    def test_generated_documents_install_projection_units_on_dev_only(self):
        import om_release
        units = ({'/etc/systemd/system/om-projection.' + extension for extension in ('service', 'timer', 'path')}
                 | {'/etc/systemd/system/om-projection-inputs.service',
                    '/etc/systemd/system/om-projection-inputs.timer',
                    '/etc/systemd/system/om-comms.service'})
        with patch.object(om_release, 'visible_memory_gib', return_value=64):
            self.assertTrue(units <= om_release.generated_documents('dev').keys())

    def test_configure_units_try_restarts_om_comms_when_unit_changes(self):
        quiet_calls = []
        with patch.object(inst, 'DEST', ROOT / 'kit'), patch.object(inst, 'visible_memory_gib', return_value=64), \
                patch.object(inst, 'cleanup_stale_units', return_value=[]), \
                patch.object(inst, 'managed_write', side_effect=lambda dest, text, *a, **k: dest == inst.OM_COMMS_SERVICE), \
                patch.object(inst, 'run', side_effect=lambda argv, **k: None), \
                patch.object(inst, 'quiet', side_effect=lambda argv, **k: quiet_calls.append(list(argv))):
            inst.configure_units()
        self.assertIn(['systemctl', 'try-restart', 'om-comms.service'], quiet_calls)

    def test_configure_units_try_restarts_om_projection_path_when_unit_changes(self):
        quiet_calls = []
        with patch.object(inst, 'DEST', ROOT / 'kit'), patch.object(inst, 'visible_memory_gib', return_value=64), \
                patch.object(inst, 'cleanup_stale_units', return_value=[]), \
                patch.object(inst, 'managed_write', side_effect=lambda dest, text, *a, **k: dest == inst.OM_PROJECTION_PATH), \
                patch.object(inst, 'run', side_effect=lambda argv, **k: None), \
                patch.object(inst, 'quiet', side_effect=lambda argv, **k: quiet_calls.append(list(argv))):
            inst.configure_units()
        self.assertIn(['systemctl', 'try-restart', 'om-projection.path'], quiet_calls)


    def test_restart_report_is_enabled_without_starting_report_or_orca(self):
        import om_release

        unit = 'om-orca-restart-report.service'
        path = '/etc/systemd/system/' + unit
        with patch.object(om_release, 'visible_memory_gib', return_value=64):
            text = om_release.generated_documents('dev')[path]
        self.assertIn('WantedBy=orca-serve.service', text)
        self.assertIn('After=orca-serve.service', text)
        self.assertIn('Type=oneshot', text)
        with (patch.object(inst, 'DEST', ROOT / 'kit'),
              patch.object(inst, 'visible_memory_gib', return_value=64),
              patch.object(inst, 'cleanup_stale_units'),
              patch.object(inst, 'managed_write'), patch.object(inst, 'quiet'),
              patch.object(inst, 'run') as run):
            inst.configure_units()
        commands = [call.args[0] for call in run.call_args_list]
        self.assertIn(['systemctl', 'enable', unit], commands)
        self.assertFalse(any('orca-serve.service' in command for command in commands))
        self.assertFalse(any(unit in command and '--now' in command for command in commands))
        self.assertNotIn('templates/' + unit, inst.ORCA_AFFECTING)


class InstallTransactionTests(unittest.TestCase):
    """A kit update must not require draining Orca; only policy activation does."""

    def test_admin_install_creates_the_store_and_seeds_no_role_records(self):
        import om_admin
        import om_admin_store as st
        from om_roles_thin import SCHEMA as rt_schema, RoleRecords, placement as rt_placement

        with tempfile.TemporaryDirectory() as temp:
            base = pathlib.Path(temp)
            store = st.Store(base / 'admin', base / 'anchor')
            records = RoleRecords(store)

            def initialize(expected):
                program = ROOT / 'kit/bin/om-admin-settle'
                with patch.object(om_admin, 'Admin') as admin, patch('sys.argv', [str(program), '--init']), \
                        patch('sys.path', list(sys.path)), contextlib.redirect_stderr(io.StringIO()):
                    admin.return_value.store = store
                    with self.assertRaises(SystemExit) as exit:
                        runpy.run_path(str(program))
                    self.assertEqual(exit.exception.code, expected)

            instance = store.init()['instance']
            store.anchor.write_text('foreign\n')
            initialize(1)
            self.assertIsNone(records.get('lead', 'os', include_unstarted=True))

            store.anchor.write_text(instance + '\n')
            initialize(0)
            # Install seeds no role record.
            self.assertIsNone(records.get('lead', 'os', include_unstarted=True))
            records.change('lead', 'os', lambda row: row.update(advisor_enabled=False),
                           create=dict(rt_placement('lead', 'os'), schema=rt_schema, state='unstarted'))
            before = records.get('lead', 'os', include_unstarted=True)
            initialize(0)
            self.assertEqual(records.get('lead', 'os', include_unstarted=True), before)

    def test_orca_affecting_set_is_the_startup_read_files(self):
        self.assertEqual(inst.ORCA_AFFECTING,
                         {'templates/orca-serve.service','lib/om_policy.py','bin/orca-serve-start'})

    def test_changed_paths_detects_new_and_changed(self):
        with tempfile.TemporaryDirectory() as d:
            kit=pathlib.Path(d);(kit/'bin').mkdir()
            (kit/'bin/om-one').write_text('a');(kit/'bin/om-two').write_text('b')
            import hashlib
            man={'bin/om-one':hashlib.sha256(b'OLD').hexdigest(),'bin/gone':'x'*64}
            got=inst.changed_paths(kit=kit,manifest=man)
            self.assertEqual(got['changed'],['bin/om-one'])
            self.assertEqual(got['new'],['bin/om-two'])
            self.assertEqual(got['removed'],['bin/gone'])

    @staticmethod
    def fake_capture(argv,*a,**k):
        if 'findmnt' in argv:return (0,'/dev/sdb1 ext4')
        if 'is-active' in argv:return (0,'active')     # Orca IS running
        if 'swapon' in argv[0]:return (0,'')           # no swap configured
        return (0,'')

    def test_running_orca_blocks_only_maintenance(self):
        with patch.object(inst,'require_host'), \
             patch.object(inst.pathlib.Path,'exists',return_value=True), \
             patch.object(inst.pwd,'getpwnam'), \
             patch.object(inst.shutil,'disk_usage',return_value=type('U',(),{'total':700_000_000_000})), \
             patch.object(inst,'capture',side_effect=self.fake_capture):
            with self.assertRaises(ValueError) as e:
                inst.owner_and_mount('dev',maintenance=True)
            self.assertIn('Orca is running',str(e.exception))
            inst.owner_and_mount('dev',maintenance=False)   # must not raise

    def test_source_promotion_is_separate_from_maintenance_drain(self):
        src=(ROOT/'kit/lib/om_install.py').read_text()
        self.assertIn('owner_and_mount(a.role, maintenance=True)',src,'foundation is the one package transaction')
        release=(ROOT/'kit/lib/om_release.py').read_text()
        self.assertIn('owner_and_mount(role, maintenance=False)',release)
        self.assertEqual(release.count('om_machine_update.apply('),1,'one call site, the composed maintenance')
        body=release[release.index('def run_maintenance('):]
        self.assertLess(body.index('om_machine_update.apply('),body.index('\ndef '),'and it lives in run_maintenance')
        self.assertIn('om_machine_update.apply(KIT, role, resolved, scope)',body,'the selected parts reach it unchanged')

    def test_update_uses_full_arch_transaction(self):
        self.assertIn("['pacman', '-Syu', '--needed', *pacman_answers(), *resolved['packages']]",
                      (ROOT/'kit/lib/om_machine_update.py').read_text())

    def test_missing_packages_parses_pacman_T(self):
        # pacman -T exits 127 for unsatisfied deps, the same code capture() uses
        # for a missing command: only requested names may be reported as missing.
        with patch.object(inst,'capture',return_value=(127,'python-yaml\npython-pyotp\n')):
            self.assertEqual(inst.missing_packages('dev'),['python-yaml','python-pyotp'])
        with patch.object(inst,'capture',return_value=(0,'')):
            self.assertEqual(inst.missing_packages('dev'),[])
        # 2.24.0 review: an unanswered pacman read as "nothing missing", which foundation and
        # --missing then reported as complete. It proves nothing either way, so it is an error.
        for answer in ((127,"FileNotFoundError: [Errno 2] No such file or directory: 'pacman'"),
                       (127,'not-a-requested-package'),(1,'error: could not open database')):
            with patch.object(inst,'capture',return_value=answer),self.assertRaisesRegex(ValueError,'could not say'):
                inst.missing_packages('dev')

    def test_missing_packages_discovers_oxipng_on_dev_only(self):
        with patch.object(inst, 'capture', return_value=(127, 'oxipng\n')) as capture:
            self.assertEqual(inst.missing_packages('dev'), ['oxipng'])
        self.assertIn('oxipng', capture.call_args.args[0][2:])

class ShellConfigurationTests(unittest.TestCase):
    """Mocked. Installing oh-my-zsh by hand replaced ~/.zshrc, dropping the kit's
    profile line, and left five unapproved entries in $HOME."""

    def template(self):
        return (ROOT/'kit/templates/zshrc').read_text()

    def test_oh_my_zsh_is_an_approved_home_entry(self):
        self.assertIn('.oh-my-zsh',inst.ENTRIES)

    def test_the_retired_directors_hermes_home_is_withdrawn_and_never_touched(self):
        """#403: `.hermes` held only the Hermes Director's profile. It leaves the allowed home entries, an older
        merged configuration loses it, and the installer has no step that writes, checks or deletes the folder."""
        self.assertNotIn('.hermes', inst.ENTRIES)
        self.assertIn('.hermes', inst.RETIRED_HOME_ENTRIES)
        self.assertNotIn('.hermes', inst.PROFILES)
        self.assertFalse(hasattr(inst, 'configure_director_profile'))
        doc = {'repos': ['demo'], 'writable_profiles': inst.PROFILES}
        self.assertFalse(p.confined_can_write(pathlib.Path('/home/j3w1/.hermes/profiles/director/config.yaml'),
                                             doc, pathlib.Path('/home/j3w1')))

    def test_oh_my_zsh_is_never_agent_writable(self):
        """writable_profiles becomes ReadWritePaths verbatim, so an agent-writable
        oh-my-zsh is code a sandboxed agent can run in the owner's login shell."""
        self.assertNotIn('.oh-my-zsh',inst.PROFILES)
        paths=p.agent_paths({'repos':['demo'],'writable_profiles':inst.PROFILES},pathlib.Path('/home/j3w1'))
        self.assertFalse([x for x in paths if x.endswith('/.oh-my-zsh')])

    def test_standard_shell_and_secret_tool_config_are_expected_home_entries(self):
        """~/.zshenv (where the OS zshrc template says OM_THEME=off goes) and ~/.infisical (the Infisical CLI
        config OS's secrets workflow uses) are standard owner config, like .zshrc; host check must not flag them."""
        for name in ('.zshenv', '.infisical', '.zshrc', '.oh-my-zsh'):
            self.assertIn(name, inst.ENTRIES)
        self.assertNotIn('.hermes', inst.ENTRIES)

    def test_the_infisical_file_keyring_is_an_expected_home_entry(self):
        """~/infisical-keyring is where the Infisical CLI keeps its file keyring when no system keyring answers;
        j3w1 confirmed it as standard config (card oq-8ad0983cb62860808e8cb10b, 2026-11-14), so host check must not
        flag it."""
        self.assertIn('infisical-keyring', inst.ENTRIES)

    def test_legacy_dropins_need_staging_and_registry_changes_need_no_orca_policy(self):
        installed={'repos':['demo'],'writable_profiles':['.cache'],'home_entries':[]}
        prospective=dict(installed,writable_profiles=['.cache','evidence'])
        with tempfile.TemporaryDirectory() as d:
            drop=pathlib.Path(d)
            with patch.object(inst,'DROPINS',drop),patch.object(inst,'config',return_value=installed):
                self.assertFalse(inst.dropins_drifted())
                self.assertFalse(inst.dropins_drifted(prospective),'registry does not drive Orca authority')
                (drop/p.INVARIANT_FILE).write_text('[Service]\nNoNewPrivileges=yes\n')
                self.assertTrue(inst.dropins_drifted(),'old confinement must be staged away')
    def test_update_asks_about_the_config_it_is_about_to_write(self):
        src=(ROOT/'kit/lib/om_release.py').read_text()
        self.assertIn('prospective = inst.dev_config_document()',src)
        self.assertIn('dropins_drifted(prospective)',src)
        self.assertIn('policy_state(prospective)',src)

    def test_config_document_merges_rather_than_replaces(self):
        """An operator-added profile or repo must survive an update, and an old-shaped
        document keeps its original repositories. The expected entries are literal,
        and the installer reads its own copy, so changing its input cannot hide a loss."""
        for existing,repos,profiles in (
                ({'repos':['mine'],'writable_profiles':['.mine'],'home_entries':['.mine']},
                 ['mine'],['.mine']),
                ({'version':2,'owner':'j3w1','repos':['orchestrate'],
                  'writable_profiles':['.local/state/orchestrate'],'home_entries':['dev','worktrees']},
                 ['orchestrate'],['.local/state/orchestrate'])):
            with self.subTest(existing=existing), patch.object(inst,'CONFIG') as cfg, \
                    patch.object(inst,'config',return_value=copy.deepcopy(existing)):
                cfg.exists.return_value=True
                doc=inst.dev_config_document()
                for repo in repos:
                    self.assertIn(repo,doc['repos'])
                for profile in profiles:
                    self.assertIn(profile,doc['writable_profiles'])
                self.assertIn('evidence',doc['writable_profiles'])
                self.assertEqual(doc['repos'],repos)
                for profile in ('.config/pod','.local/state/pod','.local/share/pod'):
                    self.assertIn(profile,doc['writable_profiles'])

    def test_configure_preserves_explicit_repositories_without_adding_defaults(self):
        """#241: registry changes stay in their lane, preserving existing entries and order."""
        with patch.object(inst, 'CONFIG') as cfg, patch.object(inst, 'config') as config:
            cfg.exists.return_value = False
            doc = inst.dev_config_document()
            config.assert_not_called()
        self.assertEqual(doc['repos'], [])

        existing = ['example-lib', 'pod', 'theme', 'mine']
        for repos, expected in ((existing, existing),
                                (existing + ['extra'], existing + ['extra']),
                                (existing + ['extra', 'extra'], existing + ['extra'])):
            with self.subTest(repos=repos), patch.object(inst, 'CONFIG') as cfg, \
                    patch.object(inst, 'config', return_value=copy.deepcopy({'repos': repos})):
                cfg.exists.return_value = True
                doc = inst.dev_config_document()
            self.assertEqual(doc['repos'], expected)
            self.assertEqual(doc['repos'].count('theme'), expected.count('theme'))

    def test_install_preserves_existing_repository_list_byte_for_byte(self):
        class RegistryWritten(Exception):
            pass

        with tempfile.TemporaryDirectory() as directory:
            home = pathlib.Path(directory)
            registry = home / 'config.json'
            registry.write_text(json.dumps({'repos': ['tools-z', 'pod', 'demo.A', 'tools-a'],
                                            'writable_profiles': []}, indent=2) + '\n')

            def repo_bytes():
                content = registry.read_bytes()
                start = content.index(b'[', content.index(b'"repos": '))
                return content[start:content.index(b']', start) + 1]

            before = repo_bytes()
            with (patch.object(c, 'CONFIG', registry), patch.object(inst, 'CONFIG', registry),
                  patch.object(inst, 'HOME', home),
                  patch.object(inst, 'prepare_owner_dirs', side_effect=RegistryWritten)):
                with self.assertRaises(RegistryWritten):
                    inst.dev_configure()
            self.assertEqual(json.loads(registry.read_bytes())['version'], 2)
            self.assertEqual(repo_bytes(), before)

    def test_configure_retires_theme_wiki_from_registry_and_clone_plan(self):
        import om_project_create as projects

        class RegistryWritten(Exception):
            pass

        with tempfile.TemporaryDirectory() as directory:
            home = pathlib.Path(directory)
            (home / 'dev').mkdir()
            registry = home / 'config.json'
            registry.write_text(json.dumps({'repos': ['mine', 'theme.wiki', 'theme'],
                                            'writable_profiles': []}))
            with (patch.object(c, 'CONFIG', registry), patch.object(inst, 'CONFIG', registry),
                  patch.object(c, 'HOME', home),
                  patch.object(inst, 'prepare_owner_dirs', side_effect=RegistryWritten),
                  patch.object(projects, 'preflight', return_value=[]),
                  contextlib.redirect_stdout(io.StringIO()) as output):
                with self.assertRaises(RegistryWritten):
                    inst.dev_configure()
                repos = c.config()['repos']
                self.assertEqual(repos[:2], ['mine', 'theme'])
                self.assertNotIn('theme.wiki', repos)
                self.assertEqual(projects.clone_all(False, as_json=True), 0)
            planned = [(row['project'], row['status']) for row in json.loads(output.getvalue())['projects']]
            self.assertEqual(planned, [(repo, projects.PLANNED) for repo in repos])

    def test_dev_configure_writes_the_generated_profile(self):
        """Capture the installed bytes before later host configuration can run."""
        class ProfileWritten(Exception):
            pass

        writes={}
        profile='/etc/profile.d/om.sh'
        def capture(path,text):
            writes[str(path)]=text.encode('utf-8')
            if str(path)==profile:
                raise ProfileWritten

        with tempfile.TemporaryDirectory() as directory:
            home=pathlib.Path(directory)
            codex=home/'.local/state/codex/config.toml'
            codex.parent.mkdir(parents=True)
            codex.write_text('check_for_update_on_startup = false\n')
            env={'PATH':'/synthetic/bin','HISTFILE':str(home/'bash_history'),
                 'OM_PROFILE_FIXTURE':'synthetic café'}
            config={'repos':['demo'],'writable_profiles':[],'home_entries':[]}
            with patch.object(inst,'HOME',home), patch.object(inst,'dev_config_document',return_value=config), \
                    patch.object(inst,'atomic'), patch.object(inst,'prepare_owner_dirs'), \
                    patch.object(inst,'append_owner'), patch.object(inst,'configure_shell',
                        side_effect=AssertionError('profile capture must precede shell configuration')), \
                    patch.object(inst,'env_values',return_value=env), \
                    patch.object(inst,'managed_write',side_effect=capture):
                expected=inst.profile_text(env).encode('utf-8')
                with self.assertRaises(ProfileWritten):
                    inst.dev_configure()
            self.assertEqual(writes[profile],expected)

    def test_theme_installer_state_is_registered_for_orca_and_workers(self):
        home=pathlib.Path('/home/j3w1')
        existing={'repos':['demo'],'writable_profiles':['.mine'],'home_entries':[]}
        with patch.object(inst,'CONFIG') as cfg,patch.object(inst,'config',return_value=existing):
            cfg.exists.return_value=True
            doc=inst.dev_config_document()
        state='.local/state/j3w1-theme'
        self.assertIn(state,inst.PROFILES)
        self.assertIn(state,doc['writable_profiles'])
        self.assertIn('.mine',doc['writable_profiles'])
        self.assertIn('ReadWritePaths=/home/j3w1/'+state+'\n',
                      '\n'.join('ReadWritePaths='+v for v in p.agent_paths(doc,home))+'\n')
        self.assertIn(str(home/state),p.agent_paths(doc,home,'demo'))
        self.assertTrue(p.confined_can_write(home/state/'pins.json',doc,home))

    def test_configure_does_not_restore_retired_metadata_registration(self):
        """A deliberate unregister must survive the next configure/update."""
        existing={'repos':['demo-app'],'writable_profiles':[], 'home_entries':[]}
        with patch.object(inst,'CONFIG') as cfg,patch.object(inst,'config',return_value=existing):
            cfg.exists.return_value=True
            doc=inst.dev_config_document()
        self.assertEqual(doc['repos'].count('demo-app'),1)
        self.assertNotIn('om-metadata',doc['repos'])
        self.assertNotIn('om-metadata-reconciler',doc['repos'])
        rendered='\n'.join('ReadWritePaths='+v for v in p.agent_paths(doc,pathlib.Path('/home/j3w1')))+'\n'
        self.assertNotIn('/om-metadata-reconciler',rendered)
        self.assertIn('ReadWritePaths=/home/j3w1/dev/demo-app\n',rendered)

    def test_fresh_configure_omits_retired_metadata_repos(self):
        with patch.object(inst,'CONFIG') as cfg:
            cfg.exists.return_value=False
            doc=inst.dev_config_document()
        self.assertNotIn('demo-app',doc['repos'])
        self.assertNotIn('om-metadata',doc['repos'])
        self.assertNotIn('om-metadata-reconciler',doc['repos'])

    def test_configure_preserves_legacy_registration_until_explicit_unregister(self):
        """Changing rebuild defaults must not silently revoke an existing root."""
        existing={'repos':['om-metadata-reconciler','om-metadata','demo-app'],
                  'writable_profiles':[], 'home_entries':[]}
        with patch.object(inst,'CONFIG') as cfg,patch.object(inst,'config',return_value=existing):
            cfg.exists.return_value=True
            doc=inst.dev_config_document()
        self.assertIn('om-metadata-reconciler',doc['repos'])
        self.assertEqual(doc['repos'].count('om-metadata'),1)
        self.assertEqual(doc['repos'].count('demo-app'),1)
        rendered='\n'.join('ReadWritePaths='+v for v in p.agent_paths(doc,pathlib.Path('/home/j3w1')))+'\n'
        for repo in ('om-metadata-reconciler','om-metadata','demo-app'):
            self.assertIn('ReadWritePaths=/home/j3w1/dev/'+repo+'\n',rendered)

    def test_deferred_restart_hint_names_the_current_command(self):
        src=(ROOT/'kit/lib/om_release.py').read_text()
        self.assertIn('sudo omctl host orca activate apply',src)
        self.assertNotIn('sudo om-orca',src)
        self.assertNotIn('sudo om-orca',(ROOT/'kit/lib/om_install.py').read_text())

    def test_evidence_is_agent_writable_by_default(self):
        """Agents record their own findings, so ~/evidence is a default writable
        profile. It reaches both sandboxes: the standalone worker's ReadWritePaths
        and, through the same agent_paths(), the orca-serve workspace drop-in that
        governs Orca's native children."""
        home=pathlib.Path('/home/j3w1')
        cfg={'repos':['demo'],'writable_profiles':inst.PROFILES}
        self.assertIn('evidence',inst.PROFILES)
        self.assertIn(str(home/'evidence'),p.agent_paths(cfg,home,'demo'))
        self.assertIn(str(home/'evidence'),p.agent_paths(cfg,home))
        self.assertIn(str(home/'evidence'),'\n'.join('ReadWritePaths='+v for v in p.agent_paths(cfg,home))+'\n')
        self.assertTrue(p.confined_can_write(home/'evidence/demo/run.log',cfg,home))

    def test_evidence_remains_an_approved_home_entry(self):
        """Writable and expected are separate facts; workspace-doctor fails closed on
        an unknown top-level entry regardless of the write policy."""
        self.assertIn('evidence',inst.ENTRIES)

    def test_evidence_being_writable_confers_no_authority(self):
        """~/.local/state/om/reports was agent-writable and once held the
        boundary acceptance record, so a sandbox could author its own certificate.
        The record moved to root-owned /var/lib/om. Making another directory
        writable must not walk that back: nothing under ~/evidence may be read as
        proof of anything."""
        import om_agent as agent
        self.assertTrue(str(agent.ACCEPTANCE).startswith('/var/lib/om/'))
        home=pathlib.Path('/home/j3w1')
        cfg={'repos':['demo'],'writable_profiles':inst.PROFILES}
        self.assertFalse(p.confined_can_write(agent.ACCEPTANCE,cfg,home),
                         'the acceptance record must stay outside every writable profile')

    def test_devbox_env_is_sourced_before_oh_my_zsh(self):
        """The shell profile assigns PATH, so loading it afterwards discards plugin additions."""
        t=self.template()
        self.assertLess(t.index('/etc/profile.d/om.sh'),t.index('oh-my-zsh.sh'))

    def test_local_override_is_sourced_last(self):
        t=self.template()
        source=[l for l in t.splitlines() if 'zshrc.local' in l and l.strip().startswith('[')]
        self.assertTrue(source,'the local override must actually be sourced')
        self.assertGreater(t.rindex(source[-1]),t.index('source "$ZSH/oh-my-zsh.sh"'))

    def test_completion_dump_leaves_home(self):
        """Its default name embeds the zsh version, so a $HOME file would fail
        workspace-doctor again under a new name on every zsh upgrade."""
        t=self.template()
        self.assertIn('ZSH_COMPDUMP',t);self.assertIn('XDG_CACHE_HOME',t)

    def test_oh_my_zsh_self_update_is_disabled(self):
        self.assertIn("zstyle ':omz:update' mode disabled",self.template())

    def test_zshrc_is_not_also_appended_to(self):
        """The template emits the profile line itself; appending would duplicate it."""
        src=(ROOT/'kit/lib/om_install.py').read_text()
        self.assertIn("for f in ('.bashrc','.profile','.bash_profile','.zprofile')",src)

    # The profile below is sourced from om_install itself rather than rebuilt here: a
    # second copy of the generator drifts from the first, and this suite exists to catch
    # what the generator actually emits.
    def source_profile(self,shell,inherited=None):
        """Source the real generated profile under `set -u` and report $HISTFILE."""
        import subprocess,tempfile,sys as _s
        _s.path.insert(0,str(ROOT/'kit/lib'))
        from om_core import env_values
        import om_install
        flag='set -Eeuo pipefail' if shell=='bash' else 'set -u'
        env=dict(os.environ);env.pop('HISTFILE',None)
        if inherited is not None:env['HISTFILE']=inherited
        with tempfile.TemporaryDirectory() as d:
            f=pathlib.Path(d)/'omctl.sh';f.write_text(om_install.profile_text(env_values()))
            r=subprocess.run([shell,'-c',flag+'; . '+str(f)+'; echo "${HISTFILE:-UNSET}"'],
                             capture_output=True,text=True,env=env)
        self.assertEqual(r.returncode,0,shell+' failed: '+r.stderr)
        self.assertEqual(r.stderr,'',shell+' wrote to stderr: '+r.stderr)
        return r.stdout.strip()

    def hist(self,shell):
        import sys as _s;_s.path.insert(0,str(ROOT/'kit/lib'))
        from om_core import env_values,HOME as H
        return str(H/'.local/state/om/zsh_history') if shell=='zsh' else env_values()['HISTFILE']

    def shells(self):
        return [s for s in ('bash','zsh') if shutil.which(s)]

    def test_generated_profile_actually_sources_under_set_u(self):
        """Assert the behaviour, not just the spelling: source the real profile text in
        bash -Eeuo pipefail and zsh -u."""
        for shell in self.shells():
            with self.subTest(shell=shell):
                self.assertEqual(self.source_profile(shell),self.hist(shell))

    def test_an_absent_histfile_still_gets_the_om_default(self):
        for shell in self.shells():
            with self.subTest(shell=shell):
                self.assertEqual(self.source_profile(shell,inherited=None),self.hist(shell))

    def test_neither_shell_inherits_the_other_shell_history_file(self):
        """zsh and bash write incompatible formats, so the other shell's CE default is
        the one inherited value that must still be replaced."""
        for shell in self.shells():
            other='bash' if shell=='zsh' else 'zsh'
            with self.subTest(shell=shell):
                self.assertEqual(self.source_profile(shell,inherited=self.hist(other)),self.hist(shell))

    def test_a_history_file_the_host_chose_for_this_terminal_is_kept(self):
        """Orca exports HISTFILE per pty under ~/.config/orca, a directory its hardened
        unit can write. Overwriting it pointed zsh at a path ProtectHome keeps read-only,
        so every Orca terminal opened with `locking failed ...: read-only file system`."""
        host='/home/j3w1/.config/orca/terminal-history/deadbeef/zsh_history'
        for shell in self.shells():
            with self.subTest(shell=shell):
                self.assertEqual(self.source_profile(shell,inherited=host),host)

    def test_the_profile_leaves_no_helper_variables_behind(self):
        import subprocess,tempfile,sys as _s
        _s.path.insert(0,str(ROOT/'kit/lib'))
        from om_core import env_values
        import om_install
        with tempfile.TemporaryDirectory() as d:
            f=pathlib.Path(d)/'omctl.sh';f.write_text(om_install.profile_text(env_values()))
            for shell in self.shells():
                r=subprocess.run([shell,'-c','set -u; . '+str(f)+'; echo "${om_histfile:-gone}${om_other_histfile:-gone}"'],
                                 capture_output=True,text=True)
                self.assertEqual(r.stdout.strip(),'gonegone',shell+' leaked a helper variable')

    def test_login_shell_change_is_idempotent(self):
        with patch.object(inst,'capture',return_value=(0,'j3w1:x:1000:1000::/home/j3w1:/usr/bin/zsh')), \
             patch.object(inst,'run') as r,patch.object(inst.pathlib.Path,'exists',return_value=True), \
             patch.object(inst,'managed_write'),contextlib.redirect_stdout(io.StringIO()):
            inst.ensure_login_shell()
        r.assert_not_called()

    def test_login_shell_is_set_when_it_differs(self):
        with patch.object(inst,'capture',return_value=(0,'j3w1:x:1000:1000::/home/j3w1:/usr/bin/bash')), \
             patch.object(inst,'run') as r,patch.object(inst.pathlib.Path,'exists',return_value=True), \
             patch.object(inst,'managed_write'),contextlib.redirect_stdout(io.StringIO()):
            inst.ensure_login_shell()
        r.assert_called_once_with(['chsh','-s','/usr/bin/zsh','j3w1'])


class ShellThemeTests(unittest.TestCase):
    """j3w1/theme as the colour scheme of every shell on dev, and agnoster on dev.

    The palette is generated from the vendored tokens and emitted only to an interactive
    shell on a terminal; the prompt names ANSI slots, so its contrast is judged against
    the palette the snippet sets. The emission tests run the snippet in a real bash on a
    pseudo-terminal, so they check the bytes a terminal would receive.
    """

    SNIPPET = ROOT / 'kit/templates/om-theme.sh'
    NAMES = ('black', 'red', 'green', 'yellow', 'blue', 'magenta', 'cyan', 'white')

    def palette(self):
        return support.tool('gen-theme').terminal_roles()

    def test_the_snippet_is_generated_from_the_default_profile_terminal_roles(self):
        gen = support.tool('gen-theme')
        lock = json.loads((ROOT / 'theme.lock.json').read_text())
        self.assertEqual(self.SNIPPET.read_text(), gen.render_sh(gen.terminal_roles(), lock))
        t = self.palette()
        self.assertEqual((t['bg'], t['fg'], t['ansi-4']), ('#000000', '#ffa2a7', '#82b4ff'),
                         'the default profile, not the extended or heritage one')
        self.assertEqual(t['ansi-6'], '#78d4d4')
        text = self.SNIPPET.read_text()
        for n in range(16):
            self.assertIn('\\033]4;%d;%s\\007' % (n, t['ansi-%d' % n]), text)
            self.assertIn('\\033]P%x%s' % (n, t['ansi-%d' % n][1:]), text)

    def emitted(self, env=None, twice=False, interactive=True, tty=True):
        """The bytes a terminal receives when bash sources the snippet."""
        import pty
        env = dict({'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': '/nonexistent',
                    'TERM': 'xterm-256color'}, **(env or {}))
        body = '. ' + str(self.SNIPPET) + ('; . ' + str(self.SNIPPET) if twice else '')
        argv = ['bash', '--norc', '--noprofile'] + (['-i'] if interactive else []) + ['-c', body]
        if not tty:
            return subprocess.run(argv, env=env, capture_output=True, timeout=20).stdout
        leader, follower = pty.openpty()
        try:
            proc = subprocess.Popen(argv, env=env, stdin=follower, stdout=follower, stderr=subprocess.DEVNULL)
            os.close(follower); follower = None
            out = b''
            while True:
                try:
                    chunk = os.read(leader, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                out += chunk
            proc.wait(timeout=20)
            return out
        finally:
            os.close(leader)
            if follower is not None:
                os.close(follower)

    def test_an_interactive_terminal_gets_the_palette_once(self):
        t = self.palette()
        out = self.emitted()
        self.assertIn(('\x1b]4;4;%s\x07' % t['ansi-4']).encode(), out)
        self.assertIn(('\x1b]11;%s\x07' % t['bg']).encode(), out)
        self.assertEqual(self.emitted(twice=True).count(b'\x1b]4;0;'), 1,
                         'a login zsh runs it through /etc/profile and again from ~/.zshrc')

    def test_the_linux_console_gets_its_own_palette_sequence(self):
        out = self.emitted({'TERM': 'linux'})
        self.assertIn(b'\x1b]P0000000', out)
        self.assertNotIn(b'\x1b]4;', out)

    def test_nothing_is_emitted_outside_an_interactive_terminal_or_when_declined(self):
        self.assertEqual(self.emitted(interactive=False), b'', 'scripts and units never see it')
        self.assertEqual(self.emitted(tty=False), b'', 'nor a pipe')
        for env in ({'TERM': 'dumb'}, {'NO_COLOR': '1'}, {'OM_THEME': 'off'}, {'TMUX': '/tmp/t,1,0'},
                    {'STY': '1.pts'}):
            with self.subTest(env):
                self.assertNotIn(b'\x1b]', self.emitted(env))

    @staticmethod
    def contrast(a, b):
        def lum(hexcolour):
            def lin(c):
                c /= 255
                return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
            r, g, b_ = (int(hexcolour[i:i + 2], 16) for i in (1, 3, 5))
            return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b_)
        hi, lo = sorted((lum(a), lum(b)), reverse=True)
        return (hi + 0.05) / (lo + 0.05)

    def test_every_agnoster_segment_is_readable_in_the_palette(self):
        """Agnoster's defaults at the pinned Oh My Zsh commit, overridden by the zshrc.
        Its own black-on-blue directory would be about 2:1 on the j3w1 palette."""
        import re
        set_ = dict(re.findall(r'''^(AGNOSTER_[A-Z_]+)=['"]?(#[0-9a-fA-F]{6}|\w+)['"]?$''',
                               ShellConfigurationTests.template(self), re.M))
        pairs = {  # segment: ((fg variable, agnoster default), (bg variable, agnoster default))
            'context': (('AGNOSTER_CONTEXT_FG', 'default'), ('AGNOSTER_CONTEXT_BG', 'black')),
            'dir': (('AGNOSTER_DIR_FG', '#ffa2a7'), ('AGNOSTER_DIR_BG', '#000000')),
            'git clean': (('AGNOSTER_GIT_CLEAN_FG', 'black'), ('AGNOSTER_GIT_CLEAN_BG', 'green')),
            'git dirty': (('AGNOSTER_GIT_DIRTY_FG', 'black'), ('AGNOSTER_GIT_DIRTY_BG', 'magenta')),
            'venv': (('AGNOSTER_VENV_FG', '#ffa2a7'), ('AGNOSTER_VENV_BG', '#000000')),
            'status': (('AGNOSTER_STATUS_FG', 'default'), ('AGNOSTER_STATUS_BG', 'black')),
            'status error': (('AGNOSTER_STATUS_RETVAL_FG', 'red'), ('AGNOSTER_STATUS_BG', 'black')),
            'status root': (('AGNOSTER_STATUS_ROOT_FG', 'yellow'), ('AGNOSTER_STATUS_BG', 'black')),
            'status jobs': (('AGNOSTER_STATUS_JOB_FG', 'cyan'), ('AGNOSTER_STATUS_BG', 'black')),
        }
        t = self.palette()
        colour = lambda name: name if name.startswith('#') else t['fg'] if name == 'default' else t['ansi-%d' % self.NAMES.index(name)]
        chosen = {}
        for segment, ((fg_var, fg), (bg_var, bg)) in pairs.items():
            fg, bg = set_.get(fg_var, fg), set_.get(bg_var, bg)
            chosen[segment] = (fg, bg)
            with self.subTest(segment, fg=fg, bg=bg):
                self.assertGreaterEqual(self.contrast(colour(fg), colour(bg)), 4.5)
        self.assertNotEqual(chosen['git clean'][1], chosen['git dirty'][1])

    def test_agnoster_prompt_hex_matches_vendored_terminal_tokens(self):
        import re
        css=(ROOT/'vendor/j3w1-theme/exports/tokens.css').read_text().split(':root',1)[1].split('}',1)[0]
        tokens=dict(re.findall(r'--color-terminal-(prompt-bg|prompt-text):\s*(#[0-9a-fA-F]{6});',css))
        self.assertEqual(set(tokens),{'prompt-bg','prompt-text'})
        set_=dict(re.findall(r'''^(AGNOSTER_[A-Z_]+)=['"]?(#[0-9a-fA-F]{6}|\w+)['"]?$''',
                                 ShellConfigurationTests.template(self),re.M))
        for segment in ('DIR','VENV'):
            self.assertEqual(set_.get('AGNOSTER_'+segment+'_BG'),tokens['prompt-bg'])
            self.assertEqual(set_.get('AGNOSTER_'+segment+'_FG'),tokens['prompt-text'])

    def test_the_zshrc_sources_the_palette_then_picks_agnoster_except_on_the_console(self):
        text = ShellConfigurationTests.template(self)
        order = [text.index('. /etc/profile.d/om.sh'), text.index('. /etc/profile.d/om-theme.sh'),
                 text.index('ZSH_THEME="agnoster"'), text.index('source "$ZSH/oh-my-zsh.sh"')]
        self.assertEqual(order, sorted(order))
        self.assertRegex(text, r'if \[\[ \$TERM == linux \]\]; then\n  ZSH_THEME="robbyrussell"\nelse\n  ZSH_THEME="agnoster"')

    def test_agnoster_hides_user_at_host_for_the_owner_only(self):
        """agnoster-zsh-theme#39: the segment showed j3w1@forge on every line, and
        agnoster's own rule keeps it over SSH whatever DEFAULT_USER says. The override must
        follow oh-my-zsh, which defines the function, and still name any other user."""
        import re, shutil
        text = ShellConfigurationTests.template(self)
        self.assertIn('DEFAULT_USER=j3w1', text)
        self.assertLess(text.index('source "$ZSH/oh-my-zsh.sh"'), text.index('prompt_context() {'))
        body = re.search(r'^prompt_context\(\) \{\n.*?^\}', text, re.S | re.M).group(0)
        self.assertNotIn('SSH_CLIENT', body)
        if not shutil.which('zsh'):
            self.skipTest('zsh is not installed here')
        probe = ('prompt_segment() { print -r -- "SEGMENT $3"; }\n' + body + '\n'
                 'DEFAULT_USER=$USERNAME; prompt_context; print -r -- owner-done\n'
                 'DEFAULT_USER=somebody-else; prompt_context\n')
        out = subprocess.run(['zsh', '-f', '-c', probe], capture_output=True, text=True, timeout=20).stdout
        owner, other = out.split('owner-done\n')
        self.assertEqual(owner, '', 'nothing for the owner, local or over SSH')
        self.assertIn('SEGMENT', other); self.assertIn('%n@%m', other)

    def test_dev_installs_the_palette_through_the_drift_ledger(self):
        written = []
        with patch.object(inst, 'managed_write', side_effect=lambda path, text, *a: written.append((path, text))), \
             patch.object(inst, 'DEST', ROOT / 'kit'):
            inst.configure_theme()
        self.assertEqual(written, [(inst.THEME_PROFILE, self.SNIPPET.read_text())])
        import om_manage, om_release
        called = []
        with tempfile.TemporaryDirectory() as d:
            state = pathlib.Path(d) / 'install-files.json'
            with patch.object(inst, 'configure_editor'), patch.object(inst, 'write_sudoers'), \
                 patch.object(inst, 'dev_configure'), \
                 patch.object(om_manage, 'STATE', state), \
                 patch.object(inst, 'configure_theme', side_effect=lambda: called.append('dev')):
                om_release.reconcile_config('dev')
        self.assertEqual(called, ['dev'])
        self.assertEqual(om_release.generated_documents('dev')[inst.THEME_PROFILE], self.SNIPPET.read_text())


class ApplySysctlTests(unittest.TestCase):
    """2.27.0: the verdict is what the kernel reads for CE's keys, not sysctl's exit status. In a
    booted container most of /proc/sys is read-only while CE's values already hold."""

    def proc(self, t, values):
        root = pathlib.Path(t)
        for key, value in values.items():
            path = root / key.replace('.', '/')
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(value + '\n')
        return root

    def test_om_keys_holding_their_values_pass_even_when_other_keys_are_refused(self):
        text = inst.STATIC_DOCUMENTS[inst.SYSCTL]
        with tempfile.TemporaryDirectory() as t:
            proc = self.proc(t, inst.sysctl_values(text))
            out = io.StringIO()
            with patch.object(inst, 'capture', return_value=(255, 'sysctl: setting key "kernel.foo": Read-only file system')), \
                 contextlib.redirect_stdout(out):
                inst.apply_sysctl(text, proc)
        self.assertIn('kernel.foo', out.getvalue(), 'the refusal is reported, not hidden')

    def test_a_om_key_that_did_not_take_effect_fails(self):
        text = 'net.ipv4.ip_forward=0\nnet.ipv6.conf.all.forwarding=0\n'
        with tempfile.TemporaryDirectory() as t:
            proc = self.proc(t, {'net.ipv4.ip_forward': '1', 'net.ipv6.conf.all.forwarding': '0'})
            with patch.object(inst, 'capture', return_value=(0, '')), self.assertRaisesRegex(ValueError, 'ip_forward=1'):
                inst.apply_sysctl(text, proc)
            (proc / 'net/ipv4/ip_forward').unlink()
            with patch.object(inst, 'capture', return_value=(0, '')), self.assertRaisesRegex(ValueError, 'FileNotFoundError'):
                inst.apply_sysctl(text, proc)

    def test_values_are_parsed_like_sysctl_d(self):
        self.assertEqual(inst.sysctl_values('# c\n; c\n-net.a.b = 1\nkernel.x=4 5\n\n'), {'net.a.b': '1', 'kernel.x': '4 5'})


class BaseRoleTests(unittest.TestCase):
    def test_dev_keeps_its_own_system_files(self):
        self.assertEqual(inst.system_documents('dev')[inst.SYSCTL], inst.STATIC_DOCUMENTS[inst.SYSCTL])
        self.assertIn('inotify', inst.system_documents('dev')[inst.SYSCTL])

    def test_every_role_reconciles_and_renders_its_own_documents(self):
        import om_manage, om_release
        with tempfile.TemporaryDirectory() as d:
            state = pathlib.Path(d) / 'install-files.json'
            called = []
            with patch.object(inst, 'configure_editor'), patch.object(inst, 'write_sudoers'), \
                 patch.object(inst, 'configure_theme'), patch.object(om_manage, 'STATE', state), \
                 patch.object(inst, 'dev_configure', side_effect=lambda: called.append('dev_configure')):
                om_release.reconcile_config('dev')
            self.assertEqual(called, ['dev_configure'])
        docs = om_release.generated_documents('dev')
        self.assertEqual(docs[inst.JOURNALD], inst.STATIC_DOCUMENTS[inst.JOURNALD])

    def test_foundation_accepts_only_the_dev_role(self):
        text = (ROOT / 'kit/lib/om_install.py').read_text()
        self.assertIn("ap.add_argument('role',choices=('dev',))", text)


class StorageContractTests(unittest.TestCase):
    """Where agents put what a task leaves behind, outside the repository.

    ~/evidence and ~/archive are shared and writable to every agent, at the owner's request:
    a Codex session export to ~/archive/pod failed with a read-only file system because
    archive was only an approved home entry. ~/.local/state/om/tasks was the agents'
    output folder until 2.20.0. Removing it from PROFILES alone would not retire it, because
    the config merge carries every installed entry forward."""
    home=pathlib.Path('/home/j3w1')
    retired='.local/state/om/tasks'

    def document(self,profiles):
        existing={'repos':['demo'],'writable_profiles':profiles,'home_entries':[]}
        with patch.object(inst,'CONFIG') as cfg,patch.object(inst,'config',return_value=existing):
            cfg.exists.return_value=True
            return inst.dev_config_document()

    def test_evidence_and_archive_are_writable_to_orca_and_workers(self):
        self.assertIn('evidence',inst.PROFILES)
        self.assertIn('archive',inst.PROFILES)
        doc=self.document([])
        rendered='\n'.join('ReadWritePaths='+v for v in p.agent_paths(doc,self.home))+'\n'
        self.assertIn('ReadWritePaths=/home/j3w1/evidence\n',rendered)
        self.assertIn('ReadWritePaths=/home/j3w1/archive\n',rendered)
        self.assertTrue(p.confined_can_write('/home/j3w1/archive/pod/codex-session-01a0d54e.md',doc,self.home))
        worker=' '.join(c.sandbox_props(doc,'demo'))
        self.assertIn('/home/j3w1/archive',worker)
        self.assertIn('/home/j3w1/evidence',worker)

    def test_the_grant_stops_at_archive(self):
        doc=self.document([])
        self.assertNotIn('reference',inst.PROFILES)
        self.assertFalse(p.confined_can_write('/home/j3w1/reference/notes.md',doc,self.home))
        self.assertFalse(p.confined_can_write('/home/j3w1/archive-copy',doc,self.home))
        self.assertFalse(p.confined_can_write('/home/j3w1/new-folder',doc,self.home))

    def test_the_owner_gets_every_state_folder_its_processes_write_on_a_fresh_install(self):
        """4.3.0 e2e acceptance: on a fresh install ~/.local/state/om is root's, so an owner-run process
        could not create its records there. The installer gives the owner each such folder (0700), takes back
        one left behind, and refuses a link there. (Re-seated from the removed cleanup engine's folder.)"""
        home = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home)
        folder = home / '.local/state/om/reports'
        folder.mkdir(parents=True, mode=0o755)          # left behind by an earlier, root-run attempt
        config = {'writable_profiles': [], 'repos': []}
        with patch.object(inst, 'HOME', home), patch.object(c, 'uidgid', return_value=(4242, 4242)), \
                patch.object(os, 'chown') as chown:          # one os module: om_core's and om_install's
            inst.prepare_owner_dirs(config)
            self.assertIn((folder, 4242, 4242), [call.args for call in chown.call_args_list])
            self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
            shutil.rmtree(folder)
            folder.symlink_to(home)
            with self.assertRaisesRegex(ValueError, 'symlink'):
                inst.prepare_owner_dirs(config)
        self.assertFalse((home / '.local/state/om/cleanup').exists())   # the removed engine's folder

    def test_task_state_is_no_longer_a_default_profile(self):
        self.assertNotIn(self.retired,inst.PROFILES)
        self.assertEqual(inst.RETIRED_PROFILE,self.retired)

    def test_an_installed_task_state_grant_is_retired_by_the_update(self):
        doc=self.document(['.mine',self.retired,'.cache','.theirs'])
        self.assertNotIn(self.retired,doc['writable_profiles'])
        self.assertEqual([x for x in doc['writable_profiles'] if x in ('.mine','.cache','.theirs')],
                         ['.mine','.cache','.theirs'],'operator entries survive, in their order')
        rendered='\n'.join('ReadWritePaths='+v for v in p.agent_paths(doc,self.home))+'\n'
        self.assertNotIn('om/tasks',rendered)
        self.assertFalse(p.confined_can_write('/home/j3w1/.local/state/om/tasks/demo/x',doc,self.home))

    def test_only_the_exact_retired_entry_is_dropped(self):
        """A narrower or neighbouring folder an operator granted is theirs to keep."""
        kept=[self.retired+'/demo','.local/state/om/reports']
        doc=self.document(kept)
        for entry in kept:self.assertIn(entry,doc['writable_profiles'])


class LauncherOwnershipTests(unittest.TestCase):
    """2.24.0: what the owner runs is not writable by sandboxed workers. The owner PATH began with
    ~/.local/share/pnpm, and ~/.local/bin/claude and junie ran code from folders workers could write."""
    home = pathlib.Path('/home/j3w1')

    def writable(self, path, profiles):
        return any(path == self.home / prof or self.home / prof in path.parents for prof in profiles)

    def test_nothing_on_the_owner_path_is_worker_writable(self):
        with patch.object(c, 'HOME', self.home):
            path = c.env_values()['PATH'].split(':')
        self.assertNotIn(str(self.home / '.local/share/pnpm'), path)
        self.assertNotIn(str(self.home / '.local/share/pnpm/bin'), path)
        for entry in path:
            with self.subTest(entry):
                self.assertFalse(self.writable(pathlib.Path(entry), inst.PROFILES), entry + ' is worker-writable')

    def test_no_launcher_om_installs_runs_code_workers_can_write(self):
        import om_toolchain as tc
        homes = {'claude': self.home / '.local/share/claude/versions', 'junie': self.home / '.local/share/junie/versions',
                 'npm tools': self.home / '.npm-global/ce-tools', 'launchers': self.home / '.local/bin'}
        for name, where in homes.items():
            with self.subTest(name):
                self.assertFalse(self.writable(where, inst.PROFILES), name)
        for tool, launcher in tc.LAUNCHERS.items():
            self.assertFalse(self.writable(pathlib.Path(str(launcher).replace(str(tc.HOME), str(self.home))), inst.PROFILES), tool)

    def test_an_installed_grant_on_the_tool_folders_is_retired(self):
        existing = {'repos': ['demo'], 'home_entries': [],
                    'writable_profiles': ['.mine', '.local/share/claude', '.local/share/junie', '.local/share/pnpm']}
        with patch.object(inst, 'CONFIG') as cfg, patch.object(inst, 'config', return_value=existing):
            cfg.exists.return_value = True
            doc = inst.dev_config_document()
        self.assertNotIn('.local/share/claude', doc['writable_profiles'])
        self.assertNotIn('.local/share/junie', doc['writable_profiles'])
        self.assertIn('.mine', doc['writable_profiles'], 'operator grants survive')
        self.assertIn('.local/share/pnpm', doc['writable_profiles'], 'the pnpm cache stays writable, only off PATH')
        self.assertFalse(p.confined_can_write('/home/j3w1/.local/share/claude/versions/9.9.9', doc, self.home))

    def test_the_self_updaters_that_would_need_those_folders_are_off(self):
        env = c.env_values()
        self.assertEqual((env['DISABLE_AUTOUPDATER'], env['JUNIE_SKIP_UPDATE_CHECK']), ('1', '1'))
        # agy's documented switch (antigravity.google/docs/cli/troubleshooting): its updater rewrote
        # ~/.local/share/agy/versions/1.5.18/agy with 1.5.19 in place, which `update pins` then refused.
        self.assertEqual(env['AGY_CLI_DISABLE_AUTO_UPDATE'], 'true')
        self.assertIn('export AGY_CLI_DISABLE_AUTO_UPDATE="true"', inst.profile_text(env))


class AgentPolicyReferenceTests(unittest.TestCase):
    """Mocked. Owner and tool instruction files are owner content: whatever they say is
    preserved, and the one reference line is appended when it is missing."""

    def references(self,home):
        with patch.object(inst,'HOME',home),patch.object(inst,'uidgid',return_value=(1000,1000)), \
             patch.object(inst.os,'chown'),patch.object(inst.os,'fchown'):
            return inst.agent_policy_references(home)

    def test_every_target_gets_the_reference_and_a_rerun_changes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            home=pathlib.Path(d)
            for rel in inst.AGENT_POLICY_TARGETS:(home/rel).parent.mkdir(parents=True,exist_ok=True)
            changed=self.references(home)
            self.assertEqual(sorted(changed),sorted(home/rel for rel in inst.AGENT_POLICY_TARGETS))
            for rel in inst.AGENT_POLICY_TARGETS:
                self.assertEqual((home/rel).read_text(),inst.AGENT_POLICY_REFERENCE+'\n')
            self.assertEqual(self.references(home),[])

    def test_custom_content_is_preserved_and_extended_once(self):
        custom='Keep this personal rule.\n'
        with tempfile.TemporaryDirectory() as d:
            home=pathlib.Path(d);f=home/'AGENTS.md';f.write_text(custom)
            for rel in inst.AGENT_POLICY_TARGETS:(home/rel).parent.mkdir(parents=True,exist_ok=True)
            self.references(home)
            text=f.read_text();self.assertTrue(text.startswith(custom))
            self.assertEqual(text.count(inst.AGENT_POLICY_REFERENCE),1)
            before=f.stat().st_mtime_ns;self.references(home)
            self.assertEqual(f.stat().st_mtime_ns,before,'a file that carries the reference is left alone')

    def test_in_home_symlink_updates_its_target(self):
        with tempfile.TemporaryDirectory() as d:
            home=pathlib.Path(d);target=home/'state/AGENTS.md';target.parent.mkdir()
            target.write_text('personal\n');link=home/'link';link.symlink_to(target)
            with patch.object(inst,'HOME',home),patch.object(inst,'uidgid',return_value=(1000,1000)), \
                 patch.object(inst.os,'chown'),patch.object(inst.os,'fchown'):
                self.assertTrue(inst.append_owner(link,inst.AGENT_POLICY_REFERENCE,'Read /etc/om/AGENTS.md'))
            self.assertIn(inst.AGENT_POLICY_REFERENCE,target.read_text())
            self.assertTrue(link.is_symlink())

    def test_escaping_symlink_is_refused_without_writing(self):
        with tempfile.TemporaryDirectory() as d,tempfile.TemporaryDirectory() as outside:
            home=pathlib.Path(d);target=pathlib.Path(outside)/'AGENTS.md';target.write_text('personal\n')
            link=home/'link';link.symlink_to(target)
            with patch.object(inst,'HOME',home),self.assertRaisesRegex(ValueError,'escapes HOME'):
                inst.append_owner(link,inst.AGENT_POLICY_REFERENCE,'Read /etc/om/AGENTS.md')
            self.assertEqual(target.read_text(),'personal\n')


class ClaudePolicyImportTests(unittest.TestCase):
    """Mocked. Claude loads the host convention once: the import sits only in the user-global
    memory, and the copy the kit once appended to ~/CLAUDE.md is removed, line only."""

    IMPORT='@/etc/om/AGENTS.md'
    CARD_IMPORT='@/etc/om/PROFILES.md'
    IMPORTS=IMPORT+'\n\n'+CARD_IMPORT+'\n'

    def run_import(self,home):
        with patch.object(inst,'HOME',home),patch.object(inst,'uidgid',return_value=(1000,1000)), \
             patch.object(inst.os,'chown'),patch.object(inst.os,'fchown'):
            return inst.claude_policy_import(home)

    def files(self,home):
        return home/'.local/state/claude/CLAUDE.md',home/'CLAUDE.md'

    def test_the_target_is_the_user_global_memory_every_session_reads(self):
        self.assertEqual(inst.CLAUDE_POLICY_IMPORT,self.IMPORT)
        self.assertEqual(str(c.HOME/inst.CLAUDE_POLICY_TARGET),c.env_values()['CLAUDE_CONFIG_DIR']+'/CLAUDE.md')

    def test_two_imports_become_exactly_one_in_the_user_global_file(self):
        with tempfile.TemporaryDirectory() as d:
            home=pathlib.Path(d);memory,retired=self.files(home);memory.parent.mkdir(parents=True)
            memory.write_text(self.IMPORT+'\n');retired.write_text('\n'+self.IMPORT+'\n')
            self.assertEqual(self.run_import(home),[memory,retired])
            self.assertEqual(memory.read_text(),self.IMPORTS)
            self.assertEqual(retired.read_bytes(),b'\n','only the import line goes')
            self.assertEqual(sum(f.read_text().count(self.IMPORT) for f in (memory,retired)),1)

    def test_a_near_match_in_the_user_global_file_is_not_the_import(self):
        # Review a26: a substring check let '@/etc/om/AGENTS.md.bak' stand in for the import, so the
        # real one in ~/CLAUDE.md was removed and no exact import was left.
        for near in (self.IMPORT+'.bak\n','# '+self.IMPORT+'\n','  '+self.IMPORT+'\n'):
            with self.subTest(kept=near),tempfile.TemporaryDirectory() as d:
                home=pathlib.Path(d);memory,retired=self.files(home);memory.parent.mkdir(parents=True)
                memory.write_text(near);retired.write_text(self.IMPORT+'\n')
                self.assertEqual(self.run_import(home),[memory,retired])
                self.assertEqual(memory.read_text(),near+'\n'+self.IMPORTS,'the near match stays, the imports are added')
                self.assertEqual(retired.read_bytes(),b'')
                lines=[line for f in (memory,retired) for line in f.read_text().split('\n')]
                self.assertEqual(lines.count(self.IMPORT),1,'exactly one exact import')

    def test_duplicate_imports_in_the_user_global_file_become_one(self):
        with tempfile.TemporaryDirectory() as d:
            home=pathlib.Path(d);memory,retired=self.files(home);memory.parent.mkdir(parents=True)
            memory.write_text('Mine.\n'+self.IMPORT+'\nMore.\n'+self.IMPORT+'\n'+self.IMPORT)
            retired.write_text('Rule.\n'+self.IMPORT+'\n')
            self.assertEqual(self.run_import(home),[memory,retired])
            self.assertEqual(memory.read_text(),'Mine.\n'+self.IMPORT+'\nMore.\n\n'+self.CARD_IMPORT+'\n',
                             'the first is kept, the rest go')
            self.assertEqual(retired.read_text(),'Rule.\n')
            self.assertEqual(self.run_import(home),[],'and a second run changes nothing')

    def test_a_fresh_home_gets_one_import_and_no_home_claude_file(self):
        with tempfile.TemporaryDirectory() as d:
            home=pathlib.Path(d);memory,retired=self.files(home)
            self.assertEqual(self.run_import(home),[memory])
            self.assertEqual(memory.read_text(),self.IMPORTS)
            self.assertFalse(retired.exists(),'the retired target is never created')

    def test_other_lines_in_home_claude_stay_byte_for_byte(self):
        cases={'Personal rule.\n\n'+self.IMPORT+'\nLater line.\n':'Personal rule.\n\nLater line.\n',
               'Personal rule.\n'+self.IMPORT:'Personal rule.\n',
               '  '+self.IMPORT+'\n'+self.IMPORT+'.bak\r\n'+self.IMPORT+'\ncafé\n':
                   '  '+self.IMPORT+'\n'+self.IMPORT+'.bak\r\ncafé\n'}
        for before,after in cases.items():
            with self.subTest(before=before),tempfile.TemporaryDirectory() as d:
                home=pathlib.Path(d);memory,retired=self.files(home);retired.write_text(before)
                self.assertEqual(self.run_import(home),[memory,retired])
                self.assertEqual(retired.read_bytes(),after.encode())

    def test_a_home_claude_holding_only_the_import_is_emptied_not_deleted(self):
        with tempfile.TemporaryDirectory() as d:
            home=pathlib.Path(d);memory,retired=self.files(home);retired.write_text(self.IMPORT+'\n')
            self.run_import(home)
            self.assertTrue(retired.is_file())
            self.assertEqual(retired.read_bytes(),b'')
            self.assertEqual(stat.S_IMODE(retired.stat().st_mode),0o600)

    def test_a_second_run_changes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            home=pathlib.Path(d);memory,retired=self.files(home)
            retired.write_text('Personal rule.\n'+self.IMPORT+'\n')
            self.run_import(home)
            before=[(f.read_bytes(),f.stat().st_mtime_ns) for f in (memory,retired)]
            self.assertEqual(self.run_import(home),[])
            self.assertEqual([(f.read_bytes(),f.stat().st_mtime_ns) for f in (memory,retired)],before)

    def test_in_home_symlink_edits_its_target(self):
        with tempfile.TemporaryDirectory() as d:
            home=pathlib.Path(d);memory,retired=self.files(home)
            target=home/'notes/CLAUDE.md';target.parent.mkdir();target.write_text('mine\n'+self.IMPORT+'\n')
            retired.symlink_to(target)
            self.run_import(home)
            self.assertTrue(retired.is_symlink())
            self.assertEqual(target.read_text(),'mine\n')

    def test_a_home_claude_that_is_the_user_global_file_keeps_its_import(self):
        for link in ('symlink','hardlink'):
            with self.subTest(link=link),tempfile.TemporaryDirectory() as d:
                home=pathlib.Path(d);memory,retired=self.files(home);memory.parent.mkdir(parents=True)
                memory.write_text('mine\n'+self.IMPORT+'\n')
                retired.symlink_to(memory) if link=='symlink' else retired.hardlink_to(memory)
                self.assertEqual(self.run_import(home), [memory] if link == 'symlink' else [memory, retired])
                self.assertEqual(memory.read_text(), 'mine\n'+self.IMPORTS)
                self.assertEqual(retired.read_text(), 'mine\n'+self.IMPORTS if link == 'symlink' else 'mine\n')

    def test_escaping_symlink_is_refused_without_writing(self):
        with tempfile.TemporaryDirectory() as d,tempfile.TemporaryDirectory() as outside:
            home=pathlib.Path(d);memory,retired=self.files(home)
            target=pathlib.Path(outside)/'CLAUDE.md';target.write_text(self.IMPORT+'\n')
            retired.symlink_to(target)
            with self.assertRaisesRegex(ValueError,'escapes HOME'):
                self.run_import(home)
            self.assertEqual(target.read_text(),self.IMPORT+'\n')
            self.assertEqual(memory.read_text(),self.IMPORTS,'the kept imports are written first')

    def test_dev_configure_uses_it_and_appends_to_no_claude_file(self):
        class Reached(Exception):
            pass

        with tempfile.TemporaryDirectory() as d:
            home=pathlib.Path(d);codex=home/'.local/state/codex/config.toml';codex.parent.mkdir(parents=True)
            codex.write_text('check_for_update_on_startup = false\n')
            config={'repos':['demo'],'writable_profiles':[],'home_entries':[]}
            with patch.object(inst,'HOME',home),patch.object(inst,'DEST',ROOT/'kit'), \
                    patch.object(inst,'dev_config_document',return_value=config), \
                    patch.object(inst,'atomic'),patch.object(inst,'prepare_owner_dirs'), \
                    patch.object(inst,'append_owner') as append,patch.object(inst,'configure_shell'), \
                    patch.object(inst,'managed_write'),patch.object(inst,'agent_policy_references'), \
                    patch.object(inst,'claude_policy_import',side_effect=Reached) as claude:
                with self.assertRaises(Reached):
                    inst.dev_configure()
            claude.assert_called_once_with()
            self.assertFalse([call for call in append.call_args_list if 'CLAUDE.md' in str(call.args[0])])

    def test_profiles_card_is_written_and_listed_as_a_generated_dev_document(self):
        import om_release

        class ReachedOwnerPolicy(Exception):
            pass

        path = '/etc/om/PROFILES.md'
        text = (ROOT / 'kit/templates/PROFILES.md').read_text()
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            codex = home / '.local/state/codex/config.toml'
            codex.parent.mkdir(parents=True)
            codex.write_text('check_for_update_on_startup = false\n')
            with (patch.object(inst, 'HOME', home), patch.object(inst, 'DEST', ROOT / 'kit'),
                  patch.object(inst, 'dev_config_document', return_value={'repos': [], 'writable_profiles': []}),
                  patch.object(inst, 'atomic'), patch.object(inst, 'prepare_owner_dirs'),
                  patch.object(inst, 'env_values', return_value={'HISTFILE': str(home / '.bash_history')}),
                  patch.object(inst, 'append_owner'), patch.object(inst, 'configure_shell'),
                  patch.object(inst, 'managed_write') as write,
                  patch.object(inst, 'agent_policy_references', side_effect=ReachedOwnerPolicy)):
                with self.assertRaises(ReachedOwnerPolicy):
                    inst.dev_configure()
            write.assert_any_call(path, text)
        with patch.object(om_release, 'visible_memory_gib', return_value=64):
            self.assertEqual(om_release.generated_documents('dev')[path], text)


class CheckoutStateTests(unittest.TestCase):
    """What the update refuses and what it pulls, against real throwaway repositories.

    Git runs for real here, in temporary directories, with HOME pointed at the fixture so
    the caller's own Git configuration cannot change the answer.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = pathlib.Path(self.tmp.name)
        env = patch.dict(os.environ, {'HOME': str(self.base), 'GIT_CONFIG_NOSYSTEM': '1',
                                      'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@x',
                                      'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@x'})
        env.start(); self.addCleanup(env.stop)
        out = patch('sys.stdout', new_callable=io.StringIO)
        self.out = out.start(); self.addCleanup(out.stop)

    def checkout(self):
        return support.git_repo(self.base / 'checkout', {
            '.gitignore': '__pycache__/\n*.env\nlocal/\n', 'kit/templates/toolchain.json': '{}\n',
            'kit/lib/om_x.py': 'x = 1\n'}, home=self.base)

    def test_a_clean_checkout_has_nothing_unreviewed(self):
        root = self.checkout()
        (root / 'kit/lib/__pycache__').mkdir(); (root / 'kit/lib/__pycache__/om_x.pyc').write_text('')
        (root / 'local').mkdir(); (root / 'local/notes').write_text('mine')
        self.assertEqual(inst.unreviewed_changes(root), [],
                         'bytecode caches and ignored files outside kit/ are never installed')

    def test_every_change_the_install_could_carry_is_reported(self):
        root = self.checkout()
        (root / 'kit/templates/toolchain.json').write_text('{"claude": "9"}\n')
        (root / 'kit/lib/stray.py').write_text('')
        (root / 'notes.txt').write_text('')
        (root / 'kit/lib/local.env').write_text('')      # ignored, but _sync_source copies it
        self.assertEqual(sorted(inst.unreviewed_changes(root)),
                         sorted([' M kit/templates/toolchain.json', '?? kit/lib/stray.py',
                                 '?? notes.txt', '!! kit/lib/local.env']))

    def test_a_staged_rename_is_one_entry(self):
        root = self.checkout()
        support.git(root, 'mv', 'kit/lib/om_x.py', 'kit/lib/om_y.py', home=self.base)
        self.assertEqual(inst.unreviewed_changes(root), ['R  kit/lib/om_y.py'])

    def test_a_folder_that_is_not_a_git_checkout_is_not_judged_here(self):
        (self.base / 'archive/kit').mkdir(parents=True)
        self.assertIsNone(inst.unreviewed_changes(self.base / 'archive'))

    def origin_and_checkout(self):
        origin = support.git_repo(self.base / 'seed', {'VERSION': '1\n'}, home=self.base)
        bare = self.base / 'origin.git'
        subprocess.run(['git', 'clone', '-q', '--bare', str(origin), str(bare)], check=True)
        subprocess.run(['git', 'clone', '-q', str(bare), str(self.base / 'co')], check=True)
        return origin, bare, self.base / 'co'

    def advance(self, bare, name):
        work = self.base / ('w-' + name)
        subprocess.run(['git', 'clone', '-q', str(bare), str(work)], check=True)
        (work / name).write_text(name)
        support.git(work, 'add', '-A', home=self.base); support.git(work, 'commit', '-q', '-m', name, home=self.base)
        support.git(work, 'push', '-q', 'origin', 'HEAD:main', home=self.base)

    def head(self, root):
        return support.git(root, 'rev-parse', 'HEAD', home=self.base).stdout.strip()

    def test_a_clean_checkout_behind_origin_fast_forwards_only_when_authorized(self):
        _, bare, co = self.origin_and_checkout()
        self.advance(bare, 'next')
        before = self.head(co)
        with patch.object(inst, 'offer', return_value=False):
            self.assertFalse(inst.pull_checkout(co))
        self.assertEqual(self.head(co), before, 'a declined PULL leaves the checkout where it was')
        self.assertTrue(inst.pull_checkout(co, assume_yes=True))
        self.assertEqual(self.head(co), support.git(co, 'rev-parse', 'origin/main', home=self.base).stdout.strip())

    def test_ahead_diverged_and_dirty_checkouts_are_never_moved(self):
        _, bare, co = self.origin_and_checkout()
        (co / 'local').write_text('mine')
        support.git(co, 'add', '-A', home=self.base); support.git(co, 'commit', '-q', '-m', 'local', home=self.base)
        ahead = self.head(co)
        self.assertFalse(inst.pull_checkout(co, assume_yes=True))
        self.assertEqual(self.head(co), ahead)
        self.advance(bare, 'upstream')                                  # now diverged
        self.assertFalse(inst.pull_checkout(co, assume_yes=True))
        self.assertEqual(self.head(co), ahead)
        self.assertIn('diverged', self.out.getvalue())
        (co / 'local').write_text('edited')                             # and dirty
        self.assertFalse(inst.pull_checkout(co, assume_yes=True))
        self.assertEqual((co / 'local').read_text(), 'edited')


class ManifestSelfHealTests(unittest.TestCase):
    """Mocked. SHA256SUMS is derived data: every path it lists is git-tracked, so a clean
    tree already attests those bytes and regenerating blesses nothing new. A dirty tree
    is the opposite case and must never be certified automatically."""

    def setUp(self):
        self.t=tempfile.TemporaryDirectory();self.root=pathlib.Path(self.t.name)
        (self.root/'SHA256SUMS').write_text('aa  kit/lib/x.py\nbb  kit/bin/y\n')

    def tearDown(self):self.t.cleanup()

    def run_heal(self,status='',tracked='kit/lib/x.py kit/bin/y',after=0,gate=0):
        calls=[(1,'FAIL release manifest: kit/lib/x.py'),(0,'true'),(0,status),(0,tracked),
               (after,'PASS release manifest' if after==0 else 'still bad'),
               (gate,'gate out')]
        with patch.object(inst,'capture',side_effect=calls),patch.object(inst,'run') as r, \
             patch.object(inst,'as_owner',side_effect=lambda c:c),contextlib.redirect_stdout(io.StringIO()) as out:
            ok=inst.verified_source(self.root)
        return ok,r,out.getvalue()

    def test_clean_tree_with_stale_manifest_self_heals(self):
        ok,r,text=self.run_heal()
        self.assertTrue(ok)
        self.assertTrue(any('make-manifest.py' in str(c) for c in r.call_args_list))
        self.assertIn('PASS development gate',text)

    def test_dirty_tree_is_never_certified(self):
        ok,r,text=self.run_heal(status=' M kit/lib/om_policy.py')
        self.assertFalse(ok)
        r.assert_not_called()
        self.assertIn('unreviewed source',text)

    def test_manifest_covering_untracked_files_refuses(self):
        """Then a clean tree does not attest the manifest's contents, so the whole
        safety argument for regenerating collapses."""
        ok,r,text=self.run_heal(tracked='kit/lib/x.py')
        self.assertFalse(ok)
        r.assert_not_called()
        self.assertIn('git does not track',text)

    def test_a_failing_gate_after_regeneration_stops_the_install(self):
        """The gate is tests/run.sh, which also runs the secrets scan."""
        ok,_,text=self.run_heal(gate=1)
        self.assertFalse(ok);self.assertIn('FAIL development gate',text)

    def test_an_unpacked_release_that_fails_is_final_and_blames_no_uncommitted_change(self):
        """When Git is unavailable, `git status` there answered 'command not found', which read as
        uncommitted changes. An unpacked release's manifest is its own, never regenerated."""
        calls=[(1,'FAIL release manifest: kit/lib/x.py'),(127,"env: 'git': No such file or directory")]
        with patch.object(inst,'capture',side_effect=calls) as cap,patch.object(inst,'run') as r, \
             patch.object(inst,'as_owner',side_effect=lambda c:c),contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertFalse(inst.verified_source(self.root))
        r.assert_not_called(); self.assertEqual(cap.call_count,2)
        self.assertIn('Not a Git checkout',out.getvalue()); self.assertNotIn('uncommitted',out.getvalue())

    def test_verification_that_already_passes_changes_nothing(self):
        with patch.object(inst,'capture',return_value=(0,'PASS release manifest: 2 source files match.')), \
             patch.object(inst,'run') as r,patch.object(inst,'as_owner',side_effect=lambda c:c), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(inst.verified_source(self.root))
        r.assert_not_called()


class FoundationTests(unittest.TestCase):
    """Mocked. install.sh is bootstrap and recovery only; foundation uses the release primitives."""
    def test_doctl_native_package(self):self.assertIn('doctl',inst.DEV_PACKAGES)
    def test_inetutils_on_dev(self):
        self.assertIn('inetutils',inst.DEV_PACKAGES)
    def test_oxipng_dev_only_package(self):
        self.assertIn('oxipng',inst.DEV_PACKAGES)
    def test_install_sh_exposes_only_bootstrap_and_recovery(self):
        """install.sh is for a machine omctl cannot yet run on, or cannot repair itself on.
        Every routine stage points at the one control surface."""
        s=(ROOT/'install.sh').read_text()
        self.assertIn('preflight|home|foundation|recovery',s)
        self.assertNotIn('--configure-only',s);self.assertNotIn('--code-only',s);self.assertNotIn('20-install-agents',s)
        for stage in ('update|configure|code-only', 'tools)', 'orca)', 'access)', '--compat'):
            self.assertNotIn(stage,s)
        self.assertIn("'Unknown stage. No action performed.'",s)
        self.assertIn("from om_release import recovery_main",s)
    def test_package_preflight_dns_enforced(self):self.assertIn("if not query()['healthy']",(ROOT/'kit/lib/om_install.py').read_text())
    def test_codex_existing_source_not_truncated(self):
        with tempfile.TemporaryDirectory() as directory:
            home = pathlib.Path(directory)
            source = home / '.local/state/codex/config.toml'
            managed = home / '.config/orca/codex-runtime-home/home/config.toml'
            source.parent.mkdir(parents=True)
            managed.parent.mkdir(parents=True)
            managed.write_text('model = "orca"\n')
            with patch.object(inst, 'HOME', home), patch.object(inst, 'atomic'), \
                    patch.object(inst, 'dev_config_document', return_value={'repos': [], 'writable_profiles': []}), \
                    patch.object(inst, 'prepare_owner_dirs'), \
                    patch.object(inst, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                    patch.object(inst, 'env_values', side_effect=RuntimeError('config steps complete')):
                with self.assertRaisesRegex(ValueError, 'source missing'):
                    inst.dev_configure()
                self.assertFalse(source.exists())
                self.assertEqual(managed.read_text(), 'model = "orca"\n')
                source.write_text('model = "owner"\n')
                with self.assertRaisesRegex(RuntimeError, 'config steps complete'):
                    inst.dev_configure()
            self.assertEqual(source.read_text(), 'check_for_update_on_startup = false\nmodel = "owner"\n')
            self.assertEqual(managed.read_text(), 'check_for_update_on_startup = false\nmodel = "orca"\n')
    def test_home_entries_include_evidence_and_orca(self):
        self.assertIn('evidence',inst.ENTRIES);self.assertIn('orca',inst.ENTRIES)
    def test_home_entries_allow_every_folder_om_browser_setup_creates(self):
        # 4.4.0's browser setup made ~/Downloads (for ~/Downloads/om-browser), which the layout contract refused
        # (unexpected-home-entry): on dev every worktree and registry change stopped.
        import om_browser, om_browser_launch as launch
        tops={path.relative_to(launch.HOME).parts[0] for path,_ in om_browser.owner_folders()}
        self.assertEqual(tops-set(inst.ENTRIES),set(),'browser setup creates home entries the layout contract refuses')
    def test_foundation_uses_the_release_primitives_then_pinned_tools(self):
        text=(ROOT/'kit/lib/om_install.py').read_text()
        self.assertLess(text.index("run(['pacman','-Syu','--needed']+pacman_answers()+packages"),text.index('sync_source(a.role)'))
        self.assertLess(text.index('om_release.reconcile_config(a.role)'),text.index('om_machine_update.install_pinned(KIT)'))
        self.assertLess(text.index('om_machine_update.install_pinned(KIT)'),text.index('om_orca.write_policy()'))
        self.assertNotIn('activate_now',text);self.assertNotIn("'start','orca-serve",text)
    def foundation(self, staged, found):
        import om_release, om_machine_update, om_orca, om_manage
        calls = []
        empty = {'packages': [], 'tools': [], 'conflicts': [], 'not_inspectable': [], 'targets': [], 'package_blocked': None}
        with tempfile.TemporaryDirectory() as tmp, patch.object(inst, 'DEST', pathlib.Path(tmp) / 'kit'), \
             patch.object(inst, 'owner_and_mount'), patch('om_network.query', return_value={'healthy': True}), \
             patch.object(inst, 'confirm'), patch.object(om_manage, 'authorize'), \
             patch.object(inst, 'run', side_effect=lambda argv, **k: calls.append(tuple(argv))), \
             patch.object(inst, 'sync_source'), patch.object(om_release, 'reconcile_config'), \
             patch.object(om_machine_update, 'install_pinned', side_effect=lambda kit: calls.append('tools')), \
             patch.object(om_orca, 'write_policy'), \
             patch.object(om_release, 'stage_hermes', side_effect=lambda changed: calls.append('hermes') or staged), \
             patch.object(om_machine_update, 'missing_components',
                          **({'side_effect': found} if isinstance(found, Exception) else {'return_value': dict(empty, **found)})), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            code = inst.main(['dev', '--yes'])
        return code, calls, out.getvalue()

    def test_foundation_stages_hermes_and_says_complete_only_when_it_is(self):
        code, calls, out = self.foundation({'state': 'staged'}, {})
        self.assertEqual(code, 0)
        packages, *after = calls
        self.assertEqual(packages[:3], ('pacman', '-Syu', '--needed'))
        self.assertIn('nodejs', packages)
        self.assertNotIn('nodejs-lts-krypton', packages)
        self.assertEqual(after, ['tools', 'hermes'])
        self.assertIn('every declared component is installed', out)

    def test_an_incomplete_foundation_names_what_is_missing_and_exits_1(self):
        code, _, out = self.foundation({'state': 'failed', 'detail': 'build unit failed'},
                                       {'packages': ['age'], 'tools': ['pod']})
        self.assertEqual(code, 1)
        for text in ('Foundation INCOMPLETE', 'OM Hermes release not staged (failed: build unit failed)', 'packages age',
                     'tools pod', 'sudo omctl host update apply --missing'):
            self.assertIn(text, out)
        self.assertNotIn('Foundation complete', out)

    def test_only_a_staged_hermes_is_called_staged(self):
        # 2.24.0 review: only "failed" counted, so a missing account or a blocked build still
        # printed "OM Hermes is staged and stopped".
        for state in ('not-installed', 'blocked', 'unknown'):
            code, _, out = self.foundation({'state': state, 'detail': 'why'}, {})
            self.assertEqual(code, 1, state)
            self.assertIn('OM Hermes release not staged (' + state + ': why)', out)
            self.assertNotIn('staged and stopped', out)
        code, _, out = self.foundation({'state': 'not-pinned'}, {})
        self.assertEqual(code, 0)
        self.assertIn('this release pins no OM Hermes', out)

    def test_foundation_that_cannot_inspect_its_components_is_incomplete(self):
        code, _, out = self.foundation({'state': 'staged'}, ValueError('pacman -T could not say'))
        self.assertEqual(code, 1)
        self.assertIn('not inspectable: the declared components (pacman -T could not say)', out)
        self.assertNotIn('Foundation complete', out)

    def test_optional_db_defaults_to_plan(self):
        self.assertIn("if not a.apply:return 0",(ROOT/'kit/lib/om_database.py').read_text())

    def test_native_database_units_use_the_configured_account(self):
        import om_database

        for engine in ('postgresql', 'mariadb'):
            with self.subTest(engine=engine):
                directory = pathlib.Path('/srv/om-db') / engine
                default = om_database.unit(engine, directory)
                with patch.object(om_database, 'OWNER', 'alex'):
                    alternate = om_database.unit(engine, directory)
                self.assertIn('User=j3w1\nGroup=j3w1\n', default)
                self.assertIn('User=alex\nGroup=alex\n', alternate)
                self.assertEqual(alternate, default.replace('User=j3w1\nGroup=j3w1\n', 'User=alex\nGroup=alex\n'))

    def test_mariadb_initialization_uses_the_configured_account(self):
        import om_database

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(om_database, 'BASE', pathlib.Path(tmp)), \
                patch.object(om_database, 'OWNER', 'alex'), \
                patch.object(om_database, 'require_host'), \
                patch.object(om_database, 'capture', side_effect=[(1, 'inactive'), (0, '/home')]), \
                patch.object(om_database.socket, 'socket'), \
                patch.object(shutil, 'which', return_value='/usr/bin/mariadbd'), \
                patch.object(om_database, 'confirm'), patch.object(om_database, 'user_dir'), \
                patch.object(om_database, 'atomic'), patch.object(om_database.os, 'chown'), \
                patch.object(om_database, 'uidgid', return_value=(1000, 1000)), \
                patch.object(om_database, 'managed_write') as install_unit, \
                patch.object(om_database, 'run') as run:
            self.assertEqual(om_database.main(['mariadb', 'setup', 'apply']), 0)

        argv = run.call_args_list[0].args[0]
        self.assertEqual(argv[0], 'mariadb-install-db')
        self.assertIn('--user=alex', argv)
        self.assertIn('--auth-root-authentication-method=socket', argv)
        self.assertIn('--auth-root-socket-user=alex', argv)
        self.assertIn('User=alex\nGroup=alex\n', install_unit.call_args.args[1])


class QuietStepTests(unittest.TestCase):
    """visudo's "parsed OK", PHP's banner and "Git LFS initialized." ran through the
    middle of the update report. Success says nothing; failure keeps the evidence."""

    def test_success_prints_nothing_and_captures_the_output(self):
        with patch.object(inst, 'run') as run, contextlib.redirect_stderr(io.StringIO()) as err:
            inst.quiet(['visudo', '-cf', '/tmp/x'])
        self.assertEqual(run.call_args.kwargs['stdout'], subprocess.PIPE)
        self.assertEqual(run.call_args.kwargs['stderr'], subprocess.STDOUT)
        self.assertEqual(err.getvalue(), '')

    def test_failure_prints_what_the_step_said_and_still_raises(self):
        boom = subprocess.CalledProcessError(1, ['visudo'], output='/tmp/x: syntax error near line 1')
        with patch.object(inst, 'run', side_effect=boom), contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(subprocess.CalledProcessError):
                inst.quiet(['visudo', '-cf', '/tmp/x'])
        self.assertIn('syntax error near line 1', err.getvalue())

    def test_a_sudoers_fragment_is_still_validated_before_it_is_written(self):
        order = []
        with tempfile.TemporaryDirectory() as tmp:
            path = str(pathlib.Path(tmp) / '10-om-editor')
            with patch.dict(inst.STATIC_DOCUMENTS, {path: 'Defaults editor=/usr/bin/vim\n'}), \
                 patch.object(inst, 'atomic'), \
                 patch.object(inst, 'quiet', side_effect=lambda a, **k: order.append(a[0])), \
                 patch.object(inst, 'managed_write', side_effect=lambda *a, **k: order.append('write')):
                inst.write_sudoers(path)
        self.assertEqual(order, ['visudo', 'write'])


class BrowserStagingTests(unittest.TestCase):
    """OM Browser (#137): every release writes its units, slice, group and folders, and enables none of it;
    only sudo omctl host browser setup apply does."""

    def configure(self, udev_running=True):
        import om_install as inst
        calls = []
        # A listening udev is a socket in /run/udev; never read this machine's, supply one (or none).
        with tempfile.TemporaryDirectory() as td:
            socket = pathlib.Path(td) / 'io.systemd.Udev'
            if udev_running:
                socket.touch()
            with patch.object(inst, 'DEST', ROOT / 'kit'), patch.object(inst, 'visible_memory_gib', return_value=62.8), \
                    patch.object(inst, 'UDEV_CONTROL_SOCKETS', (socket,)), \
                    patch.object(inst, 'cleanup_stale_units', return_value=[]), \
                    patch.object(inst, 'managed_write', side_effect=lambda dest, text, *a, **k: calls.append(['write', dest, text])), \
                    patch.object(inst, 'run', side_effect=lambda argv, **k: calls.append(list(argv))), \
                    patch.object(inst, 'quiet', side_effect=lambda argv, **k: calls.append(list(argv))), \
                    contextlib.redirect_stdout(io.StringIO()):
                inst.configure_units()
        return calls

    def test_udev_rules_reload_only_a_listening_udev_and_the_install_goes_on_without_one(self):
        # A container has no udev daemon; udevadm control then fails, and a udev that
        # is not running reads every rules file when it starts, so there is nobody to notify.
        calls = self.configure(udev_running=False)
        argvs = [c for c in calls if c[0] != 'write']
        self.assertNotIn(['udevadm', 'control', '--reload-rules'], argvs)
        self.assertTrue(any(c[0] == 'write' and c[1].startswith('/etc/udev/rules.d/') for c in calls),
                        'the rules file is still written')
        self.assertIn(['install', '-d', '-m', '0755'], [c[:4] for c in argvs],
                      'configuration continues past the udev step')
        self.assertIn(['udevadm', 'control', '--reload-rules'],
                      [c for c in self.configure(udev_running=True) if c[0] != 'write'])

    def test_release_does_not_restore_retired_docker_config(self):
        import om_release

        with patch.object(om_release, 'KIT', ROOT / 'kit'):
            release = om_release.generated_documents('dev')
            self.assertNotIn(inst.RETIRED_DOCKER_DAEMON, release)

    def test_dev_phone_units_and_client_group_are_staged_for_dev_only(self):
        import om_release
        calls = self.configure()
        written = {c[1]: c[2] for c in calls if c[0] == 'write'}
        controller = '/etc/systemd/system/om-browser-controller.service.d/om-phone.conf'
        self.assertEqual(written[controller], '[Service]\nSupplementaryGroups=om-phone-client\n')
        self.assertEqual(written['/etc/sysusers.d/om-phone.conf'], 'g om-phone-client -\n')
        self.assertIn('/etc/tmpfiles.d/om-phone.conf', written)
        self.assertIn('/etc/systemd/system/om-phone.service', written)
        self.assertIn('/etc/systemd/system/om-phone.socket', written)
        self.assertFalse(any('om-phone-client' in text and path != controller
                             for path, text in written.items() if '.service' in path))

    def test_dev_setup_never_enables_a_container_daemon_or_acquires_images(self):
        calls = self.configure()
        argvs = [c for c in calls if c[0] != 'write']
        enables = [argv for argv in argvs if argv[:2] == ['systemctl', 'enable']]
        self.assertEqual(enables, [['systemctl', 'enable', '--now', *inst.BASE_SERVICES,
                                   'om-preview-local-expire.timer', 'om-project-audit.timer', 'om-disk-hygiene.timer',
                                   'om-root-hygiene.timer', 'om-phone.socket'],
                                  ['systemctl', 'enable', 'om-orca-restart-report.service']])
        self.assertEqual(enables[0][3:], list(inst._inventory.SERVICES['dev']))
        self.assertLess(argvs.index(['systemctl', 'daemon-reload']), argvs.index(enables[0]))
        written = {c[1]: c[2] for c in calls if c[0] == 'write'}
        # FB-14: daily User=j3w1 disk hygiene + User=root paccache/rollback hygiene units & timers are installed and managed.
        self.assertIn('/etc/systemd/system/om-disk-hygiene.service', written)
        self.assertIn('/etc/systemd/system/om-disk-hygiene.timer', written)
        self.assertIn('/etc/systemd/system/om-root-hygiene.service', written)
        self.assertIn('/etc/systemd/system/om-root-hygiene.timer', written)
        # #168: om-release-recover.service is installed dormant (never enabled or started by ordinary install).
        self.assertIn('/etc/systemd/system/om-release-recover.service', written)
        rec_unit = written['/etc/systemd/system/om-release-recover.service']
        self.assertIn('Type=oneshot', rec_unit)
        self.assertIn('om_release_lane.py boot-resume', rec_unit)
        for argv in argvs:
            if argv[:2] in (['systemctl', 'enable'], ['systemctl', 'start'], ['systemctl', 'restart']):
                self.assertNotIn('om-release-recover.service', argv)
        svc = written['/etc/systemd/system/om-disk-hygiene.service']
        tmr = written['/etc/systemd/system/om-disk-hygiene.timer']
        self.assertIn('User=j3w1', svc)
        self.assertIn('Nice=19', svc)
        self.assertIn('IOSchedulingClass=idle', svc)
        self.assertIn('--user-hygiene', svc)
        self.assertIn('OnCalendar=', tmr)
        rsvc = written['/etc/systemd/system/om-root-hygiene.service']
        rtmr = written['/etc/systemd/system/om-root-hygiene.timer']
        self.assertIn('User=root', rsvc)
        self.assertIn('Nice=19', rsvc)
        self.assertIn('IOSchedulingClass=idle', rsvc)
        self.assertIn('--root-hygiene', rsvc)
        self.assertIn('OnCalendar=', rtmr)
        with tempfile.TemporaryDirectory() as tmp_reg:
            dev_units = inst.managed_units('dev', templates=support.ROOT / 'kit/templates',
                                           preview_reg=pathlib.Path(tmp_reg) / 'no-reg')
        self.assertIn('om-disk-hygiene.service', dev_units)
        self.assertIn('om-disk-hygiene.timer', dev_units)
        self.assertIn('om-root-hygiene.service', dev_units)
        self.assertIn('om-root-hygiene.timer', dev_units)
        self.assertIn('om-release-recover.service', dev_units)
        for argv in argvs:
            self.assertNotIn(pathlib.Path(argv[0]).name,
                             ('docker', 'podman', 'useradd', 'usermod', 'groupadd', 'groupmod', 'gpasswd', 'setfacl'))
            if pathlib.Path(argv[0]).name == 'systemd-sysusers':
                for path in argv[1:]:
                    self.assertNotIn('docker', written[path])
        self.assertNotIn(inst.RETIRED_DOCKER_DAEMON, written)
        for path, text in written.items():
            self.assertNotIn('/run/docker.sock', text, path)
            self.assertNotIn('/var/run/docker.sock', text, path)
            for line in text.splitlines():
                if line.startswith(('Group=', 'SupplementaryGroups=')) or path.startswith('/etc/sysusers.d/'):
                    self.assertNotIn('docker', line, path)

    def test_the_release_writes_the_browser_files_and_creates_its_group_and_folders(self):
        calls = self.configure()
        written = {c[1]: c[2] for c in calls if c[0] == 'write'}
        import om_browser, om_browser_download_cap as cap
        self.assertEqual({k: v for k, v in written.items()
                          if ('om-browser' in k or k == str(cap.MOUNT_UNIT_PATH)) and not k.startswith('/etc/chromium/')
                          and k != str(inst.BROWSER_POLICY)},
                         om_browser.documents(ROOT / 'kit/templates', 62.8))
        mount_unit = written[str(cap.MOUNT_UNIT_PATH)]
        self.assertIn('What=/home/.om-browser-downloads/downloads.img\n', mount_unit)
        self.assertIn('Where=/home/j3w1/Downloads/om-browser\n', mount_unit)
        self.assertIn('Options=loop,rw,nodev,nosuid,noexec,nodiscard\n', mount_unit)
        udev_rule = written[str(cap.UDEV_RULE_PATH)]
        self.assertIn('ATTR{loop/backing_file}=="/home/.om-browser-downloads/downloads.img"', udev_rule)
        self.assertIn('ATTR{loop/backing_file}=="/home/.om-browser-downloads/.downloads.img.stage"', udev_rule)
        self.assertIn('ATTR{queue/discard_max_bytes}="0"', udev_rule)
        self.assertIn('MemoryMax=9G', written['/etc/systemd/system/om-browser.slice'])
        argvs = [c for c in calls if c[0] != 'write']
        self.assertIn(['systemd-sysusers', '/etc/sysusers.d/om-browser.conf'], argvs)
        self.assertIn(['systemd-tmpfiles', '--create', '/etc/tmpfiles.d/om-browser.conf'], argvs)
        self.assertIn(['udevadm', 'control', '--reload-rules'], argvs)
        self.assertFalse([argv for argv in argvs if cap.MOUNT_UNIT in argv],
                         'release stages the download mount inactive and never enables or starts it')
        self.assertNotIn(str(cap.STATE_PATH), written,
                         'ordinary install must not commit download-cap activation state')
        self.assertNotIn(str(cap.BROWSER_DROPIN_PATH), written,
                         'ordinary install must not write committed download-cap drop-ins')
        self.assertNotIn(str(cap.CONTROLLER_DROPIN_PATH), written,
                         'ordinary install must not write committed download-cap drop-ins')
        self.assertFalse([k for k in written if '/Downloads/' in k or '.om-browser-downloads' in k],
                         'ordinary install must not touch Downloads or create a backing image')
        reload = argvs.index(['systemctl', 'daemon-reload'])
        self.assertLess(reload, argvs.index(['systemd-sysusers', '/etc/sysusers.d/om-browser.conf']))

    def test_configure_units_reconciles_mounted_download_cap_loop_discard_without_restarting_browser(self):
        import om_install as inst
        calls = []
        loop_guard_calls = []
        with patch.object(inst, 'DEST', ROOT / 'kit'), patch.object(inst, 'visible_memory_gib', return_value=62.8), \
                patch.object(inst, 'cleanup_stale_units', return_value=[]), \
                patch.object(inst, 'managed_write', side_effect=lambda dest, text, *a, **k: calls.append(['write', dest])), \
                patch.object(inst, 'run', side_effect=lambda argv, **k: calls.append(list(argv))), \
                patch.object(inst, 'quiet', side_effect=lambda argv, **k: calls.append(list(argv))), \
                patch.object(inst, 'reconcile_browser_download_cap_loop_discard',
                             side_effect=lambda: loop_guard_calls.append(1) or {'state': 'ok', 'changed': True}), \
                tempfile.NamedTemporaryFile() as udev_socket, \
                patch.object(inst, 'UDEV_CONTROL_SOCKETS', (pathlib.Path(udev_socket.name),)):
            inst.configure_units()
        self.assertEqual(loop_guard_calls, [1])
        self.assertIn(['udevadm', 'control', '--reload-rules'], calls)
        self.assertFalse([c for c in calls if c[:2] in (['systemctl', 'restart'], ['systemctl', 'try-restart'],
                                                        ['systemctl', 'stop'], ['systemctl', 'start'])
                          and any('om-browser' in w for w in c)])

    def test_reconcile_config_updates_stale_pre_rename_browser_extension_settings(self):
        """#746: normal dev config reconciliation updates exact stale /usr/local/lib/ce-devbox/browser/extension
        in browser.json to /usr/local/lib/om/browser/extension while preserving
        unrelated configuration and leaving custom or absent files untouched."""
        import functools
        import om_browser_launch as L
        import om_manage
        import om_release

        stale = '/usr/local/lib/ce-devbox/browser/extension'
        installed = '/usr/local/lib/om/browser/extension'
        phones = [{'id': 'phone', 'address': '100.64.0.52', 'port': 5900, 'password_id': 'p1'}]
        main_doc = {'schema': 1, 'extension': stale, 'native_host': 'com.example.om_browser', 'phones': phones}

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / 'home'
            codex = home / '.local/state/codex/config.toml'
            codex.parent.mkdir(parents=True)
            codex.write_text('check_for_update_on_startup = false\n')
            etc = root / 'etc'
            etc.mkdir()
            browser_path = etc / 'browser.json'
            browser_path.write_text(json.dumps(main_doc, indent=2) + '\n')
            os.chmod(browser_path, 0o644)

            with contextlib.ExitStack() as stack:
                for p in (
                    patch.object(om_manage, 'STATE', root / 'no-install-files.json'),
                    patch.object(inst, 'HOME', home), patch.object(inst, 'DEST', ROOT / 'kit'),
                    patch.object(inst, 'configure_editor'), patch.object(inst, 'configure_theme'),
                    patch.object(inst, 'write_sudoers'),
                    patch.object(inst, 'dev_config_document', return_value={'repos': [], 'writable_profiles': []}),
                    patch.object(inst, 'atomic'), patch.object(inst, 'prepare_owner_dirs'),
                    patch.object(inst, 'env_values', return_value={'HISTFILE': str(home / '.bash_history')}),
                    patch.object(inst, 'managed_write'), patch.object(inst, 'append_owner'),
                    patch.object(inst, 'configure_shell'), patch.object(inst, 'agent_policy_references'),
                    patch.object(inst, 'claude_policy_import'), patch.object(inst, 'agy_policy_plugin'),
                    patch.object(inst, 'agent_question_policy'),
                    patch.object(inst, 'visible_memory_gib', return_value=62.8),
                    patch.object(inst, 'apply_sysctl'),
                    patch.object(inst, 'php_ini_target', return_value=('/etc/php/conf.d/60-om.ini', '')),
                    patch.object(inst, 'write_completions'),
                    patch.object(inst, 'configure_units'),
                    patch.object(inst, 'as_owner', side_effect=lambda cmd: cmd),
                    patch.object(inst, 'run'), patch.object(inst, 'quiet'),
                    patch.object(L, 'SETTINGS', browser_path),
                    patch.object(L, 'read_settings', functools.partial(L.read_settings, trusted_uid=os.getuid())),
                ):
                    stack.enter_context(p)
                om_release.reconcile_config('dev')
                self.assertEqual(json.loads(browser_path.read_text()), dict(main_doc, extension=installed))
                self.assertEqual(os.stat(browser_path).st_mode & 0o777, 0o644)

                # Restrictive permissions (0600) on legacy settings are preserved.
                browser_path.write_text(json.dumps(main_doc, indent=2) + '\n')
                os.chmod(browser_path, 0o600)
                om_release.reconcile_config('dev')
                self.assertEqual(json.loads(browser_path.read_text()), dict(main_doc, extension=installed))
                self.assertEqual(os.stat(browser_path).st_mode & 0o777, 0o600)

                # Custom extension and absent settings are left untouched.
                custom = dict(main_doc, extension='/opt/custom-extension')
                browser_path.write_text(json.dumps(custom, indent=2) + '\n')
                os.chmod(browser_path, 0o644)
                om_release.reconcile_config('dev')
                self.assertEqual(json.loads(browser_path.read_text()), custom)
                browser_path.unlink()
                om_release.reconcile_config('dev')
                self.assertFalse(browser_path.exists())

    def test_the_release_writes_the_native_messaging_manifest_world_readable(self):
        calls = self.configure()
        written = {c[1]: c[2] for c in calls if c[0] == 'write'}
        path = '/etc/chromium/native-messaging-hosts/com.example.om_browser.json'
        self.assertEqual(str(inst.NATIVE_MESSAGING_MANIFEST), path)
        manifest = json.loads(written[path])
        self.assertEqual(manifest, json.loads((ROOT / 'kit/templates/chromium-native-messaging-host.json').read_text()))
        self.assertEqual(manifest['path'], str(inst.DEST / 'bin/om-browser-native'))
        self.assertTrue((ROOT / 'kit/bin/om-browser-native').is_file())
        argvs = [c for c in calls if c[0] != 'write']
        folders = ['install', '-d', '-m', '0755', '/etc/chromium', '/etc/chromium/native-messaging-hosts',
                   '/etc/chromium/policies', '/etc/chromium/policies/managed', '/etc/om/browser-policies']
        self.assertIn(folders, argvs)
        writes = [i for i, c in enumerate(calls) if c[0] == 'write' and c[1] == path]
        self.assertLess(writes[0], calls.index(folders), 'the folders are made readable after the write created them')

    def test_the_release_stages_om_browsers_policy_for_its_chromium_only(self):
        """HOST-2 and DELTAB-10: OM Browser's managed policy (user-level native hosts off; local file pages, the
        remote-inspection page and the extensions page blocked) is staged in a CE folder that om-browser.service
        binds; nothing is written where every other Chromium on dev reads its policies."""
        calls = self.configure()
        written = {c[1]: c[2] for c in calls if c[0] == 'write'}
        path = '/etc/om/browser-policies/om-browser.json'
        self.assertEqual(str(inst.BROWSER_POLICY), path)
        template = (ROOT / 'kit/templates/chromium-policy-om-browser.json').read_text()
        self.assertEqual(json.loads(written[path]), json.loads(instances.browser_policy(template, instances.MAIN)))
        self.assertNotIn('@', written[path])
        self.assertEqual([p for p in written if p.startswith('/etc/chromium/policies')], [],
                         'no managed policy for every Chromium on dev')
        folders = next(c for c in calls if c[:4] == ['install', '-d', '-m', '0755'])
        self.assertIn('/etc/om/browser-policies', folders, 'Chromium reads its policy as the owner')
        self.assertIn('/etc/chromium/policies/managed', folders, 'the empty mount point the unit binds onto')
        self.assertLess(next(i for i, c in enumerate(calls) if c[0] == 'write' and c[1] == path), calls.index(folders))
        import om_release
        with patch.object(om_release, 'visible_memory_gib', return_value=62.8):
            docs = om_release.generated_documents('dev')
            self.assertIn(path, docs, 'the plan shows it')
            self.assertEqual([p for p in docs if p.startswith('/etc/chromium/policies')], [])

    def test_every_release_stages_the_certificate_window_closed_and_lists_it_in_no_plan(self):
        """PES #149 R12 c: the certificate window beside the policy (om_pm_api.CERT_WINDOW_FILE) is runtime state the
        secrets broker writes for at most CERT_WINDOW_S. Every release writes it closed, root 0644, whatever the broker
        left there (forced: no REPLACE question for a window the broker had open), so no window outlives an install.
        It is no reviewed generated file: the plan never lists it, and nothing else is written in that folder."""
        import om_install as inst
        import om_password_manager as pm
        import om_pm_api
        calls = []
        with patch.object(inst, 'DEST', ROOT / 'kit'), patch.object(inst, 'visible_memory_gib', return_value=62.8), \
                patch.object(inst, 'cleanup_stale_units', return_value=[]), \
                patch.object(inst, 'managed_write', side_effect=lambda dest, text, *a, **k: calls.append((dest, text, a, k))), \
                patch.object(inst, 'run', side_effect=lambda argv, **k: None), \
                patch.object(inst, 'quiet', side_effect=lambda argv, **k: None):
            inst.configure_units()
        self.assertEqual(str(inst.CERT_WINDOW), om_pm_api.CERT_WINDOW_FILE)
        window = [c for c in calls if c[0] == str(inst.CERT_WINDOW)]
        self.assertEqual(len(window), 1)
        self.assertEqual(window[0][1].encode(), pm.WINDOW_CLOSED, 'the same bytes the broker writes when it closes it')
        self.assertEqual(window[0][3], {'force': True})
        self.assertEqual(window[0][2], (), 'the default mode: root 0644, Chromium reads it as the owner')
        self.assertEqual(sorted(c[0] for c in calls if c[0].startswith(str(inst.BROWSER_POLICIES))),
                         sorted([str(inst.BROWSER_POLICY), str(inst.CERT_WINDOW)]))
        browser = [i for i, c in enumerate(calls) if c[0] == str(inst.BROWSER_POLICY)]
        self.assertLess(browser[0], calls.index(window[0]))
        import om_release
        with patch.object(om_release, 'visible_memory_gib', return_value=62.8):
            self.assertNotIn(str(inst.CERT_WINDOW), om_release.generated_documents('dev'))
        policy = json.loads((ROOT / 'kit/templates/chromium-policy-om-browser.json').read_text())
        self.assertIs(policy['SSLErrorOverrideAllowed'], False, 'nobody clicks through a certificate error by default')
        self.assertNotIn('SSLErrorOverrideAllowedForOrigins', policy, 'the per-host list is the window file\'s alone')

    def test_only_the_browser_unit_binds_the_policy_where_its_chromium_and_the_launcher_read_it(self):
        """DELTAB-10: the policy reaches OM Browser's Chromium through its own unit. The bind has no "-", so a missing
        policy stops the unit instead of starting Chromium without it, and the launcher checks the path its own
        process sees, inside that bind."""
        import om_browser_launch
        bind = 'BindReadOnlyPaths=' + str(inst.BROWSER_POLICIES) + ':' + str(inst.CHROMIUM_POLICIES)
        import om_browser_instances as I
        units = {p.name: I.render(p.read_text(), I.MAIN) for p in (ROOT / 'kit/templates').glob('om-browser*')}
        self.assertIn(bind, units['om-browser.service'].splitlines())
        binds = [n for n, t in units.items() if any(line.startswith(('BindPaths=', 'BindReadOnlyPaths='))
                                                    and str(inst.BROWSER_POLICIES) in line for line in t.splitlines())]
        self.assertEqual(binds, ['om-browser.service'])
        # Besides it, only the certificate window's guard names the folder: it writes the window file there, closing an
        # old window (PR B review B6), as the secrets broker does.
        self.assertEqual(sorted(n for n, t in units.items() if str(inst.BROWSER_POLICIES) in t),
                         ['om-browser-cert-window.service', 'om-browser.service'])
        self.assertIn('ReadWritePaths=-' + str(inst.BROWSER_POLICIES),
                      units['om-browser-cert-window.service'].splitlines())
        self.assertEqual(om_browser_launch.CHROMIUM_POLICY, inst.CHROMIUM_POLICIES / inst.BROWSER_POLICY.name)
        self.assertEqual(str(inst.CHROMIUM_POLICIES), '/etc/chromium/policies/managed', "Chromium's own folder")

    def test_the_policy_leaves_the_controllers_cdp_pipe_and_extension_reloads_working(self):
        """Chromium 154 under these policies (scratch runs, fix2-host-report.md in the PES #137 evidence):
        DeveloperToolsAvailability 2 answers every Target.attachToTarget on the pipe with "Not allowed", which stops
        the engine; RemoteDebuggingAllowed false is the policy against remote debugging itself (not run);
        ExtensionDeveloperModeSettings 1 turns the developer mode setup seeds off, and an unpacked extension that calls
        chrome.runtime.reload() is then disabled for good (Extensions.loadUnpacked does not bring it back). The
        template sets none of them."""
        policy = json.loads((ROOT / 'kit/templates/chromium-policy-om-browser.json').read_text())
        for name in ('DeveloperToolsAvailability', 'RemoteDebuggingAllowed', 'ExtensionDeveloperModeSettings'):
            self.assertNotIn(name, policy)
        import om_browser
        self.assertIs(json.loads(om_browser.seed_documents()['Default/Preferences'])['extensions']['ui']['developer_mode'],
                      True)
        self.assertIs(policy['NativeMessagingUserLevelHosts'], False)
        self.assertTrue(all(isinstance(p, str) for p in policy['URLBlocklist']))

    def test_the_policy_opens_lan_names_to_plain_http_and_changes_nothing_global(self):
        """PES #149 R12 (b): OM Browser reaches private hosts over plain http without an upgrade or a prompt. In
        Chromium 154, HTTPS-Upgrades and balanced HTTPS-First already leave private IP literals and names without a
        public suffix (.lan, .local) alone, and Local Network Access does not check main-frame navigations; .home.arpa
        is on the public suffix list, so it needs HttpAllowlist (pr-b-lan-research.md in the PES #149 evidence). The
        allowlist names only the LAN suffixes, and the policy sets nothing global: no HTTPS-Upgrades or HTTPS-First
        switch, no Local Network Access opt-out or wildcard, no certificate-error override, so public sites keep
        Chromium's defaults."""
        policy = json.loads((ROOT / 'kit/templates/chromium-policy-om-browser.json').read_text())
        self.assertEqual(policy['HttpAllowlist'], ['[*.]home.arpa', '[*.]lan', '[*.]local'])
        for name in ('HttpsUpgradesEnabled', 'HttpsOnlyMode', 'LocalNetworkAccessRestrictionsTemporaryOptOut',
                     'LocalNetworkAccessAllowedForUrls', 'LocalNetworkAllowedForUrls', 'LocalNetworkAccessIpAddressSpaceOverrides',
                     'InsecurePrivateNetworkRequestsAllowed', 'InsecurePrivateNetworkRequestsAllowedForUrls',
                     'SSLErrorOverrideAllowedForOrigins', 'CACertificates', 'CACertificatesWithConstraints'):
            self.assertNotIn(name, policy)
        self.assertIs(policy.get('SSLErrorOverrideAllowed'), False)

    def test_the_policy_closes_the_om_extensions_own_pages_and_its_worker_list(self):
        """FINALB-3: the CE extension's contexts receive every password a page submits, and DevTools stays, so its pages
        (typed, opened by a tab, its toolbar popup) and chrome://serviceworker-internals (which inspects its worker) are
        blocked. The pattern is the extension's host alone: a URLBlocklist path is a literal prefix, and Chromium 154
        loaded every CE page under ".../*" (scratch runs, fix8-host-report.md in the PES #137 evidence)."""
        import base64
        import hashlib
        import om_browser_native
        key = json.loads((ROOT / 'kit/browser/extension/manifest.json').read_text())['key']
        digest = hashlib.sha256(base64.b64decode(key)).hexdigest()[:32]
        extension_id = ''.join(chr(ord('a') + int(c, 16)) for c in digest)
        self.assertEqual(extension_id, om_browser_native.EXTENSION_ID)
        blocked = json.loads((ROOT / 'kit/templates/chromium-policy-om-browser.json').read_text())['URLBlocklist']
        self.assertIn('chrome-extension://' + extension_id, blocked)
        self.assertIn('chrome://serviceworker-internals', blocked)
        self.assertEqual([b for b in blocked if b.startswith('chrome-extension://') and '/' in b[len('chrome-extension://'):]],
                         [], 'no path in an extension pattern')

    def test_the_native_messaging_template_is_not_staged_as_a_unit(self):
        import om_browser, om_browser_download_cap as cap
        self.assertFalse([k for k in om_browser.documents(ROOT / 'kit/templates', 62.8) if 'native-messaging' in k])
        docs = inst.browser_documents(ROOT / 'kit/templates', 62.8)
        self.assertEqual([k for k in docs if not k.startswith(('/etc/systemd/', '/etc/sysusers.d/', '/etc/tmpfiles.d/'))],
                         [str(cap.UDEV_RULE_PATH),
                          str(inst.NATIVE_MESSAGING_MANIFEST), str(inst.BROWSER_POLICY)])

    def test_the_release_enables_and_starts_nothing_of_om_browser(self):
        for argv in (c for c in self.configure() if c[0] != 'write'):
            self.assertFalse([w for w in argv if w.startswith('om-browser')], argv)

    def test_the_vault_broker_units_are_staged_and_none_is_started(self):
        # PES #149: the relay's confirmation socket and service and the adoption oneshot join the broker's units.
        # Staging enables nothing: vault configure enables the sockets, and adoption runs only when started.
        docs = inst.secrets_documents(ROOT / 'kit/templates')
        self.assertEqual(sorted(docs), ['/etc/systemd/system/' + name for name in sorted(
            ('om-secrets-broker.socket', 'om-secrets-broker@.service', 'om-secrets-relay.socket',
             'om-secrets-relay@.service', 'om-pm-adopt.service'))])
        for path, text in docs.items():
            self.assertEqual(text, (ROOT / 'kit/templates' / pathlib.Path(path).name).read_text())
        import om_release
        with patch.object(om_release, 'visible_memory_gib', return_value=78.0):
            generated = om_release.generated_documents('dev')
        self.assertLessEqual(set(docs), set(generated))
        calls = self.configure()
        self.assertEqual({c[1]: c[2] for c in calls if c[0] == 'write' and c[1] in docs}, docs, 'every release writes them')
        for argv in (c for c in calls if c[0] != 'write'):
            self.assertFalse([w for w in argv if w.startswith(('om-secrets', 'om-pm-adopt'))], argv)

    def test_the_plan_lists_the_browser_files_and_leaves_the_slice_out_when_memory_is_unknown(self):
        import om_release
        with patch.object(om_release, 'visible_memory_gib', side_effect=OSError('no /proc')):
            docs = om_release.generated_documents('dev')
        self.assertIn('/etc/systemd/system/om-browser.service', docs)
        self.assertNotIn('/etc/systemd/system/om-browser.slice', docs)
        with patch.object(om_release, 'visible_memory_gib', return_value=78.0):
            docs = om_release.generated_documents('dev')
        self.assertIn('MemoryMax=11G', docs['/etc/systemd/system/om-browser.slice'])
        self.assertIn('/etc/chromium/native-messaging-hosts/com.example.om_browser.json', docs)
        import om_browser_download_cap as cap
        self.assertIn(str(cap.MOUNT_UNIT_PATH), docs)
        self.assertIn(str(cap.UDEV_RULE_PATH), docs)


class RulesLinkInstallTests(links.LinkFixture):
    def test_unpack_and_install_with_and_without_link(self):
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        base = {'VERSION': '5.0.0\n', 'AGENTS.md': 'rules\n', 'kit/lib/om_demo.py': 'V = 1\n',
                'kit/lib/om_install.py': 'DOCKER_FREE_DEV_KIT = True\n',
                'kit/bin/omctl': '#!/usr/bin/env python3\nprint("ok")\n',
                **{'docs/' + n: 'Policy\n' for n in inst._inventory.RUNTIME_POLICY_DOCUMENTS}}
        for label, extra, symlink in (('link', {}, ('CLAUDE.md', 'AGENTS.md')), ('regular', {'CLAUDE.md': '@AGENTS.md\n'}, None)):
            with self.subTest(label=label):
                repo = self.make_repo({**base, **extra}, symlink=symlink)
                os.chmod(repo / 'kit/bin/omctl', 0o755)
                git(repo, 'add', 'kit/bin/omctl')
                git(repo, 'commit', '-q', '--allow-empty', '-m', 'exec bit')
                head = git(repo, 'rev-parse', 'HEAD').stdout.strip()
                out = tmp / ('out-' + label)
                chmods, real_chmod = [], os.chmod
                with patch.object(pt.os, 'chmod', side_effect=lambda p, m, *a, **k: (chmods.append(pathlib.Path(p)), real_chmod(p, m, *a, **k))[1]):
                    pt.materialize(repo, head, out, as_root=False)
                self.assertEqual((out / 'CLAUDE.md').is_symlink(), symlink is not None)
                if symlink is not None:
                    self.assertEqual(os.readlink(out / 'CLAUDE.md'), 'AGENTS.md')
                    self.assertNotIn(out / 'CLAUDE.md', chmods)
                else:
                    self.assertEqual((out / 'CLAUDE.md').read_bytes(), b'@AGENTS.md\n')
                mode_before = stat.S_IMODE((out / 'AGENTS.md').lstat().st_mode)
                self.assertNotIn('CLAUDE.md', inst.source_files(out / 'kit'))
                dest, bindir = tmp / ('inst-' + label), tmp / ('bin-' + label)
                bindir.mkdir()
                with (patch.object(inst, 'KIT', out / 'kit'), patch.object(inst, 'DEST', dest),
                      patch.object(inst, 'ROLLBACK', tmp / ('rb-' + label)), patch.object(inst, 'BINDIR', bindir)):
                    inst._sync_source('dev')
                self.assertEqual((dest / 'lib/om_demo.py').read_text(), 'V = 1\n')
                self.assertFalse((dest / 'CLAUDE.md').exists() or (dest / 'CLAUDE.md').is_symlink())
                self.assertEqual((out / 'AGENTS.md').read_bytes(), b'rules\n')
                self.assertEqual(stat.S_IMODE((out / 'AGENTS.md').lstat().st_mode), mode_before)


class NotInstalledTests(unittest.TestCase):
    """OM Browser's engine and extension test harnesses stay in the repository: the copy and the change list
    skip them alike, so the installed manifest and integrity never expect them."""

    def kit(self, d):
        kit = pathlib.Path(d) / 'kit'
        policies = pathlib.Path(d) / 'docs'
        policies.mkdir()
        for policy in inst._inventory.RUNTIME_POLICY_DOCUMENTS:
            (policies / policy).parent.mkdir(parents=True, exist_ok=True)
            (policies / policy).write_text('Fixture runtime policy.\n')
        for rel, text in (('lib/om_install.py', 'DOCKER_FREE_DEV_KIT = True\n'),
                          ('lib/om_x.py', 'X = 1\n'), ('browser/engine/package.json', '{}'),
                          ('browser/engine/engine.js', '//'), ('browser/engine/test/fake-browser.js', '//'),
                          ('browser/engine/test/live/launcher.js', '//'), ('browser/extension/manifest.json', '{}'),
                          ('browser/extension/lib/common.js', '//'), ('browser/extension/test/index.js', '//'),
                          ('browser/extension/test/fixtures/forms.json', '{}')):
            (kit / rel).parent.mkdir(parents=True, exist_ok=True)
            (kit / rel).write_text(text)
        return kit

    def test_the_copy_leaves_the_engine_tests_out_of_the_tree_and_its_manifest(self):
        with tempfile.TemporaryDirectory() as d:
            kit, dest, bindir = self.kit(d), pathlib.Path(d) / 'installed', pathlib.Path(d) / 'bin'
            bindir.mkdir()
            previous_umask = os.umask(0o077)
            try:
                with patch.object(inst, 'KIT', kit), patch.object(inst, 'DEST', dest), \
                     patch.object(inst, 'ROLLBACK', pathlib.Path(d) / 'rollback'), patch.object(inst, 'BINDIR', bindir), \
                     patch.object(inst, 'release_document', return_value={'version': '9.9.9'}):
                    inst._sync_source('dev')
            finally:
                os.umask(previous_umask)
            self.assertEqual((dest / 'docs').stat().st_mode & 0o777, 0o755)
            for name in inst._inventory.RUNTIME_POLICY_DOCUMENTS:
                path = dest / 'docs' / name
                self.assertEqual(path.parent.stat().st_mode & 0o777, 0o755, name)
                self.assertEqual(path.stat().st_mode & 0o777, 0o644, name)
            self.assertTrue((dest / 'browser/engine/engine.js').is_file())
            self.assertTrue((dest / 'browser/extension/lib/common.js').is_file())
            self.assertFalse((dest / 'browser/engine/test').exists())
            self.assertFalse((dest / 'browser/extension/test').exists())
            manifest = json.loads((dest / inst.MANIFEST_FILE).read_text())
            self.assertIn('browser/engine/package.json', manifest)
            self.assertIn('browser/extension/manifest.json', manifest)
            self.assertFalse([k for k in manifest if k.startswith(('browser/engine/test', 'browser/extension/test'))])
            self.assertEqual(inst.changed_paths(kit=kit, manifest=manifest), {'new': [], 'changed': [], 'removed': []})

    def test_runtime_policy_folder_cannot_be_a_symlink(self):
        with tempfile.TemporaryDirectory() as d:
            kit = self.kit(d)
            folder = kit.parent / 'docs/agents'
            alias = kit.parent / 'policy-alias'
            folder.rename(alias)
            folder.symlink_to(alias, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, 'Runtime policy source directory must not be a symlink'):
                inst.policy_sources(kit, required=True)

    def test_every_non_utf8_installable_kit_file_is_registered_as_binary(self):
        kit = ROOT / 'kit'
        missing = []
        for source in kit.rglob('*'):
            relative = source.relative_to(kit)
            if '__pycache__' in relative.parts or inst.not_installed(relative) or not source.is_file():
                continue
            if relative.as_posix() in inst.BINARY_ASSETS:
                continue
            try:
                source.read_text(encoding='utf-8')
            except UnicodeDecodeError:
                missing.append(relative.as_posix())
        self.assertFalse(missing, 'Add these non-UTF-8 kit files to BINARY_ASSETS\n'
                         + '\n'.join(sorted(missing)))

    def test_workboard_font_installs_byte_identical(self):
        relative = 'browser/ui/static/fonts/SourceCodeVF-Upright.ttf.woff2'
        font = (ROOT / 'kit' / relative).read_bytes()
        with tempfile.TemporaryDirectory() as d:
            kit, dest, bindir = self.kit(d), pathlib.Path(d) / 'installed', pathlib.Path(d) / 'bin'
            bindir.mkdir()
            source = kit / relative
            source.parent.mkdir(parents=True)
            source.write_bytes(font)
            with patch.object(inst, 'KIT', kit), patch.object(inst, 'DEST', dest), \
                 patch.object(inst, 'BINDIR', bindir), \
                 patch.object(inst, 'release_document', return_value={'version': '9.9.9'}):
                inst._sync_source('dev')
            installed = dest / relative
            self.assertEqual(installed.read_bytes(), font)
            self.assertEqual(stat.S_IMODE(installed.stat().st_mode), 0o644)

    def test_only_those_folders_are_left_out(self):
        self.assertEqual(inst.NOT_INSTALLED, ('browser/engine/test', 'browser/extension/test'))
        for rel in ('browser/engine/test', 'browser/engine/test/live/launcher.js', 'browser/extension/test',
                    'browser/extension/test/fixtures/forms.json'):
            self.assertTrue(inst.not_installed(rel), rel)
        for rel in ('browser/engine/engine.js', 'browser/engine/testing.js', 'lib/test/x.py', 'browser/engine',
                    'browser/extension', 'browser/extension/content.js', 'browser/extension/lib/fields.js'):
            self.assertFalse(inst.not_installed(rel), rel)

    def test_nothing_installed_loads_a_left_out_folder(self):
        """What the release copies must run without the test folders: no require, import, importScripts or
        page script reaches into them, and the extension's manifest names none of their files."""
        loads = re.compile(r"""(?:require\(|import\s*\(|from\s+|importScripts\([^)]*|src=)\s*['"](?:\./|\.\./)*test/""")
        kit = ROOT / 'kit'
        checked = 0
        for path in sorted((kit / 'browser').rglob('*')):
            rel = path.relative_to(kit)
            if not path.is_file() or 'node_modules' in rel.parts or inst.not_installed(str(rel)):
                continue
            if path.suffix in ('.js', '.html', '.mjs', '.cjs'):
                checked += 1
                self.assertIsNone(loads.search(path.read_text()), str(rel))
        self.assertGreater(checked, 5)
        manifest = json.loads((kit / 'browser/extension/manifest.json').read_text())
        named = [manifest['background']['service_worker']]
        named += [f for cs in manifest['content_scripts'] for f in cs['js']]
        for rel in named:
            self.assertFalse(inst.not_installed('browser/extension/' + rel), rel)
            self.assertTrue((kit / 'browser/extension' / rel).is_file(), rel)


class StaleUnitCleanupTests(unittest.TestCase):
    """Mocked. Releases disable, stop and remove stale om-*.{service,timer,socket,path} units
    and stale om-*.{service,socket,timer}.d drop-in directories per role."""

    def test_dev_role_removes_stale_units_and_dropins_and_preserves_managed_and_foreign(self):
        with tempfile.TemporaryDirectory() as tmp:
            unit_dir = pathlib.Path(tmp)
            keep_managed = ('om-monitor.timer', 'om-monitor.service', 'om-hermes.service',
                            'om-hermes-env.path', 'om-browser-controller.socket', 'om-gov-admission.socket',
                            'om-phone.socket', 'om-preview-local-expire.timer', 'om-postgresql-dev.service')
            keep_foreign = ('sshd.service', 'orca-serve.service', 'nginx.service', 'custom.timer',
                            'custom.socket', 'custom.path')
            stale = ('om-obsolete.service', 'om-obsolete.timer', 'om-obsolete.socket', 'om-obsolete.path',
                     'om-retired-worker.service')
            for name in (*keep_managed, *keep_foreign, *stale):
                (unit_dir / name).write_text('[Unit]\nDescription=test\n')
            stale_dropins = ('om-obsolete.service.d', 'om-obsolete.socket.d', 'om-obsolete.timer.d')
            for dname in stale_dropins:
                (unit_dir / dname).mkdir()
            owner_stale_dropin = unit_dir / 'om-obsolete-owner.service.d'
            owner_stale_dropin.mkdir()
            (owner_stale_dropin / 'override.conf').write_text('[Unit]\n# owner drop-in\n')
            keep_dropins = ('om-browser-controller.service.d',
                            'om-gov-admission.socket.d', 'om-monitor.timer.d',
                            'om-workloads.slice.d', 'sshd.service.d')
            for dname in keep_dropins:
                ddir = unit_dir / dname
                ddir.mkdir()
                (ddir / 'override.conf').write_text('[Unit]\n')
            outside = unit_dir / 'outside-target'
            outside.mkdir()
            (outside / 'keep.conf').write_text('keep\n')
            (unit_dir / 'om-linked.service.d').symlink_to(outside)
            calls = []
            import om_manage
            with patch.object(inst, 'DEST', ROOT / 'kit'), \
                 patch.object(om_manage, 'STATE', unit_dir / 'no-install-files.json'), \
                 patch.object(inst, 'capture', side_effect=lambda argv, **k: (calls.append(list(argv)), (0, ''))[1]), \
                 contextlib.redirect_stdout(io.StringIO()):
                removed = inst.cleanup_stale_units('dev', unit_dir=unit_dir, preview_reg=unit_dir / 'no-previews')
            self.assertEqual(removed, [
                'om-obsolete.timer', 'om-obsolete.path', 'om-obsolete.socket',
                'om-obsolete.service', 'om-retired-worker.service',
                'om-obsolete.service.d', 'om-obsolete.socket.d', 'om-obsolete.timer.d',
            ])
            self.assertEqual(calls, [
                ['systemctl', 'disable', '--now', 'om-obsolete.timer'],
                ['systemctl', 'stop', 'om-obsolete.timer'],
                ['systemctl', 'disable', '--now', 'om-obsolete.path'],
                ['systemctl', 'stop', 'om-obsolete.path'],
                ['systemctl', 'disable', '--now', 'om-obsolete.socket'],
                ['systemctl', 'stop', 'om-obsolete.socket'],
                ['systemctl', 'disable', '--now', 'om-obsolete.service'],
                ['systemctl', 'stop', 'om-obsolete.service'],
                ['systemctl', 'disable', '--now', 'om-retired-worker.service'],
                ['systemctl', 'stop', 'om-retired-worker.service'],
            ])
            for name in (*stale, *stale_dropins):
                self.assertFalse((unit_dir / name).exists(), name)
            self.assertEqual((owner_stale_dropin / 'override.conf').read_text(), '[Unit]\n# owner drop-in\n')
            for name in (*keep_managed, *keep_foreign):
                self.assertTrue((unit_dir / name).exists(), name)
            for dname in keep_dropins:
                self.assertTrue((unit_dir / dname / 'override.conf').is_file(), dname)
            self.assertTrue((unit_dir / 'om-linked.service.d').is_symlink())
            self.assertTrue((outside / 'keep.conf').is_file())

    def test_configure_units_runs_stale_cleanup_before_daemon_reload(self):
        import om_manage
        with tempfile.TemporaryDirectory() as tmp:
            unit_dir = pathlib.Path(tmp)
            (unit_dir / 'om-stale.timer').write_text('[Timer]\n')
            (unit_dir / 'om-stale.service').write_text('[Service]\n')
            events = []
            with patch.object(inst, 'SYSTEMD_DIR', unit_dir), \
                 patch.object(inst, 'DEST', ROOT / 'kit'), \
                 patch.object(om_manage, 'STATE', unit_dir / 'no-install-files.json'), \
                 patch.object(inst, 'visible_memory_gib', return_value=62.8), \
                 patch.object(inst, 'managed_write', return_value=False), \
                 patch.object(inst, 'quiet'), \
                 patch.object(inst, 'run', side_effect=lambda argv, **k: events.append(list(argv))), \
                 patch.object(inst, 'capture', side_effect=lambda argv, **k: (
                     events.append(list(argv)),
                     (0, ''),
                 )[1]), \
                 contextlib.redirect_stdout(io.StringIO()):
                inst.configure_units()
            self.assertFalse((unit_dir / 'om-stale.timer').exists())
            self.assertFalse((unit_dir / 'om-stale.service').exists())
            self.assertLess(events.index(['systemctl', 'disable', '--now', 'om-stale.timer']),
                            events.index(['systemctl', 'daemon-reload']))

    def test_unknown_role_and_missing_unit_dir(self):
        with self.assertRaisesRegex(ValueError, 'Unknown role'):
            inst.managed_units('unknown')
        with self.assertRaisesRegex(ValueError, 'Unknown role'):
            inst.cleanup_stale_units('unknown')
        with tempfile.TemporaryDirectory() as tmp:
            missing = pathlib.Path(tmp) / 'absent'
            with patch.object(inst, 'capture', side_effect=AssertionError('must not invoke systemctl')):
                self.assertEqual(inst.cleanup_stale_units('dev', unit_dir=missing), [])

    def test_dev_cleanup_preserves_registered_preview_units_and_dropins(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            unit_dir = base / 'systemd'
            unit_dir.mkdir()
            preview_reg = base / 'preview-local'
            preview_reg.mkdir()
            (preview_reg / 'demo.json').write_text(json.dumps({'id': 'demo', 'port': 18080}) + '\n')
            (unit_dir / 'om-preview-demo.service').write_text('[Unit]\nDescription=live preview\n')
            (unit_dir / 'om-preview-demo.service.d').mkdir()
            (unit_dir / 'om-preview-demo.service.d' / 'override.conf').write_text('[Service]\n')
            (unit_dir / 'om-preview-orphan.service').write_text('[Unit]\nDescription=orphan preview\n')
            (unit_dir / 'om-preview-orphan.service.d').mkdir()
            (unit_dir / 'om-preview-orphan-owner.service.d').mkdir()
            (unit_dir / 'om-preview-orphan-owner.service.d' / 'override.conf').write_text('[Service]\n# owner\n')
            calls = []
            import om_manage
            with patch.object(inst, 'DEST', ROOT / 'kit'), \
                 patch.object(om_manage, 'STATE', base / 'no-install-files.json'), \
                 patch.object(inst, 'capture', side_effect=lambda argv, **k: (calls.append(list(argv)), (0, ''))[1]), \
                 contextlib.redirect_stdout(io.StringIO()):
                removed = inst.cleanup_stale_units('dev', unit_dir=unit_dir, preview_reg=preview_reg)
            self.assertEqual(removed, ['om-preview-orphan.service', 'om-preview-orphan.service.d'])
            self.assertTrue((unit_dir / 'om-preview-demo.service').is_file())
            self.assertTrue((unit_dir / 'om-preview-demo.service.d' / 'override.conf').is_file())
            self.assertFalse((unit_dir / 'om-preview-orphan.service').exists())
            self.assertFalse((unit_dir / 'om-preview-orphan.service.d').exists())
            self.assertEqual((unit_dir / 'om-preview-orphan-owner.service.d' / 'override.conf').read_text(),
                             '[Service]\n# owner\n')
            self.assertFalse(any('om-preview-demo' in arg for argv in calls for arg in argv))

    def test_dev_cleanup_fails_closed_when_preview_registry_is_unreadable_or_corrupt(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            unit_dir = base / 'systemd'
            unit_dir.mkdir()
            (unit_dir / 'om-preview-demo.service').write_text('[Unit]\n')
            (unit_dir / 'om-obsolete.service').write_text('[Unit]\n')
            preview_reg = base / 'preview-local'
            preview_reg.mkdir()
            (preview_reg / 'corrupt.json').write_text('{not valid json\n')
            out = io.StringIO()
            with patch.object(inst, 'DEST', ROOT / 'kit'), \
                 patch.object(inst, 'capture', side_effect=AssertionError('must fail closed without systemctl')), \
                 contextlib.redirect_stdout(out):
                removed = inst.cleanup_stale_units('dev', unit_dir=unit_dir, preview_reg=preview_reg)
            self.assertEqual(removed, [])
            self.assertIn('Skipping stale-unit cleanup', out.getvalue())
            self.assertTrue((unit_dir / 'om-preview-demo.service').is_file())
            self.assertTrue((unit_dir / 'om-obsolete.service').is_file())

            # Unreadable directory (OSError) also fails closed.
            out2 = io.StringIO()
            with patch.object(inst, 'DEST', ROOT / 'kit'), \
                 patch.object(inst, '_preview_dev_units', side_effect=PermissionError('denied')), \
                 patch.object(inst, 'capture', side_effect=AssertionError('must fail closed without systemctl')), \
                 contextlib.redirect_stdout(out2):
                removed2 = inst.cleanup_stale_units('dev', unit_dir=unit_dir, preview_reg=preview_reg)
            self.assertEqual(removed2, [])
            self.assertIn('Skipping stale-unit cleanup', out2.getvalue())
            self.assertTrue((unit_dir / 'om-preview-demo.service').is_file())

    def test_cleanup_fails_closed_when_managed_ledger_is_unreadable_or_corrupt(self):
        import om_manage
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            unit_dir = base / 'systemd'
            unit_dir.mkdir()
            (unit_dir / 'om-obsolete.service').write_text('[Unit]\n')
            state = base / 'install-files.json'
            state.write_text('{not valid json\n')
            out = io.StringIO()
            with patch.object(inst, 'DEST', ROOT / 'kit'), \
                 patch.object(om_manage, 'STATE', state), \
                 patch.object(inst, 'capture', side_effect=AssertionError('must fail closed without systemctl')), \
                 contextlib.redirect_stdout(out):
                removed = inst.cleanup_stale_units('dev', unit_dir=unit_dir, preview_reg=base / 'no-previews')
            self.assertEqual(removed, [])
            self.assertIn('cannot read managed file ledger', out.getvalue())
            self.assertTrue((unit_dir / 'om-obsolete.service').is_file())

    def test_recorded_stale_units_and_dropins_honor_replace_ledger_and_symlinks(self):
        import om_manage
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            unit_dir = base / 'systemd'
            unit_dir.mkdir()
            state = base / 'install-files.json'
            rollback = base / 'rollback'
            stock_unit = unit_dir / 'om-retired-stock.service'
            edited_unit = unit_dir / 'om-monitor-om.service'
            edited_unit_drop = unit_dir / 'om-monitor-om.service.d'
            edited_unit_drop.mkdir()
            (edited_unit_drop / 'override.conf').write_text('[Service]\n# owner override\n')
            drop_dir = unit_dir / 'om-old-drop.service.d'
            drop_dir.mkdir()
            edited_drop = drop_dir / '10-managed.conf'
            unrecorded = unit_dir / 'om-unrecorded.service'
            unrecorded.write_text('[Unit]\nDescription=unrecorded\n')
            outside = base / 'outside'
            outside.mkdir()
            (outside / 'keep.conf').write_text('keep\n')
            (unit_dir / 'om-linked.service.d').symlink_to(outside)

            with patch.object(om_manage, 'STATE', state), patch.object(om_manage, 'ROLLBACK', rollback):
                om_manage.managed_write(stock_unit, '[Unit]\nDescription=stock\n')
                om_manage.managed_write(edited_unit, '[Unit]\nDescription=stock-om\n')
                om_manage.managed_write(edited_drop, '[Service]\nEnvironment=STOCK=1\n')
            edited_unit.write_text('[Unit]\nDescription=owner-edited-om\n')
            edited_drop.write_text('[Service]\nEnvironment=OWNER=1\n')

            # Pass 1: decline REPLACE -> unedited & unrecorded removed; hand-edited unit & drop-in retained.
            calls1 = []
            def fake_capture1(argv, **k):
                calls1.append((list(argv), (unit_dir / argv[-1]).exists()))
                return (0, '')
            with patch.object(inst, 'DEST', ROOT / 'kit'), \
                 patch.object(om_manage, 'STATE', state), \
                 patch.object(om_manage, 'ROLLBACK', rollback), \
                 patch.object(inst, 'capture', side_effect=fake_capture1), \
                 patch.object(om_manage.sys.stdin, 'isatty', return_value=True), \
                 patch('builtins.input', return_value=''), \
                 contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                removed1 = inst.cleanup_stale_units('dev', unit_dir=unit_dir, preview_reg=base / 'no-previews')
            self.assertEqual(removed1, ['om-retired-stock.service', 'om-unrecorded.service'])
            self.assertFalse(stock_unit.exists())
            self.assertFalse(unrecorded.exists())
            self.assertTrue(edited_unit.exists())
            self.assertTrue((edited_unit_drop / 'override.conf').is_file())
            self.assertTrue(edited_drop.exists())
            self.assertTrue((unit_dir / 'om-linked.service.d').is_symlink())
            self.assertTrue((outside / 'keep.conf').is_file())
            # Hand-edited unit was NOT disabled or stopped on decline.
            self.assertFalse(any('om-monitor-om.service' in argv for argv, _ in calls1))
            # Unedited recorded unit was disabled/stopped while file still existed.
            self.assertIn((['systemctl', 'disable', '--now', 'om-retired-stock.service'], True), calls1)
            self.assertEqual(sorted(json.loads(state.read_text())), sorted([str(edited_unit), str(edited_drop)]))

            # Pass 2: accept REPLACE -> stop/disable before unlink, rollback saved, ledger cleared;
            # empty drop-in dir removed, non-empty drop-in with unrecorded owner override preserved.
            calls2 = []
            def fake_capture2(argv, **k):
                calls2.append((list(argv), (unit_dir / argv[-1]).exists()))
                return (0, '')
            with patch.object(inst, 'DEST', ROOT / 'kit'), \
                 patch.object(om_manage, 'STATE', state), \
                 patch.object(om_manage, 'ROLLBACK', rollback), \
                 patch.object(inst, 'capture', side_effect=fake_capture2), \
                 patch.object(om_manage.sys.stdin, 'isatty', return_value=True), \
                 patch('builtins.input', return_value='REPLACE'), \
                 contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                removed2 = inst.cleanup_stale_units('dev', unit_dir=unit_dir, preview_reg=base / 'no-previews')
            self.assertEqual(removed2, ['om-monitor-om.service', 'om-old-drop.service.d'])
            self.assertIn((['systemctl', 'disable', '--now', 'om-monitor-om.service'], True), calls2)
            self.assertIn((['systemctl', 'stop', 'om-monitor-om.service'], True), calls2)
            self.assertFalse(edited_unit.exists())
            self.assertEqual((edited_unit_drop / 'override.conf').read_text(), '[Service]\n# owner override\n')
            self.assertFalse(drop_dir.exists())
            self.assertEqual(json.loads(state.read_text()), {})
            self.assertEqual(len(list(rollback.glob('*-om-monitor-om.service'))), 1)
            self.assertEqual(len(list(rollback.glob('*-10-managed.conf'))), 1)
            self.assertTrue((unit_dir / 'om-linked.service.d').is_symlink())
            self.assertTrue((outside / 'keep.conf').is_file())

            # Recorded symlinked stale unit is refused without calling systemctl or unlinking.
            victim = base / 'victim.service'
            victim.write_text('[Unit]\n')
            sym_unit = unit_dir / 'om-sym.service'
            sym_unit.symlink_to(victim)
            state.write_text(json.dumps({str(sym_unit): '0' * 64}) + '\n')
            with patch.object(inst, 'DEST', ROOT / 'kit'), \
                 patch.object(om_manage, 'STATE', state), \
                 patch.object(inst, 'capture', side_effect=AssertionError('must not stop symlink')):
                with self.assertRaisesRegex(ValueError, 'symlink'):
                    inst.cleanup_stale_units('dev', unit_dir=unit_dir, preview_reg=base / 'no-previews')
            self.assertTrue(sym_unit.is_symlink())
            self.assertTrue(victim.exists())

    def test_stale_dropins_preserve_unrecorded_owner_files_on_dev_and_repeat_runs(self):
        import om_manage
        for role in ('dev',):
            with self.subTest(role=role), tempfile.TemporaryDirectory() as tmp:
                base = pathlib.Path(tmp)
                unit_dir = base / 'systemd'
                unit_dir.mkdir()
                state = base / 'install-files.json'
                rollback = base / 'rollback'

                empty_dir = unit_dir / 'om-empty.service.d'
                empty_dir.mkdir()
                owner_only_dir = unit_dir / 'om-owner-only.service.d'
                owner_only_dir.mkdir()
                owner_only_file = owner_only_dir / '99-owner.conf'
                owner_only_file.write_text('[Service]\n# owner only\n')

                mixed_dir = unit_dir / 'om-mixed.service.d'
                mixed_dir.mkdir()
                mixed_stock = mixed_dir / '10-stock.conf'
                mixed_edited = mixed_dir / '20-edited.conf'
                mixed_owner = mixed_dir / '99-owner.conf'
                mixed_owner.write_text('[Service]\n# owner sibling\n')

                managed_only_dir = unit_dir / 'om-managed-only.service.d'
                managed_only_dir.mkdir()
                managed_only_edited = managed_only_dir / '10-managed.conf'

                with patch.object(om_manage, 'STATE', state), patch.object(om_manage, 'ROLLBACK', rollback):
                    om_manage.managed_write(mixed_stock, '[Service]\nEnvironment=STOCK=1\n')
                    om_manage.managed_write(mixed_edited, '[Service]\nEnvironment=OLD=1\n')
                    om_manage.managed_write(managed_only_edited, '[Service]\nEnvironment=OLD2=1\n')
                mixed_edited.write_text('[Service]\nEnvironment=OWNER_EDITED=1\n')
                managed_only_edited.write_text('[Service]\nEnvironment=OWNER_EDITED2=1\n')

                def run_cleanup(answer, allow_prompt=True):
                    kwargs = {'preview_reg': base / 'no-previews'} if role == 'dev' else {}
                    with contextlib.ExitStack() as stack:
                        stack.enter_context(patch.object(inst, 'DEST', ROOT / 'kit'))
                        stack.enter_context(patch.object(om_manage, 'STATE', state))
                        stack.enter_context(patch.object(om_manage, 'ROLLBACK', rollback))
                        stack.enter_context(patch.object(inst, 'capture', return_value=(0, '')))
                        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
                        if allow_prompt:
                            stack.enter_context(patch.object(om_manage.sys.stdin, 'isatty', return_value=True))
                            stack.enter_context(patch('builtins.input', return_value=answer))
                        else:
                            stack.enter_context(patch.object(om_manage, 'offer', side_effect=AssertionError('must not prompt')))
                        return inst.cleanup_stale_units(role, unit_dir=unit_dir, **kwargs)

                # Pass 1 (decline REPLACE): empty dir & stock recorded child removed; edited recorded & all owner files stay.
                removed1 = run_cleanup('')
                self.assertEqual(removed1, ['om-empty.service.d'])
                self.assertFalse(empty_dir.exists())
                self.assertFalse(mixed_stock.exists())
                self.assertEqual(mixed_edited.read_text(), '[Service]\nEnvironment=OWNER_EDITED=1\n')
                self.assertEqual(mixed_owner.read_text(), '[Service]\n# owner sibling\n')
                self.assertEqual(owner_only_file.read_text(), '[Service]\n# owner only\n')
                self.assertEqual(managed_only_edited.read_text(), '[Service]\nEnvironment=OWNER_EDITED2=1\n')
                self.assertEqual(sorted(json.loads(state.read_text())), sorted([str(mixed_edited), str(managed_only_edited)]))

                # Pass 2 (accept REPLACE): recorded children removed with rollback; managed-only dir removed (now empty);
                # mixed dir and owner-only dir remain because of unrecorded owner files; ledger is empty.
                removed2 = run_cleanup('REPLACE')
                self.assertEqual(removed2, ['om-managed-only.service.d'])
                self.assertFalse(managed_only_dir.exists())
                self.assertFalse(mixed_edited.exists())
                self.assertTrue(mixed_dir.is_dir())
                self.assertEqual(mixed_owner.read_text(), '[Service]\n# owner sibling\n')
                self.assertEqual(owner_only_file.read_text(), '[Service]\n# owner only\n')
                self.assertEqual(json.loads(state.read_text()), {})
                self.assertEqual(len(list(rollback.glob('*-20-edited.conf'))), 1)
                self.assertEqual(len(list(rollback.glob('*-10-managed.conf'))), 1)

                # Pass 3 (repeat run): no prompts, no ledger entries added, unrecorded owner files still preserved.
                removed3 = run_cleanup('', allow_prompt=False)
                self.assertEqual(removed3, [])
                self.assertEqual(mixed_owner.read_text(), '[Service]\n# owner sibling\n')
                self.assertEqual(owner_only_file.read_text(), '[Service]\n# owner only\n')
                self.assertEqual(json.loads(state.read_text()), {})

                # Once the owner removes their unrecorded file, the now-empty stale drop-in dir is cleaned up.
                mixed_owner.unlink()
                removed4 = run_cleanup('', allow_prompt=False)
                self.assertEqual(removed4, ['om-mixed.service.d'])
                self.assertFalse(mixed_dir.exists())
                self.assertEqual(owner_only_file.read_text(), '[Service]\n# owner only\n')


class AgyPolicyPluginTests(unittest.TestCase):
    """Mocked. Antigravity loads global standing orders from ~/.gemini/config/plugins/om/."""

    def run_plugin(self, home):
        chowned = []
        fchowned = []
        events = []
        real_fchmod = os.fchmod
        real_replace = os.replace
        def spy_fchown(fd, u, g):
            fchowned.append((u, g))
            events.append(('fchown', fd, u, g))
        def spy_fchmod(fd, mode):
            events.append(('fchmod', fd, mode))
            return real_fchmod(fd, mode)
        def spy_replace(src, dst):
            events.append(('replace', pathlib.Path(dst)))
            return real_replace(src, dst)
        with patch.object(inst, 'HOME', home), patch.object(inst, 'DEST', ROOT / 'kit'), \
             patch.object(inst, 'uidgid', return_value=(1000, 1000)), \
             patch.object(inst.os, 'chown', side_effect=lambda p, u, g: chowned.append((pathlib.Path(p), u, g))), \
             patch.object(inst.os, 'fchown', side_effect=spy_fchown), \
             patch.object(inst.os, 'fchmod', side_effect=spy_fchmod), \
             patch.object(inst.os, 'replace', side_effect=spy_replace):
            changed = inst.agy_policy_plugin(home)
        self.fchowned = fchowned
        self.events = events
        return changed, chowned

    def test_fresh_home_installs_plugin_manifest_and_plain_markdown_rules_without_gemini_md(self):
        with tempfile.TemporaryDirectory() as d:
            home = pathlib.Path(d)
            changed, chowned = self.run_plugin(home)
            manifest = home / '.gemini/config/plugins/om/plugin.json'
            rules = home / '.gemini/config/plugins/om/rules/AGENTS.md'
            self.assertEqual(changed, [manifest, rules])
            self.assertFalse((home / '.gemini/GEMINI.md').exists(), 'agy ignores ~/.gemini/GEMINI.md')
            data = json.loads(manifest.read_text())
            self.assertEqual(data['name'], 'omctl')
            self.assertIn('/etc/om/AGENTS.md', data['description'])
            rules_text = rules.read_text()
            self.assertFalse(rules_text.startswith('---'), 'rules/AGENTS.md must be plain markdown with no frontmatter')
            templates = ROOT / 'kit/templates'
            expected = (templates / 'AGENTS.md').read_text().rstrip() + '\n\n' + (templates / 'PROFILES.md').read_text()
            non_git_cwd = home / 'analyst-root'
            non_git_cwd.mkdir()
            with contextlib.chdir(non_git_cwd):
                self.assertEqual(rules.read_text(), expected)
            self.assertEqual(stat.S_IMODE(manifest.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(rules.stat().st_mode), 0o600)
            chowned_paths = {p for p, u, g in chowned if (u, g) == (1000, 1000)}
            self.assertIn(rules.parent, chowned_paths)
            self.assertNotIn(manifest, chowned_paths)
            self.assertNotIn(rules, chowned_paths)
            self.assertEqual(self.fchowned, [(1000, 1000), (1000, 1000)])
            prev_idx = -1
            for target in (manifest, rules):
                rep_idx = next(i for i, ev in enumerate(self.events) if i > prev_idx and ev == ('replace', target))
                window = self.events[prev_idx + 1:rep_idx]
                self.assertTrue(any(ev[0] == 'fchown' and ev[2:] == (1000, 1000) for ev in window), window)
                self.assertTrue(any(ev[0] == 'fchmod' and ev[2] == 0o600 for ev in window), window)
                prev_idx = rep_idx

    def test_agy_policy_plugin_uses_real_fchown_and_fchmod_before_replace(self):
        uid, gid = os.getuid(), os.getgid()
        with tempfile.TemporaryDirectory() as d:
            home = pathlib.Path(d)
            manifest = home / '.gemini/config/plugins/om/plugin.json'
            rules = home / '.gemini/config/plugins/om/rules/AGENTS.md'
            events = []
            chowned_files = []
            real_chown = os.chown
            real_fchown = os.fchown
            real_fchmod = os.fchmod
            real_replace = os.replace
            def spy_chown(p, u, g):
                chowned_files.append(pathlib.Path(p))
                return real_chown(p, u, g)
            def spy_fchown(fd, u, g):
                events.append(('fchown', fd, u, g))
                return real_fchown(fd, u, g)
            def spy_fchmod(fd, mode):
                events.append(('fchmod', fd, mode))
                return real_fchmod(fd, mode)
            def spy_replace(src, dst):
                events.append(('replace', pathlib.Path(dst)))
                return real_replace(src, dst)
            with patch.object(inst, 'HOME', home), patch.object(inst, 'DEST', ROOT / 'kit'), \
                 patch.object(inst, 'uidgid', return_value=(uid, gid)), \
                 patch.object(inst.os, 'chown', side_effect=spy_chown), \
                 patch.object(inst.os, 'fchown', side_effect=spy_fchown), \
                 patch.object(inst.os, 'fchmod', side_effect=spy_fchmod), \
                 patch.object(inst.os, 'replace', side_effect=spy_replace):
                changed = inst.agy_policy_plugin(home)
            self.assertEqual(changed, [manifest, rules])
            self.assertNotIn(manifest, chowned_files)
            self.assertNotIn(rules, chowned_files)
            prev_idx = -1
            for target in (manifest, rules):
                rep_idx = next(i for i, ev in enumerate(events) if i > prev_idx and ev == ('replace', target))
                window = events[prev_idx + 1:rep_idx]
                self.assertTrue(any(ev[0] == 'fchown' and ev[2:] == (uid, gid) for ev in window), window)
                self.assertTrue(any(ev[0] == 'fchmod' and ev[2] == 0o600 for ev in window), window)
                st = target.lstat()
                self.assertEqual((st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)), (uid, gid, 0o600))
                prev_idx = rep_idx

    def test_atomic_without_owner_is_unchanged_and_with_owner_fchowns_before_replace(self):
        uid, gid = os.getuid(), os.getgid()
        with tempfile.TemporaryDirectory() as d:
            plain = pathlib.Path(d) / 'plain.txt'
            with patch.object(c.os, 'fchown') as no_fchown:
                c.atomic(plain, 'hello\n', 0o640)
            no_fchown.assert_not_called()
            self.assertEqual(plain.read_bytes(), b'hello\n')
            self.assertEqual(stat.S_IMODE(plain.lstat().st_mode), 0o640)

            owned = pathlib.Path(d) / 'owned.txt'
            events = []
            real_fchown = os.fchown
            real_fchmod = os.fchmod
            real_replace = os.replace
            def spy_fchown(fd, u, g):
                events.append(('fchown', u, g))
                return real_fchown(fd, u, g)
            def spy_fchmod(fd, mode):
                events.append(('fchmod', mode))
                return real_fchmod(fd, mode)
            def spy_replace(src, dst):
                events.append(('replace', pathlib.Path(dst)))
                return real_replace(src, dst)
            with patch.object(c.os, 'fchown', side_effect=spy_fchown), \
                 patch.object(c.os, 'fchmod', side_effect=spy_fchmod), \
                 patch.object(c.os, 'replace', side_effect=spy_replace):
                c.atomic(owned, 'owned\n', 0o600, owner=(uid, gid))
            self.assertEqual(owned.read_bytes(), b'owned\n')
            st = owned.lstat()
            self.assertEqual((st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)), (uid, gid, 0o600))
            rep_idx = events.index(('replace', owned))
            self.assertIn(('fchown', uid, gid), events[:rep_idx])
            self.assertIn(('fchmod', 0o600), events[:rep_idx])

    def test_idempotent_second_run_and_drift_repair(self):
        with tempfile.TemporaryDirectory() as d:
            home = pathlib.Path(d)
            self.run_plugin(home)
            manifest = home / '.gemini/config/plugins/om/plugin.json'
            rules = home / '.gemini/config/plugins/om/rules/AGENTS.md'
            before = [(f.read_bytes(), f.stat().st_mtime_ns) for f in (manifest, rules)]
            changed, _ = self.run_plugin(home)
            self.assertEqual(changed, [])
            self.assertEqual([(f.read_bytes(), f.stat().st_mtime_ns) for f in (manifest, rules)], before)
            rules.write_text('stale\n')
            changed, _ = self.run_plugin(home)
            self.assertEqual(changed, [rules])
            templates = ROOT / 'kit/templates'
            expected = (templates / 'AGENTS.md').read_text().rstrip() + '\n\n' + (templates / 'PROFILES.md').read_text()
            self.assertEqual(rules.read_text(), expected)

    def test_escaping_symlink_is_refused_without_writing(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as outside:
            home = pathlib.Path(d)
            target = pathlib.Path(outside) / 'AGENTS.md'
            target.write_text('outside\n')
            rules = home / '.gemini/config/plugins/om/rules/AGENTS.md'
            rules.parent.mkdir(parents=True)
            rules.symlink_to(target)
            with self.assertRaisesRegex(ValueError, 'escapes HOME'):
                self.run_plugin(home)
            self.assertEqual(target.read_text(), 'outside\n')

    def test_dev_configure_installs_agy_policy_plugin(self):
        class Reached(Exception):
            pass

        with tempfile.TemporaryDirectory() as d:
            home = pathlib.Path(d)
            codex = home / '.local/state/codex/config.toml'
            codex.parent.mkdir(parents=True)
            codex.write_text('check_for_update_on_startup = false\n')
            config = {'repos': ['demo'], 'writable_profiles': [], 'home_entries': []}
            with patch.object(inst, 'HOME', home), patch.object(inst, 'DEST', ROOT / 'kit'), \
                 patch.object(inst, 'dev_config_document', return_value=config), \
                 patch.object(inst, 'atomic'), patch.object(inst, 'prepare_owner_dirs'), \
                 patch.object(inst, 'append_owner'), patch.object(inst, 'configure_shell'), \
                 patch.object(inst, 'managed_write'), patch.object(inst, 'agent_policy_references'), \
                 patch.object(inst, 'claude_policy_import'), \
                 patch.object(inst, 'agy_policy_plugin', side_effect=Reached) as agy:
                with self.assertRaises(Reached):
                    inst.dev_configure()
            agy.assert_called_once_with()

    def test_stage_d_sentinel_directory_declared_in_admin_tmpfiles_and_home_stage_without_widening_var_lib(self):
        tmpfiles = (ROOT / 'kit/templates/om-admin.tmpfiles').read_text()
        self.assertIn('d /var/lib/om-hold 0755 root root -\n', tmpfiles)
        self.assertNotIn('d /var/lib/om ', tmpfiles)
        docs = inst.admin_documents(ROOT / 'kit/templates')
        self.assertIn('d /var/lib/om-hold 0755 root root -\n', docs[inst.ADMIN_TMPFILES])
        home_sh = (ROOT / 'kit/00-prepare-home.sh').read_text()
        self.assertIn('install -d -m 0700 /var/lib/om\n', home_sh)
        self.assertIn('install -d -m 0755 /var/lib/om-hold\n', home_sh)


class AgySurveySettingTests(unittest.TestCase):
    """#1378: om_install reconciles showFeedbackSurvey: false in ~/.gemini/antigravity-cli/settings.json safely."""

    def _settings_path(self, home):
        p = home / '.gemini/antigravity-cli/settings.json'
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def test_sets_false_when_missing_preserves_keys_owner_mode_and_second_install_is_noop(self):
        with tempfile.TemporaryDirectory() as d:
            home = pathlib.Path(d)
            settings = self._settings_path(home)
            initial = {
                'model': 'Gemini Neon (Medium)',
                'toolPermission': 'always-proceed',
                'trustedWorkspaces': ['/home/j3w1/dev/os'],
            }
            settings.write_text(json.dumps(initial, indent=2) + '\n', encoding='utf-8')
            os.chmod(settings, 0o640)
            st_before = settings.stat()

            chowned = []
            real_fchown = os.fchown

            def spy_fchown(fd, uid, gid):
                chowned.append((uid, gid))
                return real_fchown(fd, uid, gid)

            logs = []
            with patch.object(inst, 'HOME', home), \
                    patch.object(inst.os, 'fchown', side_effect=spy_fchown), \
                    patch.object(inst, 'echo', side_effect=logs.append):
                self.assertTrue(inst.agy_survey_setting(home))

            self.assertEqual(logs, [])
            self.assertEqual(chowned, [(st_before.st_uid, st_before.st_gid)])
            self.assertEqual(stat.S_IMODE(settings.stat().st_mode), 0o640)
            after = json.loads(settings.read_text(encoding='utf-8'))
            self.assertEqual(after, dict(initial, showFeedbackSurvey=False))

            # Second install changes nothing (bytes and mtime_ns identical).
            snap = (settings.read_bytes(), settings.stat().st_mtime_ns)
            with patch.object(inst, 'HOME', home), patch.object(inst, 'echo', side_effect=logs.append):
                self.assertFalse(inst.agy_survey_setting(home))
            self.assertEqual((settings.read_bytes(), settings.stat().st_mtime_ns), snap)
            self.assertEqual(logs, [])

    def test_preserves_existing_true_value(self):
        with tempfile.TemporaryDirectory() as d:
            home = pathlib.Path(d)
            settings = self._settings_path(home)
            raw = json.dumps({'model': 'Gemini Neon (Medium)', 'showFeedbackSurvey': True}, indent=2) + '\n'
            settings.write_text(raw, encoding='utf-8')
            snap = (settings.read_bytes(), settings.stat().st_mtime_ns)
            logs = []
            with patch.object(inst, 'HOME', home), patch.object(inst, 'echo', side_effect=logs.append):
                self.assertFalse(inst.agy_survey_setting(home))
            self.assertEqual((settings.read_bytes(), settings.stat().st_mtime_ns), snap)
            self.assertEqual(logs, [])

    def test_retries_once_when_file_changes_between_read_and_replace(self):
        with tempfile.TemporaryDirectory() as d:
            home = pathlib.Path(d)
            settings = self._settings_path(home)
            settings.write_text(json.dumps({'model': 'v1'}) + '\n', encoding='utf-8')
            real_lstat = os.lstat
            calls = [0]

            def racing_lstat(path, *args, **kwargs):
                if pathlib.Path(path) == settings and calls[0] == 0:
                    calls[0] += 1
                    # Simulate agy atomically rewriting settings.json with a new key before our replace.
                    alt = settings.with_name('settings.json.agy')
                    alt.write_text(json.dumps({'model': 'v2', 'trustedWorkspaces': ['/w']}) + '\n', encoding='utf-8')
                    os.replace(alt, settings)
                return real_lstat(path, *args, **kwargs)

            logs = []
            with patch.object(inst, 'HOME', home), \
                    patch.object(inst.os, 'lstat', side_effect=racing_lstat), \
                    patch.object(inst, 'echo', side_effect=logs.append):
                self.assertTrue(inst.agy_survey_setting(home))

            self.assertEqual(calls[0], 1)
            self.assertEqual(logs, [])
            after = json.loads(settings.read_text(encoding='utf-8'))
            self.assertEqual(after, {'model': 'v2', 'trustedWorkspaces': ['/w'], 'showFeedbackSurvey': False})
            self.assertEqual([p.name for p in settings.parent.iterdir()], ['settings.json'])

    def test_leaves_file_untouched_and_logs_once_if_file_changes_twice(self):
        with tempfile.TemporaryDirectory() as d:
            home = pathlib.Path(d)
            settings = self._settings_path(home)
            settings.write_text(json.dumps({'model': 'v1'}) + '\n', encoding='utf-8')
            real_lstat = os.lstat
            calls = [0]

            def always_racing_lstat(path, *args, **kwargs):
                if pathlib.Path(path) == settings:
                    calls[0] += 1
                    alt = settings.with_name(f'settings.json.agy.{calls[0]}')
                    alt.write_text(json.dumps({'model': f'v{calls[0] + 1}'}) + '\n', encoding='utf-8')
                    os.replace(alt, settings)
                return real_lstat(path, *args, **kwargs)

            logs = []
            with patch.object(inst, 'HOME', home), \
                    patch.object(inst.os, 'lstat', side_effect=always_racing_lstat), \
                    patch.object(inst, 'echo', side_effect=logs.append):
                self.assertFalse(inst.agy_survey_setting(home))

            self.assertEqual(calls[0], 2)
            self.assertEqual(len(logs), 1)
            self.assertIn('changed while updating', logs[0])
            self.assertEqual(json.loads(settings.read_text(encoding='utf-8')), {'model': 'v3'})
            self.assertEqual([p.name for p in settings.parent.iterdir()], ['settings.json'])

    def test_missing_unreadable_or_non_object_touches_nothing_and_logs_one_line(self):
        # Missing file
        with tempfile.TemporaryDirectory() as d:
            home = pathlib.Path(d)
            logs = []
            with patch.object(inst, 'HOME', home), patch.object(inst, 'echo', side_effect=logs.append):
                self.assertFalse(inst.agy_survey_setting(home))
            self.assertFalse((home / '.gemini/antigravity-cli/settings.json').exists())
            self.assertEqual(len(logs), 1)

        # Unreadable file (symlink refused by O_NOFOLLOW)
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as outside:
            home = pathlib.Path(d)
            target = pathlib.Path(outside) / 'settings.json'
            target.write_text('{"model": "x"}\n', encoding='utf-8')
            settings = self._settings_path(home)
            settings.symlink_to(target)
            logs = []
            with patch.object(inst, 'HOME', home), patch.object(inst, 'echo', side_effect=logs.append):
                self.assertFalse(inst.agy_survey_setting(home))
            self.assertEqual(target.read_text(encoding='utf-8'), '{"model": "x"}\n')
            self.assertEqual(len(logs), 1)

        # Non-object JSON (array) and invalid JSON
        for bad_raw in ('[1, 2, 3]\n', '{not valid json\n'):
            with self.subTest(bad_raw=bad_raw), tempfile.TemporaryDirectory() as d:
                home = pathlib.Path(d)
                settings = self._settings_path(home)
                settings.write_text(bad_raw, encoding='utf-8')
                logs = []
                with patch.object(inst, 'HOME', home), patch.object(inst, 'echo', side_effect=logs.append):
                    self.assertFalse(inst.agy_survey_setting(home))
                self.assertEqual(settings.read_text(encoding='utf-8'), bad_raw)
                self.assertEqual(len(logs), 1)

    def test_dev_configure_calls_agy_survey_setting(self):
        class Reached(Exception):
            pass

        with tempfile.TemporaryDirectory() as d:
            home = pathlib.Path(d)
            codex = home / '.local/state/codex/config.toml'
            codex.parent.mkdir(parents=True)
            codex.write_text('check_for_update_on_startup = false\n')
            config = {'repos': ['demo'], 'writable_profiles': [], 'home_entries': []}
            with patch.object(inst, 'HOME', home), patch.object(inst, 'DEST', ROOT / 'kit'), \
                 patch.object(inst, 'dev_config_document', return_value=config), \
                 patch.object(inst, 'atomic'), patch.object(inst, 'prepare_owner_dirs'), \
                 patch.object(inst, 'append_owner'), patch.object(inst, 'configure_shell'), \
                 patch.object(inst, 'managed_write'), patch.object(inst, 'agent_policy_references'), \
                 patch.object(inst, 'claude_policy_import'), patch.object(inst, 'agy_policy_plugin'), \
                 patch.object(inst, 'agy_survey_setting', side_effect=Reached) as survey:
                with self.assertRaises(Reached):
                    inst.dev_configure()
            survey.assert_called_once_with()


class AtomicSwapTests(unittest.TestCase):
    """A1 Swap (#168): one flushed same-filesystem exchange, pinned old copy, safe retention."""

    def _make_kit(self, base: pathlib.Path, name: str, marker: str) -> pathlib.Path:
        kit = base / name / 'kit'
        policies = base / name / 'docs'
        policies.mkdir(parents=True)
        for policy in inst._inventory.RUNTIME_POLICY_DOCUMENTS:
            (policies / policy).parent.mkdir(parents=True, exist_ok=True)
            (policies / policy).write_text('Policy.\n')
        (kit / 'bin').mkdir(parents=True)
        (kit / 'lib').mkdir(parents=True)
        (kit / 'bin/omctl').write_text('#!/bin/sh\necho ' + marker + '\n')
        (kit / 'lib/om_install.py').write_text('DOCKER_FREE_DEV_KIT = True\nMARKER = ' + repr(marker) + '\n')
        return kit

    def _run_sync(self, kit: pathlib.Path, dest: pathlib.Path, rollback: pathlib.Path,
                  bindir: pathlib.Path, version: str, *, identity_only: bool = False):
        import om_kit
        doc = {'version': version, 'manifest_digest': (version.replace('.', '') * 16)[:64].ljust(64, '0')}
        with patch.object(inst, 'KIT', kit), patch.object(inst, 'DEST', dest), \
             patch.object(inst, 'ROLLBACK', rollback), patch.object(inst, 'BINDIR', bindir), \
             patch.object(inst, 'confirm'), patch.object(inst, 'release_document', return_value=doc), \
             patch.object(om_kit, 'integrity', return_value=([], False)):
            return inst._sync_source('dev', identity_only=identity_only)

    def test_full_and_identity_only_update_use_one_flushed_exchange_with_ordered_fsyncs(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            dest, rollback, bindir = base / 'installed', base / 'rollback', base / 'bin'
            bindir.mkdir()
            kit1 = self._make_kit(base, 'v1', 'one')
            kit2 = self._make_kit(base, 'v2', 'two')
            self._run_sync(kit1, dest, rollback, bindir, '1.0.0')
            self.assertEqual((dest / 'VERSION').read_text().strip(), '1.0.0')

            for identity_only, kit, version, prior_ver in (
                (False, kit2, '2.0.0', '1.0.0'),
                (True, kit2, '2.0.1', '2.0.0'),
            ):
                with self.subTest(identity_only=identity_only):
                    events = []
                    real_tree = inst.fsync_tree
                    real_dir = inst.fsync_directory
                    real_exch = inst.exchange_dirs
                    real_rename = pathlib.Path.rename

                    def rec_tree(p):
                        events.append(('fsync_tree', p.name))
                        return real_tree(p)

                    def rec_dir(p):
                        events.append(('fsync_dir', p))
                        return real_dir(p)

                    def rec_exch(left, right):
                        events.append(('exchange', left.name, right))
                        return real_exch(left, right)

                    def rec_rename(self_p, target):
                        if self_p == dest:
                            raise AssertionError('DEST must not be renamed away before exchange')
                        if self_p.name.startswith('.om-stage-') and target.name.startswith('.om-old-'):
                            events.append(('rename_to_old', self_p.name, target.name))
                        return real_rename(self_p, target)

                    before = set(rollback.glob('kit-*'))
                    with patch.object(inst, 'fsync_tree', side_effect=rec_tree), \
                         patch.object(inst, 'fsync_directory', side_effect=rec_dir), \
                         patch.object(inst, 'exchange_dirs', side_effect=rec_exch), \
                         patch.object(pathlib.Path, 'rename', rec_rename):
                        self._run_sync(kit, dest, rollback, bindir, version, identity_only=identity_only)

                    exch_indices = [i for i, e in enumerate(events) if e[0] == 'exchange']
                    self.assertEqual(len(exch_indices), 1)
                    exch_idx = exch_indices[0]
                    retire_idx = next(i for i, e in enumerate(events) if e[0] == 'rename_to_old')
                    self.assertTrue(any(e[0] == 'fsync_tree' for e in events[:exch_idx]))
                    self.assertIn(('fsync_dir', dest.parent), events[exch_idx + 1:retire_idx])
                    self.assertEqual((dest / 'VERSION').read_text().strip(), version)
                    added = sorted(set(rollback.glob('kit-*')) - before)
                    self.assertEqual(len(added), 1)
                    self.assertEqual((added[0] / 'VERSION').read_text().strip(), prior_ver)
                    self.assertEqual(list(dest.parent.glob('.om-stage-*')), [])
                    self.assertEqual(list(dest.parent.glob('.om-old-*')), [])

    def test_interruption_before_exchange_keeps_old_dest_and_cleans_stage(self):
        import errno as err_mod
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            dest, rollback, bindir = base / 'installed', base / 'rollback', base / 'bin'
            bindir.mkdir()
            kit1 = self._make_kit(base, 'v1', 'one')
            kit2 = self._make_kit(base, 'v2', 'two')
            self._run_sync(kit1, dest, rollback, bindir, '1.0.0')

            with patch.object(inst, 'exchange_dirs', side_effect=OSError(err_mod.EXDEV, 'atomic_exchange_refused')):
                with self.assertRaises(OSError):
                    self._run_sync(kit2, dest, rollback, bindir, '2.0.0')

            self.assertEqual((dest / 'VERSION').read_text().strip(), '1.0.0')
            self.assertEqual(list(dest.parent.glob('.om-stage-*')), [])
            self.assertEqual(list(dest.parent.glob('.om-old-*')), [])
            self.assertFalse(rollback.exists())

    def test_interruption_after_exchange_never_deletes_old_program_in_finally(self):
        for point in ('post_exchange_fsync', 'rename_to_old', 'retain_prior'):
            with self.subTest(point=point), tempfile.TemporaryDirectory() as d:
                base = pathlib.Path(d)
                dest, rollback, bindir = base / 'installed', base / 'rollback', base / 'bin'
                bindir.mkdir()
                kit1 = self._make_kit(base, 'v1', 'one')
                kit2 = self._make_kit(base, 'v2', 'two')
                self._run_sync(kit1, dest, rollback, bindir, '1.0.0')

                exchanged = False
                real_exch = inst.exchange_dirs
                real_dir = inst.fsync_directory
                real_rename = pathlib.Path.rename

                def wrap_exch(left, right):
                    nonlocal exchanged
                    real_exch(left, right)
                    exchanged = True

                def fail_fsync(p):
                    if exchanged and p == dest.parent:
                        raise OSError('disk flush failed after exchange')
                    return real_dir(p)

                def fail_rename(self_p, target):
                    if exchanged and self_p.name.startswith('.om-stage-'):
                        raise OSError('rename to .om-old failed after exchange')
                    return real_rename(self_p, target)

                with contextlib.ExitStack() as stack:
                    stack.enter_context(patch.object(inst, 'exchange_dirs', side_effect=wrap_exch))
                    if point == 'post_exchange_fsync':
                        stack.enter_context(patch.object(inst, 'fsync_directory', side_effect=fail_fsync))
                    elif point == 'rename_to_old':
                        stack.enter_context(patch.object(pathlib.Path, 'rename', fail_rename))
                    else:
                        stack.enter_context(patch.object(inst, '_retain_prior', side_effect=OSError('retain failed')))
                    with self.assertRaises(OSError):
                        self._run_sync(kit2, dest, rollback, bindir, '2.0.0')

                self.assertEqual((dest / 'VERSION').read_text().strip(), '2.0.0')
                kept = list(dest.parent.glob('.om-stage-*')) + list(dest.parent.glob('.om-old-*'))
                self.assertEqual(len(kept), 1)
                self.assertEqual((kept[0] / 'VERSION').read_text().strip(), '1.0.0')

    def test_cross_filesystem_dest_refuses_before_exchange(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            dest, rollback, bindir = base / 'installed', base / 'rollback', base / 'bin'
            bindir.mkdir()
            kit1 = self._make_kit(base, 'v1', 'one')
            kit2 = self._make_kit(base, 'v2', 'two')
            self._run_sync(kit1, dest, rollback, bindir, '1.0.0')

            real_lstat = pathlib.Path.lstat

            def fake_lstat(self_p):
                st = real_lstat(self_p)
                if self_p == dest:
                    vals = list(st)
                    vals[stat.ST_DEV] = st.st_dev + 99
                    return os.stat_result(vals)
                return st

            with patch.object(pathlib.Path, 'lstat', fake_lstat), \
                 patch.object(inst, 'exchange_dirs') as exch:
                with self.assertRaisesRegex(ValueError, 'same filesystem'):
                    self._run_sync(kit2, dest, rollback, bindir, '2.0.0')
            exch.assert_not_called()
            self.assertEqual((dest / 'VERSION').read_text().strip(), '1.0.0')
            self.assertEqual(list(dest.parent.glob('.om-stage-*')), [])

    def test_cross_filesystem_retention_copies_verifies_and_preserves_retired_on_failure(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            dest, rollback, bindir = base / 'installed', base / 'rollback', base / 'bin'
            bindir.mkdir()
            kit1 = self._make_kit(base, 'v1', 'one')
            kit2 = self._make_kit(base, 'v2', 'two')
            self._run_sync(kit1, dest, rollback, bindir, '1.0.0')

            real_lstat = pathlib.Path.lstat

            def diff_rollback_dev(self_p):
                st = real_lstat(self_p)
                if self_p == rollback:
                    vals = list(st)
                    vals[stat.ST_DEV] = st.st_dev + 77
                    return os.stat_result(vals)
                return st

            with patch.object(pathlib.Path, 'lstat', diff_rollback_dev):
                self._run_sync(kit2, dest, rollback, bindir, '2.0.0')
            kits = list(rollback.glob('kit-*'))
            self.assertEqual(len(kits), 1)
            self.assertEqual((kits[0] / 'VERSION').read_text().strip(), '1.0.0')
            self.assertEqual(list(dest.parent.glob('.om-old-*')), [])
            self.assertEqual(list(rollback.glob('.kit-copy-*')), [])

            kit3 = self._make_kit(base, 'v3', 'three')
            real_copytree = shutil.copytree

            def corrupt_copy(src, dst, *args, **kw):
                res = real_copytree(src, dst, *args, **kw)
                target_file = pathlib.Path(dst) / 'lib/om_install.py'
                if target_file.is_file():
                    target_file.write_text('CORRUPTED\n')
                return res

            with patch.object(pathlib.Path, 'lstat', diff_rollback_dev), \
                 patch.object(shutil, 'copytree', side_effect=corrupt_copy):
                with self.assertRaisesRegex(ValueError, 'digest mismatch'):
                    self._run_sync(kit3, dest, rollback, bindir, '3.0.0')
            self.assertEqual((dest / 'VERSION').read_text().strip(), '3.0.0')
            self.assertEqual(len(list(rollback.glob('kit-*'))), 1)
            self.assertEqual(list(rollback.glob('.kit-copy-*')), [])
            old_left = list(dest.parent.glob('.om-old-*'))
            self.assertEqual(len(old_left), 1)
            self.assertEqual((old_left[0] / 'VERSION').read_text().strip(), '2.0.0')

    def test_release_lane_exchange_delegates_without_post_swap_flush(self):
        import om_release_lane as lane
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            left, right = base / 'left', base / 'right'
            left.mkdir()
            right.mkdir()
            (left / 'v').write_text('L')
            (right / 'v').write_text('R')
            flushed = []
            with patch.object(inst, 'exchange_dirs', wraps=inst.exchange_dirs) as exch, \
                 patch.object(inst, 'fsync_directory', side_effect=flushed.append):
                lane._exchange(left, right)
            exch.assert_called_once_with(left, right)
            self.assertEqual(flushed, [])
            self.assertEqual((left / 'v').read_text(), 'R')
            self.assertEqual((right / 'v').read_text(), 'L')

    def test_interrupt_between_swap_and_flag_preserves_old_program_by_inode(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            dest, rollback, bindir = base / 'installed', base / 'rollback', base / 'bin'
            bindir.mkdir()
            kit1 = self._make_kit(base, 'v1', 'one')
            kit2 = self._make_kit(base, 'v2', 'two')
            self._run_sync(kit1, dest, rollback, bindir, '1.0.0')

            real_exch = inst.exchange_dirs

            def swap_then_sigint(left, right):
                real_exch(left, right)
                raise KeyboardInterrupt('SIGINT immediately after renameat2')

            with patch.object(inst, 'exchange_dirs', side_effect=swap_then_sigint):
                with self.assertRaises(KeyboardInterrupt):
                    self._run_sync(kit2, dest, rollback, bindir, '2.0.0')

            self.assertEqual((dest / 'VERSION').read_text().strip(), '2.0.0')
            kept = list(dest.parent.glob('.om-stage-*'))
            self.assertEqual(len(kept), 1)
            self.assertEqual((kept[0] / 'VERSION').read_text().strip(), '1.0.0')

    def test_first_retention_flushes_absent_rollback_parent_before_removing_prior(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            dest, bindir = base / 'installed', base / 'bin'
            rollback_parent = base / 'new_var'
            rollback = rollback_parent / 'sub' / 'rollback'
            bindir.mkdir()
            kit1 = self._make_kit(base, 'v1', 'one')
            kit2 = self._make_kit(base, 'v2', 'two')
            self._run_sync(kit1, dest, rollback, bindir, '1.0.0')

            real_dir = inst.fsync_directory

            def fail_parent_flush(p):
                if pathlib.Path(p) == rollback_parent:
                    raise OSError('parent dir flush failed')
                return real_dir(p)

            with patch.object(inst, 'fsync_directory', side_effect=fail_parent_flush):
                with self.assertRaisesRegex(OSError, 'parent dir flush failed'):
                    self._run_sync(kit2, dest, rollback, bindir, '2.0.0')
            old_left = list(dest.parent.glob('.om-old-*'))
            self.assertEqual(len(old_left), 1)
            self.assertEqual((old_left[0] / 'VERSION').read_text().strip(), '1.0.0')

    def test_cross_fs_damaged_or_manifestless_prior_kept_and_recovery_repairs_alias(self):
        for kind in ('missing_manifest', 'missing_file', 'partial_manifest'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as d:
                base = pathlib.Path(d)
                dest, rollback, bindir = base / 'installed', base / 'rollback', base / 'bin'
                bindir.mkdir()
                kit1 = self._make_kit(base, 'v1', 'one')
                kit2 = self._make_kit(base, 'v2', 'two')
                self._run_sync(kit1, dest, rollback, bindir, '1.0.0')
                if kind == 'missing_manifest':
                    (dest / inst.MANIFEST_FILE).unlink()
                elif kind == 'missing_file':
                    (dest / 'lib/om_install.py').unlink()
                else:
                    manifest_path = dest / inst.MANIFEST_FILE
                    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
                    manifest.pop('lib/om_install.py')
                    manifest_path.write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
                (bindir / 'omctl').unlink()

                real_lstat = pathlib.Path.lstat

                def diff_rollback_dev(self_p):
                    st = real_lstat(self_p)
                    if self_p == rollback:
                        vals = list(st)
                        vals[stat.ST_DEV] = st.st_dev + 77
                        return os.stat_result(vals)
                    return st

                with patch.object(pathlib.Path, 'lstat', diff_rollback_dev):
                    self._run_sync(kit2, dest, rollback, bindir, '2.0.0')

                self.assertEqual((dest / 'VERSION').read_text().strip(), '2.0.0')
                self.assertTrue((bindir / 'omctl').is_symlink())
                self.assertEqual(os.readlink(bindir / 'omctl'), str(dest / 'bin/omctl'))
                self.assertEqual(list(rollback.glob('kit-*')), [])
                old_left = list(dest.parent.glob('.om-old-*'))
                self.assertEqual(len(old_left), 1)
                self.assertEqual((old_left[0] / 'VERSION').read_text().strip(), '1.0.0')

    def test_first_install_into_absent_dest_uses_flushed_plain_rename(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            dest, rollback, bindir = base / 'installed', base / 'rollback', base / 'bin'
            bindir.mkdir()
            kit1 = self._make_kit(base, 'v1', 'one')
            events = []
            real_tree = inst.fsync_tree
            real_dir = inst.fsync_directory
            real_rename = pathlib.Path.rename

            def rec_tree(p):
                events.append(('fsync_tree', p.name))
                return real_tree(p)

            def rec_dir(p):
                events.append(('fsync_dir', p))
                return real_dir(p)

            def rec_rename(self_p, target):
                if target == dest:
                    events.append(('rename', self_p.name, target))
                return real_rename(self_p, target)

            with patch.object(inst, 'fsync_tree', side_effect=rec_tree), \
                 patch.object(inst, 'fsync_directory', side_effect=rec_dir), \
                 patch.object(inst, 'exchange_dirs') as exch, \
                 patch.object(pathlib.Path, 'rename', rec_rename):
                self._run_sync(kit1, dest, rollback, bindir, '1.0.0')

            exch.assert_not_called()
            ren_idx = next(i for i, e in enumerate(events) if e[0] == 'rename')
            self.assertTrue(any(e[0] == 'fsync_tree' for e in events[:ren_idx]))
            self.assertIn(('fsync_dir', dest.parent), events[ren_idx + 1:])
            self.assertEqual((dest / 'VERSION').read_text().strip(), '1.0.0')
            self.assertFalse(rollback.exists())

    def test_recovery_uses_same_flushed_exchange(self):
        import om_kit, om_release as rel
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            dest, rollback, bindir = base / 'installed', base / 'rollback', base / 'bin'
            bindir.mkdir()
            kit1 = self._make_kit(base, 'v1', 'one')
            kit2 = self._make_kit(base, 'v2', 'two')
            self._run_sync(kit1, dest, rollback, bindir, '1.0.0')
            doc = {'version': '2.0.0', 'manifest_digest': '2' * 64}
            with patch.object(rel, 'KIT', kit2), patch.object(inst, 'KIT', kit2), \
                 patch.object(inst, 'DEST', dest), patch.object(inst, 'ROLLBACK', rollback), \
                 patch.object(inst, 'BINDIR', bindir), patch.object(inst, 'confirm'), \
                 patch.object(inst, 'release_document', return_value=doc), \
                 patch.object(inst, 'write_completions'), patch.object(rel, 'require_host'), \
                 patch.object(rel, 'transaction_lock', return_value=contextlib.nullcontext()), \
                 patch.object(rel, 'browser_controller_restarts', return_value={}), \
                 patch.object(inst, 'verified_source', return_value=True), \
                 patch('om_hold.assert_no_hold'), \
                 patch('om_orca_update.management', return_value=contextlib.nullcontext()), \
                 patch('om_orca_update.lifecycle_guard'), \
                 patch.object(om_kit, 'integrity', return_value=([], False)), \
                 patch.object(inst, 'exchange_dirs', wraps=inst.exchange_dirs) as exch:
                self.assertEqual(rel.recovery('dev'), 0)
            exch.assert_called_once()
            self.assertEqual((dest / 'VERSION').read_text().strip(), '2.0.0')

    def test_cross_fs_retention_skips_pycache_special_files(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            dest, rollback, bindir = base / 'installed', base / 'rollback', base / 'bin'
            bindir.mkdir()
            kit1 = self._make_kit(base, 'v1', 'one')
            kit2 = self._make_kit(base, 'v2', 'two')
            self._run_sync(kit1, dest, rollback, bindir, '1.0.0')
            cache_dir = dest / 'lib/__pycache__'
            cache_dir.mkdir(exist_ok=True)
            os.mkfifo(cache_dir / 'stall.fifo')

            real_lstat = pathlib.Path.lstat

            def diff_rollback_dev(self_p):
                st = real_lstat(self_p)
                if self_p == rollback:
                    vals = list(st)
                    vals[stat.ST_DEV] = st.st_dev + 77
                    return os.stat_result(vals)
                return st

            with patch.object(pathlib.Path, 'lstat', diff_rollback_dev):
                self._run_sync(kit2, dest, rollback, bindir, '2.0.0')
            kits = list(rollback.glob('kit-*'))
            self.assertEqual(len(kits), 1)
            self.assertFalse((kits[0] / 'lib/__pycache__').exists())

    def test_retry_retention_flushes_earlier_failed_nested_ancestor(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            dest, bindir = base / 'installed', base / 'bin'
            rollback = base / 'new_var' / 'sub' / 'rollback'
            bindir.mkdir()
            kit1 = self._make_kit(base, 'v1', 'one')
            kit2 = self._make_kit(base, 'v2', 'two')
            self._run_sync(kit1, dest, rollback, bindir, '1.0.0')
            # Simulate retry where directories already exist from an earlier interrupted mkdir
            rollback.mkdir(parents=True)
            flushed = []
            real_dir = inst.fsync_directory

            def rec_dir(p):
                flushed.append(pathlib.Path(p))
                return real_dir(p)

            with patch.object(inst, 'fsync_directory', side_effect=rec_dir):
                self._run_sync(kit2, dest, rollback, bindir, '2.0.0')
            self.assertIn(base, flushed)
            self.assertIn(base / 'new_var', flushed)
            self.assertIn(base / 'new_var' / 'sub', flushed)
            self.assertIn(rollback, flushed)

    def test_non_symlink_aliases_checks_candidate_kit_when_dest_target_absent(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            dest, kit, bindir = base / 'installed', base / 'kit', base / 'bin'
            dest.mkdir()
            (kit / 'bin').mkdir(parents=True)
            (kit / 'bin/omctl').write_text('#!/bin/sh\necho ok\n')
            bindir.mkdir()
            (bindir / 'omctl').write_text('regular file\n')
            with patch.object(inst, 'DEST', dest), patch.object(inst, 'BINDIR', bindir):
                self.assertEqual(inst.non_symlink_aliases(kit=kit), [str(bindir / 'omctl')])

    def test_unretained_prior_prints_plain_notice_naming_leftover_folder(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            dest, rollback, bindir = base / 'installed', base / 'rollback', base / 'bin'
            bindir.mkdir()
            kit1 = self._make_kit(base, 'v1', 'one')
            kit2 = self._make_kit(base, 'v2', 'two')
            self._run_sync(kit1, dest, rollback, bindir, '1.0.0')
            # Corrupt installed manifest so _retain_prior() refuses to move retired copy to rollback
            (dest / inst.MANIFEST_FILE).write_text('{invalid json\n')
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                backup = self._run_sync(kit2, dest, rollback, bindir, '2.0.0')
            self.assertIsNone(backup)
            leftovers = list(base.glob('.om-old-*'))
            self.assertEqual(len(leftovers), 1)
            text = out.getvalue()
            self.assertIn(str(leftovers[0]), text)
            self.assertIn('rollback retention will pin prior copies', text)
            self.assertIn('inspect and remove', text)


if __name__ == '__main__':
    unittest.main()
