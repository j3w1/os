"""Layout compatibility tests. The full move runs in the isolated release rehearsal."""
import support
from support import ROOT, git, git_repo
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import om_coordinator_launch as launch
import om_orca_names as names
import om_preview
import om_privacy_gh
import om_roles_thin as roles
import om_telegram_relay as relay
import om_worktree as wt


class NameCompatibility(unittest.TestCase):
    def test_stop_alias_has_the_same_sender_and_entity_checks(self):
        for old_word, canonical in (
            ('/ce_stop', 'os_stop'),
            ('/os_stop', 'os_stop'),
            ('/ce_status', 'os_status'),
            ('/ce_needs_you', 'os_needs_you'),
            ('/ce_work', 'os_work'),
            ('/ce_recover', 'os_recover'),
        ):
            user = {'id': 42, 'is_bot': False}
            body = {'message_id': 1, 'date': 1, 'from': user, 'chat': {'type': 'private', 'id': 42},
                    'text': old_word, 'entities': [{'type': 'bot_command', 'offset': 0, 'length': len(old_word)}]}
            update = {'message': body, 'update_id': 1}
            self.assertEqual(relay.classify_update(update, 42, set()), 'om-command')
            self.assertEqual(relay.om_command(body), canonical)
            self.assertEqual(relay.classify_update(update, 43, set()), 'drop')
            self.assertIsNone(relay.om_command(dict(body, entities=[])))
            self.assertIsNone(relay.om_command(dict(body, forward_date=1)))
        resume_body = {'message_id': 2, 'date': 1, 'from': {'id': 42, 'is_bot': False},
                       'chat': {'type': 'private', 'id': 42}, 'text': '/ce_resume',
                       'entities': [{'type': 'bot_command', 'offset': 0, 'length': len('/ce_resume')}]}
        self.assertEqual(relay.om_command(resume_body, commands=(*relay.COMMANDS, 'om_resume')), 'om_resume')

    def test_both_reviewed_manifest_paths(self):
        for folder in ('.ce', '.om'):
            path = ROOT / folder / 'deploy.yaml'
            self.assertEqual(om_preview.manifest_path(path), path)
        with self.assertRaises(ValueError):
            om_preview.manifest_path(ROOT / 'deploy.yaml')

    def test_standing_branches_never_become_jobs_or_remote_refs(self):
        for project, branch in [('os', 'os/lead'), ('demo', 'os/demo-lead')]:
            self.assertEqual(roles.placement('lead', project)['branch'], branch)
        for branch in ('os/director', 'os/lead', 'os/demo-lead', 'os/any', 'orca/ce-lead', 'orca/ce-director'):
            with self.subTest(branch=branch):
                self.assertTrue(launch.is_reserved_role_branch('refs/heads/' + branch))
                with self.assertRaises(om_privacy_gh.Refused):
                    om_privacy_gh.push('gh', 'origin', [f'HEAD a refs/heads/{branch} b'])

    def test_empty_and_colliding_short_titles_never_reuse_a_branch(self):
        self.assertEqual(names.issue_branch(names.issue_display_name(5, '')), 'om/task')
        first, second = [names.issue_branch(names.issue_display_name(i, title))
                         for i, title in [(6, 'Fix a crash'), (7, 'Fix a crash!')]]
        self.assertEqual(first, 'om/fix-a-crash')
        self.assertEqual(first, second)
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            root = git_repo(base / 'demo', {'readme': 'start'})
            git(root, 'branch', first)
            with patch.object(wt, 'registered', return_value='demo'), patch.object(
                    wt, 'roots', return_value=(root, base)):
                argv = wt.plan('add', 'demo', 'issue-7', 'HEAD', branch=second)
                self.assertNotEqual(subprocess.run(argv, capture_output=True).returncode, 0)
                self.assertFalse((base / 'issue-7').exists())


# Saved record identifiers, including old versions still recognized by readers.
FORMATS = frozenset("""
ce-admin-probe/v1 ce-analyst-close/v1 ce-analyst-launch-failure/v1 ce-auth-check/v1 ce-auth-heal/v1
ce-claude-usage/v1 ce-coordinator-handoff/v1 ce-coordinator-handover/v1 ce-coordinator-launch/v1
ce-coordinator-launch/v2 ce-delivery-weekly-counters/v1 ce-designer-launch/v1 ce-drain-list/v1
ce-edge/v1 ce-launcher-native/v1 ce-launcher-ship/v1 ce-local-times/v1 ce-monitor-findings/v1
ce-monitor-storage/v1 ce-neon-refusal-findings/v1 ce-om-board/v1 ce-om-board-v1 ce-om-inputs/v1
ce-om-projection/v1 ce-operation-caller/v1 ce-orca-contract-fixtures/v1 ce-orca-quota-cache/v1
ce-orca-quota-cache/v2 ce-orca-quota-history/v1 ce-orca-quota/v1 ce-orca-recorded/v1 ce-orca-resume/v1
ce-orca-window-part/v1 ce-owner-notices-retirement-result/v1 ce-owner-notices-retirement/v1
ce-owner-orphan-retirement/v1 ce-owner-orphan-takeover/v1 ce-owner-request-retirement-expect/v1
ce-owner-request-retirement-result/v1 ce-owner-request-retirement/v1 ce-role-result/v1 ce-role/v1
ce-roster-proof/v1 ce-seat-report/v1 ce-settlement/v1 ce-start-ready-record/v1 ce-temporary-rules/v1
ce-test-memory-caps/v1 ce-test-timings/v1 ce-vault-tree/v1 ce-verification-plan/v1 ce-verification-rules/v1
ce-verification-rules/v2 ce-weekly-delivery/v1 ce-work-board/v2 ce-workstation-ssh-recovery-private/v1
ce-workstation-ssh-recovery-target/v1 ce-workstation-ssh-recovery/v1
""".split())

# Names from other projects, the registered Analyst folder (its ID binds conversations),
# the managed question hook, old extension path and emergency stop command.
EXTERNAL = {'ce-edge', 'ce-preview-smoke',
            'ce-browser-profile', 'ce-browser-backup', 'ce-browser-backup-record',
            'ce-dev-analysts', 'ce-dev-managed-question-hook', 'ce-devbox', 'ce_stop'}
# Stored/sent/marker constants kept on their original ce-*/ce_* spelling so live data,
# remote backups, Infisical encodings, Pod holds, cookies, and workstation rules survive cutover.
STORED_VALUES = frozenset("""
ce-password-manager-store ce-password-manager ce-password-manager-backup ce-password-manager-backup-record
ce-enc ce_version ce-browser ce-op ce-operator ce-operator-notes ce-jobs-reviewed ce-links
ce_newer ce_patch ce-patches ce_delivery_absent ce_delivery_present ce_delivery_binds_record
ce_explanation ce-om-digest ce-monitor ce-watch ce-derived ce-lead ce-recover ce-replace-
ce_phase ce_wait_s ce_request_message_id ce_context_steer_ids ce_admin_session_record ce_unknown
ce-coordinator- ce-analyst-objective ce-analyst-run ce-designer-confirm ce-designer-mismatch-stop
ce-designer-keep-open ce-seat-back ce-quota ce-quota-reset ce-dev-drained ce-dev-drain
CE_ORCA_MOBILE_PAIRING CE_SECRETS CE_SECRETS_ ce-home ce-tools ce-browser-engine ce-complete
ce-uploads ce-extensions ce_ ce-cert-window ce-viewer-view ce-viewer-bar-pin
ce_workboard_last_looked ce-hermes-restore-export CE-Workstation-SSH CE-Workstation-SSH-Other-Sources
ce-systems ce_status ce_needs_you ce_work ce_recover ce_resume
""".split())
MIGRATION = {'ce-dev', 'ce-editor', 'ce-owner', 'ce-dev-stage-d', 'ce-browser-downloads', 'ce_browser',
             'ce-browser', 'ce-hermes', 'ce-hermes-build', 'ce-gd', 'ce-om-digest',
             'ce-browser-api', 'ce-dev-', 'ce-dev-phone', 'ce-telegram', 'ce-devctl', 'ce-pod-verifier',
             'ce-secrets-broker'}
PROBES = {'CE-EXAMPLE', 'CE-Browser', 'CE-CSRF', 'CE_STATE_DIR', 'CE-started', 'CE_SETTINGS',
          'ce-edge-1', 'ce-edge-old', 'ce-edge/v2', 'ce-work-board/v9', 'ce-director-tmp',
          'ce_fixture_upload', 'ce-replace-ffffffffffff', 'ce-browser-other',
          'ce-coordinator-0123456789abcdef', 'ce-coordinator-552655283a798a09'}


class LegacyNames(unittest.TestCase):
    def test_no_unlisted_names_in_tracked_paths_or_text(self):
        import re
        pattern = re.compile(r'(?<![a-zA-Z0-9])(?:ce|CE)[-_][a-zA-Z0-9_-]+(?:/v[0-9]+)?')
        errors = []
        for rel in git(ROOT, 'ls-files', '-z').stdout.split('\0'):
            if not rel or rel == 'tests/test_layout_move.py':
                continue
            raw = (ROOT / rel).read_bytes()
            text = rel + '\n' + ('' if b'\0' in raw else raw.decode(errors='replace'))
            # Stable sender ID in saved Orca mail, and old reserved role refs.
            text = re.sub(r'(service:ce-dev|orca/ce-(?:director|lead))(?![\w-])', '', text)
            allowed = EXTERNAL | FORMATS | STORED_VALUES | {'ce-edge-route', 'ce-edge-'}
            if rel == 'tools/move-layout.py':
                allowed |= MIGRATION | {
                    'ce-monitor', 'ce-om-projection', 'ce-om-projection-inputs',
                    'CE_DEV_OWNER_SESSION', 'CE_BROWSER_SCOPE', 'CE_BROWSER_ROLE',
                    'CE_CONTEXT', 'CE_AGENT_UNIT', 'CE_HERMES_SCOPE',
                }
            if rel == 'tools/move_agents.py':
                allowed |= {'ce-dev', 'ce-browser', 'ce-browser__', 'ce-browser-mcp', 'ce-agent-question-hook',
                            'ce-pod-verifier', 'ce-devctl', 'ce_auth'}
            if rel == 'kit/lib/om_auth.py':
                allowed |= {'ce-devctl'}
            if rel == 'docs/run/MAINTAIN.md':
                allowed |= {'ce-devctl', 'ce-govx'}
            if rel in ('kit/lib/om_agent_questions.py', 'tests/test_agent_questions.py'):
                # Previously shipped hook bytes and the removed managed marker.
                allowed |= {'CE_DEV_OWNER_SESSION', 'CE_AGENT_UNIT', 'CE_CONTEXT', 'ce-agent-question-hook',
                            'ce-devbox-managed-question-hook', 'ce-dev'}
            if rel == 'tests/test_agent_questions.py':
                allowed |= {'ce-devbox-managed-question-hook-extra'}
            if rel == 'kit/lib/om_install.py':
                allowed |= {'ce-dev', 'CE_CONTEXT', 'CE_AGENT_UNIT'}  # Old standard temporary folder, policy pointer, and safe-direction agent markers.
            if rel == 'kit/lib/om_browser_launch.py':
                allowed |= {'ce-browser-rollback'}  # Persistent upgrade-copy record kind.
            if rel in ('kit/lib/om_send_guard.py', 'kit/templates/orca-bash-env.sh'):
                allowed |= {'CE_CONTEXT', 'CE_AGENT_UNIT'}  # Safe-direction agent markers during transition.
            if rel == 'tests/test_send_guard.py':
                allowed |= {'CE_CONTEXT', 'CE_AGENT_UNIT', 'CE_DEV_OWNER_SESSION'}
            if rel in ('kit/lib/om_admin.py', 'kit/lib/om_hermes_state.py', 'kit/lib/om_hermes_update.py',
                       'tests/test_hermes.py', 'tests/test_hermes_update.py', 'tests/test_admin.py',
                       'tests/hermes_pristine_fixture.py'):
                allowed |= {'ce_delivery'}  # Retired extension key in the gateway's saved record.
            if rel == 'docs/browser/BROWSER-UI.md':
                allowed |= {'ce-edge-1'}  # Example of an invalid suffixed gateway identity.
            if rel == 'kit/lib/ce_release.py' or rel == 'SHA256SUMS':
                allowed |= {'ce_release'}
            if rel in ('tools/build-release.py', 'tests/test_release_build.py'):
                allowed |= {'ce-dev', 'ce_release', 'ce_kit'}  # One-way transition refusal trial.
            if rel.startswith('tests/'):
                allowed |= PROBES
            if rel == 'tests/test_docs.py':
                allowed |= {'ce-dev', 'ce_om_'}
            if rel == 'tests/test_protected_install.py':
                allowed |= {'ce-dev'}
            if rel == 'tests/fixtures/orca-4.6.5/10-om-security.conf':
                allowed |= {'ce-owner-pts'}  # Exact historical bytes pinned by the migration test.
            if rel == 'tests/test_om_board.py':
                allowed |= {'ce-work-board-v9'}  # Keep the backup name until this format is retired.
            if rel == 'tests/test_browser_ui_identity.py':
                allowed |= {'CE-EDGE'}  # Case-insensitive checks of the external gateway name.
            if rel in ('kit/browser/ui/vendor/novnc/PROVENANCE.json', 'tests/test_browser_ui.py'):
                allowed |= {'CE-C3-touch-cancel'}
            for name in sorted(set(pattern.findall(text)) - allowed):
                errors.append((rel, name))
        self.assertEqual(errors, [])


class SystemParentWalk(unittest.TestCase):
    def test_a11_all_move_roots_match_the_shipped_directory_owners(self):
        import stat
        from types import SimpleNamespace
        import om_browser_instances as browser
        import om_browser_viewer
        import om_core
        import om_hermes_paths as hp
        import om_owner_pts
        m = support.tool('move-layout')
        home = om_core.HOME
        users = {'root': 0, 'om-telegram': 1701, 'om-hermes': 1702, om_core.OWNER: 1703}
        groups = {**users, 'om-browser': 1704, 'om-phone-client': 1705, 'om-browser-auth': 1706}
        accounts = [[kind, name.replace('om-', 'ce-'), name, number]
                    for kind, table in (('user', users), ('group', groups))
                    for name, number in table.items() if name.startswith('om-')]
        state = dict(home=str(home), uid=users[om_core.OWNER], gid=groups[om_core.OWNER], accounts=accounts)
        # Roots created outside unit and tmpfiles declarations. Lock stems
        # supply the names of legacy directories.
        # support.py redirects LOCAL_REG for I/O. This table only describes the shipped path.
        direct = {om_core.ETC, om_core.INSTALLED, hp.ROOT, om_core.VAR, pathlib.Path('/var/lib/om-preview-local'),
                  pathlib.Path('/var/cache/om'), pathlib.Path('/var/lib/om-trust-probe'),
                  pathlib.Path('/var/lib/om-govr'), pathlib.Path('/var/lib/om-govx')}
        locks = [*om_core.LOCKS.values(), hp.LOCK, om_browser_viewer.LOCK,
                 '/run/om-home-prepare.lock', '/run/om-hermes-boundary-probe.lock']
        direct.update(pathlib.Path(name).with_suffix('') for name in locks)
        owners = {path: ('root', 'root', '0755') for path in direct}
        for path in (om_owner_pts.BASE, om_core.VIEWER_TLS_DIR, pathlib.Path('/home/.om-browser-downloads')):
            owners[path] = ('root', 'root', '0700')
        for path in (home / '.config/om', home / '.cache/om', home / '.local/share/om', om_core.STATE,
                     home / '.local/state/om-gd', browser.MAIN.data, browser.MAIN.state, browser.MAIN.downloads):
            owners[path] = (om_core.OWNER, om_core.OWNER, '0700')
        for template in (ROOT / 'kit/templates').glob('om-*'):
            if template.suffix not in ('.tmpfiles', '.service', '.socket'):
                continue
            lines = browser.render(template.read_text(), browser.MAIN).splitlines()
            if template.suffix == '.tmpfiles':
                for line in lines:
                    if line.startswith('d '):
                        _, name, mode, user, group, *_ = line.split()
                        owners[pathlib.Path(name)] = (user, group, mode)
                continue
            unit = dict(line.split('=', 1) for line in lines if '=' in line and not line.startswith('#'))
            stream = unit.get('ListenStream', '')
            if stream.startswith('/run/'):
                owners[pathlib.Path(stream).parent] = ('root', 'root', unit.get('DirectoryMode', '0755'))
            for key, base in (('RuntimeDirectory', '/run'), ('StateDirectory', '/var/lib'), ('CacheDirectory', '/var/cache')):
                user = unit.get('User', 'root')
                for name in unit.get(key, '').split():
                    owners[pathlib.Path(base) / name] = (user, unit.get('Group', user), unit.get(key + 'Mode', '0755'))
        for old, new in m.paths(str(home)):
            with self.subTest(old=old, new=new):
                self.assertIn(new, owners, f'No known owner for {old} -> {new}')
                user, group, mode = owners[new]
                self.assertIn(user, users, f'Unknown owner for {new}')
                self.assertIn(group, groups, f'Unknown group for {new}')
                info = SimpleNamespace(st_mode=stat.S_IFDIR | int(mode, 8), st_uid=users[user], st_gid=groups[group])
                for folder in (old, new):
                    m.check_folder(folder, info, state)
                    if str(new) == '/run/om-telegram':
                        # The relay changes the runtime group after startup.
                        running = SimpleNamespace(st_mode=info.st_mode, st_uid=info.st_uid, st_gid=groups['om-browser-auth'])
                        m.check_folder(folder, running, state)
                        with self.assertRaises(ValueError):
                            m.check_folder(folder / 'other', running, state)
                    foreign = SimpleNamespace(st_mode=info.st_mode, st_uid=1900, st_gid=info.st_gid)
                    with self.assertRaises(ValueError):
                        m.check_folder(folder, foreign, state)

    def test_a11_real_system_parent_and_open_tmp(self):
        m = support.tool('move-layout')
        m.checked_dir(pathlib.Path('/etc'))
        with tempfile.TemporaryDirectory(dir='/tmp') as folder:
            with self.assertRaisesRegex(ValueError, r'Unsafe return parent: /tmp, expected root'):
                m.checked_dir(pathlib.Path(folder))


class MoveTests(unittest.TestCase):
    def setUp(self):
        import os
        import om_orca_proc
        self.move = support.tool('move-layout')
        # Provide the daemon response at the CLI boundary, including errors in the Serve cases.
        self.serve_capture = self.enterContext(patch('om_browser_viewer.capture', return_value=(0, '{}')))
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        # The temporary mount stands in for /, and CI creates the system tree
        # without root. Preserve actual child modes and any injected foreign UID.
        check_folder = self.move.check_folder
        def fixture_folder(folder, info, state):
            if folder == self.root.parent or (folder.is_relative_to(self.root) and info.st_uid == os.getuid()):
                fields = list(info)
                fields[4] = 0
                if folder == self.root.parent:
                    fields[0] &= ~0o022
                info = os.stat_result(fields)
            check_folder(folder, info, state)
        self.enterContext(patch.object(self.move, 'check_folder', new=fixture_folder))
        # The interruption fixtures use these symbolic names for mocked ports.
        open_parent = self.move.open_parent
        def fixture_parent(path, state=None):
            if str(path) in ('entry', 'old/entry', 'new/entry', 'folder/.git', 'settings'):
                path = self.root / 'ports' / path
                path.parent.mkdir(parents=True, exist_ok=True)
            return open_parent(path, state)
        self.enterContext(patch.object(self.move, 'open_parent', new=fixture_parent))
        # The hosted test user cannot traverse the runner's sudoers directory.
        self.enterContext(self._a11_stage(pathlib.Path('/etc/sudoers.d/.om-sudoers-check'),
                                         self.root / '.om-sudoers-check'))
        self.enterContext(patch.object(self.move, 'BASE', self.root))
        self.enterContext(patch.object(self.move, 'JOURNAL', self.root / 'move.json'))
        commands = self.root / 'fixture-commands'
        commands.mkdir(mode=0o755, parents=True)
        self.enterContext(patch.object(self.move, 'BIN', commands / 'omctl'))
        self.enterContext(patch.object(self.move, 'LINK', commands / 'ce-dev'))
        inspect = self.move.restore_members
        def fixture_members(archive, roots, trees):
            # Earlier tests model tar with a stub command and a sentinel instead of an archive.
            if archive.stat().st_size < 16 and archive.read_bytes() in (b'bak', b'archive'):
                return {name: None for name in roots}
            return inspect(archive, roots, trees)
        self.enterContext(patch.object(self.move, 'restore_members', side_effect=fixture_members))
        census = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.proc = census / 'proc'
        self.groups = census / 'cgroup'
        self.proc.mkdir()
        self.groups.mkdir()
        # Keep writer enumeration inside the fixture. The login checks compare
        # the test process's start tick with the value saved by the test.
        pid = str(os.getpid())
        self.task_proc = census / 'move-proc'
        (self.task_proc / pid).mkdir(parents=True)
        (self.task_proc / pid / 'stat').write_bytes((pathlib.Path('/proc') / pid / 'stat').read_bytes())
        self.enterContext(patch.object(self.move, 'PROC', self.task_proc))
        (self.groups / 'cgroup.controllers').touch()
        self.service = dict(ControlGroup='', KillMode='process', ActiveState='inactive', MainPID='0')
        self.enterContext(patch.object(om_orca_proc, '_service', return_value=self.service))
        self.enterContext(patch.object(om_orca_proc, 'CGROUP', self.groups))
        self.enterContext(patch.object(om_orca_proc, 'PROC', self.proc))
        # Filesystem and PID 1 ports stay in the fixture. The guard tests exercise the real files below.
        self.real_guard = getattr(self.move, 'start_guard', None)
        self.enterContext(patch.object(self.move, 'start_guard', create=True))
        self.real_inventory = self.move.slice_inventory
        self.slice_view = self.enterContext(patch.object(
            self.move, 'slice_inventory', return_value='Id=system.slice\nActiveState=active\nJob=\nControlGroup=/system.slice\n', create=True))

    def test_orca_survivors_after_stop_block_move_and_manual_undo_before_writes(self):
        import io
        m = self.move
        # KillMode=process left the main unit inactive with a child in a subgroup.
        group = '/ce.slice/ce-workloads.slice/orca-serve.service'
        self.service['ControlGroup'] = group
        root = self.groups / group.lstrip('/')
        child = root / 'agents'
        child.mkdir(parents=True)
        (root / 'cgroup.procs').write_text('')
        (child / 'cgroup.procs').write_text('123\n')
        process = self.proc / '123'
        process.mkdir()
        (process / 'comm').write_text('survivor\n')
        (process / 'environ').write_bytes(b'HOME=/tmp\0')
        state = dict(done=['access'], attempted=['access'], moves=[], accounts=[], branches=[], access=[])

        def forward_refusal(reason):
            with patch.object(m, 'hold'), patch.object(m, 'checked_dir', side_effect=ValueError('past census')), \
                    self.assertRaisesRegex(ValueError, reason):
                m.preflight({'commit': 'a' * 40})
            self.assertFalse(m.JOURNAL.exists())

        for active in ('failed', 'inactive'):
            self.service['ActiveState'] = active
            with self.subTest(active=active):
                forward_refusal('1 .*survivor.*DRAINED')
                with self.assertRaisesRegex(ValueError, '1 .*survivor.*DRAINED'):
                    m.back_preflight(state, {'access'})
                self.assertFalse(m.JOURNAL.exists())
        # Even if systemd no longer reports a group, inspect both known slices.
        self.service['ControlGroup'] = ''
        (child / 'cgroup.procs').unlink()
        forward_refusal('process list')
        with self.assertRaisesRegex(ValueError, 'process list'):
            m.back_preflight(state, {'access'})
        (child / 'cgroup.procs').touch()
        (process / 'environ').write_bytes(b'ORCA_TERMINAL_HANDLE=term_external\0')
        forward_refusal('1 .*survivor.*DRAINED')
        with patch('sys.stderr', new_callable=io.StringIO) as log:
            m.back_preflight(state, {'access'})
        self.assertIn('survivor', log.getvalue())
        self.assertNotIn('term_external', log.getvalue())
        (process / 'environ').unlink()
        (process / 'environ').mkdir()
        forward_refusal('process environment')
        self.service.clear()
        forward_refusal('ControlGroup')
        with self.assertRaisesRegex(ValueError, 'ControlGroup'):
            m.back_preflight(state, {'access'})

    def test_orca_group_does_not_prevent_automatic_undo_after_early_failure(self):
        import os
        m = self.move
        pid = os.getpid()
        start = pathlib.Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19]
        state = dict(home=str(self.root), original_login=[pid, start], done=['access', 'login'],
                     attempted=['access', 'login'], access=[], moves=[], branches=[], accounts=[],
                     enabled=[], active=[], units=[])

        def failed_stop(_):
            self.service.clear()  # systemd is no longer readable
            raise ValueError('early stop failed')

        with patch.object(m, 'quiesce', side_effect=failed_stop), patch.object(m, 'check_access'), \
                patch.object(m, 'check_hermes_build_network', return_value=[]), \
                patch.object(m, 'read_sshd_backup', return_value=None), patch.object(m, 'exists', return_value=False), \
                patch.object(m, 'run'), self.assertRaisesRegex(ValueError, 'early stop failed'):
            m.forward(state, {})
        self.assertEqual(state['last'], ['back', 'done'])

    def test_registered_analyst_folder_is_not_a_move(self):
        self.assertEqual(launch.ANALYSTS_ROOT_REL, ('.local', 'share', 'ce-dev-analysts'))
        self.assertFalse(any('analysts' in str(p) for pair in self.move.paths('/home/example') for p in pair))
        self.assertEqual(self.move.managed_name('/home/example/.local/share/ce-dev-analysts'),
                         '/home/example/.local/share/ce-dev-analysts')

    def test_managed_name_maps_only_known_os_paths_and_leaves_foreign_names_untouched(self):
        for foreign in ('/etc/ce-edge/door.d/app.json', '/etc/ce-neighbour/settings.toml',
                        '/etc/systemd/system/ce-foreign.service', '/var/lib/ce-devbox/state'):
            self.assertEqual(self.move.managed_name(foreign), foreign)
        for old, new in (
            ('/etc/ce-dev/browser.json', '/etc/om/browser.json'),
            ('/etc/systemd/system/ce-hermes-broker@.service', '/etc/systemd/system/om-hermes-broker@.service'),
            ('/etc/systemd/system/ce-browser.service.d/ce-download-cap.conf',
             '/etc/systemd/system/om-browser.service.d/om-download-cap.conf'),
            ('/etc/sudoers.d/20-ce-owner', '/etc/sudoers.d/20-om-owner'),
            ('/etc/systemd/system/ce-om-projection.service', '/etc/systemd/system/om-projection.service'),
        ):
            self.assertEqual(self.move.managed_name(old), new)

    def test_rename_replay_requires_the_original_inode(self):
        a, b = self.root / 'a', self.root / 'b'
        a.mkdir()
        ident = a.stat().st_dev, a.stat().st_ino
        b.symlink_to(self.root / 'missing')
        with self.assertRaises(ValueError):
            self.move.rename(a, b, *ident)
        self.assertTrue(a.is_dir())
        b.unlink()
        self.move.rename(a, b, *ident)
        self.move.rename(a, b, *ident)
        b.rename(self.root / 'elsewhere')
        b.mkdir()
        with self.assertRaises(ValueError):
            self.move.rename(a, b, *ident)

    def test_records_detect_edits_even_when_count_is_unchanged(self):
        folder = self.root / 'admin/owner-requests'
        folder.mkdir(parents=True)
        card = folder / 'request.json'
        card.write_bytes(b'{"state":"open"}')
        snapshot = self.move.records(self.root, self.root)
        card.write_bytes(b'{"state":"lost"}')
        self.assertNotEqual(self.move.records(self.root, self.root), snapshot)

    def test_missing_settings_or_dangling_target_cannot_start_a_move(self):
        old = self.root / 'old'
        old.mkdir()
        self.enterContext(patch.object(self.move, 'OLD', old))
        self.enterContext(patch.object(self.move, 'checked_dir'))
        self.enterContext(patch.object(self.move, 'hold'))
        run = self.enterContext(patch.object(self.move, 'run', return_value='inactive'))
        with self.assertRaises(self.move.om_settings.SettingsError):
            self.move.preflight({'commit': 'a' * 40})
        run.assert_not_called()
        target = self.root / 'new'
        target.symlink_to(self.root / 'missing')
        self.enterContext(patch.object(self.move, 'paths', return_value=[(old, target)]))
        self.enterContext(patch.object(self.move, 'fresh_login'))
        self.enterContext(patch.object(self.move, 'ACCESS', ()))
        self.enterContext(patch.object(self.move, 'UNITS', self.root / 'systemd'))
        self.enterContext(patch.object(self.move, 'plan_files'))
        self.enterContext(patch.object(self.move, 'role_plan'))
        self.enterContext(patch.object(self.move.move_agents, 'main'))
        self.enterContext(patch.object(self.move.om_settings, 'load', return_value=dict(home='/home/test', linux_user='test')))
        self.enterContext(patch.object(self.move.om_settings, 'check_not_invented'))
        with self.assertRaisesRegex(ValueError, 'Target exists'):
            self.move.preflight({'commit': 'a' * 40})
        self.assertFalse(self.move.JOURNAL.exists())
        self.assertTrue(old.is_dir())

    def test_each_pending_or_completed_step_can_return_or_continue(self):
        import json
        import os
        from contextlib import ExitStack
        from unittest.mock import Mock
        m = self.move
        original = self.root / 'original'
        target = self.root / 'target'
        original.mkdir()
        (original / 'proof').write_bytes(b'keep')
        info = original.stat()
        pid = os.getpid()
        started = pathlib.Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19]
        points = ['backup', 'access', 'login', 'stop', 'group:old', 'user:old', 'move:' + str(original),
                  'branch:folder', 'edit:settings', 'files', 'mount', 'install', 'enable', 'start']
        for point in points:
            for phase in ('pending', 'done'):
                resume_modes = (True, False) if point in ('access', 'login') else (False,)
                for resume in resume_modes:
                    with self.subTest(point=point, phase=phase, resume=resume), ExitStack() as stack:
                        state = dict(commit='a' * 40, original_login=[pid, started], approved=m.today(),
                                     done=[], moves=[[str(original), str(target), info.st_dev, info.st_ino]],
                                     accounts=[['group', 'old', 'new', 2], ['user', 'old', 'new', 3]],
                                     branches=[['folder', 'old', 'new']], edits=['settings'], records={},
                                     active=['old.mount'], enabled=[], targets=[], units=[['old.mount', 'new.mount']],
                                     access=[], home=str(self.root), download_mount=['old', 'new'])
                        actions = {key: Mock() for key in (
                            'backup', 'access', 'quiesce', 'account_move', 'branch', 'edit', 'prepare_files',
                            'install', 'control', 'check_access', 'run', 'restore', 'back_preflight')}
                        stack.enter_context(patch.multiple(m, **actions))
                        mounts = {'old'}
                        def control(action, units):
                            for unit in units:
                                name = unit.removesuffix('.mount')
                                if action == 'stop':
                                    mounts.discard(name)
                                if action == 'start':
                                    mounts.add(name)
                        actions['control'].side_effect = control
                        actions['quiesce'].side_effect = lambda _: mounts.discard('old')
                        stack.enter_context(patch.object(m.os.path, 'ismount', side_effect=mounts.__contains__))
                        stack.enter_context(patch.object(m, 'records', return_value={}))
                        stack.enter_context(patch.object(m.om_settings, 'load'))
                        stack.enter_context(patch.object(m, 'OLD', self.root / 'unused'))
                        stack.enter_context(patch.object(m, 'exists', side_effect=lambda p:
                            p.is_relative_to(self.root) and p.exists()))
                        stack.enter_context(patch.object(m, 'check_open_ops', return_value=[]))

                        def cycle():
                            if 'login' not in state['done']:
                                m.forward(state, {})
                                m.once(state, 'login', lambda: None)
                            m.forward(state, {})

                        save = m.save

                        def interrupt(current, step, result):
                            save(current, step, result)
                            if (step, result) == (point, phase):
                                raise InterruptedError

                        with patch.object(m, 'save', interrupt), self.assertRaises(InterruptedError):
                            cycle()
                        if m.JOURNAL.exists():
                            state = json.loads(m.JOURNAL.read_bytes())
                            if resume:
                                cycle()
                                self.assertEqual(state['last'], ['forward', 'done'])
                                self.assertEqual((target / 'proof').read_bytes(), b'keep')
                                actions['install'].assert_called_once()
                            else:
                                if 'stop' in state.get('attempted', ()):
                                    with self.assertRaisesRegex(ValueError, r'run --back first'):
                                        m.forward(state, {})
                            m.back(state)
                        self.assertEqual(mounts, {'old'})
                        self.assertFalse(target.exists())
                        self.assertEqual((original / 'proof').read_bytes(), b'keep')

    def test_no_login_proof_means_no_old_file_is_removed(self):
        m = self.move
        state = dict(done=[], commit='a' * 40)
        with patch.object(m, 'backup') as bak, patch.object(m, 'access'), patch.object(m, 'quiesce') as stop:
            m.forward(state, {})
            bak.assert_not_called()
            stop.assert_not_called()
            self.assertEqual(state['done'], ['access'])

    def test_socket_handler_inventory_and_runtime_limits(self):
        import re
        m = self.move
        templates = ROOT / 'kit/templates'
        limits = {}
        for sock in templates.glob('om-*.socket'):
            if re.search(r'(?m)^\s*Accept\s*=\s*yes\s*$', sock.read_text()):
                service = templates / (sock.stem + '@.service')
                seconds = re.search(r'(?m)^RuntimeMaxSec=(\d+)$', service.read_text())
                self.assertIsNotNone(seconds, service)
                limits[sock.stem] = int(seconds[1])
        self.assertEqual(limits, {'om-gov-admission': 300, 'om-owner-requests': 300, 'om-hermes-broker': 1800,
                                  'om-gov-credential': 30, 'om-secrets-broker': 90, 'om-secrets-relay': 90})
        self.assertEqual(m.HANDLER_WAIT, 100)
        for name in ('om-gov-credential', 'om-secrets-broker', 'om-secrets-relay'):
            self.assertGreater(m.HANDLER_WAIT, limits[name])
        self.assertEqual(set(m.admission_patterns(undo=True)), {n + '@*.service' for n in limits})
        self.assertEqual(set(m.admission_patterns(undo=False)), {'ce-' + n[3:] + '@*.service' for n in limits})

    @staticmethod
    def _service_row(unit, active='active', job='', load='loaded'):
        return (f'Id={unit}\nLoadState={load}\nActiveState={active}\nJob={job}\nSlice=system.slice\n'
                'ControlGroup=\nMainPID=1771\nExecMainStartTimestamp=Wed 06:00\n')

    def test_a9_handler_jobs_and_live_instances_without_fragments_both_ways(self):
        m = self.move
        with patch.object(m, 'HANDLER_WAIT', 0):
            for undo in (False, True):
                for pattern in m.admission_patterns(undo=undo):
                    unit = pattern.replace('*', '33')
                    for active, job, load in [('active', '', 'loaded'), ('inactive', '42', 'loaded'),
                                              ('failed', '43', 'loaded'), ('active', '', 'not-found')]:
                        with self.subTest(unit=unit, active=active, load=load):
                            self.slice_view.return_value = self._service_row(unit, active, job, load)
                            with self.assertRaisesRegex(ValueError, unit):
                                m.check_admission_handlers(undo=undo)
        idle = self._service_row('other.service', 'inactive')
        for bad in ('', subprocess.CalledProcessError(1, 'systemctl')):
            self.slice_view.side_effect = [bad, idle]
            m.check_admission_handlers(undo=True)
            self.slice_view.side_effect = [bad, bad]
            state = {}
            with self.assertRaisesRegex(ValueError, 'Cannot read admission.*--back'):
                m.check_admission_handlers(undo=True, state=state)
            self.assertEqual(state['last'], ['back-requests', 'unreadable'])

    def test_quiesce_refuses_admission_instances_left_after_their_sockets_stop(self):
        import io
        m = self.move
        pairs = dict(m.unit_pairs(str(self.root)))
        for name in ('ce-gov-admission', 'ce-owner-requests', 'ce-hermes-broker',
                     'ce-gov-credential', 'ce-secrets-broker', 'ce-secrets-relay'):
            sock, template = name + '.socket', name + '@.service'
            state = dict(home=str(self.root), moves=[], active=[sock], enabled=[sock],
                         units=[[u, pairs[u]] for u in (sock, template)])
            instance = name + '@1-123-456.service'
            for current in ('running', 'start-pre', 'dead'):
                calls = []

                def system(*args, **kw):
                    calls.append(args)
                    if args[:2] == ('systemctl', 'show') and '*' in args:
                        self.assertIn(('systemctl', 'stop', sock), calls)
                        self.assertIn('Job', args[4])
                        self.assertIn(name + '@*.service', m.admission_patterns(undo=False))
                        status = {'running': 'active', 'start-pre': 'activating', 'dead': 'inactive'}[current]
                        return self._service_row(instance, status)
                    return ''

                elapsed = [0]

                def advance(seconds):
                    elapsed[0] += seconds
                    self.assertLessEqual(elapsed[0], 100)

                with self.subTest(name=name, current=current), patch.object(m, 'run', side_effect=system), \
                        patch.object(m, 'slice_inventory', new=self.real_inventory), \
                        patch.object(m, 'records', return_value={}), patch.object(m, 'check_open_ops', return_value=[]), \
                        patch('sys.stderr', new_callable=io.StringIO) as log, \
                        patch.object(m.time, 'monotonic', side_effect=lambda: elapsed[0]), \
                        patch.object(m.time, 'sleep', side_effect=advance) as delay:
                    if current == 'dead':
                        m.quiesce(state)
                        delay.assert_not_called()
                    else:
                        with self.assertRaisesRegex(ValueError, instance) as refused:
                            m.quiesce(state)
                        self.assertNotIn(('systemctl', 'disable', sock), calls)
                        self.assertEqual(elapsed[0], 100)
                        self.assertEqual(log.getvalue().count(instance), 1)
                        self.assertIn('nothing was moved', str(refused.exception))
                        self.assertIn('wait a few minutes', str(refused.exception))
                        self.assertIn('move line', str(refused.exception))

    def test_quiesce_gives_all_handlers_one_grace_period_and_ignores_other_units(self):
        m = self.move
        pairs = dict(m.unit_pairs(str(self.root)))
        sockets = ['ce-owner-requests.socket', 'ce-hermes-broker.socket']
        state = dict(home=str(self.root), moves=[], active=sockets, enabled=sockets, units=list(pairs.items()))
        busy = self._service_row('ce-owner-requests@1.service') + '\n' + self._service_row('ce-hermes-broker@2.service', 'activating')
        unrelated = self._service_row('ce-owner-requests-extra@3.service') + '\n' + self._service_row('om-owner-requests@4.service')
        replies = iter([busy + '\n' + unrelated, unrelated])
        idle = self.slice_view.return_value
        self.slice_view.side_effect = lambda *a: next(replies, idle)

        def system(*args, **kw):
            return 'inactive'

        with patch.object(m, 'run', side_effect=system), patch.object(m, 'records', return_value={}), \
                patch.object(m.subprocess, 'run'), patch.object(m.time, 'sleep') as delay, \
                patch.object(m, 'check_open_ops', return_value=[]), \
                patch.object(m.time, 'monotonic', side_effect=lambda: sum(c.args[0] for c in delay.call_args_list)):
            m.quiesce(state)
        self.assertLessEqual(sum(c.args[0] for c in delay.call_args_list), 1)
        self.assertIsNone(next(replies, None))

    def test_handler_finishing_midway_releases_shared_wait_immediately(self):
        import io
        m = self.move
        elapsed = [0]

        def advance(seconds):
            elapsed[0] += seconds
            self.assertLessEqual(elapsed[0], 100)

        def system(*args, **kw):
            return '\n'.join(self._service_row(unit) for unit, end in
                             [('ce-owner-requests@8.service', 10), ('ce-secrets-relay@4.service', 47)]
                             if elapsed[0] < end) or self.slice_view.return_value
        self.slice_view.side_effect = system

        with patch.object(m, 'run', side_effect=system), patch('sys.stderr', new_callable=io.StringIO) as log, \
                patch.object(m.time, 'sleep', side_effect=advance), \
                patch.object(m.time, 'monotonic', side_effect=lambda: elapsed[0]):
            m.check_admission_handlers()
        self.assertEqual(elapsed[0], 47)
        self.assertEqual(len(log.getvalue().splitlines()), 1)
        self.assertIn('ce-owner-requests@8.service', log.getvalue())
        self.assertIn('ce-secrets-relay@4.service', log.getvalue())

    def test_busy_download_mount_stops_before_renames_and_hermes_slice_is_managed(self):
        m = self.move
        self.enterContext(patch.object(m, 'check_open_ops', return_value=[]))
        self.assertIn(('ce-hermes.slice', 'om-hermes.slice'), list(m.unit_pairs(str(self.root))))
        with patch.object(m, 'control') as control, patch.object(m.os.path, 'ismount', return_value=True):
            with self.assertRaisesRegex(ValueError, 'did not unmount'):
                m.quiesce(dict(active=['old.mount'], units=[['old.mount', 'new.mount']], download_mount=['old', 'new']))
            control.assert_called_once_with('stop', ['old.mount'])
        with patch.object(m, 'control') as control, patch.object(m.subprocess, 'run') as barrier, \
                patch.object(m, 'run', return_value='active'):
            with self.assertRaisesRegex(ValueError, 'Scheduled job did not finish: ce-monitor.service'):
                m.quiesce(dict(active=['ce-monitor.timer'], units=[['ce-monitor.service', 'om-monitor.service']]))
            control.assert_called_once_with('stop', ['ce-monitor.timer'])
            barrier.assert_called_once()
            self.assertIn('After=ce-monitor.service', barrier.call_args.args[0])



    def test_archived_lead_has_no_git_step_and_live_missing_seat_stops(self):
        import json
        m = self.move
        roles = self.root / 'roles'
        roles.mkdir()
        proc = self.root / 'proc'
        proc.mkdir()
        (proc / '10').mkdir()
        (proc / '10/environ').write_bytes(b'')
        (proc / '11').mkdir()
        (proc / '11/environ').write_bytes(b'PATH=/usr/bin\0ORCA_TERMINAL_HANDLE=term_other\0')
        (proc / '13').mkdir()  # vanished process (no environ file)
        record = roles / 'lead-sample.json'
        row = dict(role='lead', project='sample', state='retired', terminal=None, pending=None,
                   worktree=str(self.root / 'worktrees/sample/lead'), branch='orca/ce-lead')
        record.write_text(json.dumps(row))
        original = record.read_bytes()
        state = dict(home=str(self.root), owner='owner', edits=[])
        with patch.object(m, 'ROLES', roles), patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(m, 'OLD', self.root), patch.object(m, 'PROC', proc), patch.object(m, 'git') as git_step:
            m.role_plan(state)
            self.assertEqual(state['records_without_folder'], ['sample'])
            self.assertEqual(state['branches'], [])
            self.assertEqual(record.read_bytes(), original)
            # Retired lead retaining a dead terminal passes when Orca is inactive and /proc has no match.
            record.write_text(json.dumps(dict(row, terminal='term_old')))
            with patch.object(m, 'run', return_value='inactive'):
                m.role_plan(state)
                self.assertEqual(state['records_without_folder'], ['sample'])
            # Passes when Orca is active with a complete list that omits term_old.
            orca_ok = json.dumps({'ok': True, 'result': {
                'terminals': [{'handle': 'term_other'}], 'truncated': False, 'nextCursor': None, 'totalCount': 1,
            }})
            with patch.object(m, 'run', side_effect=['active', orca_ok]):
                m.role_plan(state)
                self.assertEqual(state['records_without_folder'], ['sample'])
            # Refuses if term_old is listed in Orca, if Orca list is truncated/unreadable, or if /proc holds it.
            orca_live = json.dumps({'ok': True, 'result': {
                'terminals': [{'handle': 'term_old'}], 'truncated': False, 'nextCursor': None, 'totalCount': 1,
            }})
            with patch.object(m, 'run', side_effect=['active', orca_live]), \
                    self.assertRaisesRegex(ValueError, 'live Orca terminal'):
                m.role_plan(state)
            orca_trunc = json.dumps({'ok': True, 'result': {
                'terminals': [], 'truncated': True, 'nextCursor': 'next', 'totalCount': 1,
            }})
            with patch.object(m, 'run', side_effect=['active', orca_trunc]), \
                    self.assertRaisesRegex(ValueError, 'Orca'):
                m.role_plan(state)
            with patch.object(m, 'run', side_effect=['active', subprocess.CalledProcessError(1, 'orca')]), \
                    self.assertRaisesRegex(ValueError, 'Orca'):
                m.role_plan(state)
            (proc / '12').mkdir()
            (proc / '12/environ').write_bytes(b'ORCA_TERMINAL_HANDLE=term_old\0')
            with self.assertRaisesRegex(ValueError, 'live process'):
                m.role_plan(state)
            (proc / '12/environ').unlink()
            (proc / '12').rmdir()
            # Permission error while scanning /proc refuses; vanished process does not.
            with patch.object(pathlib.Path, 'read_bytes', side_effect=PermissionError('denied')), \
                    self.assertRaisesRegex(ValueError, 'process environment'):
                m.proc_terminals()
            for change in (dict(state='running'), dict(state='unknown')):
                record.write_text(json.dumps(dict(row, **change)))
                with self.assertRaisesRegex(ValueError, 'missing lead folder'):
                    m.role_plan(state)
            git_step.assert_not_called()

    def test_agent_entries_go_forward_back_forward_without_replacing_owner_changes(self):
        import json
        import os
        import tomllib
        a = self.move.move_agents
        state = dict(home=str(self.root), uid=os.getuid())
        before = a.old_hooks()
        owner = dict(matcher='Bash', hooks=[dict(type='command', command='owner-command')])
        group = [owner, before[0], before[1], before[3]]
        settings = dict(env={'CLAUDE_CODE_TMPDIR': str(self.root / '.cache/ce-dev/claude')},
                        hooks={'PreToolUse': group})
        original = dict(command='/usr/bin/python3', args=['-I', a.OLD])
        other = dict(original, args=['-I', a.OLD, '--instance', 'sample'])
        servers = {'ce-browser': original, 'neighbour': other, 'personal': {'command': '/opt/example'}}
        for file in a.FILES:
            path = self.root / file
            path.parent.mkdir(parents=True, exist_ok=True)
            if file == a.CLAUDE:
                path.write_text(json.dumps(settings))
            elif path.suffix == '.toml':
                path.write_text('# keep\n' + ''.join(
                    f'[mcp_servers.{key}]\ncommand = "{val["command"]}"\nargs = {json.dumps(val.get("args", []))}\n'
                    for key, val in servers.items()))
            else:
                path.write_text(json.dumps({'mcpServers': servers, 'preferences': 'unrelated'}))
            path.chmod(0o600)
        for mode in ('plan', 'forward', 'back', 'plan', 'forward'):
            a.main(state, mode)
            if mode == 'plan':
                self.assertNotIn('owner-command', json.dumps(state))
                self.assertNotIn('unrelated', json.dumps(state))
                continue
            forward = mode == 'forward'
            for file in a.FILES:
                path = self.root / file
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                if file == a.CLAUDE:
                    doc = json.loads(path.read_bytes())
                    self.assertIn(owner, doc['hooks']['PreToolUse'])
                    self.assertEqual(doc['env']['CLAUDE_CODE_TMPDIR'],
                                     str(self.root / ('.cache/om/claude' if forward else '.cache/ce-dev/claude')))
                    if not forward:
                        self.assertEqual(doc['hooks']['PreToolUse'], group)
                        self.assertEqual(doc['changed'], 1)
                    doc['changed'] = 1
                    path.write_text(json.dumps(doc))
                    continue
                if path.suffix == '.toml':
                    self.assertTrue(path.read_text().startswith('# keep\n'))
                    entries = tomllib.loads(path.read_text())['mcp_servers']
                else:
                    entries = json.loads(path.read_bytes())['mcpServers']
                key = 'om-browser' if forward else 'ce-browser'
                self.assertEqual(set(entries), {key, 'neighbour', 'personal'})
                self.assertEqual(entries[key]['args'], ['-I', a.NEW if forward else a.OLD])
                self.assertEqual(entries['neighbour']['args'], ['-I', a.NEW if forward else a.OLD, '--instance', 'sample'])
                self.assertEqual(entries['personal']['command'], '/opt/example')
        path = self.root / a.CLAUDE
        doc = json.loads(path.read_bytes())
        doc['env']['CLAUDE_CODE_TMPDIR'] = '/owner-choice'
        path.write_text(json.dumps(doc))
        with patch('sys.stderr', new_callable=__import__('io').StringIO) as error:
            a.main(state, 'back')
        self.assertIn('CLAUDE_CODE_TMPDIR', error.getvalue())
        self.assertEqual(json.loads(path.read_bytes())['env']['CLAUDE_CODE_TMPDIR'], '/owner-choice')
        self.assertIn('ce-browser', json.loads((self.root / a.FILES[1]).read_bytes())['mcpServers'])

    def test_agent_write_refuses_a_concurrent_edit_and_unknown_old_paths(self):
        import os
        a = self.move.move_agents
        path = self.root / a.CLAUDE
        path.parent.mkdir(parents=True)
        path.write_text('{}')
        path.chmod(0o600)
        info, raw = a.read(path, os.getuid())
        path.write_text('{"new": true}')
        with self.assertRaises(ValueError):
            a.write(path, info, raw, '{"other":true}')
        self.assertEqual(path.read_text(), '{"new": true}')
        path.write_text('{"custom":"/usr/local/lib/ce-dev/secret-leaf-marker"}')
        with self.assertRaisesRegex(ValueError, 'Agent fields') as error:
            a.main(dict(home=str(self.root), uid=os.getuid()), 'plan')
        self.assertNotIn('secret-leaf-marker', str(error.exception))
        self.assertNotIn('/usr/local/lib/ce-dev', str(error.exception))

    def test_agent_plugin_migrates_reverts_and_refuses_edits(self):
        import os
        a = self.move.move_agents
        etc = self.root / 'etc'
        etc.mkdir()
        (etc / 'AGENTS.md').write_text('old orders\n')
        (etc / 'PROFILES.md').write_text('old profiles\n')
        old_dir = self.root / a.PLUGIN
        new_dir = self.root / a.install.AGY_PLUGIN_DIR
        (old_dir / 'rules').mkdir(parents=True)
        old_manifest = a.install.AGY_PLUGIN_MANIFEST_TEXT.replace('/etc/om/', '/etc/ce-dev/')
        old_rules = 'old orders\n\nold profiles\n'
        (old_dir / 'plugin.json').write_text(old_manifest)
        (old_dir / 'rules/AGENTS.md').write_text(old_rules)
        for p in (old_dir / 'plugin.json', old_dir / 'rules/AGENTS.md'):
            p.chmod(0o600)
        import json as _json
        cs = self.root / a.CLAUDE
        cs.parent.mkdir(parents=True, exist_ok=True)
        cs.write_text(_json.dumps({
            'env': {'CLAUDE_CODE_TMPDIR': str(self.root / '.cache/ce-dev/claude')},
            'hooks': {'PreToolUse': list(a.old_hooks()[:2])},
        }) + '\n')
        cs.chmod(0o600)
        state = dict(home=str(self.root), uid=os.getuid())
        with patch.object(a, 'ETC', etc):
            a.main(state, 'plan')
            self.assertEqual(state['agent_fields'][a.PLUGIN], {'plugin': True})
            a.main(state, 'forward')
            self.assertFalse(old_dir.exists())
            self.assertTrue(new_dir.is_dir())
            (new_dir / 'plugin.json').write_text(a.install.AGY_PLUGIN_MANIFEST_TEXT)
            (new_dir / 'rules/AGENTS.md').write_text('new orders\n')
            a.main(state, 'installed')
            a.main(state, 'back')
            self.assertFalse(new_dir.exists())
            self.assertEqual((old_dir / 'plugin.json').read_text(), old_manifest)
            self.assertEqual((old_dir / 'rules/AGENTS.md').read_text(), old_rules)
            (old_dir / 'rules/AGENTS.md').write_text('custom owner edit\n')
            with self.assertRaisesRegex(ValueError, 'Agent fields'):
                a.main(dict(home=str(self.root), uid=os.getuid()), 'plan')

    def test_literal_pre_move_claude_mail_hook_migrates_and_reverts(self):
        import json
        import os
        a = self.move.move_agents
        literal_mail_cmd = (
            ': ce-dev-managed-question-hook; : mail-check; '
            'if [ "${CE_DEV_OWNER_SESSION:-}" = 1 ]; then exit 0; fi; '
            'if [ -n "${ORCA_TERMINAL_HANDLE:-}" ] || [ "${CE_CONTEXT:-}" = coding ] '
            '|| [ -n "${CE_AGENT_UNIT:-}" ]; then exec /usr/bin/python3 -I '
            '/usr/local/lib/ce-dev/bin/ce-agent-question-hook --mail-check; fi'
        )
        mail_hook = {'matcher': '^Bash$', 'hooks': [{'type': 'command', 'command': literal_mail_cmd, 'timeout': 5}]}
        path = self.root / a.CLAUDE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            'env': {'CLAUDE_CODE_TMPDIR': str(self.root / '.cache/ce-dev/claude')},
            'hooks': {'PreToolUse': [mail_hook]},
        }))
        path.chmod(0o600)
        state = dict(home=str(self.root), uid=os.getuid())
        a.main(state, 'plan')
        a.main(state, 'forward')
        migrated = json.loads(path.read_bytes())['hooks']['PreToolUse']
        self.assertIn(a.hooks.mail_settings(), migrated)
        self.assertNotIn(literal_mail_cmd, path.read_text())
        a.main(state, 'back')
        self.assertEqual(json.loads(path.read_bytes())['hooks']['PreToolUse'], [mail_hook])

    def test_project_cache_keys_kept_byte_for_byte_and_other_old_paths_refused(self):
        import json
        import os
        a = self.move.move_agents
        p1 = str(self.root / '.cache/ce-dev/tasks/demo/one')
        p2 = str(self.root / '.cache/ce-devbox/tasks/demo/two')
        claude_json = self.root / '.local/state/claude/.claude.json'
        claude_settings = self.root / '.local/state/claude/settings.json'
        codex_toml = self.root / '.local/state/codex/config.toml'
        for p in (claude_json, claude_settings, codex_toml):
            p.parent.mkdir(parents=True, exist_ok=True)
        claude_settings.write_text(json.dumps({
            'env': {'CLAUDE_CODE_TMPDIR': str(self.root / '.cache/ce-dev/claude')},
            'hooks': {'PreToolUse': list(a.old_hooks()[:2])},
        }) + '\n')
        claude_settings.chmod(0o600)
        claude_raw = json.dumps({
            'projects': {p1: {'allowedTools': []}, p2: {'hasTrustDialogAccepted': True}},
            'unrelated': 'keep',
        }, indent=2) + '\n'
        codex_raw = (
            f'[projects."{p1}"]\ntrust_level = "trusted"\n\n'
            f'[projects."{p2}"]\ntrust_level = "trusted"\n'
        )
        claude_json.write_text(claude_raw)
        codex_toml.write_text(codex_raw)
        for p in (claude_json, codex_toml):
            p.chmod(0o600)
        state = dict(home=str(self.root), uid=os.getuid())
        a.main(state, 'plan')
        self.assertEqual(state['kept_project_keys'], {
            '.local/state/claude/.claude.json': 2,
            '.local/state/codex/config.toml': 2,
        })
        self.assertNotIn(p1, json.dumps(state))
        self.assertNotIn(p2, json.dumps(state))
        a.main(state, 'forward')
        self.assertEqual(claude_json.read_text(), claude_raw)
        self.assertEqual(codex_toml.read_text(), codex_raw)
        a.main(state, 'back')
        self.assertEqual(claude_json.read_text(), claude_raw)
        self.assertEqual(codex_toml.read_text(), codex_raw)
        # Refusals beside .claude.json: old path inside value, /var/cache key, non-projects key.
        for bad_doc in (
            {'projects': {p1: {'cwd': p1}}},
            {'projects': {p1: {'hook': '/etc/ce-dev/x'}}},
            {'projects': {'/var/cache/ce-dev/tasks/demo': {'allowedTools': []}}},
            {'other': {p1: {}}},
        ):
            claude_json.write_text(json.dumps(bad_doc))
            with self.assertRaisesRegex(ValueError, r'\.claude\.json'):
                a.main(dict(home=str(self.root), uid=os.getuid()), 'plan')
        claude_json.write_text(claude_raw)
        # Refusals beside Codex config.toml: old path in body, /var/cache table, old path in comment.
        for bad_toml in (
            f'[projects."{p1}"]\ntrust_level = "trusted"\ncwd = "{p1}"\n',
            '[projects."/var/cache/ce-dev/tasks/demo"]\ntrust_level = "trusted"\n',
            f'[projects."{p1}"] # /etc/ce-dev/old\ntrust_level = "trusted"\n',
        ):
            codex_toml.write_text(bad_toml)
            with self.assertRaisesRegex(ValueError, r'config\.toml'):
                a.main(dict(home=str(self.root), uid=os.getuid()), 'plan')

    def test_failed_units_and_preflight_collect_all_stops_with_recovery_action(self):
        import json
        m = self.move
        ledger = self.root / 'install-files.json'
        drifted = self.root / 'etc-file'
        drifted.write_text('edited')
        ledger.write_text(json.dumps({str(drifted): '0' * 64}))
        state = dict(home=str(self.root), units=[['ce-monitor.service', 'om-monitor.service'],
                                                 ['ce-project-audit.service', 'om-project-audit.service']],
                     access=[], active=[], enabled=[])
        errors = []
        with patch.object(m, 'OLD', self.root / 'old'), patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(m, 'run', side_effect=['failed', 'failed']), \
                patch.object(m, 'Path', side_effect=lambda p: ledger if str(p) == '/var/lib/ce-dev/install-files.json' else pathlib.Path(p)):
            m.plan_files(state, lambda ok, msg: None if ok else errors.append(msg))
        joined = '\n'.join(errors)
        self.assertIn('Managed file drift', joined)
        self.assertIn('ce-monitor.service', joined)
        self.assertIn('journalctl -u ce-monitor.service', joined)
        self.assertIn('systemctl reset-failed ce-monitor.service', joined)
        self.assertIn('ce-project-audit.service', joined)
        self.assertIn('systemctl reset-failed ce-project-audit.service', joined)

    def test_browser_policies_and_renamed_originals_cleaned_forward_and_back(self):
        import json
        m = self.move
        self.assertEqual(m.managed_name('/etc/ce-dev/browser-policies/ce-cert-window.json'),
                         '/etc/om/browser-policies/om-cert-window.json')
        self.assertEqual(m.managed_name('/etc/systemd/system/ce.slice'), '/etc/systemd/system/om.slice')
        self.assertEqual(m.managed_name('/etc/systemd/system/home-demo-Downloads-ce\\x2dbrowser.mount'),
                         '/etc/systemd/system/home-demo-Downloads-om\\x2dbrowser.mount')
        etc_old = self.root / 'etc/ce-dev'
        etc_new = self.root / 'etc/om'
        (etc_new / 'browser-policies').mkdir(parents=True)
        (etc_new / 'browser-policies/ce-browser.json').write_text('{}')
        (etc_new / 'browser-policies/ce-cert-window.json').write_text('{"SSLErrorOverrideAllowedForOrigins":[]}')
        policy = etc_new / 'browser-policies'
        saved_policy = (policy.stat(), m.fingerprint(policy))
        (etc_new / 'AGENTS.md').write_text('keep')
        native = self.root / 'etc/chromium/native-messaging-hosts/com.example.ce_browser.json'
        bash_c = self.root / 'etc/bash_completion.d/ce-dev'
        zsh_c = self.root / 'usr/local/share/zsh/site-functions/_ce-dev'
        for p in (native, bash_c, zsh_c):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text('old')
        orig_sshd = self.root / 'original-sshd-1'
        orig_sshd_text = 'Include /etc/ssh/sshd_config.d/*.conf\n'
        orig_sshd.write_text(orig_sshd_text)
        orig_sshd.chmod(0o600)
        sshd = self.root / 'sshd_config'
        sshd.write_text(orig_sshd_text)
        data = self.root / 'var/lib/om'
        data.mkdir(parents=True)
        state = dict(
            home=str(self.root), ledger={}, access=[], units=[],
            sshd_backup={'name': orig_sshd.name,
                         'sha256': __import__('hashlib').sha256(orig_sshd_text.encode()).hexdigest(),
                         'mode': 0o600},
            moves=[[str(etc_old), str(etc_new), etc_new.stat().st_dev, etc_new.stat().st_ino]],
            originals=[
                str(etc_old / 'browser-policies/ce-browser.json'),
                str(etc_old / 'browser-policies/ce-cert-window.json'),
                str(etc_old / 'AGENTS.md'),
                str(native), str(bash_c), str(zsh_c),
            ],
            targets=[
                str(etc_new / 'browser-policies/om-browser.json'),
                str(etc_new / 'browser-policies/ce-cert-window.json'),
                str(etc_new / 'AGENTS.md'),
            ],
            done=[], attempted=['files', 'move:' + str(etc_old)], branches=[], accounts=[], edits=[],
            active=[], enabled=[], records={}, commit='a' * 40,
        )
        self.enterContext(patch.object(m, 'OLD', etc_old))
        self.enterContext(patch.object(m, 'NEW', etc_new))
        with patch.object(m, 'DATA', data), patch.object(m, 'SSH', sshd), \
                patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(m, 'check_access'), patch.object(m, 'run'):
            m.prepare_files(state)
        self.assertFalse((etc_new / 'browser-policies/ce-browser.json').exists())
        self.assertFalse((etc_new / 'browser-policies/ce-cert-window.json').exists())
        self.assertFalse(native.exists())
        self.assertFalse(bash_c.exists())
        self.assertFalse(zsh_c.exists())
        self.assertTrue((etc_new / 'AGENTS.md').exists())
        # The install writer keeps the certificate filename and changes the browser filename.
        (policy / 'om-browser.json').write_text('{"new":true}')
        (policy / 'ce-cert-window.json').write_text('{"new":true}')
        (self.root / 'before.tar').write_bytes(b'bak')
        state['backup'] = __import__('hashlib').sha256(b'bak').hexdigest()
        with patch.object(m.om_kit, '_owned', return_value=True), patch.object(m, 'restore'), \
                patch.object(m, 'check_access'), patch.object(m, 'run'):
            m.back(state)
        self.assertTrue(etc_old.is_dir())
        returned = etc_old / 'browser-policies'
        self.assertEqual(m.fingerprint(returned), saved_policy[1])
        self.assertEqual(returned.stat()[0:6], saved_policy[0][0:6])
        kept, = self.root.rglob('om-browser.json')
        self.assertNotEqual(kept.parent, returned)
        self.assertEqual(kept.read_text(), '{"new":true}')

    def test_config_json_writable_profiles_migrates_known_and_refuses_unknown(self):
        import json
        m = self.move
        etc_old = self.root / 'etc/ce-dev'
        etc_new = self.root / 'etc/om'
        etc_old.mkdir(parents=True)
        cfg = etc_old / 'config.json'
        cfg.write_text(json.dumps({
            'version': 2,
            'writable_profiles': [
                '.local/state/pod', '.local/state/ce-devbox/reports',
                '.local/state/ce-gd', '.local/state/ce-dev/reports', 'custom',
            ],
        }))
        roles = self.root / 'roles'
        roles.mkdir()
        state = dict(home=str(self.root), edits=[])
        with patch.object(m, 'OLD', etc_old), patch.object(m, 'ROLES', roles), \
                patch.object(m.om_kit, '_owned', return_value=True):
            m.role_plan(state)
        self.assertIn(str(cfg), state['edits'])
        before_raw = cfg.read_bytes()
        etc_old.rename(etc_new)
        state['moves'] = [[str(etc_old), str(etc_new)]]
        with patch.object(m.os, 'chown'):
            m.edit(state, str(cfg))
        updated = json.loads((etc_new / 'config.json').read_bytes())
        self.assertEqual(updated['writable_profiles'], [
            '.local/state/pod', '.local/state/ce-devbox/reports',
            '.local/state/om-gd', '.local/state/om/reports', 'custom',
        ])
        # Restored original keeps .local/state/ce-devbox/reports intact too.
        etc_new.rename(etc_old)
        cfg.write_bytes(before_raw)
        self.assertIn('.local/state/ce-devbox/reports', json.loads(cfg.read_bytes())['writable_profiles'])
        # Any other unknown legacy entry (including other ce-devbox paths) must still stop preflight.
        for bad_entry in ('.local/state/ce-custom/data', '.local/state/ce-devbox/other'):
            cfg.write_text(json.dumps({'writable_profiles': ['.local/state/ce-devbox/reports', bad_entry]}))
            with patch.object(m, 'OLD', etc_old), patch.object(m, 'ROLES', roles), \
                    patch.object(m.om_kit, '_owned', return_value=True), \
                    self.assertRaisesRegex(ValueError, bad_entry):
                m.role_plan(dict(home=str(self.root), edits=[]))

    def test_backup_runs_after_quiesce_and_records_timing_and_named_exclusions(self):
        import os
        m = self.move
        order = []
        pid = os.getpid()
        started = pathlib.Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19]
        state = dict(commit='a' * 40, original_login=[pid, started], approved=m.today(),
                     done=['access', 'login'], moves=[], accounts=[], branches=[], edits=[],
                     records={}, active=[], enabled=[], targets=[], units=[], access=[], home=str(self.root))
        with patch.object(m, 'quiesce', side_effect=lambda _: order.append('stop')), \
                patch.object(m, 'backup', side_effect=lambda _: order.append('backup')), \
                patch.object(m, 'om_settings'), patch.object(m, 'prepare_files'), patch.object(m, 'install'), \
                patch.object(m, 'records', return_value={}), \
                patch.object(m, 'control'), patch.object(m, 'exists', return_value=False):
            m.forward(state, {})
        self.assertEqual(order, ['stop', 'backup'])
        # Verify backup() excludes caches/aside-moved trees, names them, and records backup_seconds.
        cache_dir = self.root / '.cache/ce-dev'
        cache_dir.mkdir(parents=True)
        keep_dir = self.root / 'keep'
        keep_dir.mkdir()
        (keep_dir / 'file.txt').write_text('ok')
        tar_calls = []
        def fake_run(*args, **kw):
            tar_calls.append(args)
            if '-cpf' in args:
                (self.root / 'before.tar').write_bytes(b'archive')
        bak_state = dict(home=str(self.root), originals=[], edits=[],
                         moves=[[str(cache_dir), str(self.root / '.cache/om')], [str(keep_dir), str(self.root / 'keep2')]])
        with patch.object(m, 'run', side_effect=fake_run):
            m.backup(bak_state)
        self.assertIn(str(cache_dir), bak_state['backup_excluded'])
        self.assertIsInstance(bak_state['backup_seconds'], float)
        cpf_args = tar_calls[0]
        self.assertIn(str(keep_dir).lstrip('/'), cpf_args)
        self.assertNotIn(str(cache_dir).lstrip('/'), cpf_args)

    def test_hermes_deferred_start_and_rollback_after_new_hermes_mutated_state(self):
        import io
        import os
        import tarfile
        m = self.move
        pid = os.getpid()
        started = pathlib.Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19]
        state = dict(commit='a' * 40, original_login=[pid, started], approved=m.today(),
                     done=['access', 'login'], moves=[], accounts=[], branches=[], edits=[],
                     records={}, active=['ce-hermes.service', 'ce-browser.service'], enabled=[],
                     targets=[], units=[['ce-hermes.service', 'om-hermes.service'],
                                        ['ce-browser.service', 'om-browser.service']],
                     access=[], home=str(self.root))
        started_units = []
        with patch.object(m, 'quiesce'), patch.object(m, 'backup'), patch.object(m, 'om_settings'), \
                patch.object(m, 'prepare_files'), patch.object(m, 'install'), \
                patch.object(m, 'records', return_value={}), \
                patch.object(m, 'control', side_effect=lambda act, u: started_units.extend(u) if act == 'start' else None), \
                patch.object(m, 'exists', return_value=False), \
                patch('sys.stdout', new_callable=io.StringIO) as out, \
                patch('sys.stderr', new_callable=io.StringIO) as err:
            m.forward(state, {})
        self.assertTrue(state.get('hermes_deferred'))
        self.assertEqual(started_units, ['om-browser.service'])
        self.assertIn('Hermes: not started, rebuild owed', out.getvalue())
        self.assertIn('Hermes: not started, rebuild owed', err.getvalue())
        # Rollback after new Hermes ran once and mutated /home/ce-hermes, /var/lib/ce-dev/hermes, and /etc/hermes/config.yaml.
        fs = self.root / 'fs'
        h_home = fs / 'home/ce-hermes'
        h_state = fs / 'var/lib/ce-dev/hermes'
        h_cfg = fs / 'etc/hermes/config.yaml'
        (h_home / '.hermes').mkdir(parents=True)
        h_state.mkdir(parents=True)
        h_cfg.parent.mkdir(parents=True)
        (h_home / '.hermes/jobs.json').write_text('{"old": true}\n')
        (h_state / 'admin-mode.json').write_text('{"mode": "old"}\n')
        h_cfg.write_text('old: true\n')
        archive = self.root / 'before.tar'
        with tarfile.open(archive, 'w') as tar:
            import io
            member = tarfile.TarInfo('var/lib/ce-dev/install-files.json')
            member.size = 3
            tar.addfile(member, io.BytesIO(b'{}\n'))
            tar.add(h_home, arcname='home/ce-hermes')
            tar.add(h_state, arcname='var/lib/ce-dev/hermes')
            tar.add(h_cfg, arcname='etc/hermes/config.yaml')
        # Mutate as if new Hermes ran once on the moved directories.
        (h_home / '.hermes/jobs.json').write_text('{"mutated": true}\n')
        (h_home / '.hermes/om-only.txt').write_text('extra')
        (h_state / 'new-run.json').write_text('extra')
        h_cfg.write_text('new: true\n')
        rstate = dict(
            home=str(self.root),
            backup=__import__('hashlib').sha256(archive.read_bytes()).hexdigest(),
            originals=[], edits=[], records={},
            reversing=['install', 'hermes-config'],
            hermes_backup=['/home/ce-hermes', '/var/lib/ce-dev/hermes', '/etc/hermes/config.yaml'],
        )
        def fake_tar(*args, **kw):
            names = list(args[args.index('--') + 1:])
            with tarfile.open(archive, 'r') as tar:
                members = [mem for mem in tar.getmembers()
                           if any(mem.name == n or mem.name.startswith(n + '/') for n in names)]
                tar.extractall(fs, members=members, filter='data')
        real_path = pathlib.Path
        def remap(p):
            s = str(p)
            for prefix in ('/home/ce-hermes', '/var/lib/ce-dev/hermes', '/etc/hermes'):
                if s == prefix or s.startswith(prefix + '/'):
                    return fs / s.lstrip('/')
            return real_path(p)
        with patch.object(m, 'Path', side_effect=remap), patch.object(m, 'run', side_effect=fake_tar), \
                patch.object(m, 'records', return_value={}):
            m.restore(rstate)
        self.assertEqual((h_home / '.hermes/jobs.json').read_text(), '{"old": true}\n')
        self.assertFalse((h_home / '.hermes/om-only.txt').exists())
        self.assertFalse((h_state / 'new-run.json').exists())
        self.assertEqual((h_state / 'admin-mode.json').read_text(), '{"mode": "old"}\n')
        self.assertEqual(h_cfg.read_text(), 'old: true\n')

    def test_forced_failure_between_install_and_start_stops_units_and_reverts_plugin(self):
        import os
        m = self.move
        a = m.move_agents
        # Part 1 (a2.6): install ran, failed before enable/start; back() must stop, disable and unlink om-* units.
        units_dir = self.root / 'systemd'
        units_dir.mkdir()
        for unit in ('om-phone.socket', 'om-disk-hygiene.timer', 'om-orca-restart-report.service'):
            (units_dir / unit).write_text('[Unit]\n')
        (self.root / 'before.tar').write_bytes(b'bak')
        state = dict(
            commit='a' * 40, home=str(self.root), done=['access', 'login', 'stop', 'backup', 'files', 'install'],
            attempted=['access', 'login', 'stop', 'backup', 'files', 'install'],
            moves=[], accounts=[], branches=[], edits=[], access=[],
            units=[['ce-disk-hygiene.timer', 'om-disk-hygiene.timer']],
            targets=[str(units_dir / 'om-disk-hygiene.timer')],
            active=[], enabled=[], records={},
            backup=__import__('hashlib').sha256(b'bak').hexdigest(),
        )
        ctl = []
        with patch.object(m, 'UNITS', units_dir), patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(m, 'control', side_effect=lambda act, u: ctl.append((act, list(u)))), \
                patch.object(m, 'restore'), patch.object(m, 'check_access'), patch.object(m, 'run'), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()):
            m.back(state)
        stopped = [u for act, us in ctl if act == 'stop' for u in us]
        disabled = [u for act, us in ctl if act == 'disable' for u in us]
        for unit in ('om-phone.socket', 'om-disk-hygiene.timer', 'om-orca-restart-report.service'):
            self.assertIn(unit, stopped)
            self.assertIn(unit, disabled)
            self.assertFalse((units_dir / unit).exists())
        # Part 2 (a2.7): install overwrote AGY plugin before agent-readback ran; back() must still revert cleanly.
        etc = self.root / 'etc'
        etc.mkdir()
        (etc / 'AGENTS.md').write_text('old orders\n')
        (etc / 'PROFILES.md').write_text('old profiles\n')
        old_dir = self.root / a.PLUGIN
        new_dir = self.root / a.install.AGY_PLUGIN_DIR
        (old_dir / 'rules').mkdir(parents=True)
        old_manifest = a.install.AGY_PLUGIN_MANIFEST_TEXT.replace('/etc/om/', '/etc/ce-dev/')
        old_rules = 'old orders\n\nold profiles\n'
        (old_dir / 'plugin.json').write_text(old_manifest)
        (old_dir / 'rules/AGENTS.md').write_text(old_rules)
        for p in (old_dir / 'plugin.json', old_dir / 'rules/AGENTS.md'):
            p.chmod(0o600)
        import json as _json2
        cs2 = self.root / a.CLAUDE
        cs2.parent.mkdir(parents=True, exist_ok=True)
        cs2.write_text(_json2.dumps({
            'env': {'CLAUDE_CODE_TMPDIR': str(self.root / '.cache/ce-dev/claude')},
            'hooks': {'PreToolUse': list(a.old_hooks()[:2])},
        }) + '\n')
        cs2.chmod(0o600)
        pstate = dict(home=str(self.root), uid=os.getuid())
        with patch.object(a, 'ETC', etc):
            a.main(pstate, 'plan')
            a.main(pstate, 'forward')
            expected = a.expected_installed_plugin()
            (new_dir / 'plugin.json').write_text(expected['plugin.json'])
            (new_dir / 'rules/AGENTS.md').write_text(expected['rules/AGENTS.md'])
            # Deliberately skip a.main(pstate, 'installed') to simulate failure before agent-readback.
            a.main(pstate, 'back')
            self.assertFalse(new_dir.exists())
            self.assertEqual((old_dir / 'plugin.json').read_text(), old_manifest)
            self.assertEqual((old_dir / 'rules/AGENTS.md').read_text(), old_rules)
            # Hand-edited rules without agent-readback must still be preserved (not overwritten).
            a.main(pstate, 'plan')
            a.main(pstate, 'forward')
            (new_dir / 'rules/AGENTS.md').write_text('hand edited by owner\n')
            with patch('sys.stderr', new_callable=__import__('io').StringIO) as err:
                a.main(pstate, 'back')
            self.assertIn(a.PLUGIN, err.getvalue())
            self.assertEqual((new_dir / 'rules/AGENTS.md').read_text(), 'hand edited by owner\n')

    def test_agent_write_tolerates_atime_update_and_back_fails_when_agent_unrestored(self):
        import io
        import json
        import os
        import types
        m = self.move
        a = m.move_agents
        path = self.root / a.CLAUDE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"env":{"CLAUDE_CODE_TMPDIR":"' + str(self.root / '.cache/om/claude') + '"}}')
        path.chmod(0o600)
        info, raw = a.read(path, os.getuid())
        def fake_stat(**overrides):
            fields = {k: getattr(info, k) for k in (
                'st_dev', 'st_ino', 'st_size', 'st_atime', 'st_atime_ns',
                'st_mtime', 'st_mtime_ns', 'st_ctime', 'st_ctime_ns', 'st_uid', 'st_gid', 'st_mode')}
            fields.update(overrides)
            return types.SimpleNamespace(**fields)
        # Access time alone differing (as relatime does on first read) must NOT block write/restore.
        before_atime = fake_stat(st_atime=info.st_atime - 60, st_atime_ns=info.st_atime_ns - 60_000_000_000)
        self.assertEqual(a.stat_key(before_atime), a.stat_key(info))
        restored = '{"env":{"CLAUDE_CODE_TMPDIR":"' + str(self.root / '.cache/ce-dev/claude') + '"}}\n'
        a.write(path, before_atime, raw, restored)
        self.assertEqual(path.read_text(), restored)
        # Changing ctime, size, mode, or file content MUST each be refused.
        info2, raw2 = a.read(path, os.getuid())
        def fake_stat2(**overrides):
            fields = {k: getattr(info2, k) for k in (
                'st_dev', 'st_ino', 'st_size', 'st_atime', 'st_atime_ns',
                'st_mtime', 'st_mtime_ns', 'st_ctime', 'st_ctime_ns', 'st_uid', 'st_gid', 'st_mode')}
            fields.update(overrides)
            return types.SimpleNamespace(**fields)
        for label, bad in (
            ('ctime', fake_stat2(st_ctime_ns=info2.st_ctime_ns - 1)),
            ('size', fake_stat2(st_size=info2.st_size + 1)),
            ('mode', fake_stat2(st_mode=info2.st_mode ^ 0o004)),
        ):
            with self.subTest(changed=label), self.assertRaisesRegex(ValueError, 'settings changed'):
                a.write(path, bad, raw2, '{"env":{}}\n')
            self.assertEqual(path.read_text(), restored)
        path.write_text('{"env":{"CLAUDE_CODE_TMPDIR":"/owner-edit"}}\n')
        with self.assertRaisesRegex(ValueError, 'settings changed'):
            a.write(path, info2, raw2, '{"env":{}}\n')
        self.assertEqual(path.read_text(), '{"env":{"CLAUDE_CODE_TMPDIR":"/owner-edit"}}\n')
        # In back(), if an agent file cannot be restored, everything else comes back first, then back() errors.
        state = dict(
            commit='a' * 40, home=str(self.root), uid=os.getuid(),
            done=['access', 'login', 'stop', 'backup', 'agents'],
            attempted=['access', 'login', 'stop', 'backup', 'agents'],
            moves=[], accounts=[], branches=[], edits=[], access=[], units=[], targets=[],
            active=['ce-browser.service'], enabled=['ce-browser.service'], records={},
            agent_fields={a.CLAUDE: {'temp': True}},
        )
        ctl = []
        with patch.object(m, 'control', side_effect=lambda act, u: ctl.append((act, list(u)))), \
                patch.object(m, 'check_access'), patch.object(m, 'run'), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()), \
                patch('sys.stderr', new_callable=io.StringIO):
            with self.assertRaisesRegex(ValueError, r'\.local/state/claude/settings\.json \(CLAUDE_CODE_TMPDIR\)'):
                m.back(state)
        self.assertIn(('enable', ['ce-browser.service']), ctl)
        self.assertIn(('start', ['ce-browser.service']), ctl)
        self.assertEqual(json.loads(m.JOURNAL.read_bytes())['last'], ['back', 'incomplete'])

    def test_back_preflight_refusal_leaves_new_installation_untouched_and_distinguishes_sides(self):
        import hashlib
        from unittest.mock import Mock
        m = self.move
        # rename() distinguishes missing/changed source from occupied target.
        src, dst = self.root / 'src', self.root / 'dst'
        src.mkdir()
        ident = src.stat().st_dev, src.stat().st_ino
        dst.mkdir()
        with self.assertRaisesRegex(ValueError, 'Occupied target'):
            m.rename(src, dst, *ident)
        dst.rmdir()
        with self.assertRaisesRegex(ValueError, 'Unexpected source'):
            m.rename(src, dst, ident[0], ident[1] + 999)
        # back() preflight refuses BEFORE stopping units, moving /usr/local/lib/om aside, or undoing branches.
        om_state = self.root / '.local/state/om'
        old_state = self.root / '.local/state/ce-dev'
        om_state.mkdir(parents=True)
        (self.root / 'before.tar').write_bytes(b'bak')
        state = dict(
            commit='a' * 40, home=str(self.root), owner='owner',
            done=['access', 'login', 'stop', 'backup', 'move:' + str(old_state), 'branch:lead', 'files', 'install'],
            attempted=['access', 'login', 'stop', 'backup', 'move:' + str(old_state), 'branch:lead', 'files', 'install'],
            moves=[[str(old_state), str(om_state), om_state.stat().st_dev, om_state.stat().st_ino + 12345]],
            accounts=[], branches=[['lead', 'orca/ce-lead', 'os/lead']], edits=[], access=[], units=[], targets=[],
            active=[], enabled=[], records={}, backup=hashlib.sha256(b'bak').hexdigest(),
        )
        ctl = Mock()
        br = Mock()
        with patch.object(m, 'control', ctl), patch.object(m, 'branch', br), \
                patch.object(m, 'git', return_value='os/lead'), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()):
            with self.assertRaisesRegex(ValueError, r'(?s)Rollback preflight refused.*Unexpected source'):
                m.back(state)
        ctl.assert_not_called()
        br.assert_not_called()
        self.assertNotIn('reversing', state)
        self.assertFalse(m.JOURNAL.exists())
        self.assertTrue(om_state.is_dir())

    def test_back_moves_recreated_empty_and_non_empty_old_state_folder_aside(self):
        import hashlib
        import io
        m = self.move
        for non_empty in (False, True):
            with self.subTest(non_empty=non_empty):
                sub = self.root / ('non-empty' if non_empty else 'empty')
                old_state = sub / '.local/state/ce-dev'
                om_state = sub / '.local/state/om'
                om_state.mkdir(parents=True)
                (om_state / 'original.txt').write_text('moved-state')
                orig_id = om_state.stat().st_dev, om_state.stat().st_ino
                # Recreate ~/.local/state/ce-dev (empty or non-empty) after installation finished.
                old_state.mkdir(parents=True)
                if non_empty:
                    (old_state / 'reports').mkdir()
                    (old_state / 'reports/late.txt').write_text('keep-me')
                bak = self.root / 'before.tar'
                bak.write_bytes(b'archive')
                state = dict(
                    commit='a' * 40, home=str(sub),
                    done=['access', 'login', 'stop', 'backup', 'move:' + str(old_state), 'files', 'install'],
                    attempted=['access', 'login', 'stop', 'backup', 'move:' + str(old_state), 'files', 'install'],
                    moves=[[str(old_state), str(om_state), *orig_id]],
                    accounts=[], branches=[], edits=[], access=[], units=[], targets=[],
                    active=[], enabled=[], records={}, backup=hashlib.sha256(b'archive').hexdigest(),
                )
                with patch.object(m, 'control'), patch.object(m, 'restore'), patch.object(m, 'check_access'), \
                        patch.object(m, 'run'), \
                        patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()), \
                        patch('sys.stderr', new_callable=io.StringIO) as err:
                    m.back(state)
                self.assertFalse(om_state.exists())
                self.assertEqual((old_state.stat().st_dev, old_state.stat().st_ino), orig_id)
                self.assertEqual((old_state / 'original.txt').read_text(), 'moved-state')
                self.assertEqual(len(state['aside']), 1)
                aside_path = pathlib.Path(state['aside'][0][1])
                self.assertTrue(aside_path.is_dir())
                self.assertIn(str(aside_path), err.getvalue())
                if non_empty:
                    self.assertEqual((aside_path / 'reports/late.txt').read_text(), 'keep-me')

    def test_install_run_logged_captures_full_output_to_root_only_file(self):
        import re
        import sys
        m = self.move
        log_path = self.root / 'install-test.log'
        with self.assertRaisesRegex(ValueError, re.escape(str(log_path))):
            m.run_logged(log_path, sys.executable, '-c',
                         'import sys; print("out-line"); print("err-line", file=sys.stderr); sys.exit(3)')
        self.assertEqual(log_path.stat().st_mode & 0o777, 0o600)
        body = log_path.read_text()
        self.assertIn('out-line', body)
        self.assertIn('err-line', body)

    def test_back_preflight_allows_mounted_download_folder_and_verifies_inode_after_unmount(self):
        import hashlib
        m = self.move
        dl = self.root / 'Downloads'
        dl.mkdir()
        old_dl = dl / 'ce-browser'
        new_dl = dl / 'om-browser'
        underlying = dl / '.underlying-real-inode'
        underlying.mkdir()
        orig_id = underlying.stat().st_dev, underlying.stat().st_ino
        # While mounted, stat(new_dl) sees a different inode (mounted fs root); unmounting reveals underlying orig_id.
        new_dl.mkdir()
        self.assertNotEqual((new_dl.stat().st_dev, new_dl.stat().st_ino), orig_id)
        units_dir = self.root / 'systemd'
        units_dir.mkdir()
        mount_unit = 'home-demo-Downloads-om\\x2dbrowser.mount'
        (units_dir / mount_unit).write_text('[Mount]\n')
        (self.root / 'before.tar').write_bytes(b'bak')
        mounts = {str(new_dl)}
        def fake_control(action, units):
            if action == 'stop' and mount_unit in units:
                mounts.discard(str(new_dl))
                new_dl.rmdir()
                underlying.rename(new_dl)
            if action == 'start' and 'home-demo-Downloads-ce\\x2dbrowser.mount' in units:
                mounts.add(str(old_dl))
        state = dict(
            commit='a' * 40, home=str(self.root),
            done=['access', 'login', 'stop', 'backup', 'move:' + str(old_dl), 'files', 'mount', 'install'],
            attempted=['access', 'login', 'stop', 'backup', 'move:' + str(old_dl), 'files', 'mount', 'install'],
            moves=[[str(old_dl), str(new_dl), *orig_id]],
            accounts=[], branches=[], edits=[], access=[],
            units=[['home-demo-Downloads-ce\\x2dbrowser.mount', mount_unit]],
            targets=[str(units_dir / mount_unit)],
            active=['home-demo-Downloads-ce\\x2dbrowser.mount'], enabled=[], records={},
            download_mount=[str(old_dl), str(new_dl)],
            backup=hashlib.sha256(b'bak').hexdigest(),
        )
        with patch.object(m, 'UNITS', units_dir), patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(m, 'control', side_effect=fake_control), patch.object(m, 'restore'), \
                patch.object(m, 'check_access'), patch.object(m, 'run', return_value=''), \
                patch.object(m.os.path, 'ismount', side_effect=mounts.__contains__), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()):
            m.back(state)
        self.assertTrue(old_dl.is_dir())
        self.assertEqual((old_dl.stat().st_dev, old_dl.stat().st_ino), orig_id)
        self.assertFalse(new_dl.exists())
        self.assertEqual(mounts, {str(old_dl)})

    def test_back_skips_missing_om_units_on_early_install_failure_and_retries_mount_cleanly(self):
        import hashlib
        import io
        import json
        import os
        m = self.move
        a = m.move_agents
        # Part 1 (a3.1): early install() failure wrote om-monitor.timer but not om-browser.service.
        units_dir = self.root / 'systemd'
        units_dir.mkdir()
        (units_dir / 'om-monitor.timer').write_text('[Timer]\n')
        (self.root / 'before.tar').write_bytes(b'bak')
        state1 = dict(
            commit='a' * 40, home=str(self.root),
            done=['access', 'login', 'stop', 'backup', 'files'],
            attempted=['access', 'login', 'stop', 'backup', 'files', 'install'],
            moves=[], accounts=[], branches=[], edits=[], access=[],
            units=[['ce-browser.service', 'om-browser.service'], ['ce-monitor.timer', 'om-monitor.timer']],
            targets=[str(units_dir / 'om-browser.service'), str(units_dir / 'om-monitor.timer')],
            active=['ce-browser.service', 'ce-monitor.timer'], enabled=['ce-browser.service'],
            records={}, backup=hashlib.sha256(b'bak').hexdigest(),
        )
        ctl1 = []
        with patch.object(m, 'UNITS', units_dir), patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(m, 'control', side_effect=lambda act, u: ctl1.append((act, list(u)))), \
                patch.object(m, 'restore'), patch.object(m, 'check_access'), patch.object(m, 'run'), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()):
            m.back(state1)
        stopped = [u for act, us in ctl1 if act == 'stop' for u in us]
        disabled = [u for act, us in ctl1 if act == 'disable' for u in us]
        self.assertIn('om-monitor.timer', stopped)
        self.assertIn('om-monitor.timer', disabled)
        self.assertNotIn('om-browser.service', stopped)
        self.assertNotIn('om-browser.service', disabled)
        # Part 2 (a3.2): --back retry after unrestored_agents with download_mount must not re-stop unlinked .mount unit.
        (self.root / 'Downloads/ce-browser').mkdir(parents=True)
        mount_unit = 'home-demo-Downloads-om\\x2dbrowser.mount'
        (units_dir / mount_unit).write_text('[Mount]\n')
        (self.root / 'before.tar').write_bytes(b'bak')
        claude = self.root / a.CLAUDE
        claude.parent.mkdir(parents=True, exist_ok=True)
        claude.write_text(json.dumps({'env': {'CLAUDE_CODE_TMPDIR': '/owner-edit'}}))
        claude.chmod(0o600)
        mounts = {str(self.root / 'Downloads/om-browser')}
        ctl2 = []
        def ctl_retry(action, units):
            ctl2.append((action, list(units)))
            if action == 'stop' and mount_unit in units:
                mounts.discard(str(self.root / 'Downloads/om-browser'))
            if action == 'start' and 'home-demo-Downloads-ce\\x2dbrowser.mount' in units:
                mounts.add(str(self.root / 'Downloads/ce-browser'))
        state2 = dict(
            commit='a' * 40, home=str(self.root), uid=os.getuid(),
            done=['access', 'login', 'stop', 'backup', 'agents', 'files', 'mount'],
            attempted=['access', 'login', 'stop', 'backup', 'agents', 'files', 'mount'],
            moves=[], accounts=[], branches=[], edits=[], access=[],
            units=[['home-demo-Downloads-ce\\x2dbrowser.mount', mount_unit]],
            targets=[str(units_dir / mount_unit)],
            active=['home-demo-Downloads-ce\\x2dbrowser.mount'], enabled=[], records={},
            download_mount=[str(self.root / 'Downloads/ce-browser'), str(self.root / 'Downloads/om-browser')],
            agent_fields={a.CLAUDE: {'temp': True}},
            backup=hashlib.sha256(b'bak').hexdigest(),
        )
        def retry_run(*args, **kwargs):
            if args[0] == 'systemd-escape':
                return state2['units'][0][state2['download_mount'].index(args[-1])]
            return ''
        with patch.object(m, 'UNITS', units_dir), patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(m, 'control', side_effect=ctl_retry), patch.object(m, 'restore'), \
                patch.object(m, 'check_access'), patch.object(m, 'run', side_effect=retry_run), \
                patch.object(m.os.path, 'ismount', side_effect=mounts.__contains__), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()), \
                patch('sys.stderr', new_callable=io.StringIO):
            with self.assertRaisesRegex(ValueError, r'CLAUDE_CODE_TMPDIR'):
                m.back(state2)
        self.assertFalse((units_dir / mount_unit).exists())
        # Resolve agent file and retry --back from persisted move.json.
        claude.write_text(json.dumps({'env': {'CLAUDE_CODE_TMPDIR': str(self.root / '.cache/om/claude')}}))
        ctl2.clear()
        saved = json.loads(m.JOURNAL.read_bytes())
        with patch.object(m, 'UNITS', units_dir), patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(m, 'control', side_effect=ctl_retry), patch.object(m, 'restore'), \
                patch.object(m, 'check_access'), patch.object(m, 'run', side_effect=retry_run), \
                patch.object(m.os.path, 'ismount', side_effect=mounts.__contains__), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()):
            m.back(saved)
        self.assertFalse(any(act == 'stop' and mount_unit in us for act, us in ctl2))
        self.assertEqual(json.loads(claude.read_bytes())['env']['CLAUDE_CODE_TMPDIR'],
                         str(self.root / '.cache/ce-dev/claude'))
        self.assertFalse(m.JOURNAL.exists())

    def test_back_is_safe_from_every_forward_step_and_when_back_runs_twice(self):
        import hashlib
        import json
        import os
        from contextlib import ExitStack
        from unittest.mock import Mock
        m = self.move
        pid = os.getpid()
        started = pathlib.Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19]
        forward_steps = [
            'access', 'login', 'stop', 'backup', 'agents', 'group:old', 'user:old',
            'move:DIR', 'branch:folder', 'edit:settings', 'files', 'mount', 'install',
            'hermes-config', 'agent-readback', 'enable', 'start',
        ]
        # 1) Stop just before/during/after every forward step and verify REAL back_preflight + back() complete.
        for step_tpl in forward_steps:
            for phase in ('pending', 'done'):
                with self.subTest(forward_step=step_tpl, phase=phase), ExitStack() as stack:
                    sub = self.root / f'fwd-{step_tpl.replace(":", "_")}-{phase}'
                    sub.mkdir()
                    original = sub / 'original'
                    target = sub / 'target'
                    original.mkdir()
                    (original / 'proof').write_bytes(b'keep')
                    info = original.stat()
                    step = step_tpl.replace('DIR', str(original))
                    units_dir = sub / 'systemd'
                    units_dir.mkdir()
                    bak = self.root / 'before.tar'
                    bak.write_bytes(b'archive')
                    bak_sha = hashlib.sha256(b'archive').hexdigest()
                    mounts = {'old'}
                    accounts = {('group', 'old'): 2, ('user', 'old'): 3}
                    cur_branch = ['old']
                    state = dict(
                        commit='a' * 40, original_login=[pid, started], approved=m.today(),
                        done=[], moves=[[str(original), str(target), info.st_dev, info.st_ino]],
                        accounts=[['group', 'old', 'new', 2], ['user', 'old', 'new', 3]],
                        branches=[['folder', 'old', 'new']], edits=['settings'], records={},
                        active=['old.mount', 'ce-browser.service'], enabled=['ce-browser.service'],
                        targets=[str(units_dir / 'new.mount'), str(units_dir / 'om-browser.service')],
                        units=[['old.mount', 'new.mount'], ['ce-browser.service', 'om-browser.service']],
                        access=[], home=str(sub), uid=os.getuid(), owner='owner',
                        download_mount=['old', 'new'], agent_fields={'x': {'k': 1}}, backup=bak_sha,
                    )
                    def fake_account(kind, name):
                        return 99 if (kind, name) == ('user', 'om-hermes') else accounts.get((kind, name))
                    def fake_account_move(kind, old_n, new_n, num):
                        if (kind, old_n) in accounts:
                            del accounts[(kind, old_n)]
                        accounts[(kind, new_n)] = num
                    def fake_branch(_st, _folder, old_b, new_b):
                        cur_branch[0] = new_b
                    def fake_control(action, unit_list):
                        for u in unit_list:
                            if u.endswith('.mount'):
                                name = u.removesuffix('.mount')
                                if action == 'stop':
                                    mounts.discard(name)
                                elif action == 'start':
                                    mounts.add(name)
                    def fake_install(_proof):
                        (units_dir / 'om-browser.service').write_text('[Service]\n')
                    def fake_prepare(_st):
                        (units_dir / 'new.mount').write_text('[Mount]\n')
                    stack.enter_context(patch.object(m, 'UNITS', units_dir))
                    stack.enter_context(patch.object(m, 'OLD', sub / 'unused-old'))
                    stack.enter_context(patch.object(m, 'NEW', sub / 'unused-new'))
                    stack.enter_context(patch.object(m.om_kit, '_owned', return_value=True))
                    stack.enter_context(patch.object(m, 'backup'))
                    stack.enter_context(patch.object(m, 'access'))
                    stack.enter_context(patch.object(m, 'quiesce', side_effect=lambda _: mounts.discard('old')))
                    stack.enter_context(patch.object(m, 'account', side_effect=fake_account))
                    stack.enter_context(patch.object(m, 'account_move', side_effect=fake_account_move))
                    stack.enter_context(patch.object(m, 'branch', side_effect=fake_branch))
                    stack.enter_context(patch.object(m, 'git', side_effect=lambda *a: cur_branch[0]))
                    stack.enter_context(patch.object(m, 'edit'))
                    stack.enter_context(patch.object(m, 'prepare_files', side_effect=fake_prepare))
                    stack.enter_context(patch.object(m, 'install', side_effect=fake_install))
                    stack.enter_context(patch.object(m, 'reconcile_hermes'))
                    stack.enter_context(patch.object(m, 'control', side_effect=fake_control))
                    stack.enter_context(patch.object(m, 'check_access'))
                    stack.enter_context(patch.object(m, 'run', return_value=''))
                    stack.enter_context(patch.object(m, 'restore'))
                    stack.enter_context(patch.object(m, 'records', return_value={}))
                    stack.enter_context(patch.object(m.om_settings, 'load'))
                    stack.enter_context(patch.object(m.move_agents, 'main', return_value=[]))
                    stack.enter_context(patch.object(m.os.path, 'ismount', side_effect=mounts.__contains__))
                    stack.enter_context(patch.object(m, 'exists', side_effect=lambda p: (
                        True if str(p) == '/etc/hermes/config.yaml' else (p.is_relative_to(self.root) and p.exists())
                    )))
                    orig_save = m.save
                    def stop_at(cur, stp, outcome):
                        orig_save(cur, stp, outcome)
                        if (stp, outcome) == (step, phase):
                            raise InterruptedError
                    with patch.object(m, 'save', stop_at), self.assertRaises(InterruptedError):
                        m.forward(state, {})
                        if 'login' not in state['done']:
                            m.once(state, 'login', lambda: None)
                        m.forward(state, {})
                    if m.JOURNAL.exists():
                        saved = json.loads(m.JOURNAL.read_bytes())
                        m.back(saved)
                    self.assertFalse(m.JOURNAL.exists())
                    self.assertTrue(original.is_dir())
                    self.assertFalse(target.exists())
                    self.assertEqual(cur_branch[0], 'old')
                    self.assertEqual(mounts, {'old'})
        # 2) Interrupt back() itself at every back-* step and verify running back() a second time completes cleanly.
        back_steps = ['back-stop', 'back-disable', 'back-mount', 'back-branch:folder',
                      'back-move:DIR', 'back-user:old', 'back-group:old', 'back-restore', 'back-agents']
        for bstep_tpl in back_steps:
            with self.subTest(back_interrupted_at=bstep_tpl), ExitStack() as stack:
                sub = self.root / f'dbl-{bstep_tpl.replace(":", "_")}'
                sub.mkdir()
                original = sub / 'original'
                target = sub / 'target'
                target.mkdir()
                (target / 'proof').write_bytes(b'keep')
                info = target.stat()
                bstep = bstep_tpl.replace('DIR', str(original))
                units_dir = sub / 'systemd'
                units_dir.mkdir()
                (units_dir / 'new.mount').write_text('[Mount]\n')
                (units_dir / 'om-browser.service').write_text('[Service]\n')
                bak = self.root / 'before.tar'
                bak.write_bytes(b'archive')
                bak_sha = hashlib.sha256(b'archive').hexdigest()
                mounts = {'new'}
                accounts = {('group', 'new'): 2, ('user', 'new'): 3}
                cur_branch = ['new']
                attempted = ['access', 'login', 'stop', 'backup', 'agents', 'group:old', 'user:old',
                             'move:' + str(original), 'branch:folder', 'edit:settings', 'files', 'mount',
                             'install', 'enable', 'start']
                state = dict(
                    commit='a' * 40, done=list(attempted), attempted=list(attempted),
                    moves=[[str(original), str(target), info.st_dev, info.st_ino]],
                    accounts=[['group', 'old', 'new', 2], ['user', 'old', 'new', 3]],
                    branches=[['folder', 'old', 'new']], edits=['settings'], records={},
                    active=['old.mount', 'ce-browser.service'], enabled=['ce-browser.service'],
                    targets=[str(units_dir / 'new.mount'), str(units_dir / 'om-browser.service')],
                    units=[['old.mount', 'new.mount'], ['ce-browser.service', 'om-browser.service']],
                    access=[], home=str(sub), uid=os.getuid(), owner='owner',
                    download_mount=['old', 'new'], agent_fields={'x': {'k': 1}}, backup=bak_sha,
                )
                def fake_account2(kind, name):
                    return accounts.get((kind, name))
                def fake_account_move2(kind, old_n, new_n, num):
                    if (kind, old_n) in accounts:
                        del accounts[(kind, old_n)]
                    accounts[(kind, new_n)] = num
                def fake_branch2(_st, _folder, old_b, new_b):
                    cur_branch[0] = new_b
                def fake_control2(action, unit_list):
                    for u in unit_list:
                        if u.endswith('.mount'):
                            name = u.removesuffix('.mount')
                            if action == 'stop':
                                mounts.discard(name)
                            elif action == 'start':
                                mounts.add(name)
                stack.enter_context(patch.object(m, 'UNITS', units_dir))
                stack.enter_context(patch.object(m, 'OLD', sub / 'unused-old'))
                stack.enter_context(patch.object(m, 'NEW', sub / 'unused-new'))
                stack.enter_context(patch.object(m.om_kit, '_owned', return_value=True))
                stack.enter_context(patch.object(m, 'account', side_effect=fake_account2))
                stack.enter_context(patch.object(m, 'account_move', side_effect=fake_account_move2))
                stack.enter_context(patch.object(m, 'branch', side_effect=fake_branch2))
                stack.enter_context(patch.object(m, 'git', side_effect=lambda *a: cur_branch[0]))
                stack.enter_context(patch.object(m, 'control', side_effect=fake_control2))
                stack.enter_context(patch.object(m, 'check_access'))
                stack.enter_context(patch.object(m, 'run', return_value=''))
                stack.enter_context(patch.object(m, 'restore'))
                stack.enter_context(patch.object(m.move_agents, 'main', return_value=[]))
                stack.enter_context(patch.object(m.os.path, 'ismount', side_effect=mounts.__contains__))
                stack.enter_context(patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()))
                orig_save = m.save
                def stop_back(cur, stp, outcome):
                    orig_save(cur, stp, outcome)
                    if (stp, outcome) == (bstep, 'done'):
                        raise InterruptedError
                with patch.object(m, 'save', stop_back), self.assertRaises(InterruptedError):
                    m.back(state)
                # Run back() a second time from persisted move.json and verify clean completion.
                reloaded = json.loads(m.JOURNAL.read_bytes())
                m.back(reloaded)
                self.assertFalse(m.JOURNAL.exists())
                self.assertTrue(original.is_dir())
                self.assertFalse(target.exists())
                self.assertEqual(cur_branch[0], 'old')
                self.assertEqual(mounts, {'old'})

    def test_back_resets_failed_new_units_and_restores_release_transaction_state(self):
        import hashlib
        import tarfile
        from unittest.mock import Mock
        m = self.move
        # 1) Fault #3: back() runs systemctl reset-failed on exactly the new om-* unit names (never a blanket reset).
        units_dir = self.root / 'systemd'
        units_dir.mkdir()
        (self.root / 'before.tar').write_bytes(b'bak')
        state = dict(
            commit='a' * 40, home=str(self.root),
            done=['access', 'login', 'stop', 'backup', 'files', 'install'],
            attempted=['access', 'login', 'stop', 'backup', 'files', 'install'],
            moves=[], accounts=[], branches=[], edits=[], access=[],
            units=[['ce-project-audit.service', 'om-project-audit.service']],
            targets=[], active=[], enabled=[], records={},
            backup=hashlib.sha256(b'bak').hexdigest(),
        )
        run_calls = []
        with patch.object(m, 'UNITS', units_dir), patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(m, 'control'), patch.object(m, 'restore'), patch.object(m, 'check_access'), \
                patch.object(m, 'run', side_effect=lambda *args, **kw: run_calls.append((list(args), kw)) or ''), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()):
            m.back(state)
        reset_calls = [(argv, kw) for argv, kw in run_calls if argv[:2] == ['systemctl', 'reset-failed']]
        self.assertEqual(len(reset_calls), 1)
        self.assertEqual(reset_calls[0][1].get('check'), False)
        self.assertIn('om-project-audit.service', reset_calls[0][0])
        self.assertFalse(any(u.startswith('ce-') for u in reset_calls[0][0][2:]))
        # 2) Fault #4: restore() restores pre-move release-update-status.json and removes newly created release-lane.json.
        fs = self.root / 'fs'
        var = fs / 'var/lib/ce-dev'
        var.mkdir(parents=True)
        status_file = var / 'release-update-status.json'
        lane_file = var / 'release-lane.json'
        status_file.write_text('{"to_version": "0.6.634"}\n')
        archive = self.root / 'before.tar'
        with tarfile.open(archive, 'w') as tar:
            import io
            member = tarfile.TarInfo('var/lib/ce-dev/install-files.json')
            member.size = 3
            tar.addfile(member, io.BytesIO(b'{}\n'))
            tar.add(status_file, arcname='var/lib/ce-dev/release-update-status.json')
        # Simulate forward install overwriting status_file and creating lane_file.
        status_file.write_text('{"to_version": "0.6.635"}\n')
        lane_file.write_text('{"status": "FORWARD"}\n')
        rstate = dict(
            home=str(self.root), backup=hashlib.sha256(archive.read_bytes()).hexdigest(),
            originals=[], edits=[], records={}, reversing=['install'],
            release_state=['/var/lib/ce-dev/release-update-status.json'],
        )
        def fake_tar(*args, **kw):
            names = list(args[args.index('--') + 1:])
            with tarfile.open(archive, 'r') as tar:
                members = [mem for mem in tar.getmembers()
                           if any(mem.name == n or mem.name.startswith(n + '/') for n in names)]
                tar.extractall(fs, members=members, filter='data')
        real_path = pathlib.Path
        def remap(p):
            s = str(p)
            if s == '/var/lib/ce-dev' or s.startswith('/var/lib/ce-dev/'):
                return fs / s.lstrip('/')
            return real_path(p)
        with patch.object(m, 'Path', side_effect=remap), patch.object(m, 'run', side_effect=fake_tar), \
                patch.object(m, 'records', return_value={}):
            m.restore(rstate)
        self.assertEqual(status_file.read_text(), '{"to_version": "0.6.634"}\n')
        self.assertFalse(lane_file.exists())

    def test_backup_exclusions_report_tar_args_and_roundtrip_with_phone_store(self):
        import hashlib
        import io
        import os
        m = self.move
        # 1) Exact 5 excluded subtrees (no wildcards), shared by tar -cpf and tar --compare, missing paths ok.
        excl_args = m.tar_exclude_args(str(self.root))
        self.assertEqual(excl_args[:2], ['--anchored', '--no-wildcards'])
        expected_five = [
            'var/lib/ce-dev/rollback',
            str(self.root / '.local/state/ce-dev/installers').lstrip('/'),
            'var/lib/ce-dev/orca-update',
            'home/ce-dev-phone/store',
            str(self.root / '.local/share/ce-browser/rollback').lstrip('/'),
        ]
        for rel in expected_five:
            self.assertIn('--exclude=' + rel, excl_args)
        self.assertFalse(any('release-src' in a or 'hermes' in a for a in excl_args))
        # Present subset prints size + "comes back by renaming" and phone image notice; missing ones are no error.
        inst_dir = self.root / '.local/state/ce-dev/installers'
        inst_dir.mkdir(parents=True)
        (inst_dir / 'pkg.bin').write_bytes(b'x' * 4096)
        phone_old = self.root / 'home/ce-dev-phone'
        phone_store = phone_old / 'store'
        phone_store.mkdir(parents=True)
        (phone_store / 'db.sql').write_bytes(b'libpod-db')
        (phone_store / 'db.sql').chmod(0o640)
        real_path = pathlib.Path
        def map_phone(p):
            s = str(p)
            if s.startswith('/home/ce-dev-phone'):
                return self.root / s.lstrip('/')
            return real_path(p)
        with patch.object(m, 'Path', side_effect=map_phone), patch('sys.stdout', new_callable=io.StringIO) as out:
            m.report_backup_exclusions(str(self.root))
        text = out.getvalue()
        self.assertIn(str(inst_dir), text)
        self.assertIn('comes back by renaming', text)
        self.assertIn('The phone loads its image again at the first start (about 1.2 GB)', text)
        # Verify backup() passes the EXACT same exclude args to both -cpf and --compare.
        tar_calls = []
        def fake_tar(*args, **kw):
            tar_calls.append(list(args))
            if '-cpf' in args:
                (self.root / 'before.tar').write_bytes(b'archive')
        bak_state = dict(home=str(self.root), originals=[], edits=[], moves=[[str(self.root / '.local/state/ce-dev'), str(self.root / '.local/state/om')]])
        with patch.object(m, 'run', side_effect=fake_tar):
            m.backup(bak_state)
        self.assertEqual(len(tar_calls), 2)
        for call_argv in tar_calls:
            for arg in excl_args:
                self.assertIn(arg, call_argv)
        # 2) Forward + back roundtrip: excluded installers & phone store return with exact file names, sizes, owners, modes,
        #    even after a start under new names created a fresh om-phone/store and wrote into installers.
        phone_new = self.root / 'home/om-phone'
        om_store = phone_new / 'store'
        saved_store = phone_new / '.os-before-phone-store'
        (phone_old / 'keys').mkdir()
        (phone_old / 'keys/adbkey').write_text('key')
        st_old_dir = self.root / '.local/state/ce-dev'
        st_new_dir = self.root / '.local/state/om'
        orig_store_stat = (phone_store / 'db.sql').stat()
        orig_inst_stat = (inst_dir / 'pkg.bin').stat()
        phone_id = phone_old.stat().st_dev, phone_old.stat().st_ino
        store_id = phone_store.stat().st_dev, phone_store.stat().st_ino
        st_id = st_old_dir.stat().st_dev, st_old_dir.stat().st_ino
        # Forward renames: state dir, phone dir, then phone store aside.
        m.rename(st_old_dir, st_new_dir, *st_id)
        m.rename(phone_old, phone_new, *phone_id)
        m.rename(om_store, saved_store, *store_id)
        # Simulate new-name start creating a fresh om-phone/store and writing a file inside it.
        om_store.mkdir()
        (om_store / 'new-db.sql').write_text('fresh-om-store')
        (self.root / 'before.tar').write_bytes(b'archive')
        bstate = dict(
            commit='a' * 40, home=str(self.root),
            done=['access', 'login', 'stop', 'backup', 'move:' + str(st_old_dir), 'move:' + str(phone_old), 'phone-store', 'files', 'install'],
            attempted=['access', 'login', 'stop', 'backup', 'move:' + str(st_old_dir), 'move:' + str(phone_old), 'phone-store', 'files', 'install'],
            moves=[[str(st_old_dir), str(st_new_dir), *st_id], [str(phone_old), str(phone_new), *phone_id]],
            phone_store=[str(phone_store), str(om_store), str(saved_store), *store_id],
            accounts=[], branches=[], edits=[], access=[], units=[], targets=[],
            active=[], enabled=[], records={}, backup=hashlib.sha256(b'archive').hexdigest(),
        )
        with patch.object(m, 'control'), patch.object(m, 'restore'), patch.object(m, 'check_access'), \
                patch.object(m, 'run', return_value=''), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()), \
                patch('sys.stderr', new_callable=io.StringIO):
            m.back(bstate)
        self.assertTrue(phone_store.is_dir())
        self.assertEqual((phone_store.stat().st_dev, phone_store.stat().st_ino), store_id)
        restored_db = (phone_store / 'db.sql').stat()
        self.assertEqual((restored_db.st_size, restored_db.st_uid, restored_db.st_gid, restored_db.st_mode),
                         (orig_store_stat.st_size, orig_store_stat.st_uid, orig_store_stat.st_gid, orig_store_stat.st_mode))
        restored_inst = (inst_dir / 'pkg.bin').stat()
        self.assertEqual((restored_inst.st_size, restored_inst.st_uid, restored_inst.st_gid, restored_inst.st_mode),
                         (orig_inst_stat.st_size, orig_inst_stat.st_uid, orig_inst_stat.st_gid, orig_inst_stat.st_mode))
        # The newly created om-phone/store was moved aside inside /home/ce-dev-phone, never deleted.
        aside_dirs = [p for p in phone_old.iterdir() if p.name.startswith('.os-back-aside-store-')]
        self.assertEqual(len(aside_dirs), 1)
        self.assertEqual((aside_dirs[0] / 'new-db.sql').read_text(), 'fresh-om-store')

    def test_main_and_run_use_root_cwd_from_unreadable_directory(self):
        import json
        import os
        import sys
        m = self.move
        restricted = self.root / 'root-only'
        restricted.mkdir(mode=0o700)
        log_path = self.root / 'cwd.log'
        orig_cwd = os.getcwd()
        try:
            os.chdir(restricted)
            got = m.run(sys.executable, '-c', 'import os; print(os.getcwd())', read=True).strip()
            self.assertEqual(got, '/')
            m.run_logged(log_path, sys.executable, '-c', 'import os; print(os.getcwd())')
            self.assertIn('\n/\n', log_path.read_text())
            m.JOURNAL.write_text(json.dumps({'commit': 'a' * 40}))
            with patch.object(sys, 'argv', ['move-layout.py', '--back-run']), \
                    patch.object(m, 'identity', return_value={'commit': 'a' * 40}), \
                    patch.object(m, 'hold'), patch.object(m, 'back'):
                m.main()
            self.assertEqual(os.getcwd(), '/')
        finally:
            os.chdir(orig_cwd)

    def test_layout_move_skips_rollback_retention_only_during_install_step(self):
        import json
        import os
        import om_release
        uid = os.getuid()
        move_dir = self.root / 'os-move'
        move_dir.mkdir(mode=0o700)
        journal = move_dir / 'move.json'
        self.assertFalse(om_release._in_layout_move(move_dir, owner_uid=uid))
        journal.write_text(json.dumps({'last': ['install', 'pending']}))
        journal.chmod(0o600)
        self.assertTrue(om_release._in_layout_move(move_dir, owner_uid=uid))
        for other in (['install', 'done'], ['forward', 'done'], ['back', 'pending']):
            journal.write_text(json.dumps({'last': other}))
            self.assertFalse(om_release._in_layout_move(move_dir, owner_uid=uid))
        journal.write_text(json.dumps({'last': ['install', 'pending']}))
        journal.chmod(0o644)
        self.assertFalse(om_release._in_layout_move(move_dir, owner_uid=uid))
        journal.unlink()
        real = self.root / 'real.json'
        real.write_text(json.dumps({'last': ['install', 'pending']}))
        real.chmod(0o600)
        journal.symlink_to(real)
        self.assertFalse(om_release._in_layout_move(move_dir, owner_uid=uid))
        src = (ROOT / 'kit/lib/om_release.py').read_text()
        self.assertIn('and not _in_layout_move():\n            record_rollback_retention(', src)

    def test_in_layout_move_requires_exact_owner_group_and_modes(self):
        import json
        import os
        import om_release
        uid, gid = os.getuid(), os.getgid()
        move_dir = self.root / 'os-move-strict'
        move_dir.mkdir(mode=0o700)
        journal = move_dir / 'move.json'
        journal.write_text(json.dumps({'last': ['install', 'pending']}))
        journal.chmod(0o600)
        try:
            self.assertTrue(om_release._in_layout_move(move_dir, owner_uid=uid, owner_gid=gid))
            self.assertFalse(om_release._in_layout_move(move_dir, owner_uid=uid, owner_gid=gid + 1))
            journal.chmod(0o400)
            self.assertFalse(om_release._in_layout_move(move_dir, owner_uid=uid, owner_gid=gid))
            journal.chmod(0o600)
            move_dir.chmod(0o500)
            self.assertFalse(om_release._in_layout_move(move_dir, owner_uid=uid, owner_gid=gid))
        finally:
            move_dir.chmod(0o700)
            journal.chmod(0o600)

    def test_back_stops_loaded_om_slice_removes_mount_dropins_and_ignores_not_found_dead_stubs(self):
        import hashlib
        import io
        import json
        import om_browser_download_cap as cap
        m = self.move
        # 1) back() stops om.slice iff LoadState == 'loaded', cleans drop-ins + empty unit .d dirs (not udev rules.d),
        #    and prints the /var/lib/ce-dev/rollback note.
        units_dir = self.root / 'systemd'
        drop_dir = units_dir / 'om-browser.service.d'
        drop_dir.mkdir(parents=True)
        drop_file = drop_dir / 'om-download-cap.conf'
        drop_file.write_text('[Unit]\nRequires=test.mount\n')
        udev_dir = self.root / 'udev/rules.d'
        udev_dir.mkdir(parents=True)
        udev_file = udev_dir / '90-om-browser-download-cap.rules'
        udev_file.write_text('# rule\n')
        (units_dir / 'om-workloads.slice').write_text('[Slice]\n')
        (self.root / 'before.tar').write_bytes(b'bak')
        for om_slice_state, expect_slice in (('loaded', True), ('not-found', False)):
            drop_dir.mkdir(parents=True, exist_ok=True)
            drop_file.write_text('[Unit]\nRequires=test.mount\n')
            udev_file.write_text('# rule\n')
            (units_dir / 'om-workloads.slice').write_text('[Slice]\n')
            (self.root / 'before.tar').write_bytes(b'bak')
            bstate = dict(
                commit='a' * 40, home=str(self.root),
                done=['access', 'login', 'stop', 'backup', 'files', 'install'],
                attempted=['access', 'login', 'stop', 'backup', 'files', 'install'],
                moves=[], accounts=[], branches=[], edits=[], access=[],
                units=[], targets=[str(drop_file), str(udev_file)],
                active=[], enabled=[], records={},
                backup=hashlib.sha256(b'bak').hexdigest(),
            )
            ctl = []
            def fake_run(*args, **kw):
                if list(args) == ['systemctl', 'show', '-p', 'LoadState', '--value', 'om.slice']:
                    return om_slice_state + '\n'
                return ''
            with patch.object(m, 'UNITS', units_dir), patch.object(m.om_kit, '_owned', return_value=True), \
                    patch.object(m, 'control', side_effect=lambda act, u: ctl.append((act, list(u)))), \
                    patch.object(m, 'restore'), patch.object(m, 'check_access'), \
                    patch.object(m, 'run', side_effect=fake_run), \
                    patch.object(m, 'exists', side_effect=lambda p: p == pathlib.Path('/var/lib/ce-dev/rollback') or (p.is_relative_to(self.root) and p.exists())), \
                    patch('sys.stderr', new_callable=io.StringIO) as err:
                m.back(bstate)
            stopped = [u for act, us in ctl if act == 'stop' for u in us]
            disabled = [u for act, us in ctl if act == 'disable' for u in us]
            if expect_slice:
                self.assertIn('om.slice', stopped)
            else:
                self.assertNotIn('om.slice', stopped)
            self.assertNotIn('om.slice', disabled)
            self.assertFalse(drop_file.exists())
            self.assertFalse(drop_dir.exists())
            self.assertFalse(udev_file.exists())
            self.assertTrue(udev_dir.is_dir())
            self.assertIn('/var/lib/ce-dev/rollback', err.getvalue())
        # 2) plan_files() adds download-cap udev rule + drop-ins to targets whenever a .mount unit is planned,
        #    even when browser-download-cap.json is absent.
        old_etc = self.root / 'etc/ce-dev'
        old_etc.mkdir(parents=True)
        fake_udev = self.root / 'fake-udev/90-om-browser-download-cap.rules'
        fake_drop = self.root / 'fake-systemd/om-browser.service.d/om-download-cap.conf'
        inventory = self.root / 'install-files.json'
        inventory.write_bytes(b'{}')
        pstate = dict(
            home=str(self.root), access=[], active=[], enabled=[],
            units=[['home-u-Downloads-ce\\x2dbrowser.mount', 'home-u-Downloads-om\\x2dbrowser.mount']],
        )
        errs = []
        with patch.object(m, 'OLD', old_etc), patch.object(m, 'UNITS', units_dir), \
                patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(cap, 'UDEV_RULE_PATH', fake_udev), \
                patch.object(cap, 'DROPIN_PATHS', (fake_drop,)), \
                patch.object(m, 'run', return_value='inactive\n'), \
                patch.object(m, 'LEDGER', str(inventory)):
            m.plan_files(pstate, lambda ok, msg: None if ok else errs.append(msg))
        self.assertEqual(errs, [])
        self.assertIn(str(fake_udev), pstate['targets'])
        self.assertIn(str(fake_drop), pstate['targets'])
        # 3) preflight() ignores not-found inactive dead stubs in list-units --all, but refuses loaded or failed targets.
        old_etc2 = self.root / 'etc2/ce-dev'
        old_etc2.mkdir(parents=True)
        sshd = self.root / 'sshd_config'
        sshd.write_text('Include /etc/ssh/sshd_config.d/*.conf\n')
        def run_preflight(list_units_text):
            def pf_run(*args, **kw):
                if args[:2] == ('systemctl', 'list-unit-files'):
                    return ''
                if args[:2] == ('systemctl', 'list-units'):
                    return list_units_text
                if args[:2] == ('systemctl', 'show'):
                    return 'inactive\n'
                return ''
            with patch.object(m, 'hold'), patch.object(m, 'checked_dir'), patch.object(m, 'OLD', old_etc2), \
                    patch.object(m, 'SSH', sshd), patch.object(m, 'UNITS', units_dir), \
                    patch.object(m, 'fresh_login', return_value=[1, '1']), \
                    patch.object(m, 'plan_files'), patch.object(m, 'role_plan'), \
                    patch.object(m, 'unit_pairs', return_value=[('ce.slice', 'om.slice'), ('ce-monitor.service', 'om-monitor.service')]), \
                    patch.object(m, 'run', side_effect=pf_run), \
                    patch.object(m.om_settings, 'load', return_value={'home': str(self.root), 'linux_user': 'root'}), \
                    patch.object(m.om_settings, 'check_not_invented'), \
                    patch.object(m.om_kit, '_owned', return_value=True), \
                    patch.object(m.om_kit, 'installed_release', return_value={'state': 'ok', 'version': '0.6.634', 'source_commit': 'b' * 40}), \
                    patch.object(m, 'exists', return_value=False), \
                    patch.object(m.move_agents, 'main'):
                with self.assertRaises(ValueError) as ctx:
                    m.preflight({'commit': 'a' * 40})
                return str(ctx.exception)
        dead_stub_err = run_preflight('  om.slice not-found inactive dead om.slice\n')
        self.assertNotIn('Target unit is already loaded: om.slice', dead_stub_err)
        loaded_err = run_preflight('  om.slice loaded active active Slice /om\n')
        self.assertIn('Target unit is already loaded: om.slice', loaded_err)
        failed_err = run_preflight('● om-monitor.service not-found failed failed om-monitor.service\n')
        self.assertIn('Target unit is already loaded: om-monitor.service', failed_err)

    def test_back_preserves_post_move_watch_answered_card_and_send_cursor_across_retry(self):
        import hashlib
        import json
        import tarfile
        m = self.move
        fs = self.root / 'r1fs'
        var_old = fs / 'var/lib/ce-dev'
        var_new = fs / 'var/lib/om'
        tg_old = fs / 'var/lib/ce-telegram'
        tg_new = fs / 'var/lib/om-telegram'
        home = fs / 'home/demo'
        for d in (var_old / 'admin/owner-requests', var_old / 'monitor', tg_old, home / '.local/state/pod'):
            d.mkdir(parents=True)
        (var_old / 'admin/watch.json').write_text('{"last_pass_at": "2026-12-27T00:00:00Z"}\n')
        (var_old / 'admin/owner-requests/oq-1.json').write_text('{"id": "oq-1", "state": "open"}\n')
        (var_old / 'monitor/state.json').write_text('{"sent_seq": 10}\n')
        (tg_old / 'offset.json').write_text('{"offset": 100}\n')
        (var_old / 'install-files.json').write_text('{}\n')
        archive = self.root / 'before.tar'
        with tarfile.open(archive, 'w') as tar:
            tar.add(var_old / 'install-files.json', arcname='var/lib/ce-dev/install-files.json')
        pre_records = m.records(str(home), var_old)
        var_id = var_old.stat().st_dev, var_old.stat().st_ino
        tg_id = tg_old.stat().st_dev, tg_old.stat().st_ino
        m.rename(var_old, var_new, *var_id)
        m.rename(tg_old, tg_new, *tg_id)
        # Simulate real post-move writes: Watch pass, answered owner card, advanced send cursor.
        (var_new / 'admin/watch.json').write_text('{"last_pass_at": "2026-12-28T05:00:00Z"}\n')
        (var_new / 'admin/owner-requests/oq-1.json').write_text('{"id": "oq-1", "state": "answered", "choice": 1}\n')
        (var_new / 'monitor/state.json').write_text('{"sent_seq": 11}\n')
        (tg_new / 'offset.json').write_text('{"offset": 105}\n')
        units_dir = fs / 'etc/systemd/system'
        units_dir.mkdir(parents=True)
        for u in ('om-monitor.timer', 'om-hermes-env.path', 'om-owner-requests.socket',
                  'om-monitor.service', 'om-telegram-relay.service', 'om-browser.slice'):
            (units_dir / u).write_text('[Unit]\n')
        state = dict(
            commit='a' * 40, home=str(home),
            done=['access', 'login', 'stop', 'backup', 'move:' + str(var_old), 'move:' + str(tg_old),
                  'files', 'install', 'enable', 'start'],
            attempted=['access', 'login', 'stop', 'backup', 'move:' + str(var_old), 'move:' + str(tg_old),
                       'files', 'install', 'enable', 'start'],
            moves=[[str(var_old), str(var_new), *var_id], [str(tg_old), str(tg_new), *tg_id]],
            originals=[], accounts=[], branches=[], edits=[], access=[],
            units=[
                ['ce-monitor.timer', 'om-monitor.timer'],
                ['ce-hermes-env.path', 'om-hermes-env.path'],
                ['ce-owner-requests.socket', 'om-owner-requests.socket'],
                ['ce-monitor.service', 'om-monitor.service'],
                ['ce-telegram-relay.service', 'om-telegram-relay.service'],
                ['ce-browser.slice', 'om-browser.slice'],
            ],
            targets=[], active=[], enabled=[], records=pre_records,
            backup=hashlib.sha256(archive.read_bytes()).hexdigest(),
        )
        ctl = []
        real_path = pathlib.Path
        def remap(p):
            s = str(p)
            if s == '/var/lib/ce-dev' or s.startswith('/var/lib/ce-dev/'):
                return fs / s.lstrip('/')
            if s == '/var/lib/om' or s.startswith('/var/lib/om/'):
                return fs / s.lstrip('/')
            return real_path(p)
        def fake_run(*args, **kw):
            if args and args[0] == 'tar':
                names = list(args[args.index('--') + 1:])
                with tarfile.open(archive, 'r') as tar:
                    members = [mem for mem in tar.getmembers()
                               if any(mem.name == n or mem.name.startswith(n + '/') for n in names)]
                    tar.extractall(fs, members=members, filter='data')
                return ''
            if args[:4] == ('systemctl', 'show', '-p', 'ActiveState'):
                return 'inactive\n'
            return ''
        orig_save = m.save
        stopped_once = []
        def interrupt_before_restore(cur, step, outcome):
            orig_save(cur, step, outcome)
            if (step, outcome) == ('back-restore', 'pending') and not stopped_once:
                stopped_once.append(True)
                raise InterruptedError
        with patch.object(m, 'DATA', var_new), patch.object(m, 'UNITS', units_dir), \
                patch.object(m, 'Path', side_effect=remap), \
                patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(m, 'control', side_effect=lambda a, u: ctl.append((a, list(u)))), \
                patch.object(m, 'check_access'), patch.object(m, 'run', side_effect=fake_run), \
                patch.object(m, 'save', side_effect=interrupt_before_restore), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()):
            with self.assertRaises(InterruptedError):
                m.back(state)
        # Retry from persisted move.json must succeed and preserve all post-move live records verbatim.
        reloaded = json.loads(m.JOURNAL.read_bytes())
        with patch.object(m, 'DATA', var_new), patch.object(m, 'UNITS', units_dir), \
                patch.object(m, 'Path', side_effect=remap), \
                patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(m, 'control', side_effect=lambda a, u: ctl.append((a, list(u)))), \
                patch.object(m, 'check_access'), patch.object(m, 'run', side_effect=fake_run), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()):
            m.back(reloaded)
        self.assertFalse(m.JOURNAL.exists())
        self.assertEqual(json.loads((var_old / 'admin/watch.json').read_text())['last_pass_at'], '2026-12-28T05:00:00Z')
        self.assertEqual(json.loads((var_old / 'admin/owner-requests/oq-1.json').read_text())['state'], 'answered')
        self.assertEqual(json.loads((var_old / 'monitor/state.json').read_text())['sent_seq'], 11)
        self.assertEqual(json.loads((tg_old / 'offset.json').read_text())['offset'], 105)
        # Stop order: timers/paths before sockets before services before slices before disable.
        stop_seq = [u for act, us in ctl if act == 'stop' for u in us]
        self.assertLess(stop_seq.index('om-monitor.timer'), stop_seq.index('om-owner-requests.socket'))
        self.assertLess(stop_seq.index('om-hermes-env.path'), stop_seq.index('om-owner-requests.socket'))
        self.assertLess(stop_seq.index('om-owner-requests.socket'), stop_seq.index('om-telegram-relay.service'))
        self.assertLess(stop_seq.index('om-telegram-relay.service'), stop_seq.index('om-browser.slice'))

    def test_back_refuses_active_orca_or_unknown_writer_and_retries_once_stopped(self):
        import hashlib
        import json
        m = self.move
        sub = self.root / 'writers'
        old_dir = sub / 'var/lib/ce-dev'
        new_dir = sub / 'var/lib/om'
        new_dir.mkdir(parents=True)
        (new_dir / 'live.db').write_text('busy')
        orig_id = new_dir.stat().st_dev, new_dir.stat().st_ino
        (self.root / 'before.tar').write_bytes(b'bak')
        bak_sha = hashlib.sha256(b'bak').hexdigest()
        fake_proc = sub / 'proc'
        (fake_proc / '424242/fd').mkdir(parents=True)
        (fake_proc / '424242/comm').write_text('rogue-writer\n')
        (fake_proc / '424242/cwd').symlink_to(sub)
        (fake_proc / '424242/exe').symlink_to('/usr/bin/python3')
        (fake_proc / '424242/fd/3').symlink_to(new_dir / 'live.db')
        def mk_state():
            return dict(
                commit='a' * 40, home=str(sub),
                done=['access', 'login', 'stop', 'backup', 'move:' + str(old_dir), 'install'],
                attempted=['access', 'login', 'stop', 'backup', 'move:' + str(old_dir), 'install'],
                moves=[[str(old_dir), str(new_dir), *orig_id]],
                accounts=[], branches=[], edits=[], access=[], units=[], targets=[],
                active=[], enabled=[], records={}, backup=bak_sha,
            )
        # 1) Active orca-serve.service stops rollback before any move.
        with patch.object(m, 'PROC', fake_proc), patch.object(m, 'control'), patch.object(m, 'restore'), \
                patch.object(m, 'check_access'), \
                patch.object(m, 'run', side_effect=lambda *a, **k: 'active\n' if 'orca-serve.service' in a else ''), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()):
            with self.assertRaisesRegex(ValueError, r'orca-serve\.service'):
                m.back(mk_state())
        self.assertTrue(new_dir.is_dir())
        self.assertFalse(old_dir.exists())
        # 2) Unknown open writer below new_dir stops rollback naming pid, comm and path (never kills it).
        with patch.object(m, 'PROC', fake_proc), patch.object(m, 'control'), patch.object(m, 'restore'), \
                patch.object(m, 'check_access'), patch.object(m, 'run', return_value='inactive\n'), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()):
            with self.assertRaisesRegex(ValueError, r'424242.*rogue-writer'):
                m.back(json.loads(m.JOURNAL.read_bytes()))
        self.assertTrue(new_dir.is_dir())
        self.assertFalse(old_dir.exists())
        # 3) Once the foreign writer closes its fd, retry completes cleanly.
        (fake_proc / '424242/fd/3').unlink()
        with patch.object(m, 'PROC', fake_proc), patch.object(m, 'control'), patch.object(m, 'restore'), \
                patch.object(m, 'check_access'), patch.object(m, 'run', return_value='inactive\n'), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()):
            m.back(json.loads(m.JOURNAL.read_bytes()))
        self.assertTrue(old_dir.is_dir())
        self.assertFalse(new_dir.exists())

    def test_access_stages_per_attempt_sshd_backup_and_back_leaves_intact_sshd_on_partial_or_mismatch(self):
        import hashlib
        import io
        import json
        m = self.move
        self.enterContext(patch.object(m, 'checked_dir'))  # Temporary test root is owned by the CI user.
        ssh_dir = self.root / 'etc/ssh'
        drop_dir = ssh_dir / 'sshd_config.d'
        drop_dir.mkdir(parents=True)
        sshd = ssh_dir / 'sshd_config'
        orig_text = 'Port 22\nInclude /etc/ssh/sshd_config.d/*.conf\n'
        sshd.write_text(orig_text)
        sshd.chmod(0o644)
        old_drop = drop_dir / '00-ce-dev.conf'
        new_drop = drop_dir / '00-om.conf'
        old_drop.write_text('AllowUsers demo\n')
        old_drop.chmod(0o600)
        # 1) Stop inside real sshd backup copy before journal records sshd_backup -> --back leaves sshd_config alone.
        state1 = dict(
            commit='a' * 40, home=str(self.root), done=[], attempted=[],
            moves=[], accounts=[], branches=[], edits=[], units=[], targets=[],
            active=[], enabled=[], records={},
            access=[[str(old_drop), str(new_drop)]],
        )
        orig_replace = m.os.replace
        def crash_on_sshd_backup(src, dst):
            if 'original-sshd-' in str(dst):
                raise InterruptedError('stop inside sshd copy')
            return orig_replace(src, dst)
        with patch.object(m, 'SSH', sshd), patch.object(m, 'ACCESS', (str(old_drop),)), \
                patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(m, 'check_access'), patch.object(m, 'run', return_value=''), \
                patch.object(m.os, 'replace', side_effect=crash_on_sshd_backup):
            with self.assertRaises(InterruptedError):
                m.once(state1, 'access', lambda: m.access(state1))
        self.assertNotIn('sshd_backup', state1)
        # Leave a partial/corrupt legacy original-sshd file to prove --back never trusts an unjournaled copy.
        (self.root / 'original-sshd').write_bytes(b'PARTIAL')
        with patch.object(m, 'SSH', sshd), patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(m, 'check_access'), patch.object(m, 'run', return_value=''), \
                patch('sys.stderr', new_callable=io.StringIO) as err:
            m.back(json.loads(m.JOURNAL.read_bytes()))
        self.assertEqual(sshd.read_text(), orig_text)
        self.assertIn('sshd_config', err.getvalue())
        # 2) Complete access() -> journal records per-attempt sshd_backup; corrupting it makes --back leave sshd alone.
        state2 = dict(
            commit='a' * 40, home=str(self.root), done=[], attempted=[],
            moves=[], accounts=[], branches=[], edits=[], units=[], targets=[],
            active=[], enabled=[], records={},
            access=[[str(old_drop), str(new_drop)]],
        )
        with patch.object(m, 'SSH', sshd), patch.object(m, 'ACCESS', (str(old_drop),)), \
                patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(m, 'check_access'), patch.object(m, 'run', return_value=''):
            m.once(state2, 'access', lambda: m.access(state2))
        first_backup = state2['sshd_backup']
        self.assertEqual(first_backup['sha256'], hashlib.sha256(orig_text.encode()).hexdigest())
        self.assertNotEqual(first_backup['name'], 'original-sshd')
        # Corrupt backup on disk and overwrite sshd with an unmutated marker to verify --back does not write corrupt bytes.
        (self.root / first_backup['name']).write_text('CORRUPTED')
        unmutated_marker = 'CURRENT_INTACT\nInclude /etc/ssh/sshd_config.d/*.conf\n'
        sshd.write_text(unmutated_marker)
        with patch.object(m, 'SSH', sshd), patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(m, 'check_access'), patch.object(m, 'run', return_value=''), \
                patch('sys.stderr', new_callable=io.StringIO) as err2:
            m.back(json.loads(m.JOURNAL.read_bytes()))
        self.assertEqual(sshd.read_text(), unmutated_marker)
        self.assertIn('sshd_config', err2.getvalue())
        # 3) Second attempt after completed return with updated sshd_config uses a fresh backup, never the older one.
        updated_text = 'Port 2222\nInclude /etc/ssh/sshd_config.d/*.conf\n'
        sshd.write_text(updated_text)
        state3 = dict(
            commit='a' * 40, home=str(self.root), done=[], attempted=[],
            moves=[], accounts=[], branches=[], edits=[], units=[], targets=[],
            active=[], enabled=[], records={},
            access=[[str(old_drop), str(new_drop)]],
        )
        with patch.object(m, 'SSH', sshd), patch.object(m, 'ACCESS', (str(old_drop),)), \
                patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(m, 'check_access'), patch.object(m, 'run', return_value=''):
            m.once(state3, 'access', lambda: m.access(state3))
        self.assertNotEqual(state3['sshd_backup']['name'], first_backup['name'])
        self.assertEqual(state3['sshd_backup']['sha256'], hashlib.sha256(updated_text.encode()).hexdigest())
        with patch.object(m, 'SSH', sshd), patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(m, 'check_access'), patch.object(m, 'run', return_value=''):
            m.back(json.loads(m.JOURNAL.read_bytes()))
        self.assertEqual(sshd.read_text(), updated_text)

    def test_maintain_guide_forbids_ordinary_update_while_back_is_open(self):
        guide = (ROOT / 'docs/run/MAINTAIN.md').read_text()
        section = guide.split('### Move the installed layout', 1)[1].split('### Install a verified release', 1)[0]
        step4 = section.split('4. **Hermes', 1)[1].split('```bash', 1)[0]
        self.assertNotIn('In the same\n   window, run `sudo omctl host update apply`', step4)
        self.assertNotIn('In the same window, run `sudo omctl host update apply`', ' '.join(step4.split()))
        self.assertIn('--back', step4)
        self.assertRegex(' '.join(step4.split()), r'(?i)way back is closed|do not run `sudo omctl host update apply`')

    def test_restore_recovers_toolchain_lock_kit_version_and_pending_flag(self):
        import hashlib
        import json
        import tarfile
        m = self.move
        self.assertIn('/var/lib/ce-dev/toolchain-lock.json', m.RELEASE_STATE)
        fs = self.root / 'r4fs'
        var = fs / 'var/lib/ce-dev'
        var.mkdir(parents=True)
        lock_file = var / 'toolchain-lock.json'
        pending_file = var / 'pending-toolchain-release.json'
        orig_lock = json.dumps({'schema_version': 1, 'versions': {'kit': '0.6.634'}, 'rebuild_release_pending': True}) + '\n'
        orig_pending = json.dumps({'pending': True, 'kit': '0.6.634'}) + '\n'
        lock_file.write_text(orig_lock)
        pending_file.write_text(orig_pending)
        archive = self.root / 'before.tar'
        with tarfile.open(archive, 'w') as tar:
            import io
            member = tarfile.TarInfo('var/lib/ce-dev/install-files.json')
            member.size = 3
            tar.addfile(member, io.BytesIO(b'{}\n'))
            tar.add(lock_file, arcname='var/lib/ce-dev/toolchain-lock.json')
            tar.add(pending_file, arcname='var/lib/ce-dev/pending-toolchain-release.json')
        # Simulate forward install updating kit version and clearing rebuild_release_pending + pending file.
        lock_file.write_text(json.dumps({'schema_version': 1, 'versions': {'kit': '0.6.635'}, 'rebuild_release_pending': False}) + '\n')
        pending_file.unlink()
        rstate = dict(
            home=str(self.root), backup=hashlib.sha256(archive.read_bytes()).hexdigest(),
            originals=[], edits=[], records={}, back_records={}, reversing=['install'],
            release_state=['/var/lib/ce-dev/toolchain-lock.json', '/var/lib/ce-dev/pending-toolchain-release.json'],
        )
        def fake_tar(*args, **kw):
            names = list(args[args.index('--') + 1:])
            with tarfile.open(archive, 'r') as tar:
                members = [mem for mem in tar.getmembers()
                           if any(mem.name == n or mem.name.startswith(n + '/') for n in names)]
                tar.extractall(fs, members=members, filter='data')
        real_path = pathlib.Path
        def remap(p):
            s = str(p)
            if s == '/var/lib/ce-dev' or s.startswith('/var/lib/ce-dev/'):
                return fs / s.lstrip('/')
            return real_path(p)
        with patch.object(m, 'Path', side_effect=remap), patch.object(m, 'run', side_effect=fake_tar), \
                patch.object(m, 'records', return_value={}):
            m.restore(rstate)
        self.assertEqual(lock_file.read_text(), orig_lock)
        self.assertEqual(pending_file.read_text(), orig_pending)
        # Also verify absent toolchain-lock.json before move is removed if install created one.
        rstate_absent = dict(rstate, release_state=[])
        with tarfile.open(archive, 'w') as tar:
            member = tarfile.TarInfo('var/lib/ce-dev/install-files.json')
            member.size = 3
            tar.addfile(member, io.BytesIO(b'{}\n'))
        rstate_absent['backup'] = hashlib.sha256(archive.read_bytes()).hexdigest()
        with patch.object(m, 'Path', side_effect=remap), patch.object(m, 'run', side_effect=fake_tar), \
                patch.object(m, 'records', return_value={}):
            m.restore(rstate_absent)
        self.assertFalse(lock_file.exists())

    def test_back_disables_mapped_download_mount_before_unlink_even_on_interrupted_enable(self):
        import hashlib
        (self.root / 'Downloads').mkdir()
        m = self.move
        units_dir = self.root / 'systemd-r5'
        units_dir.mkdir()
        mount_unit = 'home-demo-Downloads-om\\x2dbrowser.mount'
        mount_path = units_dir / mount_unit
        mount_path.write_text('[Mount]\n[Install]\nWantedBy=multi-user.target\n')
        (self.root / 'before.tar').write_bytes(b'bak')
        events = []
        def fake_control(action, units):
            for u in units:
                events.append((action, u, (units_dir / u).exists()))
        # Stopped in the middle of 'enable': 'enable' is in attempted, NOT in done.
        state = dict(
            commit='a' * 40, home=str(self.root),
            done=['access', 'login', 'stop', 'backup', 'files', 'mount', 'install'],
            attempted=['access', 'login', 'stop', 'backup', 'files', 'mount', 'install', 'enable'],
            moves=[], accounts=[], branches=[], edits=[], access=[],
            units=[['home-demo-Downloads-ce\\x2dbrowser.mount', mount_unit]],
            targets=[str(mount_path)],
            active=['home-demo-Downloads-ce\\x2dbrowser.mount'],
            enabled=['home-demo-Downloads-ce\\x2dbrowser.mount'],
            records={}, download_mount=[str(self.root / 'Downloads/ce-browser'), str(self.root / 'Downloads/om-browser')],
            backup=hashlib.sha256(b'bak').hexdigest(),
        )
        with patch.object(m, 'UNITS', units_dir), patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(m, 'control', side_effect=fake_control), patch.object(m, 'restore'), \
                patch.object(m, 'check_access'), patch.object(m, 'run', return_value='inactive\n'), \
                patch.object(m.os.path, 'ismount', side_effect=lambda p: p.endswith('ce-browser')), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()):
            m.back(state)
        self.assertIn(('disable', mount_unit, True), events)
        self.assertFalse(mount_path.exists())
        # Missing mount unit file on retry stays no error.
        (self.root / 'before.tar').write_bytes(b'bak')
        state_missing = dict(
            commit='a' * 40, home=str(self.root),
            done=['access', 'login', 'stop', 'backup', 'files', 'install'],
            attempted=['access', 'login', 'stop', 'backup', 'files', 'install', 'enable'],
            moves=[], accounts=[], branches=[], edits=[], access=[],
            units=[['home-demo-Downloads-ce\\x2dbrowser.mount', mount_unit]],
            targets=[str(mount_path)], active=[], enabled=['home-demo-Downloads-ce\\x2dbrowser.mount'],
            records={}, backup=hashlib.sha256(b'bak').hexdigest(),
        )
        events.clear()
        with patch.object(m, 'UNITS', units_dir), patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(m, 'control', side_effect=fake_control), patch.object(m, 'restore'), \
                patch.object(m, 'check_access'), patch.object(m, 'run', return_value='inactive\n'), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()):
            m.back(state_missing)
        self.assertFalse(any(act == 'disable' and u == mount_unit for act, u, _ in events))

    def test_owner_policy_files_migrate_and_revert_with_real_install_writers_preserving_owner_bytes(self):
        import json
        import os
        import om_install as inst
        a = self.move.move_agents
        uid, gid = os.getuid(), os.getgid()
        home = self.root / 'r6home'
        etc = self.root / 'r6etc'
        etc.mkdir(parents=True)
        old_agents_etc = '# Old OS Orders\n/usr/local/lib/ce-dev/docs\n'
        old_profiles_etc = '# Old Profiles\n- Director: opus/med\n'
        (etc / 'AGENTS.md').write_text(old_agents_etc)
        (etc / 'PROFILES.md').write_text(old_profiles_etc)
        old_load_set = old_agents_etc.rstrip() + '\n\n' + old_profiles_etc
        old_ref = inst.AGENT_POLICY_REFERENCE.replace('/etc/om/', '/etc/ce-dev/')
        old_claude_auth = inst.CLAUDE_POLICY_IMPORT.replace('/etc/om/', '/etc/ce-dev/')
        old_claude_prof = inst.CLAUDE_PROFILE_IMPORT.replace('/etc/om/', '/etc/ce-dev/')
        originals = {
            'AGENTS.md': 'Owner top line café\n' + old_ref + '\nOwner bottom line\n',
            '.junie/AGENTS.md': 'Junie owner rule\n' + old_ref + '\nKeep me\n',
            '.local/state/claude/CLAUDE.md': '# Personal notes\n' + old_claude_auth + '\n' + old_claude_prof + '\nEnd notes\n',
            '.local/state/codex/AGENTS.md': (
                'Codex top prose\n'
                + inst.CODEX_POLICY_BEGIN + '\n'
                + old_load_set
                + inst.CODEX_POLICY_END + '\n'
                + 'Codex bottom prose\n'
            ),
        }
        cs_r6 = home / '.local/state/claude/settings.json'
        cs_r6.parent.mkdir(parents=True, exist_ok=True)
        cs_r6.write_text(json.dumps({
            'env': {'CLAUDE_CODE_TMPDIR': str(home / '.cache/ce-dev/claude')},
            'hooks': {'PreToolUse': list(a.old_hooks()[:2])},
        }) + '\n')
        cs_r6.chmod(0o600)
        for rel, body in originals.items():
            p = home / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(body.encode('utf-8'))
            p.chmod(0o600)
        state = dict(home=str(home), uid=uid)
        with patch.object(a, 'ETC', etc):
            a.main(state, 'plan')
            # Never store owner prose in the journal.
            dumped = json.dumps(state)
            self.assertNotIn('Owner top line', dumped)
            self.assertNotIn('Codex top prose', dumped)
            a.main(state, 'forward')
            # Run the REAL om_install writers during forward install.
            with patch.object(inst, 'HOME', home), patch.object(inst, 'DEST', ROOT / 'kit'), \
                    patch.object(inst, 'ETC', etc), patch.object(inst, 'uidgid', return_value=(uid, gid)):
                inst.agent_policy_references(home)
                inst.claude_policy_import(home)
                inst.agent_question_policy()
            # Forward state: no legacy /etc/ce-dev/ references left alongside /etc/om/, owner bytes kept.
            self.assertNotIn('/etc/ce-dev/', (home / 'AGENTS.md').read_text())
            self.assertIn(inst.AGENT_POLICY_REFERENCE, (home / 'AGENTS.md').read_text())
            self.assertNotIn('/etc/ce-dev/', (home / '.junie/AGENTS.md').read_text())
            self.assertNotIn('/etc/ce-dev/', (home / '.local/state/claude/CLAUDE.md').read_text())
            self.assertIn('/usr/local/lib/om/docs', (home / '.local/state/codex/AGENTS.md').read_text())
            a.main(state, 'installed')
            issues = a.main(state, 'back')
            self.assertEqual(issues, [])
        for rel, expected in originals.items():
            self.assertEqual((home / rel).read_bytes(), expected.encode('utf-8'), rel)

    def test_absent_hold_dir_and_absent_plugin_moved_aside_on_back_so_second_preflight_passes(self):
        import hashlib
        import io
        import os
        m = self.move
        a = m.move_agents
        uid = os.getuid()
        fs = self.root / 'r8fs'
        home = fs / 'home/demo'
        home.mkdir(parents=True)
        import json as _json
        cs = home / '.local/state/claude/settings.json'
        cs.parent.mkdir(parents=True, exist_ok=True)
        cs.write_text(_json.dumps({
            'env': {'CLAUDE_CODE_TMPDIR': str(home / '.cache/ce-dev/claude')},
            'hooks': {'PreToolUse': list(a.old_hooks()[:2])},
        }) + '\n')
        cs.chmod(0o600)
        hold_old = fs / 'var/lib/ce-dev-stage-d'
        hold_new = fs / 'var/lib/om-hold'
        etc_old = fs / 'etc/ce-dev'
        etc_old.mkdir(parents=True)
        var_old = fs / 'var/lib/ce-dev'
        var_old.mkdir(parents=True)
        lib_old = fs / 'usr/local/lib/ce-dev'
        (lib_old / 'bin').mkdir(parents=True)
        (lib_old / 'bin/omctl').write_text('#!/bin/sh\n')
        bin_link = fs / 'usr/local/bin/omctl'
        bin_link.parent.mkdir(parents=True)
        bin_link.symlink_to(lib_old / 'bin/omctl')
        units_dir = fs / 'etc/systemd/system'
        units_dir.mkdir(parents=True)
        sshd = fs / 'etc/ssh/sshd_config'
        sshd.parent.mkdir(parents=True)
        sshd.write_text('Include /etc/ssh/sshd_config.d/*.conf\n')
        acc_ssh = fs / 'etc/ssh/sshd_config.d/00-ce-dev.conf'
        acc_sudo = fs / 'etc/sudoers.d/20-ce-owner'
        for p in (acc_ssh, acc_sudo):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text('# policy\n')
        new_plugin = home / a.install.AGY_PLUGIN_DIR
        def fake_paths(_h):
            yield hold_old, hold_new
        def run_pf():
            from contextlib import ExitStack
            captured = []
            with ExitStack() as stack:
                for p in (
                    patch.object(m, 'hold'), patch.object(m, 'checked_dir'), patch.object(m, 'OLD', etc_old),
                    patch.object(m, 'SSH', sshd), patch.object(m, 'UNITS', units_dir),
                    patch.object(m, 'paths', side_effect=fake_paths),
                    patch.object(m, 'fresh_login', return_value=[1, '1']),
                    patch.object(m, 'plan_files', side_effect=lambda st, chk: captured.append(st)),
                    patch.object(m, 'role_plan'),
                    patch.object(m, 'unit_pairs', return_value=[]),
                    patch.object(m, 'ACCESS', (str(acc_ssh), str(acc_sudo))),
                    patch.object(m, 'USERS', ()), patch.object(m, 'GROUPS', ()),
                    patch.object(m, 'run', return_value='inactive\n'),
                    patch.object(m, 'report_backup_exclusions'),
                    patch.object(m, 'check_stored_formats', return_value=[]),
                    patch.object(m, 'check_settings_paths', return_value=[]),
                    patch.object(m, 'check_backup_space', return_value=[]),
                    patch.object(m.om_settings, 'load', return_value={'home': str(home), 'linux_user': 'root'}),
                    patch.object(m.om_settings, 'check_not_invented'),
                    patch.object(m.om_kit, '_owned', return_value=True),
                    patch.object(m.om_kit, 'installed_release', return_value={'state': 'ok', 'version': '0.6.634', 'source_commit': 'b' * 40}),
                    patch.object(m, 'BIN', bin_link),
                    patch.object(m, 'LINK', fs / 'usr/local/bin/ce-dev'),
                    patch.object(m.pwd, 'getpwnam', return_value=type('P', (), {'pw_uid': uid, 'pw_gid': os.getgid()})()),
                ):
                    stack.enter_context(p)
                try:
                    return m.preflight({'commit': 'a' * 40}), None
                except ValueError as exc:
                    return (captured[0] if captured else None), str(exc)
        # First real preflight records absent hold_new and absent plugin with no target/agent errors.
        first_state, err_first = run_pf()
        self.assertIsNotNone(first_state)
        self.assertNotIn(str(hold_new), err_first or '')
        self.assertNotIn('Agent fields', err_first or '')
        self.assertIn(str(hold_new), first_state.get('absent_targets', []))
        self.assertTrue(first_state['agent_fields'][a.PLUGIN].get('absent'))
        # Simulate install() creating /var/lib/om-hold and ~/.gemini/config/plugins/om.
        hold_new.mkdir(parents=True)
        (hold_new / 'created.txt').write_text('from-tmpfiles')
        (new_plugin / 'rules').mkdir(parents=True)
        (new_plugin / 'plugin.json').write_text('{}')
        (new_plugin / 'rules/AGENTS.md').write_text('new')
        for f in (new_plugin / 'plugin.json', new_plugin / 'rules/AGENTS.md'):
            f.chmod(0o600)
        # Before --back, a second preflight refuses both occupied targets.
        _, err_before = run_pf()
        self.assertIsNotNone(err_before)
        self.assertIn(f'Target exists: {hold_new}', err_before)
        self.assertIn('Agent fields', err_before)
        # Now run --back: both newly created targets are moved aside (never deleted).
        (self.root / 'before.tar').write_bytes(b'bak')
        bstate = dict(
            commit='a' * 40, home=str(home), uid=uid,
            done=['access', 'login', 'stop', 'backup', 'agents', 'files', 'install'],
            attempted=['access', 'login', 'stop', 'backup', 'agents', 'files', 'install'],
            moves=[], absent_targets=list(first_state['absent_targets']),
            accounts=[], branches=[], edits=[], access=[], units=[], targets=[],
            active=[], enabled=[], records={}, agent_fields=dict(first_state['agent_fields']),
            backup=hashlib.sha256(b'bak').hexdigest(),
        )
        with patch.object(m, 'UNITS', units_dir), patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(m, 'control'), patch.object(m, 'restore'), patch.object(m, 'check_access'), \
                patch.object(m, 'run', return_value='inactive\n'), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()), \
                patch('sys.stderr', new_callable=io.StringIO):
            m.back(bstate)
        self.assertFalse(hold_new.exists())
        self.assertFalse(new_plugin.exists())
        hold_asides = list(hold_new.parent.glob('.os-back-aside-om-hold-*'))
        self.assertEqual(len(hold_asides), 1)
        self.assertEqual((hold_asides[0] / 'created.txt').read_text(), 'from-tmpfiles')
        plugin_asides = list(new_plugin.parent.glob('.os-back-aside-om-*'))
        self.assertEqual(len(plugin_asides), 1)
        self.assertEqual((plugin_asides[0] / 'rules/AGENTS.md').read_text(), 'new')
        # Real second preflight sees neither occupied target nor agent error and records hold_new absent again.
        second_state, err_after = run_pf()
        self.assertIsNotNone(second_state)
        self.assertNotIn(str(hold_new), err_after or '')
        self.assertNotIn('Agent fields', err_after or '')
        self.assertIn(str(hold_new), second_state.get('absent_targets', []))

    def test_aside_path_journaled_before_rename_and_back_phone_store_survives_interruption(self):
        import hashlib
        import io
        import json
        m = self.move
        # 1) A3: aside mapping is written to move.json BEFORE _renameat2 executes.
        victim = self.root / 'aside-target'
        victim.mkdir()
        (victim / 'keep').write_text('ok')
        jstate = dict(commit='a' * 40, done=[], attempted=[], aside=[])
        with patch.object(m.om_manage, '_renameat2', side_effect=InterruptedError('crash before rename')):
            with self.assertRaises(InterruptedError):
                m.move_aside(victim, '.os-aside-test', jstate['aside'], state=jstate)
        saved_j = json.loads(m.JOURNAL.read_bytes())
        self.assertEqual(saved_j['aside'], [[str(victim), str(self.root / '.os-aside-test')]])
        # 2) A4: interrupt back() at BOTH ('back-phone-store', 'pending') and ('back-phone-store', 'done') and retry.
        for stop_phase in ('pending', 'done'):
            with self.subTest(stop_phase=stop_phase):
                sub = self.root / f'ps-{stop_phase}'
                phone_old = sub / 'home/ce-dev-phone'
                phone_new = sub / 'home/om-phone'
                store_old = phone_old / 'store'
                store_old.mkdir(parents=True)
                (store_old / 'db.sql').write_bytes(b'orig-phone-store')
                phone_id = phone_old.stat().st_dev, phone_old.stat().st_ino
                store_id = store_old.stat().st_dev, store_old.stat().st_ino
                om_store = phone_new / 'store'
                saved_store = phone_new / '.os-before-phone-store'
                m.rename(phone_old, phone_new, *phone_id)
                m.rename(om_store, saved_store, *store_id)
                om_store.mkdir()
                (om_store / 'fresh.txt').write_text('new-store-data')
                (self.root / 'before.tar').write_bytes(b'bak')
                bstate = dict(
                    commit='a' * 40, home=str(sub),
                    done=['access', 'login', 'stop', 'backup', 'move:' + str(phone_old), 'phone-store', 'files', 'install'],
                    attempted=['access', 'login', 'stop', 'backup', 'move:' + str(phone_old), 'phone-store', 'files', 'install'],
                    moves=[[str(phone_old), str(phone_new), *phone_id]],
                    phone_store=[str(store_old), str(om_store), str(saved_store), *store_id],
                    accounts=[], branches=[], edits=[], access=[], units=[], targets=[],
                    active=[], enabled=[], records={}, backup=hashlib.sha256(b'bak').hexdigest(),
                )
                orig_save = m.save
                tripped = []
                def stop_ps(cur, step, outcome):
                    orig_save(cur, step, outcome)
                    if (step, outcome) == ('back-phone-store', stop_phase) and not tripped:
                        tripped.append(True)
                        raise InterruptedError
                with patch.object(m, 'control'), patch.object(m, 'restore'), patch.object(m, 'check_access'), \
                        patch.object(m, 'run', return_value='inactive\n'), \
                        patch.object(m, 'save', side_effect=stop_ps), \
                        patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()), \
                        patch('sys.stderr', new_callable=io.StringIO):
                    with self.assertRaises(InterruptedError):
                        m.back(bstate)
                reloaded = json.loads(m.JOURNAL.read_bytes())
                with patch.object(m, 'control'), patch.object(m, 'restore'), patch.object(m, 'check_access'), \
                        patch.object(m, 'run', return_value='inactive\n'), \
                        patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()), \
                        patch('sys.stderr', new_callable=io.StringIO):
                    m.back(reloaded)
                self.assertFalse(m.JOURNAL.exists())
                self.assertTrue(store_old.is_dir())
                self.assertEqual((store_old.stat().st_dev, store_old.stat().st_ino), store_id)
                self.assertEqual((store_old / 'db.sql').read_bytes(), b'orig-phone-store')
                asides = list(phone_old.glob('.os-back-aside-store-*'))
                self.assertEqual(len(asides), 1)
                self.assertEqual((asides[0] / 'fresh.txt').read_text(), 'new-store-data')
                # Journaled aside entry records the final post-return path under ce-dev-phone.
                self.assertTrue(any(str(asides[0]) in entry for entry in reloaded.get('aside', [])))

    def test_back_refuses_shell_cwd_below_moved_path_with_plain_cd_root_hint(self):
        import hashlib
        import json
        m = self.move
        sub = self.root / 'shell_cwd'
        old_dir = sub / 'etc/ce-dev'
        new_dir = sub / 'etc/om'
        new_dir.mkdir(parents=True)
        (new_dir / 'settings.toml').write_text('[host]\n')
        orig_id = new_dir.stat().st_dev, new_dir.stat().st_ino
        (self.root / 'before.tar').write_bytes(b'bak')
        bak_sha = hashlib.sha256(b'bak').hexdigest()
        fake_proc = sub / 'proc'
        (fake_proc / '515151/fd').mkdir(parents=True)
        (fake_proc / '515151/comm').write_text('bash\n')
        (fake_proc / '515151/cwd').symlink_to(new_dir)
        (fake_proc / '515151/exe').symlink_to('/usr/bin/bash')
        state = dict(
            commit='a' * 40, home=str(sub),
            done=['access', 'login', 'stop', 'backup', 'move:' + str(old_dir), 'install'],
            attempted=['access', 'login', 'stop', 'backup', 'move:' + str(old_dir), 'install'],
            moves=[[str(old_dir), str(new_dir), *orig_id]],
            accounts=[], branches=[], edits=[], access=[], units=[], targets=[],
            active=[], enabled=[], records={}, backup=bak_sha,
        )
        # 1) Shell cwd inside a moved path refuses plainly with "change to / and run it again".
        with patch.object(m, 'PROC', fake_proc), patch.object(m, 'control'), patch.object(m, 'restore'), \
                patch.object(m, 'check_access'), patch.object(m, 'run', return_value='inactive\n'), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()):
            with self.assertRaisesRegex(ValueError, r'change to / and run it again.*515151.*bash'):
                m.back(state)
        self.assertTrue(new_dir.is_dir())
        self.assertFalse(old_dir.exists())
        # 2) Mixed shell cwd + open fd writer still says "change to / and run it again" and names both.
        (fake_proc / '525252/fd').mkdir(parents=True)
        (fake_proc / '525252/comm').write_text('helper\n')
        (fake_proc / '525252/cwd').symlink_to('/')
        (fake_proc / '525252/exe').symlink_to('/usr/bin/python3')
        (fake_proc / '525252/fd/3').symlink_to(new_dir / 'settings.toml')
        with patch.object(m, 'PROC', fake_proc), patch.object(m, 'control'), patch.object(m, 'restore'), \
                patch.object(m, 'check_access'), patch.object(m, 'run', return_value='inactive\n'), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()):
            with self.assertRaisesRegex(ValueError, r'change to / and run it again') as err:
                m.back(json.loads(m.JOURNAL.read_bytes()))
        self.assertIn('515151', str(err.exception))
        self.assertIn('525252', str(err.exception))
        # 3) Once shell cwd leaves moved path (changed to /) and other writer closes, retry completes.
        (fake_proc / '515151/cwd').unlink()
        (fake_proc / '515151/cwd').symlink_to('/')
        (fake_proc / '525252/fd/3').unlink()
        with patch.object(m, 'PROC', fake_proc), patch.object(m, 'control'), patch.object(m, 'restore'), \
                patch.object(m, 'check_access'), patch.object(m, 'run', return_value='inactive\n'), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()):
            m.back(json.loads(m.JOURNAL.read_bytes()))
        self.assertTrue(old_dir.is_dir())
        self.assertFalse(new_dir.exists())

    def test_main_audit_start_ready_project_dir_and_watch_active_move_and_return(self):
        import hashlib
        import json
        import stat as stat_mod
        m = self.move
        sub = self.root / 'audit_sr'
        home = sub / 'home/demo'
        old_cache = home / '.cache/ce-dev'
        new_cache = home / '.cache/om'
        proj_dir = old_cache / 'claude-status/.start-ready/os'
        proj_dir.mkdir(parents=True)
        proj_dir.chmod(0o700)
        rec_payload = {
            'schema': 'ce-start-ready-record/v1',
            'project': 'os',
            'repository': 'j3w1/os',
            'issue': 255,
            'worktree': str(home / 'worktrees/os/issue-255'),
            'state': 'launched',
        }
        rec_file = proj_dir / 'issue-255.json'
        rec_file.write_text(json.dumps(rec_payload, sort_keys=True) + '\n')
        rec_file.chmod(0o600)
        flat_file = proj_dir.parent / 'issue-200.json'
        flat_file.write_text(json.dumps(dict(rec_payload, issue=200), sort_keys=True) + '\n')
        flat_file.chmod(0o600)
        (proj_dir.parent / 'start-ready.lock').write_bytes(b'')
        # Verify ~/.cache/ce-dev -> ~/.cache/om is in the move list and excluded from before.tar.
        self.assertIn((old_cache, new_cache), list(m.paths(str(home))))
        self.assertIn(str(old_cache), m.backup_excludes(str(home)))
        old_var = sub / 'var/lib/ce-dev'
        new_var = sub / 'var/lib/om'
        (old_var / 'admin').mkdir(parents=True)
        watch_doc = {
            'since': 1, 'rows': {}, 'seen': {},
            'start_ready_active': {
                'os': {
                    'refusal:start_ready_state_unreadable': 'a' * 32,
                    'damaged:os/issue-255.json': 'b' * 32,
                },
            },
        }
        watch_bytes = (json.dumps(watch_doc, sort_keys=True) + '\n').encode()
        (old_var / 'admin/watch.json').write_bytes(watch_bytes)
        cache_id = old_cache.stat().st_dev, old_cache.stat().st_ino
        var_id = old_var.stat().st_dev, old_var.stat().st_ino
        # Forward atomic renames.
        m.rename(old_cache, new_cache, *cache_id)
        m.rename(old_var, new_var, *var_id)
        moved_rec = new_cache / 'claude-status/.start-ready/os/issue-255.json'
        self.assertEqual(json.loads(moved_rec.read_text()), rec_payload)
        self.assertEqual(stat_mod.S_IMODE(moved_rec.parent.stat().st_mode), 0o700)
        self.assertEqual(stat_mod.S_IMODE(moved_rec.stat().st_mode), 0o600)
        self.assertTrue((new_cache / 'claude-status/.start-ready/issue-200.json').is_file())
        self.assertEqual((new_var / 'admin/watch.json').read_bytes(), watch_bytes)
        # Verify records() fingerprints watch.json including start_ready_active, and --back returns both.
        snap = m.records(str(home), new_var)
        self.assertEqual(snap['watch.json'], hashlib.sha256(watch_bytes).hexdigest())
        (self.root / 'before.tar').write_bytes(b'bak')
        fake_proc = sub / 'proc'
        fake_proc.mkdir()
        state = dict(
            commit='a' * 40, home=str(home),
            done=['access', 'login', 'stop', 'backup', 'move:' + str(old_cache), 'move:' + str(old_var), 'install'],
            attempted=['access', 'login', 'stop', 'backup', 'move:' + str(old_cache), 'move:' + str(old_var), 'install'],
            moves=[[str(old_cache), str(new_cache), *cache_id], [str(old_var), str(new_var), *var_id]],
            accounts=[], branches=[], edits=[], access=[], units=[], targets=[],
            active=[], enabled=[], records=snap, backup=hashlib.sha256(b'bak').hexdigest(),
        )
        with patch.object(m, 'PROC', fake_proc), patch.object(m, 'DATA', new_var), \
                patch.object(m, 'control'), patch.object(m, 'restore'), patch.object(m, 'check_access'), \
                patch.object(m, 'run', return_value='inactive\n'), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()):
            m.back(state)
        self.assertEqual(json.loads(rec_file.read_text()), rec_payload)
        self.assertEqual(stat_mod.S_IMODE(proj_dir.stat().st_mode), 0o700)
        self.assertEqual(stat_mod.S_IMODE(rec_file.stat().st_mode), 0o600)
        self.assertEqual(m.records(str(home), old_var), snap)

    def test_main_audit_neighbour_restart_socket_moves_with_etc_and_stays_untouched(self):
        import json
        import om_neighbour
        import om_secrets
        m = self.move
        sub = self.root / 'audit_neighbour'
        old_etc = sub / 'etc/ce-dev'
        new_etc = sub / 'etc/om'
        old_etc.mkdir(parents=True)
        doc = {
            'unit': 'alpha-controller.service',
            'cgroup': '/alpha.slice/alpha-controller.service',
            'units': ['alpha-controller.service', 'alpha-desk.service'],
            'restart_socket': '/run/alpha/restart.sock',
        }
        raw = (json.dumps(doc, sort_keys=True) + '\n').encode()
        (old_etc / 'neighbour.json').write_bytes(raw)
        # /etc/ce-dev -> /etc/om is in the move list; om_neighbour reads /etc/om/neighbour.json.
        self.assertIn((pathlib.Path('/etc/ce-dev'), pathlib.Path('/etc/om')), list(m.paths(str(sub))))
        self.assertEqual(om_neighbour.LIST, pathlib.Path('/etc/om/neighbour.json'))
        ident = old_etc.stat().st_dev, old_etc.stat().st_ino
        m.rename(old_etc, new_etc, *ident)
        moved = new_etc / 'neighbour.json'
        self.assertEqual(moved.read_bytes(), raw)
        with patch.object(om_neighbour, 'LIST', moved), \
                patch.object(om_secrets, 'protected_json', side_effect=lambda p, private=True: json.loads(p.read_text())):
            loaded = om_neighbour.neighbour()
        self.assertEqual(loaded['restart_socket'], '/run/alpha/restart.sock')
        # Return via rename preserves restart_socket byte-for-byte.
        m.rename(new_etc, old_etc, *ident)
        self.assertEqual((old_etc / 'neighbour.json').read_bytes(), raw)

    def test_main_audit_reboot_saved_conversations_move_sealed_and_external_stores_untouched(self):
        import json
        import om_admin_store as st
        import om_orca_resume as orca_resume
        m = self.move
        sub = self.root / 'audit_reboot'
        home = sub / 'home/demo'
        old_var = sub / 'var/lib/ce-dev'
        new_var = sub / 'var/lib/om'
        resume_dir = old_var / 'admin/orca-resume'
        win_dir = old_var / 'admin/orca-windows'
        resume_dir.mkdir(parents=True)
        win_dir.mkdir(parents=True)
        entry = {
            'id': 'a' * 24, 'handle': 'term_11111111-1111-4111-8111-111111111111',
            'incarnation': None, 'title': 'issue-137', 'worktree': str(home / 'worktrees/os/issue-137'),
            'project': 'os', 'kind': 'coordinator', 'agent': 'claude', 'model': 'opus', 'effort': 'high',
            'session': '22222222-2222-4222-8222-222222222222', 'session_file': None, 'process': None,
            'binding': {'run': 'run_111111111111'}, 'reference': 'orca-1-2', 'provider_flags': [],
            'state': 'held', 'attempts': 0, 'launch': None, 'send': None, 'reason': 'manual_resume',
        }
        manifest = {
            'schema': 'ce-orca-resume/v1',
            'id': 'win-abcdef012345',
            'reboot_from': 'boot-before-move',
            'entries': [entry],
            'seal': st.digest([orca_resume._entry_binding(entry)]),
        }
        manifest_bytes = (json.dumps(manifest, sort_keys=True) + '\n').encode()
        (resume_dir / 'win-abcdef012345.json').write_bytes(manifest_bytes)
        (win_dir / 'win-abcdef012345.json').write_text('{"id":"win-abcdef012345","effect":"reboot"}\n')
        state_bytes = json.dumps({
            'one_tap_window': {'saved_runs': ['run_111111111111'], 'saved_by_label': {'OS/issue-137': 'run_111111111111'}},
            'orca_start': {'pre_stop_seats': ['OS/issue-137'], 'saved_by_label': {'OS/issue-137': 'run_111111111111'}, 'free_sent_runs': []},
        }, sort_keys=True).encode()
        (old_var / 'admin/state.json').write_bytes(state_bytes)
        # External Orca/Claude conversation stores are deliberately untouched by the move list.
        orca_db = home / '.config/orca/profiles/default/profile-state.db'
        claude_sess = home / '.local/state/claude/sessions/1234.json'
        orca_db.parent.mkdir(parents=True)
        claude_sess.parent.mkdir(parents=True)
        orca_db.write_bytes(b'orca-profile-db-bytes')
        claude_sess.write_text('{"sessionId":"22222222-2222-4222-8222-222222222222"}\n')
        orca_ino = orca_db.stat().st_ino
        claude_ino = claude_sess.stat().st_ino
        moved_sources = {a for a, _ in m.paths(str(home))}
        self.assertNotIn(home / '.config/orca', moved_sources)
        self.assertNotIn(home / '.local/state/claude', moved_sources)
        self.assertIn(pathlib.Path('/var/lib/ce-dev'), moved_sources)
        # Forward and back move /var/lib/ce-dev <-> /var/lib/om preserving the sealed manifest and reboot state.
        var_id = old_var.stat().st_dev, old_var.stat().st_ino
        m.rename(old_var, new_var, *var_id)
        moved_manifest = json.loads((new_var / 'admin/orca-resume/win-abcdef012345.json').read_bytes())
        self.assertEqual(moved_manifest['reboot_from'], 'boot-before-move')
        self.assertEqual(moved_manifest['seal'], st.digest([orca_resume._entry_binding(e) for e in moved_manifest['entries']]))
        self.assertEqual((new_var / 'admin/state.json').read_bytes(), state_bytes)
        self.assertEqual(orca_db.stat().st_ino, orca_ino)
        self.assertEqual(claude_sess.stat().st_ino, claude_ino)
        m.rename(new_var, old_var, *var_id)
        self.assertEqual((resume_dir / 'win-abcdef012345.json').read_bytes(), manifest_bytes)
        self.assertEqual((old_var / 'admin/state.json').read_bytes(), state_bytes)

    def test_main_audit_planned_cut_release_state_and_urgent_archive_identity(self):
        import json
        import om_kit
        m = self.move
        expected_release_state = {
            '/var/lib/ce-dev/release-update-status.json',
            '/var/lib/ce-dev/release-sweep-ready.json',
            '/var/lib/ce-dev/release-lane.json',
            '/var/lib/ce-dev/machine-update-status.json',
            '/var/lib/ce-dev/pending-toolchain-release.json',
            '/var/lib/ce-dev/toolchain-lock.json',
        }
        self.assertEqual(set(m.RELEASE_STATE), expected_release_state)
        # Planned Cut optional `urgent: true` in RELEASE.json is accepted by archive identity verification.
        cut_tree = self.root / 'cut_urgent_tree'
        cut_tree.mkdir()
        (cut_tree / 'VERSION').write_text('0.6.635\n')
        (cut_tree / 'RELEASE.json').write_text(json.dumps({
            'schema_version': 1,
            'version': '0.6.635',
            'commit': 'a' * 40,
            'tree': 'b' * 40,
            'urgent': True,
        }) + '\n')
        self.assertIs(om_kit._archive_identity(cut_tree)['urgent'], True)

    def test_a5_1_migrate_admin_units_defers_now_during_layout_move_and_records_verify_runs_once(self):
        import json
        import om_admin_setup
        import om_release
        m = self.move
        sub = self.root / 'a5_1'
        unit_dir = sub / 'units'
        unit_dir.mkdir(parents=True)
        for u in (*om_admin_setup.ADMIN_UNITS_NOW, *om_admin_setup.ADMIN_UNITS_AT_BOOT,
                  om_admin_setup.MONITOR_TIMER, om_admin_setup.HERMES_BROKER_SOCKET):
            (unit_dir / u).write_text('[Unit]\n')
        class FakeStore:
            state_path = sub / 'state.json'
            def state(self):
                return {'setup': True, 'monitoring': {'state': 'active'}}
        FakeStore.state_path.write_text('{}\n')
        calls = []
        def fake_systemctl(*args):
            calls.append(args)
            if args[:2] == ('is-enabled', '--quiet') and args[2] == om_admin_setup.HERMES_SERVICE:
                return (0, '')
            if args[0] in ('is-enabled', 'is-active'):
                return (1, '')
            return (0, '')
        with patch.object(om_release, '_in_layout_move', return_value=True):
            om_admin_setup.migrate_admin_units(state_store=FakeStore(), unit_dir=unit_dir, systemctl=fake_systemctl)
        self.assertFalse(any('--now' in c for c in calls), f'migrate_admin_units must not pass --now during move: {calls}')
        self.assertTrue(any(c == ('enable', om_admin_setup.MONITOR_TIMER) for c in calls))
        # Part 2: under Rule A, forward() refuses to continue once 'stop' has been attempted.
        state = dict(
            commit='a' * 40, home=str(sub), approved=m.today(),
            done=['access', 'login', 'stop', 'backup', 'files', 'install'],
            attempted=['access', 'login', 'stop', 'backup', 'files', 'install'],
            moves=[], accounts=[], branches=[], edits=[], access=[],
            units=[['ce-monitor.timer', 'om-monitor.timer']], targets=[],
            active=['ce-monitor.timer'], enabled=['ce-monitor.timer'],
            records={'watch.json': 'h1'},
        )
        with self.assertRaisesRegex(ValueError, r'run --back first'):
            m.forward(state, {'commit': 'a' * 40})

    def test_a5_2_preflight_refuses_when_ce_telegram_store_missing(self):
        m = self.move
        sub = self.root / 'a5_2'
        old = sub / 'etc/ce-dev'
        old.mkdir(parents=True)
        var = sub / 'var/lib/ce-dev'
        lib = sub / 'usr/local/lib/ce-dev'
        var.mkdir(parents=True)
        lib.mkdir(parents=True)
        ssh = sub / 'etc/ssh/sshd_config'
        ssh.parent.mkdir(parents=True)
        ssh.write_text('Port 22\nInclude /etc/ssh/sshd_config.d/*.conf\n')
        def fake_exists(p):
            sp = str(p)
            if sp == '/var/lib/ce-telegram':
                return False
            return p.is_relative_to(self.root) and p.exists()
        with patch.object(m, 'OLD', old), patch.object(m, 'SSH', ssh), patch.object(m, 'checked_dir'), patch.object(m, 'hold'), \
                patch.object(m, 'run', return_value=''), patch.object(m, 'fresh_login', return_value=[1, '1']), \
                patch.object(m, 'ACCESS', ()), patch.object(m, 'UNITS', sub / 'systemd'), \
                patch.object(m, 'plan_files'), patch.object(m, 'role_plan'), \
                patch.object(m, 'check_stored_formats', return_value=[]), \
                patch.object(m, 'check_settings_paths', return_value=[]), \
                patch.object(m, 'check_backup_space', return_value=[]), \
                patch.object(m.move_agents, 'main'), patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(m.om_settings, 'load', return_value=dict(home=str(sub), linux_user='demo')), \
                patch.object(m.om_settings, 'check_not_invented'), \
                patch.object(m.om_kit, 'installed_release', return_value={'state': 'ok', 'version': '0.6.634', 'source_commit': 'b' * 40}), \
                patch.object(m, 'exists', side_effect=fake_exists), \
                patch.object(m, 'paths', return_value=[(var, sub / 'var/lib/om'), (lib, sub / 'usr/local/lib/om')]):
            with self.assertRaisesRegex(ValueError, r'ce-telegram'):
                m.preflight({'commit': 'a' * 40})
        self.assertFalse(m.JOURNAL.exists())

    def test_a5_3_back_refuses_before_unlinking_om_sshd_dropin_when_sshd_mutated_and_backup_missing(self):
        import hashlib
        import io
        m = self.move
        sub = self.root / 'a5_3'
        ssh_dir = sub / 'etc/ssh'
        drop_dir = ssh_dir / 'sshd_config.d'
        drop_dir.mkdir(parents=True)
        sshd = ssh_dir / 'sshd_config'
        mutated = 'Port 22\nInclude ' + str(drop_dir / '00-om.conf') + '\n'
        sshd.write_text(mutated)
        om_drop = drop_dir / '00-om.conf'
        om_drop.write_text('AllowUsers demo\n')
        (self.root / 'before.tar').write_bytes(b'bak')
        state = dict(
            commit='a' * 40, home=str(sub),
            done=['access'], attempted=['access'],
            moves=[], accounts=[], branches=[], edits=[],
            access=[[str(drop_dir / '00-ce-devbox.conf'), str(om_drop)]],
            units=[], targets=[str(om_drop)], active=[], enabled=[],
            records={}, backup=hashlib.sha256(b'bak').hexdigest(),
            sshd_backup={'name': 'original-sshd-missing', 'sha256': '0' * 64, 'mode': 0o644},
        )
        fake_proc = sub / 'proc'
        fake_proc.mkdir()
        with patch.object(m, 'SSH', sshd), patch.object(m, 'PROC', fake_proc), \
                patch.object(m, 'check_access'), patch.object(m, 'run', return_value='inactive\n'), \
                patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()), \
                patch('sys.stderr', new_callable=io.StringIO):
            with self.assertRaisesRegex(ValueError, r'sshd_config'):
                m.back(state)
        self.assertTrue(om_drop.is_file(), '00-om.conf must stay on disk when mutated sshd_config cannot be restored')
        self.assertEqual(sshd.read_text(), mutated)

    def test_a5_4_and_a5_5_cross_layout_send_dedupe_and_uuid5_keys_preserve_legacy_namespaces(self):
        import uuid
        import om_monitor
        import om_telegram_relay
        self.assertEqual(om_monitor.watch_request('abc123def456'),
                         str(uuid.uuid5(uuid.NAMESPACE_URL, 'ce-watch:abc123def456')))
        self.assertIsNotNone(om_telegram_relay.OM_DIGEST_KEY.fullmatch('ce-om-digest:2026-12-28T09:00'))
        self.assertIsNone(om_telegram_relay.OM_DIGEST_KEY.fullmatch('om-digest:2026-12-28T09:00'))
        broker_src = (ROOT / 'kit/lib/om_hermes_broker.py').read_text(encoding='utf-8')
        status_src = (ROOT / 'kit/lib/om_work/status.py').read_text(encoding='utf-8')
        mon_src = (ROOT / 'kit/lib/om_monitor.py').read_text(encoding='utf-8')
        relay_src = (ROOT / 'kit/lib/om_telegram_relay.py').read_text(encoding='utf-8')
        roles_src = (ROOT / 'kit/lib/om_roles_thin.py').read_text(encoding='utf-8')
        coord_src = (ROOT / 'kit/lib/om_coordinator_launch.py').read_text(encoding='utf-8')
        self.assertIn("'ce-om-digest:'", broker_src)
        self.assertIn("removeprefix('ce-om-digest:')", status_src)
        self.assertIn("'ce-monitor:' + ident", mon_src)
        self.assertIn("'ce-monitor:state-unreadable'", mon_src)
        self.assertIn("startswith('ce-monitor:')", relay_src)
        self.assertIn("f'ce-seat-back:{runtime}:{run_id}:{handle}'", roles_src)
        for prefix in ('ce-analyst-run:', 'ce-designer-confirm:', 'ce-designer-mismatch-stop:', 'ce-designer-keep-open:'):
            self.assertIn(prefix, coord_src)

    def test_a5_6_agent_plan_refuses_policy_file_with_cr_or_without_final_newline(self):
        import os
        ma = self.move.move_agents
        uid = os.getuid()
        for label, rel, content in (
            ('agents_crlf', 'AGENTS.md', b'owner prose\r\n'),
            ('claude_crlf', '.local/state/claude/CLAUDE.md', b'@/etc/ce-dev/AGENTS.md\r\n'),
            ('codex_crlf', '.local/state/codex/AGENTS.md', b'owner prose\r\n'),
            ('codex_no_trailing_nl', '.local/state/codex/AGENTS.md', b'owner prose'),
        ):
            with self.subTest(case=label):
                home = self.root / ('a5_6_' + label)
                target = home / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
                target.chmod(0o600)
                fields = {}
                with self.assertRaises(ValueError):
                    if rel == ma.CODEX_POLICY:
                        ma.codex_policy(home, uid, fields, 'plan', {}, lambda *_: None, None)
                    else:
                        ma.policy_lines(home, rel, uid, fields, 'plan', {}, lambda *_: None, None)

    def test_a5_7_agent_plan_refuses_missing_or_empty_claude_settings_and_accepts_three_legacy_hooks(self):
        import json
        import os
        import om_agent_questions as hooks
        ma = self.move.move_agents
        uid = os.getuid()
        # 1) Missing settings.json refuses in plan.
        h1 = self.root / 'a5_7_missing'
        h1.mkdir()
        with self.assertRaisesRegex(ValueError, r'settings\.json'):
            ma.main({'home': str(h1), 'uid': uid}, 'plan')
        # 2) Empty {} settings.json refuses in plan.
        h2 = self.root / 'a5_7_empty'
        s2 = h2 / '.local/state/claude/settings.json'
        s2.parent.mkdir(parents=True)
        s2.write_text('{}\n')
        s2.chmod(0o600)
        with self.assertRaisesRegex(ValueError, r'settings\.json'):
            ma.main({'home': str(h2), 'uid': uid}, 'plan')
        # 3) Live-matching settings.json with CLAUDE_CODE_TMPDIR + both ce-dev hooks + 3rd old ce-devbox hook succeeds.
        h3 = self.root / 'a5_7_live'
        s3 = h3 / '.local/state/claude/settings.json'
        s3.parent.mkdir(parents=True)
        prev = ma.old_hooks()
        # Pick ce-dev question hook, ce-devbox question hook, and ce-dev mail-check hook.
        h_q = next(g for g in prev if hooks.COMMAND_MARKER in g['hooks'][0]['command'] and '--mail-check' not in g['hooks'][0]['command'])
        h_box = next(g for g in prev if hooks.PREVIOUS_MARKER in g['hooks'][0]['command'] and '--mail-check' not in g['hooks'][0]['command'])
        h_mail = next(g for g in prev if hooks.COMMAND_MARKER in g['hooks'][0]['command'] and '--mail-check' in g['hooks'][0]['command'])
        orig_doc = {
            'env': {'CLAUDE_CODE_TMPDIR': str(h3 / '.cache/ce-dev/claude')},
            'hooks': {'PreToolUse': [h_q, h_box, h_mail]},
        }
        orig_raw = (json.dumps(orig_doc, indent=2) + '\n').encode()
        s3.write_bytes(orig_raw)
        s3.chmod(0o600)
        st = {'home': str(h3), 'uid': uid}
        ma.main(st, 'plan')
        self.assertEqual(len(st['agent_fields']['.local/state/claude/settings.json']['hooks']), 3)
        ma.main(st, 'forward')
        self.assertEqual(ma.main(st, 'back'), [])
        self.assertEqual(json.loads(s3.read_bytes()), orig_doc)

    def test_a5_8_identity_refuses_nonzero_gid_or_non_0700_move_base(self):
        import os
        m = self.move
        for label, gid, mode in (('nonzero_gid', 1000, 0o40700), ('mode_0500', 0, 0o40500)):
            with self.subTest(case=label):
                fake_stat = os.stat_result((mode, 1, 1, 2, 0, gid, 4096, 0, 0, 0))
                real_lstat = pathlib.Path.lstat
                def patched_lstat(p, *, _fs=fake_stat):
                    if p == m.BASE:
                        return _fs
                    return real_lstat(p)
                from types import SimpleNamespace
                fake_sys = SimpleNamespace(flags=SimpleNamespace(isolated=1), dont_write_bytecode=True)
                with patch.object(m.os, 'geteuid', return_value=0), \
                        patch.object(m, 'BASE', pathlib.Path('/var/lib/os-move')), \
                        patch.object(m, 'TREE', pathlib.Path('/var/lib/os-move/tree')), \
                        patch.object(m, 'checked_dir'), \
                        patch.object(m, 'sys', fake_sys), \
                        patch.object(pathlib.Path, 'lstat', patched_lstat):
                    with self.assertRaisesRegex(ValueError, r'0700'):
                        m.identity()

    def test_a5_9_back_open_writers_scans_installed_om_trees_and_absent_targets_with_cwd_hint(self):
        import hashlib
        m = self.move
        sub = self.root / 'a5_9'
        abs_dir = sub / 'var/lib/om-hold'
        abs_dir.mkdir(parents=True)
        (self.root / 'before.tar').write_bytes(b'bak')
        bak_sha = hashlib.sha256(b'bak').hexdigest()
        fake_proc = sub / 'proc'
        (fake_proc / '616161/fd').mkdir(parents=True)
        (fake_proc / '616161/comm').write_text('bash\n')
        (fake_proc / '616161/cwd').symlink_to(abs_dir)
        (fake_proc / '616161/exe').symlink_to('/usr/bin/bash')
        state = dict(
            commit='a' * 40, home=str(sub),
            done=['access', 'login', 'stop', 'backup', 'install'],
            attempted=['access', 'login', 'stop', 'backup', 'install'],
            moves=[], absent_targets=[str(abs_dir)],
            accounts=[], branches=[], edits=[], access=[], units=[], targets=[],
            active=[], enabled=[], records={}, backup=bak_sha,
        )
        with patch.object(m, 'PROC', fake_proc), patch.object(m, 'control'), patch.object(m, 'restore'), \
                patch.object(m, 'check_access'), patch.object(m, 'run', return_value='inactive\n'), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()):
            with self.assertRaisesRegex(ValueError, r'change to / and run it again.*616161.*bash'):
                m.back(state)
        self.assertTrue(abs_dir.is_dir())
        # Also verify installed /usr/local/lib/om is scanned when present.
        (fake_proc / '616161/cwd').unlink()
        (fake_proc / '616161/cwd').symlink_to('/usr/local/lib/om')
        def exists_with_installed(p):
            if p == pathlib.Path('/usr/local/lib/om'):
                return True
            return p.is_relative_to(self.root) and p.exists()
        with patch.object(m, 'PROC', fake_proc), patch.object(m, 'control'), patch.object(m, 'restore'), \
                patch.object(m, 'check_access'), patch.object(m, 'run', return_value='inactive\n'), \
                patch.object(m, 'checked_dir'), \
                patch.object(m, 'exists', side_effect=exists_with_installed):
            with self.assertRaisesRegex(ValueError, r'change to / and run it again.*616161.*bash'):
                m.back(dict(state, absent_targets=[]))

    def test_a5_10_plugin_back_cleans_own_staging_temps_and_still_rejects_arbitrary_extra_files(self):
        import hashlib
        import os
        ma = self.move.move_agents
        uid = os.getuid()
        home = self.root / 'a5_10'
        etc_old = self.root / 'a5_10_etc_old'
        etc_old.mkdir()
        (etc_old / 'AGENTS.md').write_text('old policy\n')
        (etc_old / 'PROFILES.md').write_text('old profiles\n')
        old_p = home / ma.PLUGIN
        new_p = home / ma.install.AGY_PLUGIN_DIR
        (new_p / 'rules').mkdir(parents=True)
        new_manifest = ma.install.AGY_PLUGIN_MANIFEST_TEXT
        new_policy = 'new policy\n'
        (new_p / 'plugin.json').write_text(new_manifest)
        (new_p / 'rules/AGENTS.md').write_text(new_policy)
        # Plant real atomic/layout staging leftovers.
        (new_p / '.plugin.json.Ab12Cd34').write_text('partial')
        (new_p / '.layout-0123456789abcdef01234567').write_text('partial')
        (new_p / 'rules/.AGENTS.md.Ef56Gh78').write_text('partial')
        for p in (new_p / 'plugin.json', new_p / 'rules/AGENTS.md',
                  new_p / '.plugin.json.Ab12Cd34', new_p / '.layout-0123456789abcdef01234567',
                  new_p / 'rules/.AGENTS.md.Ef56Gh78'):
            p.chmod(0o600)
        fields = {
            'plugin': True,
            'plugin.json': hashlib.sha256(new_manifest.encode()).hexdigest(),
            'rules/AGENTS.md': hashlib.sha256(new_policy.encode()).hexdigest(),
        }
        with patch.object(ma, 'ETC', etc_old):
            ma.plugin(home, uid, fields, 'back')
        self.assertTrue(old_p.is_dir())
        self.assertFalse(new_p.exists())
        self.assertEqual(sorted(p.name for p in old_p.iterdir()), ['plugin.json', 'rules'])
        self.assertEqual(sorted(p.name for p in (old_p / 'rules').iterdir()), ['AGENTS.md'])
        # Arbitrary extra file MUST still fail validation.
        old_p.rename(new_p)
        (new_p / 'extra.txt').write_text('stray')
        with patch.object(ma, 'ETC', etc_old):
            with self.assertRaisesRegex(ValueError, r'unknown plugin'):
                ma.plugin(home, uid, fields, 'back')

    def test_mechanical_constant_diff_gate_forbids_unclassified_om_stored_constants(self):
        import ast
        import re

        # Stored/sent/marker constants kept on old spelling MUST NEVER regress to om-*/om_*/OM_*.
        FORBIDDEN_STORED = re.compile(
            r'(?:(?<!user\.email=)om-password-manager(?:-store|-backup|-backup-record)?|om-enc:|'
            r'om-watch:|(?<!ce-)om-digest:|om-monitor:(?:state-unreadable)?(?=$|[^ ])|'
            r'om-seat-back:|om-analyst-(?:run|objective):|om-designer-(?:confirm|mismatch-stop|keep-open):|'
            r'om-coordinator-(?!launch)|om-op:|om-quota-reset:|om-quota(?![\w-])|om-drain(?:ed)?(?![\w-])|'
            r'om-derived(?![\w-])|om-lead(?![\w-])|om-recover:|(?<!\.)om-replace-|'
            r'\.om-jobs-reviewed|\.om-complete|\.om-patches\.json|\.om-uploads|\.om-extensions|'
            r'user\.om_|om_explanation\b|om_newer\b|om_patch\b|om_phase\b|om_wait_s\b|'
            r'om_request_message_id\b|om_context_steer_ids\b|om_delivery_(?:absent|present|binds_record)\b|'
            r'om_admin_session_record\b|om_unknown\b|om-operator(?:-notes)?\b|'
            r'__Host-om-(?:browser|viewer-view|viewer-bar-pin)\b|om_workboard_last_looked\b|'
            r'om-cert-window\.json|om-hermes-restore-export\b|OM_ORCA_MOBILE_PAIRING\b|'
            r'OM-Workstation-SSH|on-hold:owner\b|(?<![/.])om-home(?![\w-])|'
            r'\.npm-global/om-(?:tools|browser-engine)|\.om-systems)'
        )
        # Explicit structural classes that rightly change from ce-* to om-* (from classify_pr147_constants.py).
        ALLOWED_CLASSES = (
            ('path', 'OS filesystem, kit, template, or socket path', re.compile(
                r'^(?:/(?:etc|var|run|usr|opt|home|tmp|data|sys|system|system\.slice|root|nonexistent|om\\?\.slice)/|~?/?\.(?:local|cache|config)/|'
                r'Downloads/om-browser|(?:kit/)?(?:lib|bin|templates)/om[-_]|scripts/om-digest\.py$|'
                r'(?:chromium-policy-om-browser|com\.example\.om_browser|om-browser|om-status|om-projection-cache|om-inputs-cache)\.json$|'
                r'om-status\.txt$|om-inputs$|'
                r'com\.example\.om_browser$|90-om-browser-download-cap\.rules$|00-om-approved-inputs\.hook$|'
                r'(?:[125]0-om-[a-z-]+|om-download-cap|om-phone-controller)\.conf$|'
                r'om-browser-controller\.service\.d/om-phone\.conf$|'
                r'om-[a-z-]+\.(?:sysusers|tmpfiles|sh|css|js|svg|py)$|app/om-[a-z-]+\.(?:svg|css|js)$|'
                r'ws\+unix:///run/om-|/os_[a-z_]+$|npm_config_cache=/tmp/om-|'
                r'om-(?:acceptance|hermes-probe|npm-lock|orca-input|orca-probe|pod|push|viewer|voice)-$)'
            )),
            ('unit', 'systemd unit, slice, cgroup, or unit-derived monitor key', re.compile(
                r'^(?:om-[a-z0-9@.*_-]+\.(?:service|socket|timer|slice|path|mount)$|om\.slice(?:/om-[a-z.-]+)?$|'
                r'om-(?:gov[frx]?-|gov(?:\(\?:r-|\[xr\]-)|gov-admission@|gov-credential@|gov-reconcile|'
                r'hermes(?:-broker@|-preserve@|-chat-|-investigate-|-observe-|-build-|-probe-?|-snap-|-task-|-boundary|-effective|-guarded|-)?|'
                r'observe(?:-)?|owner-(?:requests@|bundle-|pts|reader-|tools-|verify-)|agent-|admin-|'
                r'browser(?:-(?:auth|controller|download-cap|engine|rollback|tls-uid))?$|'
                r'as-owner$|disk-hygiene$|fetch$|git-bundle$|hold$|installer-claude$|npm-tools$|'
                r'pod$|preview-(?:local-expire)?$|project-audit$|release-$|root-hygiene$|'
                r'sandbox-probe$|telegram(?:-relay)?$|tools$|viewer-cert:?$|monitor$|comms$)|'
                r'(?:--slice=|--unit=|StateDirectory=|0::/(?:system|om)\.slice/|dev/failed-unit:|service:)om-|'
                r'/(?:om-agent-|om-hermes-observe-|\(om-(?:gov|hermes))|'
                r'\\0\[0-9a-f\]\+/unit/\(om-gov|\^\(\?:0::\)\?/(?:system|om)\\\.slice/om-|\(\?:om-hermes-observe-)'
            )),
            ('account', 'OS Linux service user or group name', re.compile(
                r'^(?:om-(?:hermes|telegram|admin|browser|browser-auth|phone|phone-client)$|'
                r'User=om-x-|user\.email=om-(?:browser|hermes|password-manager)@)'
            )),
            ('program_module_env', 'CLI program, Python module, or OM_* environment variable', re.compile(
                r'^(?:omctl$|om_[a-z0-9_]+(?:\.py|:[a-z0-9_]+)?$|test_om_[a-z0-9_]+$|'
                r'OM_[A-Z0-9_]+=?[A-Za-z0-9_]*$|'
                r'Environment=OM_|SetCredential=probe:OM-PROBE|OM-(?:PROBE|TOOL)-|'
                r'om-(?:admin|monitor|comms|browser-controller|browser-native|browser-engine|browser-launch|'
                r'coordinator-launch|assist-state|hermes-guard|hermes-guarded|hermes-effective|'
                r'telegram-relay|admission|standing-admission|viewer-cert|owner-exec-complete|observe|'
                r'browser-mcp|browser-tls|hermes-mcp|hermes-probe|hermes-boundary|hermes-build|'
                r'agent-question-hook|director-card-hook|lead-mail-hook|firewall-check|owner-pts|'
                r'pod-verifier|preview-exec|sandbox-probe|secrets-broker|digest|push|phone)(?:$|[\s:/.-])|'
                r'refs/heads/om-push$|\(\?:INFISICAL\|CE_SECRETS\|OM_SECRETS\|VAULT\)_$|'
                r'om_histfile|om_other_histfile|om-govx-probe-)'
            )),
            ('ephemeral_ui_temp', 'ephemeral HTTP header, HTML attr, or temp-staging prefix', re.compile(
                r'^(?:x-om-[a-z0-9-]+$|data-om-|notifications/om_browser/identity$|'
                r'\.(?:om-(?:new|tmp|old-|stage-|replace-|retire-|update-|sudoers-check|delivery-pressure-)|'
                r'(?:agy|launch-agy|user\.env)\.om-new$|gateway_state\.om-retire-$)|'
                r'\x00om-analyst-launch-$|hook\.om-privacy\.$|not-om-profile$|om-pm-proposal$|'
                r'om-browser-dl$|om-(?:delivery|relay|callback|command)$|:dev:/om-fixtures/|'
                r'localhost/om-phone:$|om-phone-\[0-9a-f\]\{32\}$|om-extension-present$|'
                r'om_extension_present$|om_resume$|/om_resume$)'
            )),
        )
        om_token = re.compile(r'(?<![A-Za-z0-9-])(?:om|OM)[-_][A-Za-z0-9_.:/-]+')
        violations = []
        for rel in sorted(git(ROOT, 'ls-files', 'kit/lib/').stdout.splitlines()):
            if not rel.endswith('.py'):
                continue
            src = (ROOT / rel).read_text(encoding='utf-8')
            tree = ast.parse(src)
            docs = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    if (node.body and isinstance(node.body[0], ast.Expr)
                            and isinstance(node.body[0].value, ast.Constant)
                            and isinstance(node.body[0].value.value, str)):
                        docs.add(id(node.body[0].value))
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Constant) and isinstance(node.value, str)) or id(node) in docs:
                    continue
                s = node.value
                if not om_token.search(s) and 'on-hold:owner' not in s:
                    continue
                if FORBIDDEN_STORED.search(s):
                    # Allow explicit '.om-systems' ONLY alongside '.ce-systems' in om_project_contract.py,
                    # and 'om-digest.py' ONLY alongside 'ce-om-digest.py' in om_hermes_broker/state.
                    if rel == 'kit/lib/om_project_contract.py' and s == '.om-systems':
                        continue
                    if rel in ('kit/lib/om_hermes_broker.py', 'kit/lib/om_hermes_state.py') and s in ('om-digest.py', 'scripts/om-digest.py'):
                        continue
                    if rel == 'kit/lib/om_browser_preserve.py' and s == 'om-browser':
                        continue
                    violations.append(f'{rel}:{node.lineno}: forbidden stored constant {s!r}')
                    continue
                if any(rx.search(s) for _, _, rx in ALLOWED_CLASSES):
                    continue
                if ' ' in s or '\n' in s:
                    continue  # Human prose / multi-word messages (already screened by FORBIDDEN_STORED above).
                violations.append(f'{rel}:{node.lineno}: unclassified constant {s!r}')
        # Also screen non-Python kit templates, static JS, prepare-home.sh, and Windows scripts for forbidden stored tokens.
        for rel in sorted(git(ROOT, 'ls-files', 'kit/templates/', 'kit/browser/ui/static/',
                              'kit/00-prepare-home.sh', 'machines/windows/').stdout.splitlines()):
            raw = (ROOT / rel).read_text(encoding='utf-8', errors='ignore')
            m_hit = FORBIDDEN_STORED.search(raw)
            if m_hit:
                violations.append(f'{rel}: forbidden stored constant {m_hit.group(0)!r}')
        self.assertEqual(violations, [], 'Unclassified or stored om-* constants found:\n' + '\n'.join(violations[:25]))

    def test_stored_values_old_data_to_new_code_and_new_code_to_old_format(self):
        import json
        import om_admin
        import om_admin_capabilities
        import om_admin_callers
        import om_admin_fam_github
        import om_browser_ctl
        import om_browser_preserve
        import om_coordinator_launch
        import om_decisions
        import om_hermes_state
        import om_hermes_update
        import om_machine_update
        import om_orca_maintenance
        import om_owner_requests
        import om_password_manager as pm
        import om_pm_preserve
        import om_pm_store as pms
        import om_project_contract
        import om_quota_handoff
        import om_work.status as work_status

        # 1) Password Manager: old store.json format & ce-enc:b64: values read & written compatibly for both directions.
        self.assertEqual(pms.FORMAT, 'ce-password-manager-store')
        self.assertEqual(pm.ENCODED, 'ce-enc:')
        self.assertEqual(pm.B64, 'ce-enc:b64:')
        for edge_val in (' leading', 'trailing ', '${REF}', 'ce-enc:literal'):
            enc = pm.encode(edge_val)
            self.assertTrue(enc.startswith('ce-enc:b64:'), f'expected ce-enc:b64: for {edge_val!r}, got {enc!r}')
            self.assertEqual(pm.decode(enc), edge_val)

        # 2) Hermes cron schedule with old .ce-jobs-reviewed marker stays untouched (not archived/emptied).
        self.assertEqual(om_hermes_state.JOBS_REVIEWED, 'cron/.ce-jobs-reviewed')
        hh = self.root / 'hermes_cron'
        (hh / 'cron').mkdir(parents=True)
        jobs_payload = json.dumps({'jobs': [{'id': 'daily', 'name': 'Daily digest 09:00'}]}) + '\n'
        (hh / 'cron/jobs.json').write_text(jobs_payload)
        (hh / 'cron/.ce-jobs-reviewed').write_text('reviewed\n')
        self.assertIsNone(om_hermes_state.retire_historical_jobs(hh))
        self.assertEqual((hh / 'cron/jobs.json').read_text(), jobs_payload)

        # 3) PM & Browser backup lanes, kinds, ce_version manifest key, and Windows restore script.
        self.assertEqual(pms.BACKUP_BRANCH, 'ce-password-manager')
        self.assertEqual(om_pm_preserve.BRANCH, 'ce-password-manager')
        self.assertEqual(om_pm_preserve.KIND, 'ce-password-manager-backup')
        self.assertEqual(om_pm_preserve.RECORD_KIND, 'ce-password-manager-backup-record')
        self.assertEqual(om_browser_preserve.BRANCH, 'ce-browser')
        self.assertEqual(om_browser_preserve.KIND, 'ce-browser-backup')
        pm_pres_src = (ROOT / 'kit/lib/om_pm_preserve.py').read_text(encoding='utf-8')
        br_pres_src = (ROOT / 'kit/lib/om_browser_preserve.py').read_text(encoding='utf-8')
        self.assertIn("'ce_version':", pm_pres_src)
        self.assertIn("'ce_version':", br_pres_src)
        ps1 = (ROOT / 'machines/windows/Export-BrowserRestore.ps1').read_text(encoding='utf-8')
        self.assertIn("$Branch='ce-browser'", ps1)
        self.assertIn("$Branch='ce-password-manager'", ps1)

        # 4) Holds (Pod drain & AGY quota) and GitHub operation marker.
        self.assertEqual(om_quota_handoff.AGY_HOLD_OWNER, 'ce-quota')
        self.assertTrue(om_quota_handoff._reset_overlay_source_id('agy', 100, 200).startswith('ce-quota-reset:'))
        self.assertEqual(om_orca_maintenance.POD_DRAIN_OWNER, 'ce-dev-drained')
        self.assertEqual(om_orca_maintenance.POD_MAINT_OWNER, 'ce-dev-drain')
        self.assertEqual(om_admin_fam_github.marker('op-123'), '<!-- ce-op:op-123 -->')
        caps_src = (ROOT / 'kit/lib/om_admin_capabilities.py').read_text(encoding='utf-8')
        self.assertIn(r'<!--\s*ce-op:', caps_src)

        # 5) Remaining stored keys, paths under ~/.npm-global, markers, and xattrs.
        self.assertEqual(om_coordinator_launch.COORDINATOR_AGY_AGENT_PREFIX, 'ce-coordinator-')
        coord_src = (ROOT / 'kit/lib/om_coordinator_launch.py').read_text(encoding='utf-8')
        self.assertIn('ce-analyst-objective:', coord_src)
        self.assertIsNotNone(om_decisions.RECOVER_RUN.fullmatch('ce-recover:rec-' + 'a' * 24))
        self.assertIn("'ce-recover:'", (ROOT / 'kit/lib/om_admin.py').read_text(encoding='utf-8'))
        self.assertIn("'ce-derived'", (ROOT / 'kit/lib/om_owner_requests.py').read_text(encoding='utf-8'))
        self.assertIn("'ce-derived'", (ROOT / 'kit/lib/om_work/status.py').read_text(encoding='utf-8'))
        self.assertIn('"ce-replace-"', (ROOT / 'kit/lib/om_admin_callers.py').read_text(encoding='utf-8'))
        self.assertEqual(om_machine_update.NPM_TREES.name, 'ce-tools')
        self.assertEqual(om_machine_update.ENGINE_TREES.name, 'ce-browser-engine')
        self.assertIn('.npm-global/ce-browser-engine/', str(om_browser_ctl.Config().engine_modules))
        self.assertIn("'.ce-complete'", (ROOT / 'kit/lib/om_machine_update.py').read_text(encoding='utf-8'))
        self.assertIn("'.ce-patches.json'", (ROOT / 'kit/lib/om_hermes_update.py').read_text(encoding='utf-8'))
        self.assertIn("'ce_patch'", (ROOT / 'kit/lib/om_hermes_update.py').read_text(encoding='utf-8'))
        admin_src = (ROOT / 'kit/lib/om_admin.py').read_text(encoding='utf-8')
        for k in ('ce_phase', 'ce_wait_s', 'ce_request_message_id', 'ce_context_steer_ids'):
            self.assertIn(f"'{k}'", admin_src)
        self.assertEqual(om_browser_ctl.Config().uploads.name, '.ce-uploads')
        self.assertEqual(om_browser_ctl.Config().extension_copies.name, '.ce-extensions')
        self.assertIn("startswith('user.ce_')", (ROOT / 'kit/lib/om_browser_ctl/files.py').read_text(encoding='utf-8'))
        self.assertIn('.ce-systems', om_project_contract.FORBIDDEN_ROOTS)

        # 6) New Critical/High stored-or-sent values and accept-both rules from mechanical audit.
        import om_browser_ui.web as browser_web
        import om_hermes_broker
        import om_hermes_preserve
        import om_secrets
        import om_start_ready
        import om_telegram_relay
        import om_vault_api
        self.assertEqual(om_start_ready.HOLD_LABEL, 'on-hold:j3w1')
        self.assertIn("'ce_explanation'", (ROOT / 'kit/lib/om_telegram_relay.py').read_text(encoding='utf-8'))
        self.assertIn('auto_load: [ce-operator, ce-operator-notes]',
                      (ROOT / 'kit/templates/hermes-managed.yaml').read_text(encoding='utf-8'))
        self.assertEqual(browser_web.COOKIE, '__Host-ce-browser')
        self.assertIn("'CE-Workstation-SSH'",
                      (ROOT / 'machines/windows/Enable-WorkstationSSHServer.ps1').read_text(encoding='utf-8'))
        self.assertIn('ce-hermes-restore-export',
                      (ROOT / 'machines/windows/Export-HermesRestore.ps1').read_text(encoding='utf-8'))
        self.assertEqual(om_hermes_preserve.EXPORT_KIND, 'ce-hermes-restore-export')
        # #9 Accept both old and new digest job names & script names.
        self.assertIn('OS OM 09:00', om_hermes_broker.OM_DIGEST_NAMES)
        self.assertIn('Daily digest 09:00', om_hermes_broker.OM_DIGEST_NAMES)
        self.assertIn('ce-om-digest.py', om_hermes_broker.OM_DIGEST_SCRIPTS)
        self.assertIn('om-digest.py', om_hermes_broker.OM_DIGEST_SCRIPTS)
        # #12 Forbidden env/key regex blocks BOTH CE_SECRETS_ and OM_SECRETS_.
        for forbidden in ('CE_SECRETS_TOKEN', 'OM_SECRETS_TOKEN'):
            self.assertIsNotNone(om_secrets.FORBIDDEN_ENV.search(forbidden))
            self.assertIsNotNone(om_vault_api.RESERVED_KEY.search(forbidden))
        self.assertIn('OS Watch: your wake · ', (ROOT / 'kit/lib/om_work/status.py').read_text(encoding='utf-8'))
        self.assertIn('CE_ORCA_MOBILE_PAIRING', (ROOT / 'kit/bin/orca-serve-start').read_text(encoding='utf-8'))
        self.assertEqual(om_telegram_relay.COMMANDS, ('os_stop', 'os_status', 'os_needs_you', 'os_work', 'os_recover'))
        self.assertIn('ce-cert-window.json', (ROOT / 'kit/lib/om_browser_launch.py').read_text(encoding='utf-8'))
        self.assertIn('ce_workboard_last_looked',
                      (ROOT / 'kit/browser/ui/static/om-dashboard.js').read_text(encoding='utf-8'))

    def test_preflight_stored_format_check_prints_names_only_and_refuses_unknown_missing_or_unreadable(self):
        import io
        import json
        m = self.move
        sub = self.root / 'fmt_check'
        home = sub / 'home/demo'
        var = sub / 'var/lib/ce-dev'
        pm_dir = sub / 'var/lib/ce-secrets-broker/pm'
        tg_dir = sub / 'var/lib/ce-telegram'
        hermes_home = sub / 'home/ce-hermes'
        # a6.13: init Store first (private 0700 admin root) and create a real recovery card under admin/owner-requests.
        import om_admin_store as ast
        import om_decisions as dec
        import om_owner_requests as reqs
        store = ast.Store(var / 'admin', sub / 'anchor/instance')
        store.init()
        for d in (var / 'admin/orca-resume', var / 'password-manager',
                  var / 'browser', pm_dir, tg_dir, hermes_home / '.hermes/cron',
                  home / '.cache/ce-dev/claude-status/.start-ready/os'):
            d.mkdir(parents=True, exist_ok=True)
        rec_effect = dec.confirm_row('dev.reboot', {})[1]
        rec_id = 'rec-' + 'a' * 24
        rec_decision = {
            'type': 'confirm', 'capability': 'dev.reboot', 'args': {},
            'effect': rec_effect, 'reason': 'Recovery card test',
            'proposer': {'role': dec.RECOVER_PROPOSER, 'project': 'os', 'run': 'ce-recover:' + rec_id,
                         'terminal': 'telegram-relay', 'worktree': 'none'},
            'binding': None, 'plan_digest': 'sha256:' + 'a' * 64,
        }
        dec.validate(rec_decision)
        created_req = reqs.Requests(store, clock=lambda: 1790000000).create(
            thread={'project': 'os', 'route': 'admin', 'task': 'Recovery'},
            source={'kind': 'relay', 'recover_card': rec_id, 'update_id': 1, 'message_id': 1},
            kind='decision', decision=rec_decision,
            reference='confirm:recover:reboot', revision=rec_id + ':1',
            question='confirm', options=['Approve', 'Decline'],
            expires_in_s=dec.CONFIRM_TAP_SECONDS, epoch=1,
        )
        req_file = store.root / 'owner-requests' / (created_req['id'] + '.json')
        secret_val = 'SUPER_SECRET_PASSWORD_VALUE_DO_NOT_PRINT'
        (pm_dir / 'store.json').write_text(json.dumps({
            'format': 'ce-password-manager-store', 'secret': secret_val,
        }) + '\n')
        (pm_dir / 'backup.json').write_text(json.dumps({'branch': 'ce-password-manager'}) + '\n')
        (var / 'password-manager/preservation.jsonl').write_text(
            json.dumps({'kind': 'commit', 'branch': 'ce-password-manager'}) + '\n'
            + json.dumps({'kind': 'backup', 'branch': 'ce-password-manager'}) + '\n'
            + json.dumps({'kind': 'import', 'result': 'verified'}) + '\n'
            + json.dumps({'kind': 'restore', 'result': 'restored'}) + '\n'
        )
        (var / 'browser/preservation.jsonl').write_text(
            json.dumps({'kind': 'backup', 'branch': 'ce-browser'}) + '\n'
            + json.dumps({'kind': 'headroom_notice', 'repo': 'j3w1/state', 'cap': 100, 'fits': 1}) + '\n'
            + json.dumps({'kind': 'import', 'result': 'imported'}) + '\n'
            + json.dumps({'kind': 'restore', 'result': 'restored'}) + '\n'
        )
        (hermes_home / '.hermes/cron/jobs.json').write_text('{"jobs":[]}\n')
        (hermes_home / '.hermes/cron/.ce-jobs-reviewed').write_text('ok\n')
        (var / 'admin/orca-resume/win-abcdef012345.json').write_text(
            json.dumps({'schema': 'ce-orca-resume/v1'}) + '\n'
        )
        (home / '.cache/ce-dev/claude-status/.start-ready/os/issue-1.json').write_text(
            json.dumps({'schema': 'ce-start-ready-record/v1'}) + '\n'
        )
        roots = dict(var=var, pm_dir=pm_dir, tg_dir=tg_dir, hermes_home=hermes_home)
        # 1) Valid stores pass and print names only (never secret values).
        buf = io.StringIO()
        with patch('sys.stdout', buf):
            errors = m.check_stored_formats(str(home), **roots)
        self.assertEqual(errors, [])
        out = buf.getvalue()
        self.assertIn('ce-password-manager-store', out)
        self.assertIn('preservation.jsonl:branch=ce-password-manager', out)
        self.assertIn('preservation.jsonl:branch=ce-browser', out)
        self.assertIn('preservation.jsonl:kind=headroom_notice', out)
        self.assertIn('proposer.run=ce-recover', out)
        self.assertNotIn(secret_val, out)
        # a6.13 negative: invalid recover proposer prefix under owner-requests/decision.proposer.run refuses.
        orig_req = req_file.read_text()
        bad_req = json.loads(orig_req)
        bad_req['decision']['proposer']['run'] = 'om-recover:badprefix'
        req_file.write_text(json.dumps(bad_req) + '\n')
        errs = m.check_stored_formats(str(home), **roots)
        self.assertTrue(any('Unknown recover proposer prefix' in e and req_file.name in e for e in errs), errs)
        req_file.write_text(orig_req)
        # 1b) Unknown kind or unknown branch in preservation.jsonl refuses naming the file.
        orig_br = (var / 'browser/preservation.jsonl').read_text()
        (var / 'browser/preservation.jsonl').write_text(json.dumps({'kind': 'unknown-op', 'branch': 'ce-browser'}) + '\n')
        errs = m.check_stored_formats(str(home), **roots)
        self.assertTrue(any('preservation.jsonl' in e and 'unknown-op' in e for e in errs), errs)
        (var / 'browser/preservation.jsonl').write_text(json.dumps({'kind': 'backup', 'branch': 'om-browser'}) + '\n')
        errs = m.check_stored_formats(str(home), **roots)
        self.assertTrue(any('preservation.jsonl' in e and 'om-browser' in e for e in errs), errs)
        (var / 'browser/preservation.jsonl').write_text(orig_br)
        # 2) Unknown format name refuses naming the exact file and is NOT printed as verified.
        (pm_dir / 'store.json').write_text(json.dumps({'format': 'unknown-store-v9'}) + '\n')
        bad_buf = io.StringIO()
        with patch('sys.stdout', bad_buf):
            errs = m.check_stored_formats(str(home), **roots)
        self.assertTrue(any('store.json' in e and 'unknown-store-v9' in e for e in errs), errs)
        self.assertNotIn('unknown-store-v9', bad_buf.getvalue())
        # 3) Missing format key refuses naming the exact file.
        (pm_dir / 'store.json').write_text(json.dumps({'schema': 1}) + '\n')
        errs = m.check_stored_formats(str(home), **roots)
        self.assertTrue(any('store.json' in e for e in errs), errs)
        # 4) Unreadable / corrupt JSON refuses naming the exact file.
        (pm_dir / 'store.json').write_text('{not-json\n')
        errs = m.check_stored_formats(str(home), **roots)
        self.assertTrue(any('store.json' in e for e in errs), errs)

    def test_point2_a_pod_config_verifier_single_string_rewrite_mode_0600_and_back(self):
        import json
        import os
        ma = self.move.move_agents
        uid = os.getuid()
        home = self.root / 'pod_home'
        s_file = home / '.local/state/claude/settings.json'
        s_file.parent.mkdir(parents=True, exist_ok=True)
        s_file.write_text(json.dumps({
            'env': {'CLAUDE_CODE_TMPDIR': str(home / '.cache/ce-dev/claude')},
            'hooks': {'PreToolUse': list(ma.old_hooks()[:2])},
        }) + '\n')
        s_file.chmod(0o600)
        pod_cfg = home / '.config/pod/config.yaml'
        pod_cfg.parent.mkdir(parents=True, exist_ok=True)
        orig = (
            b'# Pod config comment\n'
            b'authorization_verifier:\n'
            b'- /usr/local/lib/ce-dev/bin/ce-pod-verifier\n'
            b'decision_policy:\n'
            b'  mode: strict\n'
        )
        pod_cfg.write_bytes(orig)
        pod_cfg.chmod(0o600)
        st = {'home': str(home), 'uid': uid}
        ma.main(st, 'plan')
        ma.main(st, 'forward')
        expected_fwd = orig.replace(
            b'/usr/local/lib/ce-dev/bin/ce-pod-verifier',
            b'/usr/local/lib/om/bin/om-pod-verifier',
        )
        self.assertEqual(pod_cfg.read_bytes(), expected_fwd)
        self.assertEqual(os.stat(pod_cfg).st_mode & 0o777, 0o600)
        ma.main(st, 'back')
        self.assertEqual(pod_cfg.read_bytes(), orig)
        self.assertEqual(os.stat(pod_cfg).st_mode & 0o777, 0o600)
        # Missing verifier string refuses.
        pod_cfg.write_bytes(b'authorization_verifier:\n- /usr/bin/other\n')
        pod_cfg.chmod(0o600)
        with self.assertRaisesRegex(ValueError, r'pod/config\.yaml'):
            ma.main({'home': str(home), 'uid': uid}, 'plan')
        # Duplicate verifier string refuses.
        pod_cfg.write_bytes(
            b'authorization_verifier:\n'
            b'- /usr/local/lib/ce-dev/bin/ce-pod-verifier\n'
            b'- /usr/local/lib/ce-dev/bin/ce-pod-verifier\n'
        )
        pod_cfg.chmod(0o600)
        with self.assertRaisesRegex(ValueError, r'pod/config\.yaml'):
            ma.main({'home': str(home), 'uid': uid}, 'plan')

    def test_point2_b_neon_wrappers_and_codex_runtime_home_config_rewrite_and_back(self):
        import json
        import os
        import pathlib
        import om_auth
        ma = self.move.move_agents
        uid = os.getuid()
        home = self.root / 'neon_home'
        s_file = home / '.local/state/claude/settings.json'
        s_file.parent.mkdir(parents=True, exist_ok=True)
        s_file.write_text(json.dumps({
            'env': {'CLAUDE_CODE_TMPDIR': str(home / '.cache/ce-dev/claude')},
            'hooks': {'PreToolUse': list(ma.old_hooks()[:2])},
            'permissions': {'allow': ['Read']},
        }) + '\n')
        s_file.chmod(0o600)
        pod_cfg = home / '.config/pod/config.yaml'
        pod_cfg.parent.mkdir(parents=True, exist_ok=True)
        pod_cfg.write_bytes(b'authorization_verifier:\n- /usr/local/lib/ce-dev/bin/ce-pod-verifier\n')
        pod_cfg.chmod(0o600)
        codex_rt = home / '.config/orca/codex-runtime-home/home/config.toml'
        codex_rt.parent.mkdir(parents=True, exist_ok=True)
        codex_rt_orig = (
            b'[mcp_servers.ce-browser]\n'
            b'command = "/usr/bin/python3"\n'
            b'args = ["-I", "/usr/local/lib/ce-dev/bin/ce-browser-mcp"]\n'
        )
        codex_rt.write_bytes(codex_rt_orig)
        codex_rt.chmod(0o600)
        neon_dir = home / '.local/bin'
        neon_dir.mkdir(parents=True, exist_ok=True)
        orig_wrappers = {}
        for name, scope in (('neon', 'account'), ('neon-account', 'account'), ('neon-org', 'org')):
            body = (
                "#!/usr/bin/env python3\n"
                "# Managed by ce-devbox. API key is loaded for this process only.\n"
                "import sys\n"
                "sys.path.insert(0,'/usr/local/lib/ce-devbox/lib')\n"
                "from ce_auth import neon_exec\n"
                f"try: neon_exec({scope!r},sys.argv[1:])\n"
                "except Exception as e: print('ERROR: '+str(e),file=sys.stderr);sys.exit(2)\n"
            ).encode()
            p = neon_dir / name
            p.write_bytes(body)
            p.chmod(0o700)
            orig_wrappers[name] = body
        st = {'home': str(home), 'uid': uid}
        ma.main(st, 'plan')
        ma.main(st, 'forward')
        self.assertIn(b'/usr/local/lib/om/bin/om-browser-mcp', codex_rt.read_bytes())
        self.assertIn(b'[mcp_servers.om-browser]', codex_rt.read_bytes())
        self.assertNotIn(b'/usr/local/lib/ce-dev/', codex_rt.read_bytes())
        self.assertEqual(json.loads(s_file.read_text())['permissions']['allow'], ['Read'])
        for name in orig_wrappers:
            p = neon_dir / name
            text = p.read_text()
            self.assertIn('/usr/local/lib/om/lib', text)
            self.assertIn('from om_auth import neon_exec', text)
            self.assertIn('# Managed by omctl', text)
            self.assertEqual(os.stat(p).st_mode & 0o777, 0o700)
        ma.main(st, 'back')
        self.assertEqual(codex_rt.read_bytes(), codex_rt_orig)
        self.assertEqual(json.loads(s_file.read_text())['permissions']['allow'], ['Read'])
        for name, body in orig_wrappers.items():
            p = neon_dir / name
            self.assertEqual(p.read_bytes(), body)
            self.assertEqual(os.stat(p).st_mode & 0o777, 0o700)
        # om_auth.install_wrappers() also accepts old '# Managed by ce-devbox' launchers.
        with patch.object(om_auth, 'HOME', home), patch.object(om_auth, 'INSTALLED', pathlib.Path('/usr/local/lib/om')):
            om_auth.install_wrappers()
        self.assertIn('from om_auth import neon_exec', (neon_dir / 'neon').read_text())

    def test_point2_c_preflight_settings_scan_prints_names_only_and_refuses_unknown_file(self):
        import io
        m = self.move
        sub = self.root / 'settings_scan'
        home = sub / 'home/demo'
        etc = sub / 'etc'
        for d in (home / '.config/pod', home / '.local/bin', home / '.config/orca',
                  home / '.local/state/claude', etc / 'profile.d'):
            d.mkdir(parents=True)
        secret_tok = 'SETTINGS_SCAN_SECRET_TOKEN_NEVER_PRINT'
        (home / '.config/pod/config.yaml').write_text(
            f'token: {secret_tok}\nauthorization_verifier:\n- /usr/local/lib/ce-dev/bin/ce-pod-verifier\n'
        )
        (home / '.local/bin/neon').write_text("sys.path.insert(0,'/usr/local/lib/ce-devbox/lib')\n")
        (home / '.local/state/claude/settings.json.bak').write_text('{"hook":"/usr/local/lib/ce-dev/bin/x"}\n')
        (home / '.config/orca/orca-claude-usage.json').write_text('{"p":"/usr/local/lib/ce-dev"}\n')
        (etc / 'passwd').write_text('ce-hermes:x:999:999::/home/ce-hermes:/usr/sbin/nologin\n')
        (etc / 'profile.d/ce-dev.sh').write_text('export PATH=/usr/local/lib/ce-dev/bin:$PATH\n')
        buf = io.StringIO()
        with patch('sys.stdout', buf):
            errors = m.check_settings_paths(str(home), etc=etc)
        self.assertEqual(errors, [])
        out = buf.getvalue()
        self.assertIn('config.yaml', out)
        self.assertNotIn(secret_tok, out)
        # Invented unknown settings file referencing an old path stops the move, printing filename only.
        unknown = home / '.config/invented-app/settings.toml'
        unknown.parent.mkdir(parents=True)
        unknown.write_text(f'secret = "{secret_tok}"\nhelper = "/usr/local/lib/ce-dev/bin/ce-pod-verifier"\n')
        buf2 = io.StringIO()
        with patch('sys.stdout', buf2):
            errs = m.check_settings_paths(str(home), etc=etc)
        self.assertTrue(any('invented-app/settings.toml' in e for e in errs), errs)
        self.assertNotIn(secret_tok, buf2.getvalue())
        self.assertNotIn(secret_tok, '\n'.join(errs))

    def test_before_tar_free_space_hermes_count_checksum_and_restart_on_failure(self):
        import io
        import os
        import sqlite3
        import tarfile
        m = self.move
        sub = self.root / 'before_tar_check'
        home = sub / 'home/demo'
        hermes = sub / 'home/ce-hermes'
        (hermes / '.hermes').mkdir(parents=True)
        home.mkdir(parents=True)
        # Create a real SQLite DB in WAL mode with rows written ONLY to the -wal file.
        db_path = hermes / '.hermes/state.db'
        conn = sqlite3.connect(db_path)
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA wal_autocheckpoint=0')
        conn.execute('CREATE TABLE notes(k TEXT, v TEXT)')
        conn.commit()
        conn.execute("INSERT INTO notes VALUES ('wal_only', 'from_wal_file')")
        conn.commit()
        wal_path = hermes / '.hermes/state.db-wal'
        self.assertTrue(wal_path.is_file() and wal_path.stat().st_size > 0)
        # Keep the -wal uncheckpointed by copying the raw pair and closing connection after check, or close without checkpoint via raw copy:
        wal_bytes = wal_path.read_bytes()
        db_bytes = db_path.read_bytes()
        conn.close()
        db_path.write_bytes(db_bytes)
        wal_path.write_bytes(wal_bytes)
        # 1) check_backup_space measures real live size and refuses when free space is too low.
        fake_low = type('SV', (), {'f_bavail': 10, 'f_frsize': 4096})()
        with patch.object(m.os, 'statvfs', return_value=fake_low), patch('sys.stdout', io.StringIO()):
            errs = m.check_backup_space(str(home), base=sub / 'os-move', roots=[str(hermes)])
        self.assertTrue(any('Insufficient free space' in e for e in errs), errs)
        fake_high = type('SV', (), {'f_bavail': 10**8, 'f_frsize': 4096})()
        with patch.object(m.os, 'statvfs', return_value=fake_high), patch('sys.stdout', io.StringIO()):
            self.assertEqual(m.check_backup_space(str(home), base=sub / 'os-move', roots=[str(hermes)]), [])
        # 2) verify_hermes_backup passes when count + SHA-256 match (including -wal), and fails on missing or altered file.
        good_tar = sub / 'before.tar'
        with tarfile.open(good_tar, 'w') as tf:
            tf.add(hermes, arcname=str(hermes).lstrip('/'))
        res = m.verify_hermes_backup(good_tar, hermes_home=hermes)
        self.assertEqual(res['files'], 2)
        # Restore from tar into a fresh directory and verify WAL-only row reads back!
        restored = sub / 'restored'
        restored.mkdir()
        with tarfile.open(good_tar, 'r') as tf:
            tf.extractall(restored, filter='data')
        rc = sqlite3.connect(restored / str(db_path).lstrip('/'))
        self.assertEqual(rc.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        self.assertEqual(rc.execute("SELECT v FROM notes WHERE k='wal_only'").fetchall(), [('from_wal_file',)])
        rc.close()
        # Missing file in tar fails.
        (hermes / '.hermes/extra.txt').write_text('not in tar\n')
        with self.assertRaisesRegex(ValueError, r'read-back mismatch'):
            m.verify_hermes_backup(good_tar, hermes_home=hermes)
        (hermes / '.hermes/extra.txt').unlink()
        # Changed bytes on disk fails.
        wal_path.write_bytes(wal_bytes + b'X')
        with self.assertRaisesRegex(ValueError, r'read-back mismatch'):
            m.verify_hermes_backup(good_tar, hermes_home=hermes)
        # 3) Rule A3: forward() runs ordinary back(state) automatically when backup() fails after quiesce().
        import json
        calls = []
        state = dict(
            commit='a' * 40, home=str(home), owner='demo',
            done=['access', 'login'], attempted=['access', 'login'],
            original_login=[os.getpid(), (pathlib.Path('/proc') / str(os.getpid()) / 'stat').read_text().rsplit(')', 1)[1].split()[19]],
            enabled=['ce-hermes.service'], active=['ce-hermes.service'],
            moves=[], accounts=[], branches=[], edits=[], access=[], units=[], targets=[],
        )
        m.JOURNAL.write_text(json.dumps(state))
        with patch.object(m, 'quiesce', side_effect=lambda st: calls.append('stop')), \
                patch.object(m, 'check_open_ops', return_value=[]), \
                patch.object(m, 'backup', side_effect=ValueError('Hermes backup read-back mismatch')), \
                patch.object(m, 'back_preflight'), \
                patch.object(m, 'read_sshd_backup', return_value=None), \
                patch.object(m, 'check_access'), \
                patch.object(m, 'run', return_value=''), \
                patch.object(m, 'control', side_effect=lambda act, units: calls.append((act, list(units)))):
            with self.assertRaisesRegex(ValueError, r'read-back mismatch'):
                m.forward(state, {'commit': 'a' * 40})
        self.assertIn(('enable', ['ce-hermes.service']), calls)
        self.assertIn(('start', ['ce-hermes.service']), calls)
        self.assertFalse(m.JOURNAL.exists())
        self.assertTrue(list(self.root.glob('returned-*.json')))

    def test_settings_allow_file_unreadable_settings_and_partial_backup_restart(self):
        import io
        import os
        m = self.move
        sub = self.root / 'settings_local_allow'
        home = sub / 'home/demo'
        etc = sub / 'etc'
        base = sub / 'os-move'
        etc.mkdir(parents=True)
        base.mkdir(parents=True)
        custom = home / '.config/local-host-app/custom.json'
        custom.parent.mkdir(parents=True)
        secret_tok = 'LOCAL_ALLOW_SECRET_NEVER_PRINT'
        custom.write_text(f'{{"secret": "{secret_tok}", "helper": "/usr/local/lib/ce-dev/bin/ce-pod-verifier"}}\n')
        # 1a) Missing settings-allow.txt -> custom file is refused.
        errs = m.check_settings_paths(str(home), etc=etc, base=base)
        self.assertTrue(any('local-host-app/custom.json' in e for e in errs), errs)
        # 1b) Pre-existing base folder with root:root 0600 settings-allow.txt (line + final newline)
        # before tree/source.json are unpacked -> custom file allowed and printed when used (no secret).
        allow_file = base / 'settings-allow.txt'
        allow_file.write_text('# host-local exception\n.config/local-host-app/custom.json\n')
        allow_file.chmod(0o600)
        # Unpack tree and source.json into the already-existing base folder afterward.
        (base / 'tree').mkdir()
        (base / 'source.json').write_text('{"state": "verified", "manifest_digest": "abc"}\n')
        real_lstat = pathlib.Path.lstat
        def fake_root_lstat(p, *, mode=0o100600, uid=0, gid=0):
            if p == allow_file:
                st = real_lstat(p)
                return os.stat_result((mode, st.st_ino, st.st_dev, 1, uid, gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))
            return real_lstat(p)
        buf = io.StringIO()
        with patch.object(pathlib.Path, 'lstat', side_effect=fake_root_lstat, autospec=True), \
                patch('sys.stdout', buf):
            errs = m.check_settings_paths(str(home), etc=etc, base=base)
        self.assertEqual(errs, [])
        self.assertIn('.config/local-host-app/custom.json', buf.getvalue())
        self.assertNotIn(secret_tok, buf.getvalue())
        # 1c) Wrong mode (0644) or wrong owner (uid=1000) -> refused.
        for label, kw in (('bad_mode', dict(mode=0o100644)), ('bad_uid', dict(uid=1000))):
            with self.subTest(case=label):
                with patch.object(pathlib.Path, 'lstat', side_effect=lambda p, _kw=kw: fake_root_lstat(p, **_kw), autospec=True):
                    errs = m.check_settings_paths(str(home), etc=etc, base=base)
                self.assertTrue(any('settings-allow.txt' in e for e in errs), errs)
        # 1d) Absolute path or traversal in settings-allow.txt -> refused.
        allow_file.write_text('../outside.conf\n')
        with patch.object(pathlib.Path, 'lstat', side_effect=fake_root_lstat, autospec=True):
            errs = m.check_settings_paths(str(home), etc=etc, base=base)
        self.assertTrue(any('settings-allow.txt' in e for e in errs), errs)
        allow_file.unlink()
        # 2) Unreadable settings file (PermissionError) refuses naming the file; FileNotFoundError passes over.
        custom.unlink()
        unreadable = home / '.config/blocked-app/config.toml'
        unreadable.parent.mkdir(parents=True)
        unreadable.write_text('placeholder = 1\n')
        real_read_bytes = pathlib.Path.read_bytes
        def fake_perm_error(p):
            if p == unreadable:
                raise PermissionError(13, 'Permission denied', str(p))
            return real_read_bytes(p)
        with patch.object(pathlib.Path, 'read_bytes', side_effect=fake_perm_error, autospec=True):
            errs = m.check_settings_paths(str(home), etc=etc, base=base)
        self.assertTrue(any('blocked-app/config.toml' in e for e in errs), errs)
        def fake_vanished(p):
            if p == unreadable:
                raise FileNotFoundError(2, 'No such file', str(p))
            return real_read_bytes(p)
        with patch.object(pathlib.Path, 'read_bytes', side_effect=fake_vanished, autospec=True):
            errs = m.check_settings_paths(str(home), etc=etc, base=base)
        self.assertEqual(errs, [])
        # 3) Rule A3 double-failure: when backup() fails AND automatic back(state) also fails,
        # forward() keeps original error, tells operator on stderr that --back stays possible, and leaves move.json.
        state = dict(
            commit='a' * 40, home=str(home), owner='demo',
            done=['access', 'login'], attempted=['access', 'login'],
            original_login=[os.getpid(), (pathlib.Path('/proc') / str(os.getpid()) / 'stat').read_text().rsplit(')', 1)[1].split()[19]],
            enabled=['ce-hermes.service', 'ce-monitor.service'],
            active=['ce-hermes.service', 'ce-monitor.service'],
            moves=[], accounts=[], branches=[], edits=[], access=[], units=[], targets=[],
        )
        err_buf = io.StringIO()
        with patch.object(m, 'quiesce'), \
                patch.object(m, 'check_open_ops', return_value=[]), \
                patch.object(m, 'backup', side_effect=ValueError('Hermes backup read-back mismatch')), \
                patch.object(m, 'back', side_effect=RuntimeError('unit start failed')), \
                patch('sys.stderr', err_buf):
            with self.assertRaisesRegex(ValueError, r'read-back mismatch'):
                m.forward(state, {'commit': 'a' * 40})
        self.assertIn('unit start failed', err_buf.getvalue())
        self.assertIn('--back', err_buf.getvalue())
        self.assertTrue(m.JOURNAL.exists())

    def test_move_agents_reports_error_type_and_safe_valueerror_text(self):
        import json
        import os
        ma = self.move.move_agents
        uid = os.getuid()
        home = self.root / 'agent_err_detail'
        s_file = home / '.local/state/claude/settings.json'
        s_file.parent.mkdir(parents=True, exist_ok=True)
        secret_tok = 'SECRET_AGENT_VALUE_MUST_NOT_LEAK'
        s_file.write_text(json.dumps({
            'env': {'CLAUDE_CODE_TMPDIR': str(home / '.cache/ce-dev/claude'), 'TOKEN': secret_tok},
            'hooks': {'PreToolUse': list(ma.old_hooks()[:2])},
        }) + '\n')
        s_file.chmod(0o600)
        # 1) Own ValueError includes ValueError text and never leaks any file value.
        pod_file = home / '.config/pod/config.yaml'
        pod_file.parent.mkdir(parents=True, exist_ok=True)
        pod_file.write_text(f'token: {secret_tok}\nverifier: /usr/local/lib/ce-dev/bin/ce-pod-verifier\n')
        pod_file.chmod(0o644)
        with self.assertRaises(ValueError) as ctx:
            ma.main({'home': str(home), 'uid': uid}, 'plan')
        self.assertIn('.config/pod/config.yaml', str(ctx.exception))
        self.assertIn('ValueError: pod/config.yaml mode must be 0600', str(ctx.exception))
        self.assertNotIn(secret_tok, str(ctx.exception))
        pod_file.chmod(0o600)
        # 2) Foreign TOML parser error prints error type + line number only, never leaking values.
        bad_toml = home / '.local/state/codex/config.toml'
        bad_toml.parent.mkdir(parents=True, exist_ok=True)
        bad_toml.write_text(f'ok = "{secret_tok}"\n{{ "secret": "{secret_tok}" }}\n')
        bad_toml.chmod(0o600)
        with self.assertRaises(ValueError) as ctx2:
            ma.main({'home': str(home), 'uid': uid}, 'plan')
        self.assertIn('.local/state/codex/config.toml', str(ctx2.exception))
        self.assertIn('TOMLDecodeError line 2', str(ctx2.exception))
        self.assertNotIn(secret_tok, str(ctx2.exception))
        bad_toml.unlink()
        # 3) Foreign JSON parser error prints error type + line number only, never leaking values.
        bad_json = home / '.gemini/config/mcp_config.json'
        bad_json.parent.mkdir(parents=True, exist_ok=True)
        bad_json.write_text(f'{{\n  "secret": "{secret_tok}"\n  "broken": 1\n}}\n')
        bad_json.chmod(0o600)
        with self.assertRaises(ValueError) as ctx3:
            ma.main({'home': str(home), 'uid': uid}, 'plan')
        self.assertIn('.gemini/config/mcp_config.json', str(ctx3.exception))
        self.assertIn('JSONDecodeError line 3', str(ctx3.exception))
        self.assertNotIn(secret_tok, str(ctx3.exception))

    def test_backup_failure_restarts_dependent_units_in_single_batch_and_checks_active(self):
        import io
        import os
        import re
        m = self.move
        # Dynamically read every Requisite=/BindsTo=/PartOf=/Requires= dependency from kit/templates/
        # so any new unit with a dependency line is covered automatically.
        pair_map = {new: old for old, new in m.unit_pairs(str(self.root))}
        dep_re = re.compile(r'^(Requisite|BindsTo|PartOf|Requires)=(.+)$')
        # Map old_unit -> set of prerequisite old_units (for managed units).
        deps = {}
        for tpl in sorted((ROOT / 'kit/templates').glob('om-*')):
            if tpl.suffix not in ('.service', '.timer', '.path', '.socket', '.slice'):
                continue
            new_u = tpl.name
            old_u = pair_map.get(new_u)
            if not old_u:
                continue
            for line in tpl.read_text(encoding='utf-8').splitlines():
                hit = dep_re.match(line.strip())
                if not hit:
                    continue
                kind = hit.group(1)
                for target in hit.group(2).split():
                    t_new = target.replace('@I_PREFIX@', 'om-browser')
                    t_old = pair_map.get(t_new)
                    if t_old and kind in ('Requisite', 'BindsTo', 'Requires'):
                        deps.setdefault(old_u, set()).add(t_old)
        self.assertIn('ce-om-comms.service', deps)
        self.assertIn('ce-monitor.timer', deps['ce-om-comms.service'])

        # Order active units with dependents BEFORE prerequisites (worst-case alphabetical order)
        # and include an inactive unit in state['units'] that is NOT in state['active'].
        prereqs = sorted({p for ps in deps.values() for p in ps})
        dependents = sorted(u for u in deps if u not in prereqs)
        active_units = dependents + prereqs
        inactive_before = 'ce-hermes.service'
        self.assertNotIn(inactive_before, active_units)

        running = set()
        start_calls = []

        def fake_run(*args, read=False, check=True):
            if args[:2] == ('systemctl', 'show') and '--value' in args:
                return ('active\n' if args[-1] in running else 'inactive\n')
            if args[:2] == ('systemctl', 'enable'):
                return ''
            if args[:2] == ('systemctl', 'start'):
                units = list(args[2:])
                start_calls.append(units)
                # Real systemd orders all units passed in one `systemctl start` call:
                # prerequisites present in the same batch start before dependents (even transitively);
                # starting a dependent alone while its prerequisite is inactive fails.
                pending = list(units)
                changed = True
                while changed:
                    changed = False
                    for u in list(pending):
                        if not (deps.get(u, set()) - running):
                            running.add(u)
                            pending.remove(u)
                            changed = True
                if pending:
                    u = pending[0]
                    missing = sorted(deps.get(u, set()) - running)
                    raise RuntimeError(f'Dependency failed for {u}: missing {missing}')
                return ''
            return ''

        state = dict(
            commit='a' * 40, home=str(self.root), owner='demo',
            done=['access', 'login'], attempted=['access', 'login'],
            original_login=[os.getpid(), (pathlib.Path('/proc') / str(os.getpid()) / 'stat').read_text().rsplit(')', 1)[1].split()[19]],
            enabled=list(active_units),
            active=list(active_units),
            units=[[u, next(n for o, n in m.unit_pairs(str(self.root)) if o == u)] for u in [*active_units, inactive_before]],
            moves=[], accounts=[], branches=[], edits=[], access=[], targets=[],
        )
        err_buf = io.StringIO()
        with patch.object(m, 'quiesce'), \
                patch.object(m, 'check_open_ops', return_value=[]), \
                patch.object(m, 'backup', side_effect=ValueError('forced backup failure')), \
                patch.object(m, 'back_preflight'), \
                patch.object(m, 'SSH', self.root / 'sshd_config'), \
                patch.object(m, 'read_sshd_backup', return_value=(b'Include /etc/ssh/sshd_config.d/*.conf\n', 0o644)), \
                patch.object(m, 'check_access'), \
                patch.object(m, 'run', side_effect=fake_run), \
                patch('sys.stderr', err_buf):
            with self.assertRaisesRegex(ValueError, r'forced backup failure'):
                m.forward(state, {'commit': 'a' * 40})
        self.assertEqual(start_calls, [active_units])
        self.assertEqual(running, set(active_units))
        self.assertNotIn(inactive_before, running)
        self.assertFalse(m.JOURNAL.exists())
        self.assertTrue(list(self.root.glob('returned-*.json')))
        self.assertEqual(err_buf.getvalue(), '')

    def test_finding_8_open_or_unknown_admin_op_blocks_move_and_finished_op_survives_missing_private_govx(self):
        import json
        import om_admin as adm
        import om_admin_store as st
        m = self.move
        sub = self.root / 'finding_8'
        var = sub / 'var/lib/ce-dev'
        ops_dir = var / 'admin/ops'
        ops_dir.mkdir(parents=True)
        # 1) Finished operations pass check_open_ops cleanly (including .result sidecars).
        finished_id = 'op-aaaaaaaaaaaa'
        (ops_dir / f'{finished_id}.json').write_text(json.dumps({
            'id': finished_id, 'state': 'succeeded', 'capability': 'github.issue.comment',
            'steps': [{'n': 1, 'unit': 'ce-govx-aaaaaaaaaaaa-1.service', 'state': 'succeeded'}],
        }) + '\n')
        (ops_dir / f'{finished_id}.result.1.json').write_text('{"ok": true}\n')
        self.assertEqual(m.check_open_ops(var=var), [])
        # 2) Open ('running') and 'unknown' operations refuse naming the exact op id.
        for op_id, bad_state in (('op-111111111111', 'running'), ('op-222222222222', 'unknown')):
            p = ops_dir / f'{op_id}.json'
            p.write_text(json.dumps({'id': op_id, 'state': bad_state}) + '\n')
            errs = m.check_open_ops(var=var)
            self.assertTrue(any(op_id in e and bad_state in e for e in errs), errs)
            p.unlink()
        # 3) Corrupt/unreadable operation file refuses naming the op id.
        bad_p = ops_dir / 'op-333333333333.json'
        bad_p.write_text('{not-json\n')
        errs = m.check_open_ops(var=var)
        self.assertTrue(any('op-333333333333' in e for e in errs), errs)
        bad_p.unlink()
        # 4) After renaming, when /var/lib/private/om-govx does NOT exist, a finished old operation
        # stays listed with its recorded state and causes neither an error nor UNKNOWN.
        admin_root = sub / 'var/lib/om/admin'
        anchor = sub / 'anchor/instance'
        store = st.Store(admin_root, anchor)
        store.init()
        op_doc = {
            'schema': st.SCHEMA, 'id': finished_id, 'state': 'succeeded',
            'capability': 'github.issue.comment', 'epoch': 1,
            'created_at': '2026-12-28T00:00:00+00:00', 'updated_at': '2026-12-28T00:01:00+00:00',
            'steps': [{'n': 1, 'unit': 'ce-govx-aaaaaaaaaaaa-1.service', 'state': 'succeeded',
                       'service_result': 'success'}],
        }
        (store.ops / f'{finished_id}.json').write_text(json.dumps(op_doc) + '\n')
        missing_govx = sub / 'var/lib/private/om-govx'
        self.assertFalse(missing_govx.exists())
        admin = adm.Admin(store, registered=[], now_ns=lambda: 1_000_000_000, wall=lambda: 1790003600)
        with patch.dict(adm.RESULT_ROOTS, {adm.GOVX: missing_govx}):
            listed = store.list(strict=True)
            self.assertEqual([(o['id'], o['state']) for o in listed], [(finished_id, 'succeeded')])
            self.assertEqual(store.open_ops(strict=True), [])
            admin.reconcile()
            self.assertEqual(store.read(finished_id)['state'], 'succeeded')

    def test_hermes_build_network_precheck_head_http_ok_and_connection_error_refuses(self):
        import os
        import subprocess
        m = self.move
        self.assertEqual(
            m.HERMES_BUILD_HOSTS,
            ('github.com', 'objects.githubusercontent.com', 'raw.githubusercontent.com',
             'pypi.org', 'files.pythonhosted.org', 'registry.npmjs.org'),
        )
        missing_opt = self.root / 'no-hermes-opt'
        with patch.object(m.subprocess, 'run', side_effect=AssertionError('must not probe')):
            self.assertEqual(m.check_hermes_build_network(hermes_opt=missing_opt), [])

        hermes_opt = self.root / 'ce-hermes-opt'
        hermes_opt.mkdir()
        seen = []

        def fake_curl_ok(args, **kw):
            seen.append((list(args), kw.get('timeout')))
            url = args[-1]
            code = '403' if 'pypi.org' in url else ('404' if 'registry.npmjs.org' in url else '200')
            return subprocess.CompletedProcess(args, 0, stdout=code, stderr='')

        with patch.object(m.subprocess, 'run', side_effect=fake_curl_ok):
            self.assertEqual(m.check_hermes_build_network(hermes_opt=hermes_opt), [])
        self.assertEqual([a[-1] for a, _ in seen], [f'https://{h}/' for h in m.HERMES_BUILD_HOSTS])
        self.assertTrue(all(a[0] == '/usr/bin/curl' and '-I' in a and '--max-time' in a for a, _ in seen))

        def fake_curl_fail(args, **kw):
            url = args[-1]
            if 'files.pythonhosted.org' in url:
                return subprocess.CompletedProcess(args, 6, stdout='000', stderr='Could not resolve host')
            if 'raw.githubusercontent.com' in url:
                raise subprocess.TimeoutExpired(args, kw.get('timeout', 5))
            return subprocess.CompletedProcess(args, 0, stdout='200', stderr='')

        with patch.object(m.subprocess, 'run', side_effect=fake_curl_fail):
            errs = m.check_hermes_build_network(hermes_opt=hermes_opt)
        self.assertEqual(len(errs), 2)
        self.assertTrue(any('raw.githubusercontent.com' in e for e in errs), errs)
        self.assertTrue(any('files.pythonhosted.org' in e for e in errs), errs)

        # Total 15 s wall-clock budget bounds the subprocess calls including DNS.
        clock = [100.0]
        probed = []

        def slow_curl(args, **kw):
            probed.append((args[-1], kw.get('timeout')))
            clock[0] += 10.0
            raise subprocess.TimeoutExpired(args, kw.get('timeout', 5))

        with patch.object(m.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(m.subprocess, 'run', side_effect=slow_curl):
            budget_errs = m.check_hermes_build_network(hermes_opt=hermes_opt, timeout=5, total_timeout=15.0)
        self.assertEqual(len(budget_errs), len(m.HERMES_BUILD_HOSTS))
        self.assertEqual(len(probed), 2)
        self.assertEqual(probed[0][1], 5)
        self.assertEqual(probed[1][1], 5.0)

        # forward() must call check_hermes_build_network() BEFORE quiesce().
        state = dict(
            commit='a' * 40, home=str(self.root), owner='demo',
            done=['access', 'login'], attempted=['access', 'login'],
            original_login=[os.getpid(), (pathlib.Path('/proc') / str(os.getpid()) / 'stat').read_text().rsplit(')', 1)[1].split()[19]],
            enabled=[], active=[], units=[], moves=[], accounts=[], branches=[], edits=[], access=[], targets=[],
        )
        with patch.object(m, 'check_hermes_build_network', return_value=['Hermes build host unreachable (pypi.org): offline']), \
                patch.object(m, 'quiesce', side_effect=AssertionError('quiesce must not run when network check fails')):
            with self.assertRaisesRegex(ValueError, r'pypi\.org'):
                m.forward(state, {'commit': 'a' * 40})

    def test_rule_a_no_continue_after_stop_post_quiesce_open_ops_and_post_backup_failure_no_auto_undo(self):
        import io
        import json
        import os
        import sys
        m = self.move
        commit = 'a' * 40
        orig_login = [os.getpid(), (pathlib.Path('/proc') / str(os.getpid()) / 'stat').read_text().rsplit(')', 1)[1].split()[19]]

        # 1) Rule A2: once 'stop' is in attempted, both first command and --continue refuse in one sentence.
        stopped_state = {'commit': commit, 'owner': 'demo', 'approved': m.today(),
                         'done': ['access', 'login', 'stop'], 'attempted': ['access', 'login', 'stop']}
        m.JOURNAL.write_text(json.dumps(stopped_state))
        for argv in (['move-layout.py'], ['move-layout.py', '--continue']):
            with self.subTest(argv=argv), \
                    patch.object(sys, 'argv', argv), \
                    patch.dict(os.environ, {'SUDO_USER': 'demo'}), \
                    patch.object(m, 'identity', return_value={'commit': commit}), \
                    patch.object(m, 'hold'):
                with self.assertRaises(ValueError) as ctx:
                    m.main()
            self.assertNotIn('\n', str(ctx.exception))
            self.assertIn('--back', str(ctx.exception))

        # 2) a6.5 + Rule A3: open admin op appearing during login pause is caught after quiesce() before backup()
        # and triggers automatic back(state).
        m.JOURNAL.unlink(missing_ok=True)
        state_op = dict(
            commit=commit, home=str(self.root), owner='demo', approved=m.today(),
            done=['access', 'login'], attempted=['access', 'login'],
            original_login=orig_login, enabled=[], active=[], units=[],
            moves=[], accounts=[], branches=[], edits=[], access=[], targets=[],
        )
        m.JOURNAL.write_text(json.dumps(state_op))
        with patch.object(m, 'quiesce'), \
                patch.object(m, 'check_open_ops', return_value=['Open or unknown admin operation blocks move: op-111111111111 (state=running)']), \
                patch.object(m, 'backup', side_effect=AssertionError('backup must not run when open op found')), \
                patch.object(m, 'back') as auto_back:
            with self.assertRaisesRegex(ValueError, r'op-111111111111'):
                m.forward(state_op, {'commit': commit})
        auto_back.assert_called_once()

        # 3) Rule A4: failure at or after agents/accounts/moves/install does NOT run automatic back();
        # stops, names the step and steps.log, and says only --back.
        m.JOURNAL.unlink(missing_ok=True)
        state_late = dict(
            commit=commit, home=str(self.root), owner='demo', approved=m.today(),
            done=['access', 'login'], attempted=['access', 'login'],
            original_login=orig_login, enabled=[], active=[], units=[],
            moves=[], accounts=[['group', 'ce-demo', 'om-demo', 999]],
            branches=[], edits=[], access=[], targets=[],
        )
        err_late = io.StringIO()
        with patch.object(m, 'quiesce'), \
                patch.object(m, 'check_open_ops', return_value=[]), \
                patch.object(m, 'backup'), \
                patch.object(m, 'account_move', side_effect=RuntimeError('groupmod failed')), \
                patch.object(m, 'back', side_effect=AssertionError('no automatic undo after backup')), \
                patch('sys.stderr', err_late):
            with self.assertRaisesRegex(RuntimeError, r'groupmod failed'):
                m.forward(state_late, {'commit': commit})
        self.assertIn('group:ce-demo', err_late.getvalue())
        self.assertIn('steps.log', err_late.getvalue())
        self.assertIn('--back', err_late.getvalue())
        self.assertTrue(m.JOURNAL.exists())

    def test_back_runs_as_systemd_service_from_tree_refuses_duplicate_and_continues_after_interruption(self):
        import io
        import json
        import sys
        m = self.move
        commit = 'b' * 40
        journal_state = dict(
            commit=commit, home=str(self.root), owner='demo',
            done=['access', 'login', 'stop', 'backup', 'install'],
            attempted=['access', 'login', 'stop', 'backup', 'install'],
            moves=[], accounts=[], branches=[], edits=[], access=[], targets=[], units=[],
            active=[], enabled=[],
        )
        m.JOURNAL.write_text(json.dumps(journal_state))

        # 1) --back runs back_preflight synchronously, dispatches os-layout-back.service from TREE,
        #    prints journalctl -u os-layout-back -f, and returns without running back() synchronously.
        calls = []
        out = io.StringIO()
        with patch.object(sys, 'argv', ['move-layout.py', '--back']), \
                patch.object(m, 'identity', return_value={'commit': commit}), \
                patch.object(m, 'hold'), \
                patch.object(m, 'unit_active', return_value='inactive'), \
                patch.object(m, 'back_preflight') as pre, \
                patch.object(m, 'back', side_effect=AssertionError('must dispatch service, not run inline')), \
                patch.object(m, 'run', side_effect=lambda *a, **kw: calls.append(a) or ''), \
                patch('sys.stdout', out):
            m.main()
        pre.assert_called_once()
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            calls[0],
            ('systemd-run', '--collect', '--unit=os-layout-back', '--property=Type=exec',
             '/usr/bin/python3', '-IB', m.TREE / 'tools/move-layout.py', '--back-run'),
        )
        self.assertNotIn('/usr/local/lib/om', str(calls[0]))
        self.assertIn('journalctl -u os-layout-back -f', out.getvalue())

        # 2) Second --back while os-layout-back.service is running refuses in one sentence, changing nothing.
        for busy_state in ('active', 'activating', 'deactivating'):
            with self.subTest(busy_state=busy_state):
                with patch.object(sys, 'argv', ['move-layout.py', '--back']), \
                        patch.object(m, 'identity', return_value={'commit': commit}), \
                        patch.object(m, 'unit_active', side_effect=lambda u: busy_state if u == 'os-layout-back.service' else 'inactive'), \
                        patch.object(m, 'run', side_effect=AssertionError('must not start second service')):
                    with self.assertRaises(ValueError) as ctx:
                        m.main()
                msg = str(ctx.exception)
                self.assertNotIn('\n', msg)
                self.assertIn('os-layout-back', msg)

        # 3) Repeating --back after an interruption (reversing + partial back-* done) continues cleanly,
        #    and --back-run executes back(state) even when /usr/local/lib/om is missing or damaged.
        interrupted = dict(journal_state, reversing=['access', 'login', 'stop', 'backup', 'install'],
                           done=['access', 'login', 'stop', 'backup', 'install', 'back-stop', 'back-disable'])
        m.JOURNAL.write_text(json.dumps(interrupted))
        self.assertFalse((self.root / 'usr/local/lib/om').exists())
        calls2 = []
        with patch.object(sys, 'argv', ['move-layout.py', '--back']), \
                patch.object(m, 'identity', return_value={'commit': commit}), \
                patch.object(m, 'hold'), \
                patch.object(m, 'unit_active', return_value='inactive'), \
                patch.object(m, 'back_preflight') as pre2, \
                patch.object(m, 'run', side_effect=lambda *a, **kw: calls2.append(a) or ''):
            m.main()
        pre2.assert_called_once()
        self.assertEqual(len(calls2), 1)
        ran_state = []
        with patch.object(sys, 'argv', ['move-layout.py', '--back-run']), \
                patch.object(m, 'identity', return_value={'commit': commit}), \
                patch.object(m, 'hold'), \
                patch.object(m, 'back', side_effect=lambda s: ran_state.append(s)):
            m.main()
        self.assertEqual(len(ran_state), 1)
        self.assertIn('back-stop', ran_state[0]['done'])

    def test_rule_b_back_refuses_live_move_persists_reversing_before_unlock_and_bounded_service_lock(self):
        import fcntl
        import json
        import os
        import sys
        m = self.move
        commit = 'c' * 40
        state_doc = {
            'commit': commit, 'home': str(self.root), 'owner': 'demo', 'approved': m.today(),
            'done': ['access', 'login'], 'attempted': ['access', 'login'],
            'moves': [], 'accounts': [], 'branches': [], 'edits': [], 'access': [], 'targets': [], 'units': [],
            'active': [], 'enabled': [],
        }
        m.JOURNAL.write_text(json.dumps(state_doc))

        # 1) Rule B1: --back NEVER stops a running move; refuses in one sentence naming sudo systemctl stop os-layout-move.service.
        for busy in ('active', 'activating', 'deactivating'):
            with self.subTest(busy=busy), \
                    patch.object(sys, 'argv', ['move-layout.py', '--back']), \
                    patch.object(m, 'identity', return_value={'commit': commit}), \
                    patch.object(m, 'hold'), \
                    patch.object(m, 'unit_active', side_effect=lambda u: busy if u == 'os-layout-move.service' else 'inactive'), \
                    patch.object(m, 'control', side_effect=AssertionError('must never stop move')), \
                    patch.object(m, 'run', side_effect=AssertionError('must not dispatch back')):
                with self.assertRaises(ValueError) as ctx:
                    m.main()
            msg = str(ctx.exception)
            self.assertNotIn('\n', msg)
            self.assertIn('sudo systemctl stop os-layout-move.service', msg)
            self.assertNotIn('reversing', json.loads(m.JOURNAL.read_bytes()))

        # 2) Rule B2 / a6.6: --back persists 'reversing' under lock BEFORE unlocking and calling systemd-run.
        #    If systemd-run fails, 'reversing' is already persisted (blocking forward) and error says repeat --back.
        def fail_dispatch(*a, **kw):
            # Verify reversing was persisted BEFORE systemd-run was called!
            saved = json.loads(m.JOURNAL.read_bytes())
            self.assertIn('reversing', saved)
            raise RuntimeError('systemd-run boom')

        with patch.object(sys, 'argv', ['move-layout.py', '--back']), \
                patch.object(m, 'identity', return_value={'commit': commit}), \
                patch.object(m, 'hold'), \
                patch.object(m, 'unit_active', return_value='inactive'), \
                patch.object(m, 'back_preflight'), \
                patch.object(m, 'run', side_effect=fail_dispatch):
            with self.assertRaises(ValueError) as ctx2:
                m.main()
        self.assertIn('repeat --back', str(ctx2.exception))
        self.assertIn('reversing', json.loads(m.JOURNAL.read_bytes()))
        # Forward must now refuse because reversing is reserved.
        with patch.object(sys, 'argv', ['move-layout.py']), \
                patch.dict(os.environ, {'SUDO_USER': 'demo'}), \
                patch.object(m, 'identity', return_value={'commit': commit}), \
                patch.object(m, 'hold'):
            with self.assertRaisesRegex(ValueError, r'Finish --back first'):
                m.main()

        # 3) Rule B2: service mode (--back-run) waits for lock briefly instead of failing immediately on EWOULDBLOCK.
        flock_calls = [0]
        real_flock = fcntl.flock

        def flaky_flock(fd, op):
            if op & fcntl.LOCK_EX:
                flock_calls[0] += 1
                if flock_calls[0] <= 2:
                    raise BlockingIOError(11, 'Resource temporarily unavailable')
            return real_flock(fd, op)

        with patch.object(sys, 'argv', ['move-layout.py', '--back-run']), \
                patch.object(m, 'identity', return_value={'commit': commit}), \
                patch.object(m, 'hold'), \
                patch.object(m.fcntl, 'flock', side_effect=flaky_flock), \
                patch.object(m.time, 'sleep'), \
                patch.object(m, 'back') as run_back:
            m.main()
        self.assertEqual(flock_calls[0], 3)
        run_back.assert_called_once()

        # 4) Rule B3 / a6.8: back_preflight refusal states reason + 'repair this, then repeat --back', never 'continue'.
        bad_state = dict(state_doc, backup='0' * 64, done=['access', 'login', 'stop', 'backup', 'files'],
                         attempted=['access', 'login', 'stop', 'backup', 'files'])
        with self.assertRaises(ValueError) as ctx4:
            m.back_preflight(bad_state, set(bad_state['attempted']))
        msg4 = str(ctx4.exception)
        self.assertIn('repair this, then repeat --back', msg4)
        self.assertNotIn('continue', msg4.lower())

    def test_a6_3_hermes_build_sets_0755_parents_and_0700_cache_under_umask_077(self):
        import json
        import os
        import shutil
        import stat
        import subprocess
        import om_hermes_paths as hp
        import om_hermes_update as upd
        sub = self.root / 'hermes_umask'
        opt_root = sub / 'opt/om-hermes'
        releases = opt_root / 'releases'
        cache = sub / 'var/cache/om-hermes-build'
        pin = hp.pin_of(json.loads((ROOT / 'kit/templates/toolchain.json').read_text(encoding='utf-8')))
        old_umask = os.umask(0o077)
        try:
            def run_build_once():
                def fake_run(args, **kw):
                    rel = releases / hp.release_name(pin)
                    # Assert parents are already 0755 and cache is 0700 BEFORE the sandbox build runs!
                    self.assertEqual(stat.S_IMODE(opt_root.lstat().st_mode), 0o755)
                    self.assertEqual(stat.S_IMODE(releases.lstat().st_mode), 0o755)
                    self.assertEqual(stat.S_IMODE(rel.lstat().st_mode), 0o755)
                    self.assertEqual(stat.S_IMODE(cache.lstat().st_mode), 0o700)
                    return subprocess.CompletedProcess(args, 0, stdout='', stderr='')

                with patch.object(hp, 'ROOT', opt_root), \
                        patch.object(hp, 'RELEASES', releases), \
                        patch.object(hp, 'CURRENT', opt_root / 'current'), \
                        patch.object(hp, 'STAGED', opt_root / 'staged'), \
                        patch.object(hp, 'BUILD_CACHE', cache), \
                        patch.object(upd, 'account', return_value=(os.getuid(), os.getgid())), \
                        patch.object(upd, '_root_owned'), \
                        patch.object(upd, 'run', side_effect=fake_run), \
                        patch.object(upd, '_seal'), \
                        patch.object(upd, 'tui_readable'), \
                        patch.object(upd, 'validate'), \
                        patch.object(upd, 'pristine', return_value={'pin': pin}), \
                        patch.object(upd, 'echo'):
                    upd.build(pin)

            # Case 1: fresh /opt/om-hermes and releases created under umask 077.
            run_build_once()
            # Case 2: pre-existing 0700 parents (as from an earlier failed move) are explicitly repaired to 0755 on retry.
            rel_dir = releases / hp.release_name(pin)
            if rel_dir.exists():
                shutil.rmtree(rel_dir)
            opt_root.chmod(0o700)
            releases.chmod(0o700)
            run_build_once()
            self.assertEqual(stat.S_IMODE(opt_root.lstat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(releases.lstat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(cache.lstat().st_mode), 0o700)
        finally:
            os.umask(old_umask)

    def test_a6_11_claude_policy_lines_exact_bytes_all_eight_combinations(self):
        import json
        import os
        import om_install
        ma = self.move.move_agents
        uid = os.getuid()
        pairs = ma.POLICY_LINES['.local/state/claude/CLAUDE.md']
        old0, _ = pairs[0]
        old1, _ = pairs[1]
        cases = [
            ('empty', ''),
            ('none_lf', 'owner note\n'),
            ('none_nolf', 'owner note'),
            ('first_lf', f'owner note\n{old0}\n'),
            ('first_nolf', f'owner note\n{old0}'),
            ('second_lf', f'owner note\n{old1}\n'),
            ('second_nolf', f'owner note\n{old1}'),
            ('both_lf', f'owner note\n{old0}\n{old1}\n'),
            ('both_nolf', f'owner note\n{old0}\n{old1}'),
        ]
        for label, orig_text in cases:
            with self.subTest(case=label):
                home = self.root / f'a6_11_{label}'
                claude_dir = home / '.local/state/claude'
                claude_dir.mkdir(parents=True)
                # Also create minimal required claude settings.json for plan/forward/back.
                s_path = claude_dir / 'settings.json'
                old_h = ma.old_hooks()
                s_path.write_text(json.dumps({
                    'env': {'CLAUDE_CODE_TMPDIR': str(home / '.cache/ce-dev/claude')},
                    'hooks': {'PreToolUse': [old_h[0], old_h[len(old_h) // 2]]},
                }) + '\n')
                c_path = claude_dir / 'CLAUDE.md'
                c_path.write_bytes(orig_text.encode('utf-8'))
                st = {'home': str(home), 'uid': uid}
                ma.main(st, 'plan')
                ma.main(st, 'forward')
                # Run the REAL installer claude_policy_import() between forward and back!
                with patch.object(om_install, 'HOME', home), \
                        patch.object(om_install, 'uidgid', return_value=(uid, os.getgid())):
                    om_install.claude_policy_import(home)
                issues = ma.main(st, 'back')
                self.assertEqual(issues, [])
                self.assertEqual(c_path.read_bytes(), orig_text.encode('utf-8'))

    def test_a6_12_maintain_guide_commands_order_and_one_way_border(self):
        guide = (ROOT / 'docs/run/MAINTAIN.md').read_text(encoding='utf-8')
        section = guide.split('### Move the installed layout', 1)[1].split('### Install a verified release', 1)[0]
        self.assertNotIn('ce-devctl', section)
        self.assertIn('omctl tasks needs-you', section)
        self.assertIn('sudo omctl host admin ops', section)
        self.assertIn('sudo systemctl stop os-layout-move.service', section)
        pos_move = section.index('tools/move-layout.py\n')
        pos_prove = section.index('--prove-access')
        pos_hermes = section.index('om_hermes_update')
        self.assertLess(pos_move, pos_hermes)
        self.assertLess(pos_prove, pos_hermes)

    def test_a6_14_pre_move_checks_never_silently_skip_unreadable_dirs(self):
        import os
        m = self.move
        sub = self.root / 'a6_14'
        home = sub / 'home/demo'
        etc = sub / 'etc'
        base = sub / 'os-move'
        for d in (home / '.config/nested/locked', etc, base, sub / 'var/lib/ce-dev/admin/ops'):
            d.mkdir(parents=True)
        # 1) check_settings_paths: unreadable subdir inside ~/.config via os.walk onerror refuses naming path.
        locked = home / '.config/nested/locked'
        real_walk = os.walk

        def fake_walk(top, *a, **kw):
            onerror = kw.get('onerror')
            if pathlib.Path(top) == home / '.config/nested' and onerror is not None:
                onerror(PermissionError(13, 'Permission denied', str(locked)))
            return real_walk(top, *a, **kw)

        with patch.object(m.os, 'walk', side_effect=fake_walk):
            errs = m.check_settings_paths(str(home), etc=etc, base=base)
        self.assertTrue(any('nested/locked' in e for e in errs), errs)

        # 2) check_backup_space: unreadable dir during os.walk refuses naming path.
        broot = sub / 'broot'
        (broot / 'sub').mkdir(parents=True)

        def fake_bwalk(top, *a, **kw):
            onerror = kw.get('onerror')
            if pathlib.Path(top) == broot and onerror is not None:
                onerror(PermissionError(13, 'Permission denied', str(broot / 'sub')))
            return real_walk(top, *a, **kw)

        with patch.object(m.os, 'walk', side_effect=fake_bwalk):
            berrs = m.check_backup_space(str(home), base=base, roots=[str(broot)])
        self.assertTrue(any('broot/sub' in e for e in berrs), berrs)

        # 3) check_open_ops: unreadable ops_dir (PermissionError on lstat) refuses naming path.
        ops_dir = sub / 'var/lib/ce-dev/admin/ops'
        real_lstat = pathlib.Path.lstat

        def deny_ops(p):
            if p == ops_dir:
                raise PermissionError(13, 'Permission denied', str(p))
            return real_lstat(p)

        with patch.object(pathlib.Path, 'lstat', side_effect=deny_ops, autospec=True):
            oerrs = m.check_open_ops(var=sub / 'var/lib/ce-dev')
        self.assertTrue(any('admin/ops' in e for e in oerrs), oerrs)

    def test_dir_items_refuses_unreadable_listing_subdir_symlink_and_lstat_error(self):
        import os
        m = self.move
        sub = self.root / 'dir_items_gap'
        var = sub / 'var/lib/ce-dev'
        home = sub / 'home/demo'
        etc = sub / 'etc'
        base = sub / 'os-move'
        pm_dir = sub / 'var/lib/ce-secrets-broker/pm'
        tg_dir = sub / 'var/lib/ce-telegram'
        hermes_home = sub / 'home/ce-hermes'
        ops_dir = var / 'admin/ops'
        sr_dir = home / '.cache/ce-dev/claude-status/.start-ready'
        sr_repo = sr_dir / 'demo-repo'
        sysd = etc / 'systemd/system'
        for d in (ops_dir, sr_repo, sysd / 'real.d', base, pm_dir, tg_dir, hermes_home,
                  var / 'browser', sub / 'link_target'):
            d.mkdir(parents=True)
        (ops_dir / 'op-111111111111.json').write_text('{"state":"open"}\n')
        (sr_repo / 'issue-1.json').write_text('{"schema":"bad"}\n')
        (sysd / 'plain.d').write_text('ordinary file matching *.d\n')
        (sysd / 'real.d/override.conf').write_text('[Service]\nEnvironment=OK=1\n')

        # 1) Top-level folder listing fails (chmod 000: lstat succeeds, glob silently returns [], iterdir raises).
        # 2) One level below (.start-ready/demo-repo) listing fails while lstat succeeds.
        ops_dir.chmod(0o000)
        sr_repo.chmod(0o000)
        try:
            oerrs = m.check_open_ops(var=var)
            self.assertTrue(any('admin/ops' in e and 'PermissionError' in e for e in oerrs), oerrs)
            serrs = m.check_stored_formats(str(home), var=var, pm_dir=pm_dir, tg_dir=tg_dir, hermes_home=hermes_home)
            self.assertTrue(any('demo-repo' in e and 'PermissionError' in e for e in serrs), serrs)
        finally:
            ops_dir.chmod(0o700)
            sr_repo.chmod(0o700)

        # 3) Linked folders refuse naming "is a link, not checked"; ordinary files matching *.d or inside *.d stay allowed.
        var_link = sub / 'var_link/ce-dev'
        (var_link / 'admin').mkdir(parents=True)
        (var_link / 'admin/ops').symlink_to(sub / 'link_target')
        lerrs = m.check_open_ops(var=var_link)
        self.assertTrue(any('admin/ops' in e and 'is a link, not checked' in e for e in lerrs), lerrs)

        # Ordinary file matching *.d and ordinary file inside real.d are allowed.
        self.assertEqual(m.check_settings_paths(str(home), etc=etc, base=base), [])
        # Linked *.d folder refuses naming "is a link, not checked".
        (sysd / 'linked.d').symlink_to(sub / 'link_target')
        try:
            set_errs = m.check_settings_paths(str(home), etc=etc, base=base)
            self.assertTrue(any('linked.d' in e and 'is a link, not checked' in e for e in set_errs), set_errs)
        finally:
            (sysd / 'linked.d').unlink()

        # Linked repo folder one level below .start-ready refuses naming "is a link, not checked".
        (sr_repo / 'issue-1.json').unlink()
        (sr_dir / 'linked-repo').symlink_to(sub / 'link_target')
        try:
            sr_errs = m.check_stored_formats(str(home), var=var, pm_dir=pm_dir, tg_dir=tg_dir, hermes_home=hermes_home)
            self.assertTrue(any('linked-repo' in e and 'is a link, not checked' in e for e in sr_errs), sr_errs)
        finally:
            (sr_dir / 'linked-repo').unlink()

        # 4) lstat PermissionError on check_field / preservation.jsonl / notices.json is collected cleanly (never skipped or unhandled).
        (pm_dir / 'store.json').write_text('{}\n')
        (var / 'browser/preservation.jsonl').write_text('{}\n')
        (tg_dir / 'notices.json').write_text('{}\n')
        pm_dir.chmod(0o000)
        (var / 'browser').chmod(0o000)
        tg_dir.chmod(0o000)
        try:
            perrs = m.check_stored_formats(str(home), var=var, pm_dir=pm_dir, tg_dir=tg_dir, hermes_home=hermes_home)
            self.assertTrue(any('store.json' in e and 'PermissionError' in e for e in perrs), perrs)
            self.assertTrue(any('browser/preservation.jsonl' in e and 'PermissionError' in e for e in perrs), perrs)
            self.assertTrue(any('notices.json' in e and 'PermissionError' in e for e in perrs), perrs)
        finally:
            pm_dir.chmod(0o700)
            (var / 'browser').chmod(0o700)
            tg_dir.chmod(0o700)

    def test_a6_18_ce_gd_moves_and_returns_with_writable_profile(self):
        m = self.move
        pairs = list(m.paths('/home/example'))
        self.assertIn((pathlib.Path('/home/example/.local/state/ce-gd'),
                       pathlib.Path('/home/example/.local/state/om-gd')), pairs)
        self.assertEqual(m.WRITABLE_MAP['.local/state/ce-gd'], '.local/state/om-gd')

    def test_main_prints_clear_next_step_after_systemd_run(self):
        import io
        import json
        import os
        import sys
        m = self.move
        commit = 'd' * 40
        today_str = m.today()

        # First run (before --prove-access): prints journalctl + --prove-access hint.
        state1 = {'commit': commit, 'owner': 'demo', 'home': str(self.root), 'moves': [],
                  'approved': today_str, 'done': [], 'attempted': []}
        m.JOURNAL.write_text(json.dumps(state1))
        out1 = io.StringIO()
        with patch.object(sys, 'argv', ['move-layout.py']), \
                patch.dict(os.environ, {'SUDO_USER': 'demo'}), \
                patch.object(m, 'identity', return_value={'commit': commit}), \
                patch.object(m, 'hold'), patch.object(m, 'save'), patch.object(m, 'run'), \
                patch('sys.stdout', out1):
            m.main()
        self.assertIn('journalctl -u os-layout-move -f', out1.getvalue())
        self.assertIn('--prove-access', out1.getvalue())

        # Second run (--prove-access): prints journalctl without asking for --prove-access again.
        state2 = {**state1, 'done': ['access'], 'attempted': ['access'], 'original_login': [1, '10']}
        m.JOURNAL.write_text(json.dumps(state2))
        out2 = io.StringIO()
        with patch.object(sys, 'argv', ['move-layout.py', '--prove-access']), \
                patch.dict(os.environ, {'SUDO_USER': 'demo'}), \
                patch.object(m, 'identity', return_value={'commit': commit}), \
                patch.object(m, 'hold'), patch.object(m, 'fresh_login', return_value=[2, '20']), \
                patch.object(m, 'save'), patch.object(m, 'run'), \
                patch('sys.stdout', out2):
            m.main()
        self.assertIn('journalctl -u os-layout-move -f', out2.getvalue())
        self.assertNotIn('--prove-access', out2.getvalue())

    def test_back_stops_hermes_build_and_probe_units_and_refuses_foreign_or_chat(self):
        import hashlib
        import io
        import shutil
        m = self.move
        build_u = 'om-hermes-build-65fd8d77795e.service'
        probe_u = 'om-hermes-probe-abcdef012345.service'
        chat_u = 'om-hermes-chat-0123456789ab.service'
        bak_bytes = b'bak'
        bak_sha = hashlib.sha256(bak_bytes).hexdigest()

        def run_back_case(name, *, done, live_units, foreign_pid=False, stick_units=()):
            sub = self.root / f'hb_{name}'
            sub.mkdir(parents=True)
            (self.root / 'before.tar').write_bytes(bak_bytes)
            sshd = sub / 'sshd_config'
            sshd.write_text('Include /etc/ssh/sshd_config.d/*.conf\n')
            fake_proc = sub / 'proc'
            fake_proc.mkdir()
            active = dict(live_units)  # unit -> pid_str or None
            for u, pid in active.items():
                if pid:
                    (fake_proc / pid / 'fd').mkdir(parents=True)
                    (fake_proc / pid / 'comm').write_text(u.split('-')[2] + '\n')
                    (fake_proc / pid / 'cwd').symlink_to('/opt/om-hermes/releases/v1')
                    (fake_proc / pid / 'exe').symlink_to('/usr/bin/python3')
            if foreign_pid:
                (fake_proc / '888888/fd').mkdir(parents=True)
                (fake_proc / '888888/comm').write_text('bash\n')
                (fake_proc / '888888/cwd').symlink_to('/opt/om-hermes')
                (fake_proc / '888888/exe').symlink_to('/usr/bin/bash')
            stopped_calls = []

            def fake_run(*args, **kw):
                if args[:2] == ('systemctl', 'list-units'):
                    return ''.join(f'{u} loaded active running desc\n' for u in active)
                if args[:2] == ('systemctl', 'stop'):
                    targets = [a for a in args[2:] if not a.startswith('-')]
                    stopped_calls.extend(targets)
                    for u in targets:
                        if u in active and u not in stick_units:
                            pid = active.pop(u)
                            if pid and (fake_proc / pid).exists():
                                shutil.rmtree(fake_proc / pid)
                    return ''
                if args[:2] == ('systemctl', 'show'):
                    u = args[-1]
                    if u in stick_units:
                        return 'deactivating\n'
                    return 'active\n' if u in active else 'inactive\n'
                return ''

            def fake_exists(p):
                if p == pathlib.Path('/opt/om-hermes'):
                    return True
                return p.is_relative_to(self.root) and p.exists()

            state = dict(
                commit='a' * 40, home=str(sub),
                done=list(done),
                attempted=['access', 'login', 'stop', 'backup', 'install'],
                moves=[], absent_targets=[], accounts=[], branches=[], edits=[],
                access=[], units=[], targets=[], active=[], enabled=[],
                records={}, backup=bak_sha,
            )
            with patch.object(m, 'PROC', fake_proc), patch.object(m, 'SSH', sshd), \
                    patch.object(m, 'read_sshd_backup', return_value=(b'Include /etc/ssh/sshd_config.d/*.conf\n', 0o644)), \
                    patch.object(m, 'control'), patch.object(m, 'restore'), \
                    patch.object(m, 'check_access'), patch.object(m, 'records', return_value={}), \
                    patch.object(m, 'checked_dir'), patch.object(m, 'move_aside'), \
                    patch.object(m, 'exists', side_effect=fake_exists), \
                    patch.object(m, 'run', side_effect=fake_run), \
                    patch.object(m.time, 'sleep'), \
                    patch.object(m, 'HERMES_STOP_WAIT', 1.0, create=True), \
                    patch.object(m.time, 'monotonic', side_effect=__import__('itertools').count(0, 0.05)), \
                    patch.object(m, 'slice_inventory', side_effect=lambda t: '\n'.join(
                        self._service_row(unit, 'deactivating' if unit in stick_units else 'active')
                        for unit in active) or self.slice_view.return_value), \
                    patch('sys.stderr', new_callable=io.StringIO):
                try:
                    m.back(state)
                    return None, stopped_calls
                except ValueError as exc:
                    return str(exc), stopped_calls

        # 1) Running build unit (and probe unit) -> --back stops them and finishes cleanly.
        err1, stopped1 = run_back_case('build_and_probe', done=['access', 'login', 'stop', 'backup', 'install'],
                                       live_units={build_u: '777701', probe_u: '777702'})
        self.assertIsNone(err1)
        self.assertIn(build_u, stopped1)
        self.assertIn(probe_u, stopped1)

        # 2) Same when back-stop is ALREADY done (runs outside once() on every --back).
        err2, stopped2 = run_back_case('after_back_stop',
                                       done=['access', 'login', 'stop', 'backup', 'install', 'back-stop', 'back-disable', 'back-mount'],
                                       live_units={build_u: '777703'})
        self.assertIsNone(err2)
        self.assertIn(build_u, stopped2)

        # 3) Build unit does not end within limit -> refusal names the service and real next step, NOT "change to /".
        err3, _ = run_back_case('stuck_build', done=['access', 'login', 'stop', 'backup', 'install'],
                                live_units={build_u: '777704'}, stick_units=(build_u,))
        self.assertIsNotNone(err3)
        self.assertIn(build_u, err3)
        self.assertIn(f'sudo systemctl stop {build_u}', err3)
        self.assertNotIn('change to /', err3)

        # 4) Foreign writer below /opt/om-hermes is still refused.
        err4, _ = run_back_case('foreign_writer', done=['access', 'login', 'stop', 'backup', 'install'],
                                live_units={}, foreign_pid=True)
        self.assertIsNotNone(err4)
        self.assertIn('Unknown writers open below moved paths', err4)
        self.assertIn('888888', err4)

        # 5) om-hermes-chat-* service is NEVER stopped (refusal stays if it holds a moved path).
        err5, stopped5 = run_back_case('chat_untouched', done=['access', 'login', 'stop', 'backup', 'install'],
                                       live_units={chat_u: '777705'})
        self.assertNotIn(chat_u, stopped5)
        self.assertIsNotNone(err5)
        self.assertIn('777705', err5)

        # 6) preflight() refuses if an om-hermes-build-* or om-hermes-probe-* unit is already loaded.
        pf_sub = self.root / 'hb_preflight'
        (pf_sub / 'old').mkdir(parents=True)
        (pf_sub / 'units').mkdir()
        pf_sshd = pf_sub / 'sshd_config'
        pf_sshd.write_text('Include /etc/ssh/sshd_config.d/*.conf\n')
        for pre_u in (build_u, probe_u):
            with self.subTest(preflight_unit=pre_u):
                def pf_run(*args, _u=pre_u, **kw):
                    if args[:2] == ('systemctl', 'list-units'):
                        return f'  {_u} loaded active running Hermes installer unit\n'
                    if args[:2] == ('systemctl', 'show'):
                        return 'inactive\n'
                    return ''
                with patch.object(m, 'hold'), patch.object(m, 'checked_dir'), patch.object(m, 'OLD', pf_sub / 'old'), \
                        patch.object(m, 'SSH', pf_sshd), patch.object(m, 'UNITS', pf_sub / 'units'), \
                        patch.object(m, 'fresh_login', return_value=[1, '1']), \
                        patch.object(m, 'plan_files'), patch.object(m, 'role_plan'), \
                        patch.object(m, 'unit_pairs', return_value=[]), \
                        patch.object(m, 'run', side_effect=pf_run), \
                        patch.object(m.om_settings, 'load', return_value={'home': str(pf_sub), 'linux_user': 'root'}), \
                        patch.object(m.om_settings, 'check_not_invented'), \
                        patch.object(m.om_kit, '_owned', return_value=True), \
                        patch.object(m.om_kit, 'installed_release', return_value={'state': 'ok', 'version': '0.6.637', 'source_commit': 'b' * 40}), \
                        patch.object(m, 'exists', return_value=False), \
                        patch.object(m.move_agents, 'main'):
                    with self.assertRaises(ValueError) as ctx:
                        m.preflight({'commit': 'a' * 40})
                self.assertIn(f'Target unit is already loaded: {pre_u}', str(ctx.exception))

    def test_reboot_recovery_run_dirs_swapped_dev_sysusers_orca_enabled_and_empty_om_tmpfiles(self):
        import hashlib
        import io
        import os
        import subprocess
        m = self.move
        bak_bytes = b'bak'
        bak_sha = hashlib.sha256(bak_bytes).hexdigest()

        # 1) /run missing or recreated with new inode after a NEW boot -> back_preflight + back succeed and run systemd-tmpfiles --create on restored ce-*.conf before start.
        # 2) /run missing in the SAME boot -> back_preflight refuses.
        sub1 = self.root / 'rb_run'
        run_dir = sub1 / 'run'
        run_dir.mkdir(parents=True)
        sshd1 = sub1 / 'sshd_config'
        sshd1.write_text('Include /etc/ssh/sshd_config.d/*.conf\n')
        fake_proc1 = sub1 / 'proc'
        fake_proc1.mkdir()
        ce_tmpf = sub1 / 'etc/tmpfiles.d/ce-admin.conf'
        ce_tmpf.parent.mkdir(parents=True)
        ce_tmpf.write_text('d /run/ce-admin/om 0750 root root -\n')
        (self.root / 'before.tar').write_bytes(bak_bytes)

        # Simulate /run/ce-admin moved to /run/om-admin in boot-1 with (dev=140, ino=390);
        # also /run/ce-browser recreated in boot-2 with a DIFFERENT inode.
        (run_dir / 'ce-browser').mkdir()
        moves_run = [
            [str(run_dir / 'ce-admin'), str(run_dir / 'om-admin'), 140, 390],
            [str(run_dir / 'ce-browser'), str(run_dir / 'om-browser'), 140, 999999999],
        ]
        base_state = dict(
            commit='a' * 40, home=str(sub1), boot='boot-1',
            done=['access', 'login', 'stop', 'backup', 'move:' + str(run_dir / 'ce-admin'),
                  'move:' + str(run_dir / 'ce-browser'), 'files'],
            attempted=['access', 'login', 'stop', 'backup', 'move:' + str(run_dir / 'ce-admin'),
                       'move:' + str(run_dir / 'ce-browser'), 'files'],
            moves=moves_run, absent_targets=[], accounts=[], branches=[], edits=[],
            access=[], units=[], targets=[], originals=[str(ce_tmpf)],
            active=['ce-monitor.timer'], enabled=['ce-monitor.timer'],
            keep_enabled=['orca-serve.service'],
            records={}, backup=bak_sha,
        )
        # Same boot -> missing /run/om-admin MUST still refuse!
        with patch.object(m, 'boot_id', return_value='boot-1', create=True), \
                patch.object(m, '_is_run_path', side_effect=lambda p: str(p).startswith(str(run_dir) + '/'), create=True):
            with self.assertRaisesRegex(ValueError, r'Unexpected source'):
                m.back_preflight(dict(base_state), set(base_state['attempted']))

        # New boot -> /run entries void, --back finishes, runs systemd-tmpfiles --create on ce-admin.conf BEFORE start, and re-enables orca-serve.service (never starts it!).
        call_order = []

        def fake_run1(*args, **kw):
            call_order.append(args)
            if args[:2] == ('systemctl', 'show') and 'UnitFileState' in args:
                return 'enabled\n'
            if args[:2] == ('systemctl', 'show'):
                return 'inactive\n'
            return ''

        def fake_ctrl1(action, units):
            call_order.append(('control', action, list(units)))

        def fake_exists1(p):
            return p.is_relative_to(self.root) and p.exists()

        with patch.object(m, 'boot_id', return_value='boot-2', create=True), \
                patch.object(m, '_is_run_path', side_effect=lambda p: str(p).startswith(str(run_dir) + '/'), create=True), \
                patch.object(m, 'TMPFILES', ce_tmpf.parent, create=True), \
                patch.object(m, 'PROC', fake_proc1), patch.object(m, 'SSH', sshd1), \
                patch.object(m, 'read_sshd_backup', return_value=(b'Include /etc/ssh/sshd_config.d/*.conf\n', 0o644)), \
                patch.object(m, 'control', side_effect=fake_ctrl1), patch.object(m, 'restore'), \
                patch.object(m, 'check_access'), patch.object(m, 'records', return_value={}), \
                patch.object(m, 'exists', side_effect=fake_exists1), \
                patch.object(m, 'run', side_effect=fake_run1), \
                patch('sys.stderr', new_callable=io.StringIO):
            m.back(dict(base_state))
        tmpf_idx = next((i for i, c in enumerate(call_order) if c[:2] == ('systemd-tmpfiles', '--create')), None)
        start_idx = next((i for i, c in enumerate(call_order) if c[:2] == ('control', 'start')), None)
        enable_calls = [c[2] for c in call_order if c[:2] == ('control', 'enable')]
        start_calls = [c[2] for c in call_order if c[:2] == ('control', 'start')]
        self.assertIsNotNone(tmpf_idx, f'systemd-tmpfiles --create not called after reboot: {call_order}')
        self.assertIn(str(ce_tmpf), call_order[tmpf_idx])
        self.assertLess(tmpf_idx, start_idx, 'systemd-tmpfiles --create must run before starting services')
        self.assertTrue(any('orca-serve.service' in u for u in enable_calls), enable_calls)
        self.assertFalse(any('orca-serve.service' in u for u in start_calls), start_calls)

        # 3) Swapped st_dev after new boot (moves + phone_store) -> passes; wrong inode after new boot -> refuses.
        # 4) Empty folder recreated under old name on reboot between move and files -> moved aside cleanly.
        sub2 = self.root / 'rb_dev'
        etc_dir = sub2 / 'etc'
        etc_dir.mkdir(parents=True)
        moved_om = etc_dir / 'om'
        moved_om.mkdir()
        (moved_om / 'marker.txt').write_text('real-data\n')
        recreated_ce = etc_dir / 'ce-dev'
        recreated_ce.mkdir()  # empty folder recreated by tmpfiles.d/ce-*.conf after reboot
        om_st = moved_om.lstat()
        swapped_dev = om_st.st_dev + 77  # recorded in prior boot under a different block device number
        pstore_dir = sub2 / 'home/om-phone'
        pstore_dir.mkdir(parents=True)
        saved_store = pstore_dir / '.os-before-phone-store'
        saved_store.mkdir()
        ps_st = saved_store.lstat()
        swapped_state = dict(
            commit='a' * 40, home=str(sub2), boot='boot-1',
            done=['access', 'login', 'stop', 'backup', 'move:' + str(recreated_ce), 'phone-store'],
            attempted=['access', 'login', 'stop', 'backup', 'move:' + str(recreated_ce), 'phone-store'],
            moves=[[str(recreated_ce), str(moved_om), swapped_dev, om_st.st_ino]],
            phone_store=[str(sub2 / 'home/ce-dev-phone/store'), str(pstore_dir / 'store'),
                         str(saved_store), ps_st.st_dev + 77, ps_st.st_ino],
            absent_targets=[], accounts=[], branches=[], edits=[], access=[], units=[],
            targets=[], active=[], enabled=[], records={}, backup=bak_sha,
        )
        # Same boot with swapped dev -> MUST refuse!
        with patch.object(m, 'boot_id', return_value='boot-1', create=True):
            with self.assertRaisesRegex(ValueError, r'Unexpected source'):
                m.back_preflight(dict(swapped_state), set(swapped_state['attempted']))
        # New boot with wrong inode -> MUST refuse!
        wrong_inode = max(om_st.st_ino, recreated_ce.lstat().st_ino) + 1
        bad_ino = dict(swapped_state, moves=[[str(recreated_ce), str(moved_om), swapped_dev, wrong_inode]])
        with patch.object(m, 'boot_id', return_value='boot-2', create=True):
            with self.assertRaisesRegex(ValueError, r'Unexpected source'):
                m.back_preflight(bad_ino, set(bad_ino['attempted']))
        # New boot with swapped dev + matching inode + empty recreated old dir -> back_preflight passes and rename moves empty dir aside!
        aside = []
        with patch.object(m, 'boot_id', return_value='boot-2', create=True):
            m.back_preflight(dict(swapped_state), set(swapped_state['attempted']))
            m.rename(moved_om, recreated_ce, swapped_dev, om_st.st_ino, aside=aside, boot_changed=True)
            m.rename(saved_store, pstore_dir / 'store', ps_st.st_dev + 77, ps_st.st_ino, aside=aside, boot_changed=True)
        self.assertEqual((recreated_ce / 'marker.txt').read_text(), 'real-data\n')
        self.assertTrue((pstore_dir / 'store').is_dir())
        self.assertTrue(any('.os-back-aside-ce-dev-' in rec[1] for rec in aside), aside)

        # 5) ConditionNeedsUpdate=/etc: _etc_needs_update checks exit code 0 vs 1, and preflight refuses when True.
        with patch.object(m.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)):
            self.assertTrue(m._etc_needs_update())
        with patch.object(m.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1)):
            self.assertFalse(m._etc_needs_update())
        pf_sub = self.root / 'rb_sysusers'
        (pf_sub / 'old').mkdir(parents=True)
        (pf_sub / 'units').mkdir()
        (pf_sub / 'sshd').write_text('Include /etc/ssh/sshd_config.d/*.conf\n')
        with patch.object(m, 'hold'), patch.object(m, 'checked_dir'), patch.object(m, 'OLD', pf_sub / 'old'), \
                patch.object(m, 'SSH', pf_sub / 'sshd'), patch.object(m, 'UNITS', pf_sub / 'units'), \
                patch.object(m, 'fresh_login', return_value=[1, '1']), \
                patch.object(m, 'plan_files'), patch.object(m, 'role_plan'), \
                patch.object(m, 'unit_pairs', return_value=[]), \
                patch.object(m, '_etc_needs_update', return_value=True, create=True), \
                patch.object(m, 'run', return_value='inactive\n'), \
                patch.object(m.om_settings, 'load', return_value={'home': str(pf_sub), 'linux_user': 'root'}), \
                patch.object(m.om_settings, 'check_not_invented'), \
                patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(m.om_kit, 'installed_release', return_value={'state': 'ok', 'version': '0.6.637', 'source_commit': 'b' * 40}), \
                patch.object(m, 'exists', return_value=False), \
                patch.object(m.move_agents, 'main'):
            with self.assertRaisesRegex(ValueError, r'ConditionNeedsUpdate=/etc|reboot'):
                m.preflight({'commit': 'a' * 40})

        # 6) quiesce() disables orca-serve.service when recorded in keep_enabled.
        q_calls = []
        q_state = {'home': str(sub1), 'active': [], 'enabled': ['ce-monitor.timer'],
                   'keep_enabled': ['orca-serve.service'], 'moves': [], 'units': []}
        with patch.object(m, 'control', side_effect=lambda act, us: q_calls.append((act, list(us)))), \
                patch.object(m, 'records', return_value={}), patch.object(m, 'check_open_ops', return_value=[]):
            m.quiesce(q_state)
        self.assertTrue(any(act == 'disable' and 'orca-serve.service' in us for act, us in q_calls), q_calls)

        # 7) forward() refuses original_login PID if boot_id changed before stop.
        fwd_state = dict(
            commit='a' * 40, home=str(sub1), boot='boot-1',
            done=['access', 'login'], attempted=['access', 'login'],
            original_login=[os.getpid(), '0'],
            moves=[], accounts=[], branches=[], edits=[], access=[], units=[],
            targets=[], active=[], enabled=[], records={},
        )
        with patch.object(m, 'boot_id', return_value='boot-2', create=True), \
                patch.object(m, 'back'):
            with self.assertRaisesRegex(ValueError, r'reboot|boot|SSH login'):
                m.forward(fwd_state, {'commit': 'a' * 40})

        # 8) Persistent paths are never guessed disposable from tmpfiles contents.
        sub3 = self.root / 'rb_om_tmpf'
        (sub3 / 'etc/tmpfiles.d').mkdir(parents=True)
        om_conf = sub3 / 'etc/tmpfiles.d/om-admin.conf'
        empty_leaf = sub3 / 'etc/om/admin'
        empty_hold = sub3 / 'var/lib/om-hold'
        nonempty_dir = sub3 / 'var/lib/om-keep'
        for d in (empty_leaf, empty_hold, nonempty_dir):
            d.mkdir(parents=True)
        identities = {d: d.stat().st_ino for d in (empty_leaf, empty_leaf.parent, empty_hold)}
        (nonempty_dir / 'real.txt').write_text('keep\n')
        om_conf.write_text(f'd {empty_leaf} 0755 root root -\nd {empty_hold} 0755 root root -\nd {nonempty_dir} 0755 root root -\n')
        sshd3 = sub3 / 'sshd_config'
        sshd3.write_text('Include /etc/ssh/sshd_config.d/*.conf\n')
        fake_proc3 = sub3 / 'proc'
        fake_proc3.mkdir()
        (self.root / 'before.tar').write_bytes(bak_bytes)
        st3 = dict(
            commit='a' * 40, home=str(sub3), boot='boot-1',
            done=['access', 'login', 'stop', 'backup', 'files', 'back-restore'],
            attempted=['access', 'login', 'stop', 'backup', 'files'],
            moves=[[str(sub3 / 'etc/ce-dev'), str(sub3 / 'etc/om'), 1, 2]],
            absent_targets=[],
            accounts=[], branches=[], edits=[], access=[], units=[],
            targets=[str(om_conf)], originals=[],
            active=[], enabled=[], records={}, backup=bak_sha,
        )
        st3['done'].append('back-move:' + str(sub3 / 'etc/ce-dev'))
        err3_buf = io.StringIO()
        with patch.object(m, 'boot_id', return_value='boot-2', create=True), \
                patch.object(m, 'TMPFILES', om_conf.parent, create=True), \
                patch.object(m, 'PROC', fake_proc3), patch.object(m, 'SSH', sshd3), \
                patch.object(m, 'read_sshd_backup', return_value=(b'Include /etc/ssh/sshd_config.d/*.conf\n', 0o644)), \
                patch.object(m, 'control'), patch.object(m, 'restore'), \
                patch.object(m, 'check_access'), patch.object(m, 'records', return_value={}), \
                patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()), \
                patch.object(m, 'run', return_value='inactive\n'), \
                patch('sys.stderr', err3_buf):
            m.back(st3)
        for directory, inode in identities.items():
            self.assertEqual(directory.stat().st_ino, inode)
        self.assertTrue((nonempty_dir / 'real.txt').is_file(), 'non-empty dir must NEVER be removed')
        self.assertNotIn('Left non-empty tmpfiles directory', err3_buf.getvalue())

    def _undo_finished_move(self, calls, *, orca='inactive', after_reset='inactive',
                            sweep=None, sweep_state='inactive', reboot_dirs=None, handlers=None):
        m = self.move
        steps = ['access', 'login', 'stop', 'backup', 'files', 'install', 'records-verify', 'enable', 'start']
        state = dict(home=str(self.root), boot='before', done=steps.copy(), attempted=steps.copy(),
                     last=['forward', 'done'], moves=[], accounts=[], branches=[], edits=[], access=[],
                     originals=[], targets=[], active=[], enabled=[], keep_enabled=['orca-serve.service'],
                     units=[], records={}, om_tmpfiles_dirs=list(map(str, reboot_dirs or [])))
        units = self.root / 'units'
        units.mkdir(exist_ok=True)
        if sweep:
            state['units'] = [[m.SWEEPS[m.OM_SWEEPS.index(sweep)], sweep]]
            (units / sweep).touch()
        if handlers is not None:
            state['units'] = [['ce-owner-requests.socket', 'om-owner-requests.socket'],
                              ['ce-owner-requests@.service', 'om-owner-requests@.service']]
            (units / 'om-owner-requests.socket').touch()

        def system(*args, **kw):
            nonlocal orca
            calls.append(args)
            if handlers is not None and '*' in args:
                self.assertIn(('systemctl', 'stop', 'om-owner-requests.socket'), calls)
                if isinstance(handlers, Exception):
                    raise handlers
                return '\n'.join(self._service_row(fields[0], fields[2]) for fields in
                                 (line.split() for line in handlers.splitlines()))
            if args == ('systemctl', 'reset-failed', 'orca-serve.service'):
                orca = after_reset
            if args[:4] == ('systemctl', 'show', '-p', 'ActiveState'):
                return orca if args[-1] == 'orca-serve.service' else sweep_state
            if 'UnitFileState' in args:
                return 'enabled'
            return ''

        with patch.object(m, 'slice_inventory', new=self.real_inventory if handlers is not None else self.slice_view), \
                patch.object(m, 'boot_id', return_value='after' if reboot_dirs else 'before'), \
                patch.object(m, 'UNITS', units), patch.object(m, 'unit_pairs', return_value=[]), \
                patch.object(m, 'back_preflight'), patch.object(m, 'open_writers', return_value=[]), \
                patch.object(m, 'records', return_value={}), patch.object(m, 'restore'), \
                patch.object(m, 'read_sshd_backup', return_value=None), patch.object(m, 'check_access'), \
                patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()), \
                patch.object(m, 'run', side_effect=system), patch.object(m.subprocess, 'run'):
            m.back(state)
        self.assertEqual(state['last'], ['back', 'done'])
        self.assertFalse(m.JOURNAL.exists())

    def test_back_refuses_live_and_unreadable_handlers_before_displacement(self):
        import io
        busy = ('om-owner-requests@1.service loaded active running Request\n'
                'om-hermes-broker@2.service loaded activating start Broker\n'
                'om-gov-admission@3.service loaded deactivating stop Admission\n'
                'om-gov-credential@6.service loaded active running Credential\n'
                'om-secrets-broker@7.service loaded active running Broker\n'
                'om-secrets-relay@8.service loaded active running Relay\n'
                'ce-owner-requests@4.service loaded active running Old layout\n'
                'om-gov-admission-other@5.service loaded active running Other\n')
        with patch('sys.stderr', new_callable=io.StringIO) as log, patch.object(self.move.time, 'sleep') as delay, \
                patch.object(self.move.time, 'monotonic', side_effect=lambda: sum(c.args[0] for c in delay.call_args_list)):
            with self.assertRaisesRegex(ValueError, '30 minutes.*--back') as refused:
                self._undo_finished_move([], handlers=busy)
        self.assertIn('om-owner-requests@1.service', str(refused.exception))
        self.assertEqual(sum(c.args[0] for c in delay.call_args_list), 100)
        self.assertIn('Waiting up to 100 seconds for requests: om-owner-requests@1.service', log.getvalue())
        for name in ('om-gov-credential@6', 'om-secrets-broker@7', 'om-secrets-relay@8'):
            self.assertIn(name, log.getvalue())
        for name in ('om-owner-requests@1', 'om-hermes-broker@2', 'om-gov-admission@3'):
            self.assertIn(name, log.getvalue())
        self.assertNotIn('ce-owner-requests@4', log.getvalue())
        self.assertNotIn('om-gov-admission-other@5', log.getvalue())
        calls = []
        with self.assertRaisesRegex(ValueError, 'systemctl.*30 minutes.*--back'):
            self._undo_finished_move(calls, handlers=subprocess.CalledProcessError(1, 'systemctl'))
        self.assertEqual(sum('*' in args for args in calls), 2)

    def _slow_handler_read(self, *, undo, clears):
        m = self.move
        unit = ('om' if undo else 'ce') + '-owner-requests@9.service'
        now, expired, marks = [0.0], [], []
        state = {}

        def advance(seconds):
            now[0] += seconds

        def inventory(timeout):
            self.assertGreater(timeout, 0)
            # A full read takes 400 ms. At 95.2 s a single slow read can
            # exhaust its shortened allocation while a later read still fits.
            if timeout < 0.4 or (clears and not expired and now[0] >= 95):
                advance(timeout)
                expired.append(now[0])
                raise subprocess.TimeoutExpired('systemctl', timeout)
            advance(0.4)
            if clears and expired:
                return self.slice_view.return_value
            return self._service_row(unit)

        def record(current, step, outcome):
            current['last'] = [step, outcome]
            marks.append(outcome)

        with patch.object(m.time, 'monotonic', side_effect=lambda: now[0]), \
                patch.object(m.time, 'sleep', side_effect=advance), \
                patch.object(m, 'slice_inventory', side_effect=inventory), \
                patch.object(m, 'save', side_effect=record):
            if clears:
                m.check_admission_handlers(undo=undo, state=state)
                self.assertLess(now[0], 100)
                self.assertGreater(now[0], expired[0])
                self.assertEqual(marks, ['waiting', 'done'] if undo else [])
            else:
                with self.assertRaises(ValueError) as refusal:
                    m.check_admission_handlers(undo=undo, state=state)
                prefix = 'Return waiting for requests: ' if undo else 'Requests still busy: '
                self.assertIn(prefix + unit, str(refusal.exception))
                self.assertIn('repeat the same --back line' if undo else 'start again with the move line',
                              str(refusal.exception))
                self.assertAlmostEqual(now[0], 100)
                self.assertEqual(marks, ['waiting'] if undo else [])
        self.assertEqual(len(expired), 1)
        self.assertLess(expired[0], 100)

    def test_short_final_handler_timeout_preserves_names_in_both_directions(self):
        for undo in (False, True):
            with self.subTest(undo=undo):
                self._slow_handler_read(undo=undo, clears=False)

    def test_one_handler_timeout_then_a_clear_read_allows_progress(self):
        for undo in (False, True):
            with self.subTest(undo=undo):
                self._slow_handler_read(undo=undo, clears=True)

    def test_undo_handler_finishes_early_and_deadline_timeout_preserves_names(self):
        import io
        m = self.move
        busy = self._service_row('om-owner-requests@9.service')
        with patch.object(m, 'slice_inventory', side_effect=[busy, self.slice_view.return_value]), patch.object(m.time, 'sleep') as delay, \
                patch('sys.stderr', new_callable=io.StringIO) as log:
            m.check_admission_handlers(undo=True)
        delay.assert_called_once_with(1)
        self.assertNotIn('Still running during rollback', log.getvalue())
        for undo in (False, True):
            unit = 'om-owner-requests@9.service' if undo else 'ce-owner-requests@9.service'
            replies = [busy.replace('om-owner-requests@9.service', unit), subprocess.TimeoutExpired('systemctl', 1)]
            with self.subTest(undo=undo), patch.object(m, 'slice_inventory', side_effect=replies), \
                    patch.object(m.time, 'monotonic', side_effect=[0, 98, 99, 100]), \
                    patch.object(m.time, 'sleep'), patch('sys.stderr', new_callable=io.StringIO) as log:
                if undo:
                    with self.assertRaisesRegex(ValueError, unit + '.*30 minutes.*--back'):
                        m.check_admission_handlers(undo=True)
                else:
                    with self.assertRaisesRegex(ValueError, 'Requests still busy: ' + unit + '.*wait a few minutes'):
                        m.check_admission_handlers()
        with patch.object(m, 'slice_inventory', side_effect=subprocess.TimeoutExpired('systemctl', 5)), \
                self.assertRaises(subprocess.TimeoutExpired):
            m.check_admission_handlers()

    def test_finished_move_back_resets_only_failed_orca_and_rechecks_before_undo(self):
        import io
        unit = 'orca-serve.service'
        reset = ('systemctl', 'reset-failed', unit)
        read = ('systemctl', 'show', '-p', 'ActiveState', '--value', unit)
        for initial in ('failed', 'inactive', '', 'active', 'activating', 'deactivating', 'reloading'):
            calls = []
            with self.subTest(initial=initial), patch('sys.stderr', new_callable=io.StringIO) as log:
                if initial in ('failed', 'inactive', ''):
                    self._undo_finished_move(calls, orca=initial)
                    if initial == 'failed':
                        self.assertEqual(calls[:3], [read, reset, read])
                        self.assertRegex(log.getvalue(), r'Cleared failed state.*orca-serve\.service')
                    self.assertIn(('systemctl', 'enable', unit), calls)
                else:
                    with self.assertRaisesRegex(ValueError, r'sudo systemctl stop orca-serve\.service.*--back'):
                        self._undo_finished_move(calls, orca=initial)
                    self.assertEqual(calls, [read])
                self.assertEqual(calls.count(reset), int(initial == 'failed'))
                self.assertNotIn(('systemctl', 'start', unit), calls)
                self.assertNotIn(('systemctl', 'stop', unit), calls)
        for current in ('failed', 'active', 'activating', 'deactivating'):
            calls = []
            with self.subTest(after_reset=current):
                with self.assertRaisesRegex(ValueError, 'orca-serve.service'):
                    self._undo_finished_move(calls, orca='failed', after_reset=current)
                self.assertEqual(calls, [read, reset, read])

    def test_back_allows_finished_failed_sweeps_but_refuses_busy_ones(self):
        for unit in self.move.OM_SWEEPS:
            for current in ('failed', 'inactive', '', 'active', 'activating', 'deactivating'):
                calls = []
                with self.subTest(unit=unit, state=current):
                    if current in ('active', 'activating', 'deactivating'):
                        with self.assertRaisesRegex(ValueError, 'Scheduled job did not finish: ' + unit):
                            self._undo_finished_move(calls, sweep=unit, sweep_state=current)
                        self.assertNotIn(('systemctl', 'stop', unit), calls)
                    else:
                        self._undo_finished_move(calls, sweep=unit, sweep_state=current)
                        self.assertIn(('systemctl', 'reset-failed', unit), calls)

    def test_back_after_reboot_only_unlinks_abandoned_recorded_sockets(self):
        import io
        import socket
        m = self.move
        # This case creates a real listener and reads its kernel socket table.
        # _undo_finished_move already isolates the open-writer scan.
        self.enterContext(patch.object(m, 'PROC', pathlib.Path('/proc')))
        dead, mixed, old, unknown = [self.root / name for name in
                                     ('om-phone-api', 'om-admin', 'old', 'om-other')]
        for directory in (dead, mixed, old, unknown):
            directory.mkdir()
            with socket.socket(socket.AF_UNIX) as sock:
                sock.bind(str(directory / 'adb.sock'))
        (mixed / 'data').write_bytes(b'keep')
        (mixed / 'link').symlink_to(old / 'adb.sock')
        live = mixed / 'live socket'
        with socket.socket(socket.AF_UNIX) as listener, patch('sys.stderr', new_callable=io.StringIO) as log:
            listener.bind(str(live))
            listener.listen()
            self._undo_finished_move([], reboot_dirs=[mixed, dead])
            self.assertFalse(dead.exists())
            self.assertFalse((mixed / 'adb.sock').exists())
            self.assertTrue(live.is_socket())
            self.assertEqual((mixed / 'data').read_bytes(), b'keep')
            self.assertTrue((mixed / 'link').is_symlink())
            self.assertIn('Left non-empty tmpfiles directory after reboot: ' + str(mixed), log.getvalue())
        m._rmdir_tmpfiles([str(old)])
        self.assertTrue((old / 'adb.sock').is_socket())
        self.assertTrue((unknown / 'adb.sock').is_socket())
        with patch.object(m, 'PROC', self.root / 'missing-proc'):
            self._undo_finished_move([], reboot_dirs=[unknown])
        self.assertTrue((unknown / 'adb.sock').is_socket())

    def test_back_disables_orca_during_undo_and_never_rmdirs_unmoved_or_returned_old_dirs(self):
        import hashlib
        import io
        m = self.move
        bak_bytes = b'bak'
        bak_sha = hashlib.sha256(bak_bytes).hexdigest()

        # 1) Finished move -> --back interrupted right after back-disable disables orca-serve (never stops/starts it);
        #    finishing --back re-enables it; disabled-at-capture stays untouched.
        sub1 = self.root / 'hole1_orca'
        sub1.mkdir(parents=True)
        (self.root / 'before.tar').write_bytes(bak_bytes)
        sshd1 = sub1 / 'sshd_config'
        sshd1.write_text('Include /etc/ssh/sshd_config.d/*.conf\n')
        fake_proc1 = sub1 / 'proc'
        fake_proc1.mkdir()
        ctrl_calls = []
        orig_save = m.save

        def stop_after_back_disable(st, step, outcome):
            orig_save(st, step, outcome)
            if (step, outcome) == ('back-disable', 'done'):
                raise InterruptedError('stop after back-disable')

        def fake_run1(*args, **kw):
            if args[:2] == ('systemctl', 'show') and 'UnitFileState' in args:
                return 'enabled\n'
            return 'inactive\n'

        st1 = dict(
            commit='a' * 40, home=str(sub1), boot='boot-1',
            done=['access', 'login', 'stop', 'backup', 'files', 'install', 'enable', 'start'],
            attempted=['access', 'login', 'stop', 'backup', 'files', 'install', 'enable', 'start'],
            moves=[], absent_targets=[], accounts=[], branches=[], edits=[],
            access=[], units=[['ce-monitor.timer', 'om-monitor.timer']], targets=[], originals=[],
            active=['ce-monitor.timer'], enabled=['ce-monitor.timer'],
            keep_enabled=['orca-serve.service'], records={}, backup=bak_sha,
        )
        with patch.object(m, 'boot_id', return_value='boot-1'), \
                patch.object(m, 'PROC', fake_proc1), patch.object(m, 'SSH', sshd1), \
                patch.object(m, 'read_sshd_backup', return_value=(b'Include /etc/ssh/sshd_config.d/*.conf\n', 0o644)), \
                patch.object(m, 'control', side_effect=lambda act, us: ctrl_calls.append((act, list(us)))), \
                patch.object(m, 'restore'), patch.object(m, 'check_access'), \
                patch.object(m, 'records', return_value={}), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()), \
                patch.object(m, 'run', side_effect=fake_run1), \
                patch.object(m, 'save', side_effect=stop_after_back_disable), \
                patch('sys.stderr', new_callable=io.StringIO):
            with self.assertRaises(InterruptedError):
                m.back(st1)
        self.assertTrue(any(act == 'disable' and 'orca-serve.service' in us for act, us in ctrl_calls), ctrl_calls)
        self.assertFalse(any(act in ('stop', 'start') and 'orca-serve.service' in us for act, us in ctrl_calls), ctrl_calls)

        # Resume --back to completion -> orca-serve re-enabled (never started).
        ctrl_calls2 = []
        with patch.object(m, 'boot_id', return_value='boot-1'), \
                patch.object(m, 'PROC', fake_proc1), patch.object(m, 'SSH', sshd1), \
                patch.object(m, 'read_sshd_backup', return_value=(b'Include /etc/ssh/sshd_config.d/*.conf\n', 0o644)), \
                patch.object(m, 'control', side_effect=lambda act, us: ctrl_calls2.append((act, list(us)))), \
                patch.object(m, 'restore'), patch.object(m, 'check_access'), \
                patch.object(m, 'records', return_value={}), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()), \
                patch.object(m, 'run', side_effect=fake_run1), \
                patch('sys.stderr', new_callable=io.StringIO):
            m.back(st1)
        self.assertTrue(any(act == 'enable' and 'orca-serve.service' in us for act, us in ctrl_calls2), ctrl_calls2)
        self.assertFalse(any(act == 'start' and 'orca-serve.service' in us for act, us in ctrl_calls2), ctrl_calls2)

        # Unit disabled at capture (keep_enabled=[]) stays untouched throughout --back.
        ctrl_calls3 = []
        (self.root / 'before.tar').write_bytes(bak_bytes)
        st1_off = dict(st1, done=['access', 'login', 'stop', 'backup', 'files', 'install', 'enable', 'start'],
                       keep_enabled=[])
        st1_off.pop('reversing', None)
        with patch.object(m, 'boot_id', return_value='boot-1'), \
                patch.object(m, 'PROC', fake_proc1), patch.object(m, 'SSH', sshd1), \
                patch.object(m, 'read_sshd_backup', return_value=(b'Include /etc/ssh/sshd_config.d/*.conf\n', 0o644)), \
                patch.object(m, 'control', side_effect=lambda act, us: ctrl_calls3.append((act, list(us)))), \
                patch.object(m, 'restore'), patch.object(m, 'check_access'), \
                patch.object(m, 'records', return_value={}), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()), \
                patch.object(m, 'run', side_effect=fake_run1), \
                patch('sys.stderr', new_callable=io.StringIO):
            m.back(st1_off)
        self.assertFalse(any('orca-serve.service' in us for _, us in ctrl_calls3), ctrl_calls3)

        # 2a) Reboot BEFORE stop -> --back must NOT remove any live empty old folder from ce-*.conf.
        sub2 = self.root / 'hole2_prestop'
        tmpf_dir2 = sub2 / 'etc/tmpfiles.d'
        tmpf_dir2.mkdir(parents=True)
        live_empty = sub2 / 'var/lib/ce-dev/admin/relay'
        live_empty.mkdir(parents=True)
        ce_conf2 = tmpf_dir2 / 'ce-admin.conf'
        ce_conf2.write_text(f'd {live_empty} 2750 root root -\n')
        sshd2 = sub2 / 'sshd_config'
        sshd2.write_text('Include /etc/ssh/sshd_config.d/*.conf\n')
        fake_proc2 = sub2 / 'proc'
        fake_proc2.mkdir()
        st2 = dict(
            commit='a' * 40, home=str(sub2), boot='boot-1',
            done=['access', 'login'], attempted=['access', 'login'],
            moves=[[str(sub2 / 'var/lib/ce-dev'), str(sub2 / 'var/lib/om')]],
            absent_targets=[], accounts=[], branches=[], edits=[],
            access=[], units=[], targets=[], originals=[str(ce_conf2)],
            active=[], enabled=[], records={},
        )
        with patch.object(m, 'boot_id', return_value='boot-2'), \
                patch.object(m, 'TMPFILES', tmpf_dir2), \
                patch.object(m, 'PROC', fake_proc2), patch.object(m, 'SSH', sshd2), \
                patch.object(m, 'read_sshd_backup', return_value=(b'Include /etc/ssh/sshd_config.d/*.conf\n', 0o644)), \
                patch.object(m, 'control'), patch.object(m, 'check_access'), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()), \
                patch.object(m, 'run', return_value='inactive\n'), \
                patch('sys.stderr', new_callable=io.StringIO):
            m.back(st2)
        self.assertTrue(live_empty.is_dir(), 'live empty dir must NEVER be removed when stop/move was not attempted')

        # 2b) Preserve an unexpected collision intact, even if the child is empty.
        sub3 = self.root / 'hole2_half'
        tmpf_dir3 = sub3 / 'etc/tmpfiles.d'
        tmpf_dir3.mkdir(parents=True)
        returned_empty = sub3 / 'var/lib/ce-dev/admin/relay'
        returned_empty.mkdir(parents=True)
        recreated_old_sub = sub3 / 'etc/ce-dev/admin'
        recreated_old_sub.mkdir(parents=True)
        moved_etc_om = sub3 / 'etc/om'
        moved_etc_om.mkdir(parents=True)
        (moved_etc_om / 'real.toml').write_text('ok = true\n')
        om_st = moved_etc_om.lstat()
        ce_conf3 = tmpf_dir3 / 'ce-admin.conf'
        ce_conf3.write_text(f'd {returned_empty} 2750 root root -\nd {recreated_old_sub} 0755 root root -\n')
        sshd3 = sub3 / 'sshd_config'
        sshd3.write_text('Include /etc/ssh/sshd_config.d/*.conf\n')
        fake_proc3 = sub3 / 'proc'
        fake_proc3.mkdir()
        (self.root / 'before.tar').write_bytes(bak_bytes)
        st3 = dict(
            commit='a' * 40, home=str(sub3), boot='boot-1',
            done=['access', 'login', 'stop', 'backup',
                  'move:' + str(sub3 / 'var/lib/ce-dev'), 'move:' + str(sub3 / 'etc/ce-dev'),
                  'back-move:' + str(sub3 / 'var/lib/ce-dev')],
            attempted=['access', 'login', 'stop', 'backup',
                       'move:' + str(sub3 / 'var/lib/ce-dev'), 'move:' + str(sub3 / 'etc/ce-dev')],
            moves=[
                [str(sub3 / 'var/lib/ce-dev'), str(sub3 / 'var/lib/om'), 1, 2],
                [str(sub3 / 'etc/ce-dev'), str(moved_etc_om), om_st.st_dev, om_st.st_ino],
            ],
            absent_targets=[], accounts=[], branches=[], edits=[],
            access=[], units=[], targets=[], originals=[str(ce_conf3)],
            active=[], enabled=[], records={}, backup=bak_sha,
        )
        import json
        collision = recreated_old_sub.stat().st_ino
        save = m.save

        def cut_before_done(state, step, outcome):
            if step == 'back-move:' + str(sub3 / 'etc/ce-dev') and outcome == 'done':
                raise InterruptedError('rename durable, done not saved')
            save(state, step, outcome)

        with patch.object(m, 'boot_id', return_value='boot-2'), \
                patch.object(m, 'TMPFILES', tmpf_dir3), \
                patch.object(m, 'PROC', fake_proc3), patch.object(m, 'SSH', sshd3), \
                patch.object(m, 'read_sshd_backup', return_value=(b'Include /etc/ssh/sshd_config.d/*.conf\n', 0o644)), \
                patch.object(m, 'control'), patch.object(m, 'restore'), \
                patch.object(m, 'check_access'), patch.object(m, 'records', return_value={}), \
                patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()), \
                patch.object(m, 'run', return_value='inactive\n'), \
                patch('sys.stderr', new_callable=io.StringIO) as log:
            with patch.object(m, 'save', side_effect=cut_before_done), self.assertRaises(InterruptedError):
                m.back(st3)
            saved = json.loads(m.JOURNAL.read_bytes())
            m.back(saved)
        self.assertTrue(returned_empty.is_dir(), 'already-returned empty dir must stay on second --back')
        self.assertEqual((sub3 / 'etc/ce-dev/real.toml').read_text(), 'ok = true\n')
        aside, = (sub3 / 'etc').glob('.os-back-aside-*')
        self.assertEqual((aside / 'admin').stat().st_ino, collision)
        self.assertEqual(saved['aside'], [[str(recreated_old_sub.parent), str(aside)]])
        self.assertIn(str(aside), log.getvalue())
        self.assertEqual(log.getvalue().count('Moved recreated path aside:'), 1)


    def test_a8_writer_permission_failure_is_not_an_empty_inventory(self):
        import os
        (self.task_proc / str(os.getpid() + 1)).mkdir()
        with patch.object(os, 'readlink', side_effect=PermissionError('unreadable writer')), \
                self.assertRaisesRegex(PermissionError, 'unreadable writer'):
            self.move.open_writers([self.root / 'live'])

    def _a8_state(self):
        import hashlib
        import os
        m = self.move
        self.enterContext(patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()))
        self.enterContext(patch.object(m, 'PROC', self.proc))
        self.enterContext(patch.object(m, 'TMPFILES', self.root / 'etc/tmpfiles.d'))
        self.enterContext(patch.object(m, 'DATA', self.root / 'var/lib/om'))
        self.enterContext(patch.object(m, 'ROLES', self.root / 'var/lib/ce-dev/admin/roles'))
        self.enterContext(patch.object(m, 'SSH', self.root / 'ssh/sshd_config'))
        self.enterContext(patch.object(m, 'UNITS', self.root / 'units'))
        self.enterContext(patch.object(m.om_kit, '_owned', side_effect=lambda p, d: p.is_relative_to(self.root) and not p.is_symlink()))
        self.enterContext(patch.object(m, 'run', return_value=''))
        self.enterContext(patch.object(m, 'boot_id', return_value='second'))
        self.enterContext(patch.object(m, 'check_hermes_build_network', return_value=[]))
        self.enterContext(patch.object(m, 'check_open_ops', return_value=[]))
        self.enterContext(patch.object(m, 'check_access'))
        m.TMPFILES.mkdir(parents=True)
        (self.root / 'before.tar').write_bytes(b'archive')
        (self.proc / str(os.getpid())).mkdir()
        (self.proc / str(os.getpid()) / 'stat').write_text('0 (python) ' + '0 ' * 20)
        return dict(commit='a' * 40, home=str(self.root), owner='demo', approved=m.today(),
                    done=['access', 'login'], attempted=['access', 'login'], boot='first',
                    original_login=[os.getpid(), '0'], moves=[], absent_targets=[], edits=[], accounts=[],
                    active=[], enabled=[], units=[], originals=[], targets=[], access=[], branches=[],
                    records={}, backup=hashlib.sha256(b'archive').hexdigest())

    def _record_layout(self, state, root, pairs):
        import hashlib
        m = self.move
        home, var = root / 'home/demo', root / 'var/lib/ce-dev'
        moves = []
        for a, b in pairs:
            a, b = root / a.relative_to('/'), root / b.relative_to('/')
            a.mkdir(parents=True)
            moves.append([str(a), str(b)])
        for path in (var / 'admin/watch.json', var / 'admin/owner-requests/request.json',
                     var / 'monitor/state.json', var.with_name('ce-telegram') / 'offset.json',
                     home / '.local/state/pod/entry.json'):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('{"value":1}\n')
        creator = m.TMPFILES / 'ce-admin.conf'
        creator.write_bytes(b'original')
        (m.BASE / 'before.tar').write_bytes(b'archive')
        state.update(home=str(home), moves=moves, boot='second',
                     creators=[{str(creator): hashlib.sha256(b'original').hexdigest()}, {}])
        return var

    def _record_mount(self, root, state, ports):
        """All roots include Downloads. Model its committed mount through stop and return."""
        import json
        import os
        from functools import partial
        import om_browser_download_cap as cap
        m = self.move
        old, new = (pathlib.Path(state['home']) / 'Downloads' / name for name in ('ce-browser', 'om-browser'))
        unit = r'home-demo-Downloads-ce\x2dbrowser.mount'
        image = root / 'home/.ce-browser-downloads/downloads.img'
        drops = tuple(root / p.relative_to('/') for p in cap.DROPIN_PATHS)
        ports.enter_context(patch.object(m, 'OLD', root / 'etc/ce-dev'))
        ports.enter_context(patch.multiple(cap, MOUNTPOINT=new, MOUNT_UNIT=unit.replace('-ce', '-om'),
                                           IMAGE_PATH=root / 'home/.om-browser-downloads/downloads.img', DROPIN_PATHS=drops))
        state.update(download_mount=[str(old), str(new)], units=[[unit, cap.MOUNT_UNIT]], active=[unit])
        (m.OLD / 'browser-download-cap.json').write_text(json.dumps(dict(
            schema=1, kind='ce-browser-download-cap', state='active', limit_bytes=cap.LIMIT_BYTES,
            mountpoint=str(old), image_path=str(image), mount_unit=unit, activated_at_unix=1)))
        for path in drops:
            drop = root / 'etc/systemd/system' / path.parent.name.replace('om-', 'ce-') / 'ce-download-cap.conf'
            drop.parent.mkdir(parents=True)
            drop.write_text(cap.dropin_text(mountpoint=old, mount_unit=unit))
        inspect = partial(cap._inspect_dropins, trusted_uid=os.getuid(), boundary=root)
        ports.enter_context(patch.object(cap, '_inspect_dropins', new=inspect))
        mounted = True
        def system(*args, **kwargs):
            nonlocal mounted
            if args[0] == 'systemctl' and unit in args:
                if args[1] == 'show':
                    return 'active' if mounted else 'inactive'
                if args[1] in ('start', 'stop'):
                    mounted = args[1] == 'start'
            return ''
        ports.enter_context(patch.object(m, 'run', new=system))
        ports.enter_context(patch.object(os.path, 'ismount', new=lambda p: mounted and pathlib.Path(p) == old))

    def test_record_identity_across_every_layout_move_and_return_boundary(self):
        import copy
        import io
        import json
        import shutil
        from contextlib import ExitStack
        m, template = self.move, self._a8_state()
        pairs = list(m.paths('/home/demo'))
        saved = {'/usr/local/lib/ce-dev': '/usr/local/lib/.os-before-move', '/opt/ce-hermes': '/opt/.os-before-hermes'}
        pairs = [(a, pathlib.Path(saved.get(str(a), b))) for a, b in pairs]
        groups = {'monitor', 'owner-requests', 'pod', 'telegram', 'watch.json'}
        class Break(BaseException):
            pass
        save = m.save
        def checkpoint(state, step, outcome):
            # Persist the pending checkpoint. An effect can land before its done write.
            state['last'] = [step, outcome]
            if step == cut and outcome == 'pending':
                save(state, step, outcome)
                if not after:
                    raise Break
            if step == cut and outcome == 'done':
                raise Break
            if (step, outcome) == ('back', 'done'):
                save(state, step, outcome)
        def remap(p):
            return var if str(p) == '/var/lib/ce-dev' else pathlib.Path(p)
        for index, (source, _) in enumerate(pairs):
            for reversing in (False, True):
                for after in (False, True):
                    for reboot in (False, True):
                        with self.subTest(path=source, reverse=reversing, effect=after, reboot=reboot), \
                                tempfile.TemporaryDirectory(dir=self.root) as tmp:
                            root, state = pathlib.Path(tmp), copy.deepcopy(template)
                            var = self._record_layout(state, root, pairs)
                            cut = ('back-move:' if reversing else 'move:') + state['moves'][index][0]
                            expected = m.records(state['home'], var)
                            self.assertEqual(set(expected), groups)
                            with ExitStack() as ports, patch.object(m, 'Path', new=remap), patch.object(m, 'DATA', var.with_name('om')), \
                                    patch.object(m, 'save', new=checkpoint), patch.object(m, 'backup'), \
                                    patch.object(m.om_settings, 'load', side_effect=Break), \
                                    patch('sys.stderr', new_callable=io.StringIO):
                                self._record_mount(root, state, ports)
                                with self.assertRaises(Break):
                                    m.forward(state, {})
                                if reversing:
                                    with self.assertRaises(Break):
                                        m.back(state)
                                pending = json.loads(m.JOURNAL.read_bytes())
                                self.assertEqual(pending['last'], [cut, 'pending'])
                                if reboot:
                                    shutil.rmtree(root / 'run')
                                    for pair in pending['moves']:
                                        pair[2] += 1  # device numbers from the earlier boot
                                cut = None
                                with patch.object(m, 'boot_id', return_value='third' if reboot else 'second'), \
                                        patch.object(m, '_is_run_path', new=lambda p: pathlib.Path(p).is_relative_to(root / 'run')):
                                    m.back(pending)
                                self.assertEqual(pending['last'], ['back', 'done'])
                                self.assertFalse(m.JOURNAL.exists())
                                self.assertEqual(pending['records'], expected)
                                self.assertEqual(pending['back_records'], expected)
                                self.assertEqual(m.records(state['home'], var), expected)

    def test_occupied_forward_destination_returns_once_without_borrowing_stray_records(self):
        import copy
        import io
        import json
        m, template = self.move, self._a8_state()
        pairs = [(a, b) for a, b in m.paths('/home/demo') if str(a) in (
            '/home/ce-dev-phone', '/var/lib/ce-dev', '/var/lib/ce-telegram')]
        for collision in ('om', 'om-telegram', 'phone-store'):
            with self.subTest(collision=collision):
                root, state = self.root / collision, copy.deepcopy(template)
                var = self._record_layout(state, root, pairs)
                expected = m.records(state['home'], var)
                old_phone, new_phone = root / 'home/ce-dev-phone', root / 'home/om-phone'
                store = old_phone / 'store'
                store.mkdir()
                (store / 'original').write_text('saved')
                saved = '.os-before-phone-store'
                state['phone_store'] = [str(store), str(new_phone / 'store'), str(new_phone / saved)]
                stray = old_phone / saved if collision == 'phone-store' else var.with_name(collision)
                stray.mkdir()
                (stray / 'offset.json').write_text('unrelated')
                identity = stray.stat().st_ino
                def remap(p):
                    return var if str(p) == '/var/lib/ce-dev' else pathlib.Path(p)
                with patch.object(m, 'Path', new=remap), patch.object(m, 'DATA', var.with_name('om')), \
                        patch.object(m, 'backup'), patch('sys.stderr', new_callable=io.StringIO) as log:
                    with self.assertRaisesRegex(ValueError, 'Occupied target'):
                        m.forward(state, {})
                    pending = json.loads(m.JOURNAL.read_bytes())
                    log.seek(0)
                    log.truncate()
                    m.back_preflight(pending, set(pending['attempted']))
                    self.assertNotIn(stray.name, log.getvalue())
                    m.back(pending)
                    named = new_phone / saved if collision == 'phone-store' else stray
                    self.assertEqual(log.getvalue().count(str(named)), 1)
                    self.assertEqual(pending['back_records'], expected)
                    self.assertEqual(m.records(state['home'], var), expected)
                    self.assertEqual(pending['last'], ['back', 'done'])
                    self.assertFalse(m.JOURNAL.exists())
                self.assertEqual(stray.stat().st_ino, identity)
                self.assertEqual((stray / 'offset.json').read_text(), 'unrelated')
                self.assertEqual((store / 'original').read_text(), 'saved')

    def test_forward_replay_does_not_accept_a_replaced_source_or_unproven_destination(self):
        m = self.move
        a, b = self.root / 'old', self.root / 'new'
        a.mkdir()
        ident = a.stat().st_dev, a.stat().st_ino
        m.rename(a, b, *ident)
        a.mkdir()
        with self.assertRaisesRegex(ValueError, 'Unexpected source'):
            m.rename(a, b, *ident)
        b.rename(self.root / 'elsewhere')
        b.mkdir()
        for inspect in (False, True):
            with self.assertRaisesRegex(ValueError, 'Unexpected source'):
                m.rename(b, a, *ident, aside=[], inspect_only=inspect)

    def test_snapshot_checks_both_record_identities_and_restore_detects_real_change(self):
        import copy
        import errno
        m, template = self.move, self._a8_state()
        pairs = [(a, b) for a, b in m.paths('/home/demo') if str(a) in ('/var/lib/ce-dev', '/var/lib/ce-telegram')]
        for case in ('stray', 'missing', 'unreadable', 'incomplete', 'changed', 'recreated'):
            with self.subTest(case=case):
                root, state = self.root / case, copy.deepcopy(template)
                var = self._record_layout(state, root, pairs)
                telegram = var.with_name('ce-telegram')
                def remap(p):
                    return var if str(p) == '/var/lib/ce-dev' else pathlib.Path(p)
                with patch.object(m, 'Path', new=remap), patch.object(m, 'DATA', var.with_name('om')):
                    m.quiesce(state)
                    state['done'] += ['stop', 'backup', 'creators-off']
                    state['attempted'] = state['done'].copy()
                    if case == 'recreated':
                        for a, b, dev, ino in state['moves']:
                            m.rename(pathlib.Path(a), pathlib.Path(b), dev, ino)
                            state['attempted'].append('move:' + a)
                            pathlib.Path(a).mkdir()
                            (pathlib.Path(a) / 'extra').write_text('keep')
                        m.back(state)
                        self.assertEqual(state['back_records'], state['records'])
                        self.assertEqual(len(state['aside']), 2)
                        for _, path in state['aside']:
                            self.assertEqual((pathlib.Path(path) / 'extra').read_text(), 'keep')
                    elif case == 'stray':
                        for _, b, *_ in state['moves']:
                            pathlib.Path(b).mkdir()
                            (pathlib.Path(b) / 'extra').write_text('keep')
                        m.back(state)
                        self.assertEqual(state['back_records'], state['records'])
                        for _, b, *_ in state['moves']:
                            self.assertEqual((pathlib.Path(b) / 'extra').read_text(), 'keep')
                    elif case == 'changed':
                        restore = m.restore
                        def mutate(current):
                            (telegram / 'offset.json').write_text('{"value":2}\n')
                            restore(current)
                        with patch.object(m, 'restore', new=mutate), self.assertRaisesRegex(ValueError, 'Saved records changed'):
                            m.back(state)
                        self.assertEqual(state['last'], ['back-restore', 'pending'])
                    else:
                        original = pathlib.Path.lstat
                        def metadata(p):
                            if case == 'unreadable' and p == telegram.with_name('om-telegram'):
                                raise PermissionError(errno.EACCES, 'refused', str(p))
                            return original(p)
                        if case == 'missing':
                            telegram.rename(root / 'displaced')
                            telegram.mkdir()
                        if case == 'incomplete':
                            del state['moves'][1][2:]
                        with patch.object(pathlib.Path, 'lstat', new=metadata), \
                                self.assertRaisesRegex((OSError, ValueError), 'telegram'):
                            m.back(state)
                        self.assertNotIn('back-records', state['done'])

    def test_a9_interrupted_policy_writer_keeps_each_launcher_directory_intact(self):
        import json
        import os
        import om_browser_launch as launch
        import om_install
        m, state = self.move, self._a8_state()
        old, new = self.root / 'etc/ce-dev', self.root / 'etc/om'
        original = old / 'browser-policies'
        original.mkdir(parents=True)
        (original / 'ce-browser.json').write_text('{}')
        (original / 'ce-cert-window.json').write_text(om_install.CERT_WINDOW_CLOSED)
        (original / '.ce-browser.json.previous').write_text('old writer')
        before, folder_id = m.fingerprint(original), original.stat()
        state.update(moves=[[str(old), str(new), old.stat().st_dev, old.stat().st_ino]], ledger={},
                     originals=[str(original / 'ce-browser.json'), str(original / 'ce-cert-window.json')],
                     targets=[str(new / 'browser-policies' / n) for n in ('om-browser.json', 'ce-cert-window.json')])
        step = 'move:' + str(old)
        m.once(state, step, lambda: m.rename(old, new, *state['moves'][0][2:]))
        policy = new / 'browser-policies/om-browser.json'
        with patch.object(m, 'OLD', old), patch.object(m, 'NEW', new), patch.object(m, 'records', return_value={}), \
                patch.object(m, 'read_sshd_backup', return_value=(b'original', 0o600)), patch.object(m, 'publish_ssh'), \
                patch.object(m.om_manage, 'STATE', self.root / 'install-files.json'):
            m.once(state, 'files', lambda: m.prepare_files(state))
            state['attempted'].append('install')
            m.save(state, 'install', 'pending')
            pid = os.fork()
            if not pid:
                try:
                    replace = os.replace
                    def cut(src, dst):
                        if dst == policy:
                            os._exit(73)
                        return replace(src, dst)
                    with patch.object(os, 'replace', new=cut):
                        m.om_manage.managed_write(policy, '{"policy":true}')
                finally:
                    os._exit(2)
            self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 73)
            sibling, = policy.parent.glob('.om-browser.json.*')
            with patch.object(launch, 'CHROMIUM_POLICY', policy):
                accepted = launch.policy_folder_in_place(trusted_uid=os.getuid())
            m.back(json.loads(m.JOURNAL.read_bytes()))
        with patch.object(launch, 'CHROMIUM_POLICY', original / 'ce-browser.json'):
            self.assertTrue(launch.policy_folder_in_place(trusted_uid=os.getuid()))
        self.assertTrue(accepted)
        self.assertEqual(m.fingerprint(original), before)
        self.assertTrue(os.path.samestat(folder_id, original.stat()))
        self.assertEqual((folder_id.st_uid, folder_id.st_gid, folder_id.st_mode),
                         (original.stat().st_uid, original.stat().st_gid, original.stat().st_mode))
        preserved, = self.root.rglob(sibling.name)
        self.assertNotEqual(preserved.parent, original)
        self.assertEqual(preserved.read_text(), '{"policy":true}')

    def _listener_return(self, *, initially_active=True, shared=False, crash=False, stop_fault=None):
        import json
        m, state = self.move, self._a8_state()
        class Death(BaseException):
            pass
        service = 'ce-browser-controller.service' if shared else 'ce-dev-phone.service'
        listeners = ['ce-browser-ui.socket', 'ce-browser-ui-tls.socket'] if shared else ['ce-dev-phone.socket']
        template, instance = 'ce-owner-requests.socket', 'ce-owner-requests@7.service'
        sockets = [*listeners, template]
        active = sockets + ([service] if initially_active else [])
        state.update(boot='second', active=active.copy(), units=[[u, m.mapped(u)] for u in (*sockets, service)])
        running = {*sockets, service, instance}
        stops, starts = [], []
        armed = False
        def guard(current, phase):
            nonlocal armed
            current.setdefault('guard', {'name': 'os-move-' + 'a' * 24, 'dirs': []})
            armed = phase == 'services'
            m.save(current, 'guard-' + phase, 'done')
        def report(unit):
            row = self._service_row(unit, 'active' if unit in running else 'inactive')
            if unit in listeners:
                return row + f'Accept=no\nTriggers={service}\n'
            if unit == template:
                return row + f'Accept=yes\nTriggers={instance}\n'
            return row
        def system(*args, **kw):
            nonlocal stop_fault
            if args[:2] == ('systemctl', 'show'):
                if '*' in args:
                    return '\n'.join(report(u) for u in sorted(running))
                units = [u for u in args[2:] if u.endswith(('.socket', '.service'))]
                if '--value' in args:
                    return 'active' if units[-1] in running else 'inactive'
                return '\n'.join(report(u) for u in units)
            if args[:2] == ('systemctl', 'stop'):
                self.assertTrue(armed)
                self.assertNotIn(instance, args)
                if service in args:
                    stops.extend(u for u in args if u == service)
                    if stop_fault == 'error':
                        stop_fault = None
                        raise subprocess.CalledProcessError(1, args)
                    running.remove(service)
                    if stop_fault == 'death':
                        stop_fault = None
                        raise Death
                running.difference_update(args[2:])
            if args[:2] == ('systemctl', 'start'):
                self.assertFalse(armed)
                if service in running and any(u in args and u not in running for u in listeners):
                    raise subprocess.CalledProcessError(1, args, stderr='service already active')
                starts.append(set(args[2:]))
                running.update(args[2:])
            return ''
        def interrupt(**kw):
            self.assertTrue(armed)
            self.assertTrue(running.isdisjoint(sockets))
            self.assertIn(service, running)
            if crash:
                raise Death
            raise ValueError('refusal after socket stop')
        with patch.object(m, 'run', new=system), patch.object(m, 'start_guard', new=guard), \
                patch.object(m, 'slice_inventory', new=self.real_inventory), \
                patch.object(m, 'check_admission_handlers', side_effect=interrupt):
            if crash:
                with self.assertRaises(Death):
                    m.forward(state, {})
                m.boot_id.return_value = 'third'
                if stop_fault:
                    with self.assertRaises(Death) if stop_fault == 'death' else self.assertRaisesRegex(ValueError, service):
                        m.back(json.loads(m.JOURNAL.read_bytes()))
                    self.assertTrue(armed)
                    self.assertTrue(m.JOURNAL.exists())
                m.back(json.loads(m.JOURNAL.read_bytes()))
            else:
                with self.assertRaisesRegex(ValueError, 'refusal after socket stop'):
                    m.forward(state, {})
        self.assertEqual(starts, [set(active)])
        self.assertEqual(running, {*active, instance})
        self.assertFalse(m.JOURNAL.exists())
        return stops

    def test_listener_return_restores_initially_running_service(self):
        self.assertEqual(self._listener_return(), ['ce-dev-phone.service'])

    def test_listener_return_does_not_restart_late_service(self):
        self.assertEqual(self._listener_return(initially_active=False), ['ce-dev-phone.service'])

    def test_listener_return_after_death_and_reboot(self):
        self.assertEqual(self._listener_return(crash=True), ['ce-dev-phone.service'])

    def test_listener_return_stops_shared_trigger_once(self):
        self.assertEqual(self._listener_return(shared=True), ['ce-browser-controller.service'])

    def test_listener_return_retries_failed_stop_with_guard_armed(self):
        self.assertEqual(self._listener_return(crash=True, stop_fault='error'), ['ce-dev-phone.service'] * 2)

    def test_listener_return_replays_death_between_stop_and_lift(self):
        self.assertEqual(self._listener_return(crash=True, stop_fault='death'), ['ce-dev-phone.service'])

    def test_a9_late_phone_service_from_real_listener_stops_before_snapshot(self):
        m, state = self.move, self._a8_state()
        text = (m.TREE / 'kit/templates/om-phone.service').read_text()
        self.assertIn('Sockets=om-phone.socket', text)
        self.assertNotIn('PartOf=om-phone.socket', text)
        sock, service = 'ce-dev-phone.socket', 'ce-dev-phone.service'
        state.update(active=[sock], units=[[sock, 'om-phone.socket'], [service, 'om-phone.service']])
        running = {sock, service}
        def control(action, names):
            if action == 'stop':
                running.difference_update(names)
        def active(unit):
            return 'active' if unit in running else 'inactive'
        def inventory(*args):
            return '\n\n'.join(f'Id={u}\nSlice=system.slice\nActiveState={active(u)}\nJob=' for u in (sock, service))
        self.slice_view.side_effect = inventory
        with patch.object(m, 'control', new=control), patch.object(m, 'unit_active', new=active), \
                patch.object(m, 'records', side_effect=lambda *a: self.assertFalse(running) or {}):
            m.quiesce(state)
        self.assertEqual(state['active'], [sock])

    def test_a9_displaced_old_directory_and_returned_hermes_home_refuse_writers(self):
        import copy
        m, template = self.move, self._a8_state()
        pid = self.proc / '4432'
        (pid / 'fd').mkdir(parents=True)
        (pid / 'comm').write_text('shell')
        for restored in (False, True):
            for kind in ('cwd', 'fd/3'):
                with self.subTest(restored=restored, kind=kind):
                    root, state = self.root / f'run-{restored}-{kind[0]}', copy.deepcopy(template)
                    old, new = root / 'ce-hermes', root / 'om-hermes'
                    old.mkdir(parents=True)
                    new.mkdir()
                    source = old if restored else new
                    marker = old / 'data'
                    marker.write_text('unrelated live data')
                    (pid / kind).unlink(missing_ok=True)
                    (pid / ('fd/3' if kind == 'cwd' else 'cwd')).unlink(missing_ok=True)
                    (pid / kind).symlink_to(old if kind == 'cwd' else marker)
                    (m.BASE / 'before.tar').write_bytes(b'archive')
                    state.update(moves=[[str(old), str(new), source.stat().st_dev, source.stat().st_ino]],
                                 hermes_backup=[str(old)])
                    state['attempted'] += ['stop', 'move:' + str(old), 'files', 'install']
                    if restored:
                        state['done'].append('back-move:' + str(old))
                    with patch.object(m, 'restore') as restore, patch.object(m, 'records', return_value={}), \
                            self.assertRaisesRegex(ValueError, '4432.*shell'):
                        m.back(state)
                    restore.assert_not_called()
                    self.assertEqual(marker.read_text(), 'unrelated live data')
                    (pid / kind).unlink()

    def test_a9_admission_reactivated_after_drain_or_job_waiting_refuses_before_backup(self):
        m, template = self.move, self._a8_state()
        self.assertIn('om-hermes-broker.socket', (m.TREE / 'kit/templates/om-hermes.service').read_text())
        sock, handler = 'ce-hermes-broker.socket', 'ce-hermes-broker@11.service'
        template.update(active=[sock], units=[[sock, 'om-hermes-broker.socket']])
        self.enterContext(patch.object(m, 'HANDLER_WAIT', 0))
        for unit, active, job in [(sock, 'active', ''), (handler, 'inactive', '33')]:
            with self.subTest(unit=unit):
                drained = []
                def inventory(*args):
                    return (f'Id={unit}\nSlice=system.slice\nActiveState={active}\nJob={job}'
                            if drained else 'Id=system.slice\nActiveState=active\nJob=')
                self.slice_view.side_effect = inventory
                with patch.object(m, 'check_admission_handlers', side_effect=lambda **kw: drained.append(True)), \
                        patch.object(m, 'records') as records, self.assertRaisesRegex(ValueError, unit):
                    m.quiesce(template)
                records.assert_not_called()

    def test_a9_replayed_installed_cleanup_never_follows_reused_root(self):
        import copy
        import om_install
        m, template = self.move, self._a8_state()
        self.assertIn('managed_write(str(AUTHORITY)', pathlib.Path(om_install.__file__).read_text())
        for recorded in (False, True):
            with self.subTest(done=recorded):
                root, state = self.root / str(recorded), copy.deepcopy(template)
                old, new = root / 'etc/ce-dev', root / 'etc/om'
                old.mkdir(parents=True)
                identity = old.stat()
                (old / 'AGENTS.md').write_text('saved')
                (m.BASE / 'before.tar').write_bytes(b'archive')
                m.rename(old, new, identity.st_dev, identity.st_ino)
                m.rename(new, old, identity.st_dev, identity.st_ino, aside=[])
                new.mkdir()
                stranger = new / 'AGENTS.md'
                stranger.write_text('foreign')
                foreign = stranger.stat()
                state.update(moves=[[str(old), str(new), identity.st_dev, identity.st_ino]], targets=[str(stranger)])
                state['attempted'] += ['stop', 'move:' + str(old), 'files', 'install']
                state['reversing'] = list(state['attempted'])
                state['done'] += ['back-stop', 'back-records']
                if recorded:
                    state['done'].append('back-move:' + str(old))
                with patch.object(m, 'restore'), patch.object(m, 'records', return_value={}):
                    m.back(state)
                self.assertEqual(state['last'], ['back', 'done'])
                self.assertEqual(stranger.read_text(), 'foreign')
                self.assertEqual(stranger.stat().st_ino, foreign.st_ino)
                self.assertEqual((old / 'AGENTS.md').read_text(), 'saved')

    def test_a9_only_one_descriptor_mutation_helper_and_no_unbounded_handlers(self):
        import ast
        import re
        m = self.move
        functions = [node for node in ast.walk(ast.parse(pathlib.Path(m.__file__).read_text()))
                     if isinstance(node, ast.FunctionDef)]
        mutations = {'unlink', 'remove', 'rmdir', 'rename', 'replace', '_renameat2', '_renameat2_exchange'}
        calls = {fn.name for fn in functions for call in ast.walk(fn)
                 if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                 and call.func.attr in mutations and (call.func.attr not in ('replace', 'remove') or
                     isinstance(call.func.value, ast.Name) and call.func.value.id == 'os')}
        self.assertEqual(calls, {'mutate'})
        for pattern in m.admission_patterns(undo=True):
            unit = m.TREE / 'kit/templates' / pattern.replace('@*.', '@.')
            limit = re.search(r'^RuntimeMaxSec=(\d+)$', unit.read_text(), re.M)
            self.assertIsNotNone(limit, unit)
            self.assertTrue(0 < int(limit[1]) <= 1800, unit)

    def test_a9_handler_refusal_rechecks_on_return_even_after_back_stop(self):
        import copy
        import json
        m, template = self.move, self._a8_state()
        sock = 'om-owner-requests.socket'
        m.UNITS.mkdir()
        (m.UNITS / sock).touch()
        template.update(units=[['ce-owner-requests.socket', sock]])
        template['attempted'] += ['stop', 'creators-off', 'files', 'install']
        self.enterContext(patch.object(m, 'HANDLER_WAIT', 0))
        unit = 'om-owner-requests@7.service'
        for already in (False, True):
            with self.subTest(already_stopped=already):
                state = copy.deepcopy(template)
                (m.BASE / 'before.tar').write_bytes(b'archive')
                if already:
                    state['done'].append('back-stop')
                with patch.object(m, 'slice_inventory', return_value=self._service_row(unit)), patch.object(m, 'restore') as restore:
                    with self.assertRaisesRegex(ValueError, unit + '.*30 minutes.*--back'):
                        m.back(state)
                    restore.assert_not_called()
                pending = json.loads(m.JOURNAL.read_bytes())
                self.assertEqual(pending['last'], ['back-requests', 'waiting'])
                with patch.object(m, 'restore'):
                    m.back(pending)
                self.assertFalse(m.JOURNAL.exists())

    def test_a9_forward_busy_before_retirement_never_waits_on_return(self):
        m, state = self.move, self._a8_state()
        sock = 'ce-owner-requests.socket'
        state.update(boot='second', active=[sock], units=[[sock, 'om-owner-requests.socket']])
        calls = []
        def system(*args, **kw):
            calls.append(args)
            if '*' in args:
                return self._service_row('ce-owner-requests@7.service')
            return ''
        with patch.object(m, 'HANDLER_WAIT', 0), patch.object(m, 'run', new=system), \
                patch.object(m, 'slice_inventory', new=self.real_inventory):
            with self.assertRaisesRegex(ValueError, 'Requests still busy'):
                m.forward(state, {})
        self.assertEqual(state['last'], ['back', 'done'])
        self.assertFalse(m.JOURNAL.exists())
        self.assertIn(('systemctl', 'start', sock), calls)
        self.assertEqual(sum('*' in c for c in calls), 1)

    def test_a9_guard_replays_across_death_and_exempts_recovery(self):
        import json
        m, state = self.move, self._a8_state()
        directory = m.UNITS
        directory.mkdir()
        other = directory / 'om-phone.service.d/owner.conf'
        other.parent.mkdir()
        other.write_text('[Service]\n')
        state['attempted'].append('stop')
        def show(*args, **kw):
            if 'show' in args:
                return '\n\n'.join(f'Id={unit}\nDropInPaths=' + ' '.join(map(str, sorted(
                    (directory / (unit.replace('@osmove.', '@.') + '.d')).glob('*.conf'))))
                    for unit in args if unit.endswith(('.socket', '.timer', '.path', '.service')))
            return ''
        with patch.object(m, 'checked_dir'), patch.object(m, 'run', new=show), \
                patch.object(m, 'start_guard', new=self.real_guard):
            for phase in ('triggers', 'services'):
                m.start_guard(state, phase)
                state = json.loads(m.JOURNAL.read_bytes())
            guards = list(directory.glob('*.d/*os-move*.conf'))
            units = {p.parent.name[:-2] for p in guards}
            for name in ('ce-dev-phone.service', 'om-phone.socket', 'om-hermes-broker@.service',
                         'ce-monitor.timer', 'om-projection.path', 'orca-serve.service'):
                self.assertIn(name, units)
            for name in ('sshd.service', 'sshd.socket', 'sudo.service', 'network-online.target',
                         'NetworkManager.service', 'tailscaled.service', 'nftables.service',
                         'os-layout-back.service', 'os-layout-move.service'):
                self.assertNotIn(name, units)
            self.assertFalse(any(u.endswith('.mount') for u in units))
            for path in guards:
                self.assertIn('ConditionPathExists=!', path.read_text())
            template = json.dumps(state)
            for phase in ('triggers', 'services', 'lift'):
                with self.subTest(phase=phase):
                    state = json.loads(template)
                    m.start_guard(state, 'triggers')
                    m.start_guard(state, 'services')
                    saved = m.save
                    def die(current, step, result):
                        saved(current, step, result)
                        if step == 'guard-' + phase and result == 'pending':
                            raise InterruptedError
                    with patch.object(m, 'save', new=die), self.assertRaises(InterruptedError):
                        m.start_guard(state, phase)
                    state = json.loads(m.JOURNAL.read_bytes())
                    with patch.object(m, 'boot_id', return_value='changed'):
                        m.back(state)
                    self.assertFalse(m.JOURNAL.exists())
                    self.assertEqual([p for p in directory.rglob('*') if p.is_file()], [other])
                    self.assertEqual(other.read_text(), '[Service]\n')

    def test_a9_aside_retry_and_parent_sync_on_replayed_effect(self):
        m = self.move
        state = dict(done=[], attempted=[], aside=[])
        src, dst = self.root / 'new', self.root / 'old'
        src.mkdir()
        dst.mkdir()
        ident = (src.stat().st_dev, src.stat().st_ino)
        with patch.object(m.om_manage, '_renameat2', side_effect=InterruptedError), self.assertRaises(InterruptedError):
            m.rename(src, dst, *ident, aside=state['aside'], state=state)
        first = list(state['aside'])
        m.rename(src, dst, *ident, aside=state['aside'], state=state)
        self.assertEqual(state['aside'], first)
        self.assertTrue(pathlib.Path(first[0][1]).exists())
        with patch.object(m.os, 'fsync') as sync:
            m.rename(src, dst, *ident, aside=state['aside'], state=state, inspect_only=True)
            sync.assert_not_called()
            m.rename(src, dst, *ident, aside=state['aside'], state=state)
            sync.assert_called_once()

    def test_a9_login_inputs_checked_again_after_access(self):
        m, state = self.move, self._a8_state()
        folder = m.SSH.with_name('sshd_config.d')
        folder.mkdir(parents=True)
        m.SSH.write_text('Include /etc/ssh/sshd_config.d/*.conf\n')
        old, new = folder / '00-ce-dev.conf', folder / '00-om.conf'
        old.write_text('AllowUsers demo\n')
        extra = folder / '10-extra.conf'
        extra.write_text('# accepted\n')
        state.update(access=[[str(old), str(new)]], ledger={})
        with patch.object(m, 'checked_dir'):
            m.access(state)
            for link in (False, True):
                extra.unlink()
                if link:
                    extra.symlink_to(old)
                else:
                    extra.write_text('# changed\n')
                with self.subTest(link=link), self.assertRaisesRegex(ValueError, 'login|SSH'):
                    m.prepare_files(state)
                self.assertTrue(old.exists())
                self.assertEqual(new.read_bytes(), old.read_bytes())

    def test_a9_queued_build_is_stopped_with_a_shared_deadline(self):
        m, calls = self.move, []
        jobs = {'om-hermes-build-aabbccddeeff.service': {'Job': '7', 'ActiveState': 'inactive'}}
        def system(*args, **kw):
            calls.append(args)
            self.assertGreater(kw['timeout'], 0)
            self.assertLessEqual(kw['timeout'], 10)
            if args[:2] == ('systemctl', 'stop'):
                self.assertEqual(args[-1], next(iter(jobs)))
                jobs.clear()
            return ''
        with patch.object(m, 'active_units', side_effect=lambda timeout: jobs), patch.object(m, 'run', new=system):
            m.stop_hermes_install_units()
        self.assertFalse(jobs)
        self.assertEqual(sum('stop' in c for c in calls), 1)

    def test_a9_replaced_parent_cannot_redirect_an_unlink(self):
        m = self.move
        root = self.root / 'om'
        root.mkdir()
        child = root / 'AGENTS.md'
        child.write_text('original')
        info, expected = child.stat(), (root, root.stat())
        moved = self.root / 'moved'
        root.rename(moved)
        root.mkdir()
        # Even a link to the expected child cannot substitute for the original parent.
        child.hardlink_to(moved / child.name)
        with self.assertRaisesRegex(ValueError, 'parent'):
            m.mutate(child, info, root=expected)
        self.assertTrue(child.exists())
        self.assertEqual((moved / child.name).read_text(), 'original')

    def test_a9_start_failure_after_lift_names_unit_and_does_not_rearm(self):
        import io
        m = self.move
        with patch.object(m, 'control', side_effect=subprocess.CalledProcessError(1, 'systemctl')), \
                patch('sys.stderr', new_callable=io.StringIO) as err, self.assertRaises(subprocess.CalledProcessError):
            m.lift_and_start({}, ['om-hermes.service'])
        self.assertIn('om-hermes.service', err.getvalue())
        m.start_guard.assert_called_once_with({}, 'lift')

    def test_a9_returned_admin_root_has_no_second_lock_or_scan(self):
        import om_admin_store
        m, state = self.move, self._a8_state()
        old, new = m.DATA.with_name('ce-dev'), m.DATA
        old.mkdir(parents=True)
        state.update(moves=[[str(old), str(new), old.stat().st_dev, old.stat().st_ino]], fields={})
        state['attempted'] += ['stop', 'move:' + str(old), 'files', 'install']
        state['reversing'] = list(state['attempted'])
        state['done'] += ['back-stop', 'back-records']
        foreign = new / 'admin'
        foreign.mkdir(parents=True)
        with patch.object(m, 'restore'):
            m.back(state)
        self.assertEqual(state['last'], ['back', 'done'])
        self.assertFalse(om_admin_store.Store(foreign).lock_path.exists())
        self.assertEqual(list(foreign.iterdir()), [])

    def test_a9_agent_aside_reuses_the_destination_after_journal_interruption(self):
        import json
        import os
        m, state = self.move, self._a8_state()
        name = m.move_agents.CODEX_POLICY
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'keep')
        state.update(uid=os.getuid(), agent_fields={name: {'absent': True}})
        state['attempted'] += ['stop', 'agents']
        class Cut(BaseException):
            pass
        with patch.object(m.om_manage, '_renameat2', side_effect=Cut), self.assertRaises(Cut):
            m.back(state)
        saved = json.loads(m.JOURNAL.read_bytes())
        first = list(saved['aside'])
        self.assertEqual(len(first), 1)
        self.assertTrue(path.is_file())
        m.back(saved)
        self.assertEqual(saved['aside'], first)
        self.assertFalse(path.exists())
        self.assertEqual(pathlib.Path(first[0][1]).read_bytes(), b'keep')

    def _a9_proved_login(self):
        m, state = self.move, self._a8_state()
        folder = m.SSH.with_name('sshd_config.d')
        folder.mkdir(parents=True)
        original = b'Include /etc/ssh/sshd_config.d/*.conf\n'
        m.SSH.write_bytes(original)
        old, new = folder / '00-ce-dev.conf', folder / '00-om.conf'
        old.write_text('AllowUsers demo\n')
        other = folder / '99-archlinux.conf'
        other.write_text('# original\n')
        state.update(access=[[str(old), str(new)]], ledger={}, targets=[str(new)])
        self.enterContext(patch.object(m, 'checked_dir'))
        m.access(state)
        return m, state, original, old, other

    def _a9_preserve_edit(self, *, after_files=False, interrupt=False):
        import hashlib
        import io
        import json
        import stat
        m, state, original, old, other = self._a9_proved_login()
        if after_files:
            m.DATA.mkdir(parents=True)
            before = str(m.DATA.with_name('ce-dev'))
            state['moves'] = [[before, str(m.DATA), m.DATA.stat().st_dev, m.DATA.stat().st_ino]]
            state['attempted'] += ['stop', 'move:' + before, 'files']
            m.prepare_files(state)
            self.assertFalse(old.exists())
            self.enterContext(patch.object(m, 'restore', side_effect=lambda st: old.write_text('AllowUsers demo\n')))
        edit = b'# owner edit\n' + m.SSH.read_bytes()
        m.SSH.write_bytes(edit)
        m.SSH.chmod(0o644)
        if not after_files:
            with self.assertRaisesRegex(ValueError, 'Login conflict'):
                m.prepare_files(state)
            self.assertTrue(old.exists())
        digest = hashlib.sha256(edit).hexdigest()
        with patch('sys.stderr', new_callable=io.StringIO) as log:
            if interrupt:
                with patch.object(m, 'publish_ssh', side_effect=InterruptedError), self.assertRaises(InterruptedError):
                    m.back(state)
                self.assertEqual(m.SSH.read_bytes(), edit)
                self.assertEqual(len(list(m.BASE.glob('*' + digest + '*'))), 1)
                state = json.loads(m.JOURNAL.read_bytes())
            m.back(state)
        self.assertEqual(m.SSH.read_bytes(), original)
        self.assertFalse(m.JOURNAL.exists())
        copies = [p for p in m.BASE.iterdir() if p.is_file() and p.read_bytes() == edit]
        self.assertEqual(len(copies), 1)
        self.assertIn(digest, copies[0].name)
        self.assertEqual(stat.S_IMODE(copies[0].stat().st_mode), 0o600)
        words = (str(m.SSH), str(copies[0]), '0644', 'your edit is not active')
        self.assertTrue(any(all(w in line for w in words) for line in log.getvalue().splitlines()))

    def test_a9_preserve_ssh_edit_after_access(self):
        self._a9_preserve_edit()

    def test_a9_preserve_ssh_edit_after_files(self):
        self._a9_preserve_edit(after_files=True)

    def test_a9_replay_after_copy_before_publish(self):
        self._a9_preserve_edit(interrupt=True)

    def test_a9_access_interrupted_before_publish_distinguishes_a_real_edit(self):
        import io
        import json
        m, state = self.move, self._a8_state()
        self.enterContext(patch.object(m, 'checked_dir'))
        for edited in (False, True):
            with self.subTest(edited=edited):
                folder = m.SSH.with_name('sshd_config.d')
                folder.mkdir(parents=True, exist_ok=True)
                old, new = folder / '00-ce-dev.conf', folder / '00-om.conf'
                old.write_text('AllowUsers demo\n')
                original = b'Include /etc/ssh/sshd_config.d/*.conf\n'
                m.SSH.write_bytes(original)
                attempt = dict(state, done=[], attempted=[], access=[[str(old), str(new)]])
                with patch.object(m, 'publish_ssh', side_effect=InterruptedError), self.assertRaises(InterruptedError):
                    m.once(attempt, 'access', lambda: m.access(attempt))
                self.assertEqual(m.SSH.read_bytes(), original)
                if edited:
                    m.SSH.write_bytes(b'# edited\n' + original)
                with patch('sys.stderr', new_callable=io.StringIO) as log:
                    m.back(json.loads(m.JOURNAL.read_bytes()))
                self.assertEqual(m.SSH.read_bytes(), original)
                self.assertEqual('your edit is not active' in log.getvalue(), edited)
                self.assertEqual([p.read_bytes() for p in m.BASE.glob('edited-sshd-*')],
                                 [b'# edited\n' + original] if edited else [])

    def test_a9_hermes_park_each_root_once_even_after_interrupted_extraction(self):
        import json
        m, state = self.move, self._a8_state()
        names = ['/home/ce-hermes', '/var/lib/ce-dev/hermes']
        roots = {name: self.root / name[1:] for name in names}
        for path in roots.values():
            path.mkdir(parents=True)
            (path / 'live').write_bytes(b'preserve')
        state.update(hermes_backup=names, reversing=['install'], aside=[], back_records={})
        attempts = []
        def extract(*args, **kw):
            if args[0] == 'tar':
                attempts.append(args)
                for path in roots.values():
                    self.assertFalse(path.exists())
                    path.mkdir()
                    (path / 'restored').write_bytes(b'from archive')
                if len(attempts) <= 2:
                    raise InterruptedError
        park = m.move_aside
        def cut(*args, **kw):
            park(*args, **kw)
            raise InterruptedError
        def remap(name, *parts):
            return roots.get(str(name), pathlib.Path(name, *parts))
        with patch.object(m, 'Path', new=remap), patch.object(m, 'records', return_value={}):
            with patch.object(m, 'move_aside', side_effect=cut), self.assertRaises(InterruptedError):
                m.restore(state)
            self.assertFalse(roots[names[0]].exists())
            self.assertTrue((roots[names[1]] / 'live').exists())
            for _ in range(2):
                state = json.loads(m.JOURNAL.read_bytes())
                with patch.object(m, 'run', side_effect=extract), self.assertRaises(InterruptedError):
                    m.restore(state)
            with patch.object(m, 'run', side_effect=extract):
                m.restore(json.loads(m.JOURNAL.read_bytes()))
            self.assertEqual(len(attempts), 3)
        for path in roots.values():
            kept = list(path.parent.glob('.os-return-hermes-state-*'))
            self.assertEqual(len(kept), 1)
            self.assertEqual((kept[0] / 'live').read_bytes(), b'preserve')
            partial = list(path.parent.glob('.os-return-partial-*'))
            self.assertEqual(len(partial), 2)
            for copy in partial:
                self.assertEqual((copy / 'restored').read_bytes(), b'from archive')
            self.assertEqual((path / 'restored').read_bytes(), b'from archive')

    def test_a9_first_cleanup_keeps_changed_and_unknown_bytes_before_any_unlink(self):
        import hashlib
        import json
        import stat
        m, state = self.move, self._a8_state()
        old, new = m.DATA.with_name('ce-dev'), m.DATA
        new.mkdir(parents=True)
        state.update(moves=[[str(old), str(new), new.stat().st_dev, new.stat().st_ino]])
        state['attempted'] += ['stop', 'move:' + str(old), 'files', 'install']
        changed, extra, managed = new / 'AGENTS.md', self.root / 'completion', new / 'PROFILES.md'
        values = {changed: b'owner changes', extra: b'not in ledger', managed: b'installed'}
        state['targets'] = list(map(str, values))
        for p, raw in values.items():
            p.write_bytes(raw)
        ledger = {str(p): hashlib.sha256(b'installed').hexdigest() for p in (changed, managed)}
        (new / 'install-files.json').write_text(json.dumps(ledger))
        import om_admin_store
        write = om_admin_store.write_atomic
        def no_room(path, raw, *args, **kw):
            if raw == values[extra]:
                raise OSError(28, 'No space left on device')
            return write(path, raw, *args, **kw)
        with patch.object(m, 'restore'):
            with patch.object(om_admin_store, 'write_atomic', side_effect=no_room), \
                    self.assertRaisesRegex((ValueError, OSError), 'space'):
                m.back(state)
            self.assertEqual({p: p.read_bytes() for p in values}, values)
            m.back(json.loads(m.JOURNAL.read_bytes()))
        for path, raw in values.items():
            copies = [p for p in m.BASE.iterdir() if p.is_file() and p.read_bytes() == raw]
            self.assertEqual(len(copies), 0 if path == managed else 1)
            for copy in copies:
                self.assertEqual(stat.S_IMODE(copy.stat().st_mode), 0o600)
        self.assertTrue(old.is_dir())
        self.assertFalse(extra.exists())

    def test_a9_corrupt_installer_ledger_preserves_standalone_target(self):
        m, state = self.move, self._a8_state()
        old, new = m.DATA.with_name('ce-dev'), m.DATA
        new.mkdir(parents=True)
        (new / 'install-files.json').write_bytes(b'{')
        path = self.root / 'completion'
        path.write_bytes(b'different')
        state.update(moves=[[str(old), str(new), new.stat().st_dev, new.stat().st_ino]], targets=[str(path)])
        state['attempted'] += ['stop', 'move:' + str(old), 'files', 'install']
        with patch.object(m, 'restore'):
            m.back(state)
        self.assertFalse(path.exists())
        self.assertEqual(len([p for p in m.BASE.iterdir() if p.is_file() and p.read_bytes() == b'different']), 1)

    def test_a9_reboot_after_agent_issue_requires_fresh_starts_and_mount_proof(self):
        import json
        m, state = self.move, self._a8_state()
        state['attempted'] += ['stop', 'agents']
        state.update(active=['ce-monitor.timer'], download_mount=['old', 'new'])
        mount = self.enterContext(patch.object(m.os.path, 'ismount', side_effect=lambda p: p == 'old'))
        with patch.object(m.move_agents, 'main', side_effect=[['CLAUDE.md'], []]), \
                patch.object(m, 'lift_and_start') as start:
            with self.assertRaisesRegex(ValueError, 'CLAUDE.md'):
                m.back(state)
            self.assertEqual(start.call_count, 1)
            m.boot_id.return_value = 'third'
            mount.side_effect = lambda p: False
            with self.assertRaisesRegex(ValueError, 'Downloads mount missing'):
                m.back(json.loads(m.JOURNAL.read_bytes()))
            self.assertEqual(start.call_count, 2)
            mount.side_effect = lambda p: p == 'old'
            m.back(json.loads(m.JOURNAL.read_bytes()))
            self.assertEqual(start.call_count, 3)
        self.assertFalse(m.JOURNAL.exists())

    def test_a9_death_after_layout_restored_before_service_start(self):
        import json
        m, state = self.move, self._a8_state()
        state['attempted'].append('stop')
        state['active'] = ['ce-monitor.timer']
        save = m.save
        def cut(current, step, status):
            save(current, step, status)
            if step == 'back-restored':
                raise InterruptedError
        with patch.object(m, 'lift_and_start') as start:
            with patch.object(m, 'save', side_effect=cut), self.assertRaises(InterruptedError):
                m.back(state)
            start.assert_not_called()
            m.back(json.loads(m.JOURNAL.read_bytes()))
            start.assert_called_once()
        self.assertFalse(m.JOURNAL.exists())

    def test_a9_download_remount_after_saved_stop_is_stopped_again(self):
        m, state = self.move, self._a8_state()
        state.update(download_mount=['old', 'new'], units=[['old.mount', 'new.mount']], active=['old.mount'])
        state['attempted'] += ['stop', 'mount']
        state['done'].append('back-mount')
        mounted = {'new'}
        def control(action, units):
            if action == 'stop' and 'new.mount' in units:
                mounted.remove('new')
            if action == 'start' and 'old.mount' in units:
                mounted.add('old')
        with patch.object(m, 'control', side_effect=control), patch.object(m.os.path, 'ismount', side_effect=mounted.__contains__):
            m.back(state)
        self.assertEqual(mounted, {'old'})
        self.assertFalse(m.JOURNAL.exists())

    def test_a9_old_hermes_helpers_are_waited_for_and_never_stopped(self):
        m, state = self.move, self._a8_state()
        for suffix in ('build', 'probe', 'snap'):
            unit = f'ce-hermes-{suffix}-123456789abc.service'
            for active, job in [('active', ''), ('inactive', '9')]:
                with self.subTest(unit=unit, active=active), patch.object(m, 'HANDLER_WAIT', 0), \
                        patch.object(m, 'control') as control:
                    self.slice_view.return_value = f'Id={unit}\nActiveState={active}\nJob={job}\nSlice=system.slice\n'
                    with self.assertRaisesRegex(ValueError, unit + '.*wait.*same line'):
                        m.quiesce(state)
                    self.assertFalse(any(unit in units for (action, units), _ in control.call_args_list if action == 'stop'))

    def test_a9_orphan_before_tar_is_kept_before_next_backup(self):
        m, state = self.move, self._a8_state()
        prior = self.root / 'returned-1.json'
        prior.write_text('{"last":["back","done"]}')
        import io
        import tarfile
        generated = io.BytesIO()
        with tarfile.open(fileobj=generated, mode='w') as tar:
            member = tarfile.TarInfo('var/lib/ce-dev/install-files.json')
            member.size = 3
            tar.addfile(member, io.BytesIO(b'{}\n'))
        def archive(*args, **kw):
            if '-cpf' in args:
                (m.BASE / 'before.tar').write_bytes(generated.getvalue())
            return ''
        with patch.object(m, 'check_backup_space', return_value=[]), patch.object(m, 'run', side_effect=archive), \
                patch.object(m, 'verify_hermes_backup', return_value={}):
            m.backup(state)
        self.assertEqual((m.BASE / 'before.tar').read_bytes(), generated.getvalue())
        self.assertEqual(len([p for p in m.BASE.iterdir() if p.is_file() and p.read_bytes() == b'archive']), 1)
        self.assertTrue(prior.exists())

    def test_a9_neon_edits_survive_undo_and_an_interruption_after_parking(self):
        import json
        import os
        m, state = self.move, self._a8_state()
        a = m.move_agents
        rel = a.NEON_WRAPPERS[0]
        path = self.root / rel
        path.parent.mkdir(parents=True)
        original = self._a10_launcher(rel).read_bytes()
        path.chmod(0o700)
        fields = {}
        a.neon_wrapper(self.root, rel, os.getuid(), fields, 'plan', self.fail)
        state.update(uid=os.getuid(), agent_fields={rel: fields})
        state['attempted'] += ['stop', 'agents']
        a.main(state, 'forward')
        path.write_bytes(b'# my wrapper\n')
        move = m.move_aside
        class Cut(BaseException):
            pass
        def interrupt(*args, **kwargs):
            move(*args, **kwargs)
            raise Cut
        with patch.object(m, 'move_aside', side_effect=interrupt), self.assertRaises(Cut):
            m.back(state)
        saved = json.loads(m.JOURNAL.read_bytes())
        m.back(saved)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(path.stat().st_mode & 0o777, 0o700)
        self.assertEqual(len(saved['aside']), 1)
        self.assertEqual(pathlib.Path(saved['aside'][0][1]).read_bytes(), b'# my wrapper\n')

    def test_a9_neon_change_before_forward_is_not_discarded_on_return(self):
        import os
        m, state = self.move, self._a8_state()
        a = m.move_agents
        rel = a.NEON_WRAPPERS[0]
        path = self.root / rel
        path.parent.mkdir(parents=True)
        original = self._a10_launcher(rel).read_bytes()
        path.chmod(0o700)
        fields = {}
        a.neon_wrapper(self.root, rel, os.getuid(), fields, 'plan', self.fail)
        state.update(uid=os.getuid(), agent_fields={rel: fields})
        state['attempted'] += ['stop', 'agents']
        path.write_bytes(b'changed before forward')
        with self.assertRaisesRegex(ValueError, 'neon wrapper changed'):
            a.main(state, 'forward')
        m.back(state)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(len(state['aside']), 1)
        self.assertEqual(pathlib.Path(state['aside'][0][1]).read_bytes(), b'changed before forward')

    def test_a9_plugin_lookalike_survives_outside_restored_directory(self):
        import io
        import os
        a = self.move.move_agents
        new = self.root / a.install.AGY_PLUGIN_DIR
        (new / 'rules').mkdir(parents=True)
        (new / 'plugin.json').write_text(a.install.AGY_PLUGIN_MANIFEST_TEXT.replace('/etc/om/', '/etc/ce-dev/'))
        (new / 'rules/AGENTS.md').write_text('old')
        stray = new / 'rules/.AGENTS.md.abc12345'
        stray.write_bytes(b'not a staging file')
        with patch.object(a, 'old_etc_policy', return_value='old'), patch('sys.stderr', new_callable=io.StringIO) as log:
            a.plugin(self.root, os.getuid(), {'plugin': True}, 'back')
        old = self.root / a.PLUGIN
        self.assertTrue(old.is_dir())
        kept = [p for p in new.parent.rglob('*') if p.is_file() and p.read_bytes() == b'not a staging file']
        self.assertEqual(len(kept), 1)
        self.assertFalse(kept[0].is_relative_to(old))
        self.assertIn(str(kept[0]), log.getvalue())

    def test_a9_missing_both_plugin_names_is_reported(self):
        import io
        import json
        import os
        m, state = self.move, self._a8_state()
        a = m.move_agents
        state.update(uid=os.getuid(), agent_fields={a.PLUGIN: {'plugin': True}}, done=[], attempted=['agents'])
        old, new = self.root / a.PLUGIN, self.root / a.install.AGY_PLUGIN_DIR
        notice = (f'Plugin missing at both {old} and {new}. '
                  'The next ordinary update of the old release will recreate it.')
        with patch('sys.stderr', new_callable=io.StringIO) as log:
            self.assertEqual(a.main(state, 'back'), [])
        self.assertEqual(log.getvalue().splitlines(), [notice])
        with patch('sys.stderr', new_callable=io.StringIO) as log:
            m.back(state)
        self.assertEqual(log.getvalue().splitlines(), [notice])
        self.assertFalse(m.JOURNAL.exists())
        returned, = m.BASE.glob('returned-*.json')
        self.assertEqual(json.loads(returned.read_bytes())['last'], ['back', 'done'])

    def test_a9_interrupted_access_publication_is_not_an_owner_edit(self):
        import io
        import json
        m, state = self.move, self._a8_state()
        folder = m.SSH.with_name('sshd_config.d')
        folder.mkdir(parents=True)
        original = b'Include /etc/ssh/sshd_config.d/*.conf\n'
        m.SSH.write_bytes(original)
        old, new = folder / '00-ce-dev.conf', folder / '00-om.conf'
        old.write_text('AllowUsers demo\n')
        state.update(done=[], attempted=[], access=[[str(old), str(new)]])
        self.enterContext(patch.object(m, 'checked_dir'))
        publish = m.publish_ssh
        def cut(text, mode, *args, **kw):
            publish(text, mode, *args, **kw)
            raise InterruptedError
        with patch.object(m, 'publish_ssh', side_effect=cut), self.assertRaises(InterruptedError):
            m.once(state, 'access', lambda: m.access(state))
        self.assertEqual(m.SSH.read_text(), f'Include {new}\n')
        saved = json.loads(m.JOURNAL.read_bytes())
        self.assertNotIn('access', saved['done'])
        with patch('sys.stderr', new_callable=io.StringIO) as log:
            m.back(saved)
        self.assertEqual(m.SSH.read_bytes(), original)
        self.assertFalse(m.JOURNAL.exists())
        self.assertFalse(list(m.BASE.glob('edited-sshd-*')))
        self.assertNotIn('your edit is not active', log.getvalue())

    def test_a9_return_retries_invalid_unmanaged_include_after_restoring_layout(self):
        import json
        m, state, original, old, other = self._a9_proved_login()
        before = m.DATA.with_name('ce-dev')
        m.DATA.mkdir(parents=True)
        state['moves'] = [[str(before), str(m.DATA), m.DATA.stat().st_dev, m.DATA.stat().st_ino]]
        state['attempted'] += ['stop', 'move:' + str(before), 'files']
        state['active'] = ['ce-monitor.timer']
        m.prepare_files(state)
        other.write_text('InvalidDirective\n')
        def validate(candidate):
            if str(other) in candidate.read_text() and other.read_text() == 'InvalidDirective\n':
                raise subprocess.CalledProcessError(1, ['sshd', '-t', '-f', str(candidate)])
        with patch.object(m, 'restore', side_effect=lambda st: old.write_text('AllowUsers demo\n')) as restore, \
                patch.object(m, 'check_access', side_effect=validate), patch.object(m, 'lift_and_start') as start:
            with self.assertRaises(subprocess.CalledProcessError):
                m.back(state)
            self.assertTrue(before.is_dir())
            self.assertFalse(m.DATA.exists())
            saved = json.loads(m.JOURNAL.read_bytes())
            self.assertIn('back-restore', saved['done'])
            self.assertEqual(saved['last'], ['back-ssh', 'pending'])
            start.assert_not_called()
            other.write_text('# corrected\n')
            m.back(saved)
            restore.assert_called_once()
            start.assert_called_once_with(saved, state['active'])
        self.assertEqual(other.read_text(), '# corrected\n')
        self.assertEqual(m.SSH.read_bytes(), original)
        self.assertFalse(m.JOURNAL.exists())

    def test_a9_intermediate_return_configuration_is_journaled_before_publish(self):
        import hashlib
        import json
        m, state, original, old, other = self._a9_proved_login()
        publish = m.publish_ssh
        def cut(text, mode, *args, **kw):
            publish(text, mode, *args, **kw)
            raise InterruptedError
        with patch.object(m, 'publish_ssh', side_effect=cut), self.assertRaises(InterruptedError):
            m.back(state)
        digest = hashlib.sha256(m.SSH.read_bytes()).hexdigest()
        saved = json.loads(m.JOURNAL.read_bytes())
        self.assertIn(digest, saved.values())
        m.back(saved)
        self.assertFalse(list(m.BASE.glob('*' + digest + '*')))
        self.assertEqual(m.SSH.read_bytes(), original)

    def test_a9_unsafe_main_config_holds_before_displacement(self):
        m, state, original, old, other = self._a9_proved_login()
        src, dst = self.root / 'before', self.root / 'after'
        dst.mkdir()
        state['moves'] = [[str(src), str(dst), dst.stat().st_dev, dst.stat().st_ino]]
        state['attempted'] += ['stop', 'move:' + str(src)]
        with patch.object(m.om_kit, '_owned', side_effect=lambda p, d: p != m.SSH), \
                self.assertRaisesRegex(ValueError, str(m.SSH)):
            m.back(state)
        self.assertTrue(dst.is_dir())
        m.SSH.unlink()
        m.SSH.symlink_to(other)
        with self.assertRaisesRegex(ValueError, str(m.SSH)):
            m.back(state)
        self.assertTrue(dst.is_dir())
        self.assertTrue(m.SSH.is_symlink())
        m.SSH.unlink()
        m.SSH.write_bytes(original)
        m.back(state)
        self.assertTrue(src.is_dir())

    def _a9_unmanaged_drop(self, removed):
        import io
        m, state, original, old, other = self._a9_proved_login()
        if removed:
            other.unlink()
        else:
            other.write_text('# owner change\n')
        with self.assertRaisesRegex(ValueError, str(other)):
            m.prepare_files(state)
        with patch('sys.stderr', new_callable=io.StringIO) as log:
            m.back(state)
        self.assertIn(str(other), log.getvalue())
        self.assertEqual(m.SSH.read_bytes(), original)
        self.assertFalse(m.JOURNAL.exists())
        if removed:
            self.assertFalse(other.exists())
        else:
            self.assertEqual(other.read_text(), '# owner change\n')

    def test_a9_unmanaged_drop_changed(self):
        self._a9_unmanaged_drop(False)

    def test_a9_unmanaged_drop_removed(self):
        self._a9_unmanaged_drop(True)

    def test_a9_retry_agent_only_after_old_services_are_running(self):
        import json
        m, state, original, old, other = self._a9_proved_login()
        state['attempted'] += ['stop', 'agents']
        state['active'] = ['ce-monitor.timer']
        m.UNITS.mkdir()
        def system(*args, **kw):
            if 'show' in args and 'ce-monitor.timer' in args:
                return 'Id=ce-monitor.timer\nActiveState=active\n'
            return ''
        with patch.object(m, 'start_guard', wraps=self.real_guard) as guard, \
                patch.object(m, 'run', side_effect=system), patch.object(m, 'control') as control, \
                patch.object(m.move_agents, 'main', side_effect=[['CLAUDE.md'], []]) as agents:
            with self.assertRaisesRegex(ValueError, 'CLAUDE.md'):
                m.back(state)
            control.assert_any_call('start', ['ce-monitor.timer'])
            self.assertFalse(list(m.UNITS.rglob('*os-move-*')))
            self.slice_view.return_value = 'Id=ce-monitor.timer\nActiveState=active\nJob=\n'
            saved = json.loads(m.JOURNAL.read_bytes())
            guard.reset_mock()
            control.reset_mock()
            with patch.object(m, 'check_orca_processes', side_effect=ValueError('live Orca')), \
                    self.assertRaisesRegex(ValueError, 'live Orca'):
                m.back(saved)
            self.assertEqual(agents.call_count, 1)
            m.back(saved)
            self.assertEqual(agents.call_count, 2)
            guard.assert_not_called()
            control.assert_not_called()
        self.assertFalse(list(m.UNITS.rglob('*os-move-*')))
        self.assertFalse(m.JOURNAL.exists())

    def test_a9_link_after_restoration_does_not_prevent_service_restart(self):
        import json
        m, state, original, old, other = self._a9_proved_login()
        state['attempted'].append('stop')
        state['active'] = ['ce-monitor.timer']
        with patch.object(m, 'lift_and_start', side_effect=InterruptedError), self.assertRaises(InterruptedError):
            m.back(state)
        link = other.with_name('90-unexpected.conf')
        link.symlink_to(other)
        with patch.object(m, 'control') as control:
            m.back(json.loads(m.JOURNAL.read_bytes()))
            control.assert_any_call('start', state['active'])
        self.assertTrue(link.is_symlink())
        self.assertFalse(m.JOURNAL.exists())

    def test_a9_forward_backup_writer_advice_does_not_order_manual_return(self):
        m, state = self.move, self._a8_state()
        with patch.object(m, 'check_backup_space', return_value=[]), \
                patch.object(m, 'open_writers', return_value=['pid=71 (example) -> /example']), \
                self.assertRaisesRegex(ValueError, 'pid=71') as raised:
            m.backup(state)
        self.assertNotIn('retry --back', str(raised.exception))
        self.assertIn('automatic', str(raised.exception))

    def test_a9_packaged_link_not_present_at_proof_is_still_a_new_link(self):
        import os
        m, state = self.move, self._a8_state()
        ssh = self.root / 'etc/ssh/sshd_config'
        folder = ssh.with_name('sshd_config.d')
        folder.mkdir(parents=True)
        ssh.write_text('Include /etc/ssh/sshd_config.d/*.conf\n')
        old = folder / '00-ce-dev.conf'
        old.write_text('AllowUsers demo\n')
        state['access'] = [[str(old), str(folder / '00-om.conf')]]
        link = folder / '20-systemd-userdb.conf'
        target = self.root / 'usr/lib/systemd/sshd_config.d/20-systemd-userdb.conf'
        target.parent.mkdir(parents=True)
        target.write_bytes(b'# systemd\n')
        link.write_bytes(target.read_bytes())
        with patch.object(m, 'SSH', ssh), patch.object(m, 'checked_dir'), \
                patch.object(m.om_kit, 'PROTECTED_OWNER', os.getuid()):
            m.access(state)
            link.unlink()
            link.symlink_to('../../../usr/lib/systemd/sshd_config.d/20-systemd-userdb.conf')
            with self.assertRaisesRegex(ValueError, str(link)):
                m.back(state)
            self.assertTrue(link.is_symlink())
            self.assertTrue((folder / '00-om.conf').exists())

    def test_a9_atomic_agent_edit_after_intent_before_rename(self):
        import json
        import os
        m, state = self.move, self._a8_state()
        name = m.move_agents.CODEX_POLICY
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'first')
        state.update(uid=os.getuid(), agent_fields={name: {'absent': True}})
        state['attempted'] += ['stop', 'agents']
        class Cut(BaseException):
            pass
        with patch.object(m.om_manage, '_renameat2', side_effect=Cut), self.assertRaises(Cut):
            m.back(state)
        saved = json.loads(m.JOURNAL.read_bytes())
        dest = pathlib.Path(saved['aside'][0][1])
        self.assertFalse(dest.exists())
        replacement = path.with_name('new-content')
        replacement.write_bytes(b'owner edit')
        replacement.replace(path)
        ident = path.stat()
        m.back(saved)
        self.assertEqual(len(saved['aside']), 1)
        self.assertEqual(dest.read_bytes(), b'owner edit')
        self.assertEqual(saved['aside_sources'][str(dest)], [ident.st_dev, ident.st_ino])
        self.assertFalse(m.JOURNAL.exists())

    def test_a9_ssh_drift_holds_return_before_displacement_until_owner_correction(self):
        m, state = self.move, self._a8_state()
        old, new = self.root / 'tree-before', self.root / 'tree-after'
        folder = m.SSH.with_name('sshd_config.d')
        folder.mkdir(parents=True)
        m.SSH.write_bytes(b'Include /etc/ssh/sshd_config.d/*.conf\n')
        drop = folder / '00-ce-dev.conf'
        drop.write_text('AllowUsers demo\n')
        state.update(access=[[str(drop), str(folder / '00-om.conf')]], ledger={})
        self.enterContext(patch.object(m, 'checked_dir'))
        m.access(state)
        checked = m.SSH.read_bytes()
        new.mkdir()
        state['moves'] = [[str(old), str(new), new.stat().st_dev, new.stat().st_ino]]
        state['targets'] = [state['access'][0][1]]
        state['attempted'] += ['stop', 'move:' + str(old), 'files']
        injected = folder / '50-unexpected.conf'
        injected.symlink_to(drop)
        with self.assertRaisesRegex(ValueError, '50-unexpected.conf'):
            m.back(state)
        self.assertTrue(new.is_dir())
        self.assertFalse(old.exists())
        self.assertTrue(injected.is_symlink())
        self.assertEqual(m.SSH.read_bytes(), checked)
        injected.unlink()
        m.back(state)
        self.assertTrue(old.is_dir())
        self.assertFalse(m.JOURNAL.exists())

    def test_a9_refuses_open_certificate_before_stopping_units(self):
        m, state = self.move, self._a8_state()
        etc = self.root / 'etc/ce-dev'
        folder = etc / 'browser-policies'
        folder.mkdir(parents=True)
        (folder / 'ce-cert-window.json').write_text('{"SSLErrorOverrideAllowedForOrigins":["https://example.test"]}')
        with patch.object(m, 'OLD', etc), patch.object(m, 'control') as control, \
                self.assertRaisesRegex(ValueError, 'certificate window'):
            m.quiesce(state)
        control.assert_not_called()

    def test_a9_tar_entry_rechecks_late_writer_and_queued_phone(self):
        m, state = self.move, self._a8_state()
        old = self.root / 'home/ce-dev-phone'
        old.mkdir(parents=True)
        state.update(moves=[[str(old), str(old.with_name('om-phone')), old.stat().st_dev, old.stat().st_ino]])
        self.enterContext(patch.object(m, 'check_backup_space', return_value=[]))
        self.enterContext(patch.object(m, 'verify_hermes_backup', return_value={}))
        pid = self.proc / '5115'
        (pid / 'fd').mkdir(parents=True)
        (pid / 'comm').write_text('writer')
        for job in (False, True):
            if job:
                (pid / 'fd/7').unlink()
                self.slice_view.return_value = 'Id=ce-dev-phone.service\nSlice=system.slice\nActiveState=inactive\nJob=33'
            else:
                (pid / 'fd/7').symlink_to(old / 'data')
            with self.subTest(job=job), patch.object(m, 'run') as cmd:
                with self.assertRaisesRegex(ValueError, 'ce-dev-phone.service' if job else '5115'):
                    m.backup(state)
                self.assertFalse(any(c.args[0] == 'tar' for c in cmd.call_args_list))

    def test_a9_sweep_budget_includes_first_read_and_refuses_when_already_spent(self):
        m = self.move
        unit = m.SWEEPS[0]
        for duration in (40, 300):
            now = [0]
            def read(name, timeout):
                self.assertGreater(timeout, 0)
                if not now[0]:
                    now[0] = duration
                    return 'activating'
                return 'inactive'
            with self.subTest(duration=duration), patch.object(m, 'unit_active', new=read), \
                    patch.object(m.time, 'monotonic', side_effect=lambda: now[0]), patch.object(m.subprocess, 'run') as run:
                if duration == 300:
                    with self.assertRaisesRegex(ValueError, 'Scheduled job did not finish: ' + unit):
                        m.wait_sweeps([unit], False, set())
                    run.assert_not_called()
                else:
                    m.wait_sweeps([unit], False, set())
                    self.assertEqual(run.call_args.kwargs['timeout'], 260)

    def test_a9_checks_loaded_negative_conditions_not_just_dropin_files(self):
        import json
        m, state = self.move, self._a8_state()
        m.UNITS.mkdir()
        for name in ('ce-monitor.timer', 'om-phone.socket', 'om-owner-requests@.service'):
            (m.UNITS / name).touch()
        seen = []
        def manager(*args, **kw):
            if args[0] == 'busctl':
                seen.append(args[4])
                group = 'triggers' if args[4].endswith('timer') else 'services'
                marker = m.UNITS / ('.' + state['guard']['name'] + '-' + group)
                conditions = [['ConditionPathExists', False, True, str(marker), 0]] if valid else []
                return json.dumps({'type': 'a(sbbsi)', 'data': conditions})
            return ''
        with patch.object(m, 'checked_dir'), patch.object(m, 'run', new=manager):
            valid = False
            with self.assertRaisesRegex(ValueError, 'loaded start guard'):
                self.real_guard(state, 'triggers')
            valid = True
            self.real_guard(state, 'services')
            self.assertTrue(any('requests_40osmove_2eservice' in key for key in seen))
            self.assertTrue(any(key.endswith('socket') for key in seen))
            self.assertTrue(any(key.endswith('timer') for key in seen))
            valid = False
            self.real_guard(state, 'lift')
            self.assertFalse(list(m.UNITS.glob('*.d/*os-move*.conf')))

    def test_a8_empty_original_survives_reboot_before_forward_rename(self):
        import json
        m, state = self.move, self._a8_state()
        old = self.root / 'var/lib/ce-dev-stage-d'
        old.mkdir(parents=True)
        info = old.stat()
        conf = m.TMPFILES / 'ce-admin.conf'
        conf.write_text(f'd {old} 0755 root root -\n')
        state.update(moves=[[str(old), str(old.with_name('om-hold')), info.st_dev, info.st_ino]],
                     originals=[str(conf)])
        state['done'] += ['stop', 'backup']
        state['attempted'] = state['done'] + ['move:' + str(old)]
        m.save(state, state['attempted'][-1], 'pending')
        m.back(json.loads(m.JOURNAL.read_bytes()))
        self.assertEqual(old.stat().st_ino, info.st_ino)
        self.assertFalse(list(old.iterdir()))

    def test_a8_creators_retired_before_each_rename_and_restored_last(self):
        import hashlib
        import json
        m, state = self.move, self._a8_state()
        old = self.root / 'home/ce-hermes'
        old.mkdir(parents=True)
        new = old.with_name('om-hermes')
        marker = old / 'keep'
        marker.write_bytes(b'latest')
        inode = old.stat().st_ino
        src, dst = (m.TMPFILES / n for n in ('ce-hermes.conf', 'om-hermes.conf'))
        before, after = (f'd {p} 0700 root root -\n'.encode() for p in (old, new))
        src.write_bytes(before)
        other = m.TMPFILES / 'om-unrelated.conf'
        other.write_bytes(b'unrelated')
        state.update(boot='second', moves=[[str(old), str(new), old.stat().st_dev, inode]],
                     originals=[str(src)], targets=[str(dst)],
                     creators=[{str(src): hashlib.sha256(before).hexdigest()},
                               {str(dst): hashlib.sha256(after).hexdigest()}])
        saved = m.save

        def interrupt(st, step, result):
            if step == 'back-move:' + str(old) and result == 'done':
                raise InterruptedError('rename before done')
            saved(st, step, result)

        def install(_):
            self.assertTrue(new.is_dir())
            dst.write_bytes(after)

        def restore(*args, **kw):
            if args[0] == 'tar':
                self.assertEqual(old.stat().st_ino, inode)
                self.assertIn(str(src).lstrip('/'), args)
                src.write_bytes(before)
            return ''

        with patch.object(m, 'quiesce'), patch.object(m, 'backup'), patch.object(m, 'prepare_files'), \
                patch.object(m, 'install', side_effect=install), patch.object(m.om_settings, 'load'):
            m.forward(state, {})
        self.assertIn('creators-off', state['done'])
        self.assertLess(state['done'].index('creators-off'), state['done'].index('move:' + str(old)))
        self.assertFalse(src.exists())
        with patch.object(m, 'save', side_effect=interrupt), self.assertRaises(InterruptedError):
            m.back(state)
        pending = json.loads(m.JOURNAL.read_bytes())
        self.assertIn('back-creators-off', pending['done'])
        self.assertFalse(dst.exists())
        # Only a still-installed definition could recreate the just-returned root on this boot.
        if dst.exists():
            new.mkdir(exist_ok=True)
        with patch.object(m, 'boot_id', return_value='third'), patch.object(m, 'run', side_effect=restore):
            m.back(pending)
        self.assertFalse(new.exists())
        self.assertEqual(marker.read_bytes(), b'latest')
        self.assertEqual(src.read_bytes(), before)
        self.assertEqual(other.read_bytes(), b'unrelated')

    def test_a8_partial_creator_retirement_auto_undo_and_foreign_bytes(self):
        import hashlib
        m, state = self.move, self._a8_state()
        files = [m.TMPFILES / name for name in ('ce-admin.conf', 'ce-hermes.conf')]
        for p in files:
            p.write_bytes(b'original')
        state.update(boot='second', originals=list(map(str, files)),
                     creators=[{str(p): hashlib.sha256(b'original').hexdigest() for p in files}, {}])
        original_unlink = m.os.unlink

        def fail_second(p, *args, **kwargs):
            if pathlib.Path(p).name == files[1].name:
                raise PermissionError('second definition')
            return original_unlink(p, *args, **kwargs)

        def system(*args, **kw):
            if args[0] == 'tar':
                for p in files:
                    if str(p).lstrip('/') in args:
                        p.write_bytes(b'original')
            return ''

        with patch.object(m, 'quiesce'), patch.object(m, 'backup'), patch.object(m, 'run', side_effect=system), \
                patch.object(m.os, 'unlink', fail_second), patch.object(m.om_settings, 'load'), \
                patch.object(m, 'prepare_files', side_effect=AssertionError('crossed the border')), \
                self.assertRaisesRegex(PermissionError, 'second definition'):
            m.forward(state, {})
        self.assertEqual(state['last'], ['back', 'done'])
        self.assertEqual([p.read_bytes() for p in files], [b'original', b'original'])
        files[1].write_bytes(b'later')
        with self.assertRaisesRegex(ValueError, 'ce-hermes.conf'):
            m.retire_creators(state)
        self.assertEqual(files[1].read_bytes(), b'later')

    def test_a8_reboot_with_creators_off_access_and_independent_return(self):
        import json
        import os
        import sys
        m, state = self.move, self._a8_state()
        # No installed tree, admin state or volatile service folder. The console uses the independent journal.
        for rel in ('run', 'var/lib/ce-dev', 'var/lib/om', 'etc/ce-dev', 'etc/om'):
            self.assertFalse((self.root / rel).exists())
        state.update(login_after=0, boot='second')
        state['done'] += ['stop', 'backup', 'creators-off']
        state['attempted'] = state['done'].copy()
        m.save(state, 'creators-off', 'done')
        real_path = pathlib.Path
        ssh = self.proc / '321'
        ssh.mkdir()
        (ssh / 'exe').symlink_to('/usr/bin/sshd-session')
        (ssh / 'stat').write_text('321 (sshd-session) ' + '0 ' * 19 + '99999')
        def remap(path, *parts):
            return (self.proc if str(path) == '/proc' else real_path(path)).joinpath(*parts)
        with patch.dict(os.environ, SUDO_USER='demo'), patch.object(os, 'getppid', return_value=321), \
                patch.object(m, 'Path', side_effect=remap):
            self.assertEqual(m.fresh_login(state), [321, '99999'])
        m.run.assert_called_with('runuser', '-u', 'demo', '--', 'sudo', '-n', '/usr/bin/true')
        with patch.object(sys, 'argv', ['move-layout.py', '--back']), patch.object(m, 'hold'), \
                patch.object(m.os, 'chdir'), patch.object(m.os, 'umask'), \
                patch.object(m, 'identity', return_value={'commit': state['commit']}):
            m.main()
        self.assertIn('os-layout-back', ' '.join(map(str, m.run.call_args.args)))
        self.assertIn('reversing', json.loads(m.JOURNAL.read_bytes()))
        with patch.object(sys, 'argv', ['move-layout.py', '--back-run']), patch.object(m, 'hold'), \
                patch.object(m.os, 'chdir'), patch.object(m.os, 'umask'), \
                patch.object(m, 'identity', return_value={'commit': state['commit']}):
            m.main()
        self.assertFalse(m.JOURNAL.exists())
        self.assertTrue(list(self.root.glob('returned-*.json')))

    def test_sweep_cleanup_resets_only_failed_forward_projections_and_names_monitor_once(self):
        import io
        m = self.move
        for undo, sweeps in ((False, m.SWEEPS), (True, m.OM_SWEEPS)):
            monitor, projection, inputs = sweeps
            for failed in ((monitor,), (projection,), (inputs,), sweeps):
                states = {u: 'failed' if u in failed else 'inactive' for u in sweeps}
                resets = []
                def run(*args, **kw):
                    self.assertEqual(args[:2], ('systemctl', 'reset-failed'))
                    self.assertEqual(len(args), 3)
                    resets.append(args[2])
                    states[args[2]] = 'inactive'
                with self.subTest(undo=undo, failed=failed), patch.object(m, 'run', side_effect=run), \
                        patch.object(m, 'control'), patch.object(m, 'unit_active', side_effect=states.get), \
                        patch.object(m.subprocess, 'run'), patch.object(m, 'check_admission_handlers'), \
                        patch.object(m, 'check_open_ops', return_value=[]), patch.object(m, 'stop_hermes_install_units'), \
                        patch('sys.stderr', new_callable=io.StringIO) as log:
                    m.stop_units(dict(units=list(zip(m.SWEEPS, m.OM_SWEEPS))), list(sweeps), undo=undo)
                self.assertEqual(resets, [] if undo else [u for u in failed if u != monitor])
                if monitor in failed:
                    self.assertEqual(states[monitor], 'failed')
                    self.assertEqual(log.getvalue().count(monitor), 1)

    def test_projection_stopped_with_timer_may_be_failed_but_must_be_settled(self):
        m = self.move
        self.enterContext(patch.object(m, 'run', return_value=''))
        for undo, sweeps in ((False, m.SWEEPS), (True, m.OM_SWEEPS)):
            for unit in sweeps[1:]:
                timer = unit.removesuffix('.service') + '.timer'
                for status in ('inactive', 'failed', '', 'active', 'activating', 'deactivating'):
                    stopped = []
                    def read(name, timeout=15):
                        self.assertIn(timer, stopped)
                        return status if name == unit else 'inactive'
                    with self.subTest(unit=unit, status=status), patch.object(m, 'unit_active', side_effect=read), \
                            patch.object(m, 'control', side_effect=lambda action, units: stopped.extend(units)), \
                            patch.object(m.subprocess, 'run'), patch.object(m, 'check_admission_handlers'), \
                            patch.object(m, 'check_open_ops', return_value=[]), patch.object(m, 'stop_hermes_install_units'):
                        state = dict(units=list(zip(m.SWEEPS, m.OM_SWEEPS)))
                        if status in ('inactive', 'failed') or (undo and status == ''):
                            m.stop_units(state, [timer, unit], undo=undo)
                            self.assertEqual(stopped, [timer, timer])
                        else:
                            with self.assertRaisesRegex(ValueError, 'Scheduled job did not finish: ' + unit):
                                m.stop_units(state, [timer, unit], undo=undo)
                            self.assertEqual(stopped, [timer])

    def test_shutdown_waits_for_both_sweeps_before_services_in_each_layout(self):
        import io
        m = self.move
        for prefix in ('ce', 'om'):
            timer, path, sock, sweep, service, group = [prefix + name for name in (
                '-monitor.timer', '-projection.path', '-owner-requests.socket', '-monitor.service',
                '-telegram-relay.service', '.slice')]
            units = [timer, path, sock, sweep, service, group]
            events, elapsed, active = [], [0], [True]
            def barrier(args, **kw):
                self.assertIn('After=' + sweep, args)
                self.assertTrue(0 < kw['timeout'] <= 300)
                elapsed[0] += 61
                events.append('sweep')
                active[0] = False
            def handlers(**kw):
                events.append('handlers')
                active[0] = True
            def status(unit, timeout=15):
                return 'activating' if unit == sweep and active[0] else 'inactive'
            def read_ops(*args, **kw):
                events.append('ops')
                return []
            def inventory(*args, **kw):
                events.append('slice')
                return 'Id=system.slice\nActiveState=active\nJob=\n'
            self.slice_view.side_effect = inventory
            with self.subTest(prefix=prefix), patch.object(m, 'unit_active', side_effect=status), \
                    patch.object(m, 'managed_jobs', return_value={}), \
                    patch.object(m.subprocess, 'run', side_effect=barrier), \
                    patch.object(m, 'control', side_effect=lambda action, us: events.extend(us)), \
                    patch.object(m, 'check_admission_handlers', side_effect=handlers), \
                    patch.object(m, 'check_open_ops', side_effect=read_ops), \
                    patch.object(m, 'stop_hermes_install_units'), patch('sys.stderr', new_callable=io.StringIO) as log:
                m.stop_units(dict(units=[[u, u] for u in units]), units, undo=prefix == 'om')
            self.assertEqual(events, [timer, path, 'sweep', sock, 'handlers', 'sweep', timer, path,
                                      'ops', 'slice', service, 'slice', group] + (['ops'] if prefix == 'om' else []))
            self.assertEqual(elapsed[0], 122)
            self.assertEqual(log.getvalue().count(sweep), 2)

    def test_sweep_at_either_deadline_returns_without_stopping_the_monitor(self):
        m, state = self.move, self._a8_state()
        sweep = 'ce-monitor.service'
        timer, socket = 'ce-monitor.timer', 'ce-owner-requests.socket'
        state.update(active=[timer, socket, 'ce-telegram-relay.service'], boot='second',
                     units=[[u, m.managed_name(u)] for u in (timer, socket, sweep)])
        for during_handlers in (False, True):
            current = dict(state, attempted=['access', 'login'], done=['access', 'login'])
            active = [not during_handlers]
            def barrier(args, **kw):
                if active[0]:
                    self.assertTrue(0 < kw['timeout'] <= 300)
                    raise subprocess.TimeoutExpired(args, 300)
            def handlers(**kw):
                active[0] = True
            with self.subTest(during_handlers=during_handlers), patch.object(m, 'control') as control, \
                    patch.object(m, 'unit_active', side_effect=lambda u, timeout=15: 'activating' if active[0] else 'inactive'), \
                    patch.object(m, 'check_admission_handlers', side_effect=handlers), \
                    patch.object(m.subprocess, 'run', side_effect=barrier), patch.object(m, 'backup') as backup:
                with self.assertRaisesRegex(ValueError, 'Scheduled job did not finish: ' + sweep):
                    m.forward(current, {})
                self.assertEqual(current['last'], ['back', 'done'])
                self.assertEqual([u for c in control.call_args_list if c.args[0] == 'stop' for u in c.args[1]],
                                 [timer, socket] if during_handlers else [timer])
                backup.assert_not_called()

    def test_slice_preflight_finds_one_short_gap_in_changing_observers(self):
        elapsed, _ = self._slice_clock()
        def inventory(*args, **kw):
            if elapsed[0] == 17.2:
                return 'Id=system.slice\nActiveState=active\nJob=\n'
            return self._slice_member('ce', f'hermes-observe-{self.slice_view.call_count:012x}')
        self.slice_view.side_effect = inventory
        self.move.check_slices(False)
        self.assertEqual(elapsed[0], 17.2)

    def test_open_operation_can_finish_before_shutdown_but_unknown_and_unreadable_refuse(self):
        import io
        m = self.move
        var = self.root / 'var'
        ops = var / 'admin/ops'
        ops.mkdir(parents=True)
        record = ops / 'op-aaaaaaaaaaaa.json'
        second = ops / 'op-bbbbbbbbbbbb.json'
        real = m.check_open_ops
        def inspect(path, *args, **kw):
            return real(var, *args, **kw)
        for outcome in ('finish', 'persistent', 'unknown', 'future', 'unreadable', 'undo'):
            elapsed = [0]
            def advance(seconds):
                elapsed[0] += seconds
                self.assertLessEqual(elapsed[0], 100)
                if outcome == 'finish' and elapsed[0] == 3:
                    record.write_text('{"state":"succeeded"}')
            record.write_text('{"state":"running"}')
            second.unlink(missing_ok=True)
            if outcome in ('unknown', 'future', 'unreadable'):
                second.write_text('{' if outcome == 'unreadable' else '{"state":"' + outcome + '"}')
            with self.subTest(outcome=outcome), patch.object(m, 'control') as control, \
                    patch.object(m, 'check_open_ops', side_effect=inspect), \
                    patch.object(m, 'check_admission_handlers'), patch.object(m, 'stop_hermes_install_units'), \
                    patch.object(m.time, 'sleep', side_effect=advance), patch.object(m, 'unit_active', return_value='inactive'), \
                    patch.object(m.time, 'monotonic', side_effect=lambda: elapsed[0]), \
                    patch('sys.stderr', new_callable=io.StringIO) as log:
                if outcome in ('finish', 'undo'):
                    service = ('om' if outcome == 'undo' else 'ce') + '-telegram-relay.service'
                    m.stop_units({}, [service], undo=outcome == 'undo')
                    control.assert_called_once_with('stop', [service])
                    self.assertEqual(elapsed[0], 0 if outcome == 'undo' else 3)
                    self.assertIn(record.stem, log.getvalue())
                else:
                    with self.assertRaisesRegex(ValueError, record.stem if outcome == 'persistent' else second.stem):
                        m.stop_units({}, ['ce-telegram-relay.service'])
                    self.assertEqual(elapsed[0], 100 if outcome == 'persistent' else 0)
                    control.assert_not_called()

    def test_environment_read_refusal_names_errno_and_program_without_retry(self):
        import errno
        folder = self.root / '123'
        folder.mkdir()
        for name in ('example', '?'):
            comm = folder / 'comm'
            if name == '?':
                comm.unlink()
            else:
                comm.write_text(name + '\n')
            with patch.object(pathlib.Path, 'read_bytes', side_effect=OSError(errno.EIO, 'input error')) as read:
                with self.assertRaises(ValueError) as failure:
                    list(self.move._terminal_processes(self.root))
                for detail in ('123', 'EIO', name):
                    self.assertIn(detail, str(failure.exception))
                read.assert_called_once()

    def _slice_member(self, prefix, name):
        return f'Id={prefix}-{name}.service\nSlice={prefix}-hermes.slice\nActiveState=active\nJob=\n'

    def _slice_clock(self):
        import io
        m = self.move
        elapsed = [0]
        def advance(seconds):
            self.assertAlmostEqual(seconds, 0.2)
            elapsed[0] = round(elapsed[0] + seconds, 6)
            self.assertLessEqual(elapsed[0], 100)
        self.enterContext(patch.object(m.time, 'monotonic', side_effect=lambda: elapsed[0]))
        self.enterContext(patch.object(m.time, 'sleep', side_effect=advance))
        self.enterContext(patch.object(m, 'check_open_ops', return_value=[]))
        self.enterContext(patch.object(m, 'stop_hermes_install_units'))
        self.enterContext(patch.object(m, 'managed_jobs', return_value={}))
        self.enterContext(patch.object(m, 'check_admission_handlers'))
        self.enterContext(patch.object(m, 'unit_active', return_value='inactive'))
        return elapsed, self.enterContext(patch('sys.stderr', new_callable=io.StringIO))

    def test_slice_waits_at_both_stops_until_first_clean_inventory_each_way(self):
        m = self.move
        elapsed, log = self._slice_clock()
        clean = self.slice_view.return_value
        for undo, prefix in enumerate(('ce', 'om')):
            with self.subTest(prefix=prefix):
                elapsed[0] = 0
                log.seek(0)
                log.truncate()
                stops = []
                timer, service, group = prefix + '-monitor.timer', prefix + '-relay.service', prefix + '.slice'
                def control(action, units):
                    self.assertEqual(action, 'stop')
                    stops.append((elapsed[0], units))
                names = [f'hermes-task-{n:012x}' for n in range(3)]
                first, second, third = (self._slice_member(prefix, name) for name in names)
                self.slice_view.side_effect = [first, second, clean, third, third, clean]
                with patch.object(m, 'control', side_effect=control):
                    m.stop_units({}, [timer, service, group], undo=bool(undo))
                self.assertEqual(stops, [(0, [timer]), (0, [timer]), (0.4, [service]), (0.8, [group])])
                self.assertEqual(len(log.getvalue().splitlines()), 2)
                for name in (names[0], names[2]):
                    self.assertEqual(log.getvalue().count(name), 1)

    def test_slice_persistent_blocker_refuses_each_way_with_no_stop_and_one_budget(self):
        m = self.move
        elapsed, log = self._slice_clock()
        for prefix in ('ce', 'om'):
            with self.subTest(prefix=prefix), patch.object(m, 'control') as control:
                elapsed[0] = 0
                self.slice_view.return_value = self._slice_member(prefix, 'foreign')
                with self.assertRaisesRegex(ValueError, 'Busy slice members: ' + prefix + '-foreign.service'):
                    m.stop_units({}, [prefix + '-monitor.timer', prefix + '.slice'], undo=prefix == 'om')
                self.assertEqual(elapsed[0], 100)
                self.assertEqual(log.getvalue().count(prefix + '-foreign.service'), 1)
                self.assertEqual([c.args for c in control.call_args_list], [('stop', [prefix + '-monitor.timer'])] * 2)
                elapsed[0] = 0
                control.reset_mock()
                with self.assertRaisesRegex(ValueError, 'foreign'):
                    m.check_slices(prefix == 'om')
                self.assertEqual(elapsed[0], 100)
                control.assert_not_called()

    def test_slice_last_names_survive_deadline_timeout_and_slice_stays_running(self):
        m = self.move
        elapsed, log = self._slice_clock()
        clean = self.slice_view.return_value
        def inventory(timeout=15):
            if elapsed[0] == 99.8:
                self.assertAlmostEqual(timeout, 0.2)
                elapsed[0] += timeout
                raise subprocess.TimeoutExpired('systemctl', timeout)
            if self.slice_view.call_count == 1:
                return clean
            return self._slice_member('ce', 'guest-' + str(elapsed[0]))
        self.slice_view.side_effect = inventory
        with patch.object(m, 'control') as control:
            with self.assertRaisesRegex(ValueError, 'Busy slice members: ce-guest-99.6.service'):
                m.stop_units({}, ['ce-monitor.timer', 'ce.slice'])
            self.assertEqual([c.args for c in control.call_args_list], [('stop', ['ce-monitor.timer'])] * 2)
        self.assertEqual(elapsed[0], 100)
        self.assertEqual(len(log.getvalue().splitlines()), 1)
        self.assertIn('ce-guest-0.service', log.getvalue())

    def test_slice_wait_inventory_failure_is_immediate_even_after_a_busy_read(self):
        m = self.move
        elapsed, _ = self._slice_clock()
        for error, expected in [('Id=ce-unreadable.service', ValueError),
                                (OSError('inventory unavailable'), OSError),
                                (subprocess.TimeoutExpired('systemctl', 15), subprocess.TimeoutExpired)]:
            for prior in ([], [self._slice_member('ce', 'foreign')]):
                with self.subTest(error=error, prior=bool(prior)), patch.object(m, 'control') as control:
                    elapsed[0] = 0
                    self.slice_view.side_effect = [*prior, error]
                    with self.assertRaises(expected):
                        m.stop_units({}, ['ce-monitor.timer'])
                    self.assertEqual(elapsed[0], 0.2 * len(prior))
                    self.assertEqual([c.args for c in control.call_args_list], [('stop', ['ce-monitor.timer'])] * 2)

    def test_a8_foreign_members_and_pending_jobs_refuse_before_stopping_either_side(self):
        self.enterContext(patch.object(self.move, 'HANDLER_WAIT', 0))
        m, state = self.move, self._a8_state()
        state.update(active=['ce-monitor.timer', 'ce.slice'], enabled=[], units=[['ce.slice', 'om.slice']])
        state['attempted'] += ['stop', 'backup', 'install']
        m.UNITS.mkdir()
        (m.UNITS / 'om.slice').touch()
        with patch.object(m, 'hold'), patch.object(m, 'checked_dir', side_effect=ValueError('passed census')), \
                patch.object(m, 'control') as control, patch.object(m, 'restore'):
            for prefix in ('ce', 'om'):
                for active, job in [('active', ''), ('inactive', '27')]:
                    rows = [f'Id={prefix}-{name}.service\nSlice={prefix}-{section}.slice\n'
                            f'ActiveState={active}\nJob={job}\nControlGroup=\n'
                            for name, section in [('agent-12', 'workloads'), ('hermes-chat-7', 'hermes'),
                                                  ('govr-aaaaaaaaaaaa-1', 'gov')]]
                    self.slice_view.return_value = '\n'.join(rows)
                    with self.subTest(prefix=prefix, job=job):
                        if prefix == 'ce':
                            with self.assertRaisesRegex(ValueError, 'agent-12'):
                                m.preflight({})
                            control.assert_not_called()
                            with self.assertRaises(ValueError) as err:
                                m.quiesce(state)
                        else:
                            with self.assertRaises(ValueError) as err:
                                m.back(state)
                        for name in ('agent-12', 'hermes-chat-7', 'govr-aaaaaaaaaaaa-1'):
                            self.assertIn(prefix + '-' + name, str(err.exception))
                        self.assertEqual([c.args for c in control.call_args_list],
                                         [('stop', ['ce-monitor.timer'])] * (2 if prefix == 'ce' else 0))
                        control.reset_mock()
            for missing in ('', 'Id=ce-admin-12.service\nSlice=ce-workloads.slice\n'):
                self.slice_view.return_value = missing
                with self.assertRaisesRegex(ValueError, 'inventory|slice'):
                    m.quiesce(state)
                self.assertEqual([c.args for c in control.call_args_list], [('stop', ['ce-monitor.timer'])] * 2)
                control.reset_mock()

    def test_a8_sockets_and_operations_checked_before_stopping_services_or_slices(self):
        m, state = self.move, self._a8_state()
        names = ['ce-monitor.timer', 'ce-owner-requests.socket', 'ce-telegram-relay.service', 'ce-gov.slice']
        state.update(active=names, units=[[u, m.managed_name(u)] for u in names], boot='second')
        seen = []
        def control(action, units):
            if action == 'stop':
                seen.extend(units)
        self.enterContext(patch.object(m, 'HANDLER_WAIT', 0))
        def operations(*args, **kw):
            seen.append('operations')
            return ['op-still-running']
        with patch.object(m, 'control', side_effect=control), \
                patch.object(m, 'check_admission_handlers', side_effect=lambda **kw: seen.append('handlers')), \
                patch.object(m, 'check_open_ops', side_effect=operations), patch.object(m, 'backup') as backup:
            with self.assertRaisesRegex(ValueError, 'op-still-running'):
                m.forward(state, {})
        self.assertEqual(seen, [*names[:2], 'handlers', names[0], 'operations'])
        backup.assert_not_called()
        self.assertEqual(state['last'], ['back', 'done'])

    def test_a8_undo_preserves_unsettled_and_unreadable_ops_but_refuses_live_executor(self):
        import io
        m = self.move
        real_check = m.check_open_ops
        self.enterContext(patch.object(m, 'HANDLER_WAIT', 0))
        state = self._a8_state()
        ops = m.DATA / 'admin/ops'
        ops.mkdir(parents=True)
        old = m.DATA.with_name('ce-dev')
        records = {'op-aaaaaaaaaaaa.json': b'{"state":"unknown"}\n',
                   'op-bbbbbbbbbbbb.json': b'{"state":"running"}\n'}
        for name, raw in records.items():
            (ops / name).write_bytes(raw)
        state.update(moves=[[str(old), str(m.DATA), m.DATA.stat().st_dev, m.DATA.stat().st_ino]],
                     units=[['ce-gov.slice', 'om-gov.slice']])
        state['attempted'] += ['stop', 'backup', 'move:' + str(old), 'files', 'install']
        m.UNITS.mkdir()
        (m.UNITS / 'om-gov.slice').touch()
        self.slice_view.return_value = 'Id=om-govr-aaaaaaaaaaaa-1.service\nActiveState=active\nJob=\nSlice=om-gov.slice\n'
        read = pathlib.Path.read_bytes
        def denied(p):
            if p == ops / 'op-bbbbbbbbbbbb.json':
                raise PermissionError('unreadable op')
            return read(p)
        with patch.object(m, 'check_open_ops', real_check), patch.object(pathlib.Path, 'read_bytes', denied), \
                patch.object(m, 'control') as control, patch('sys.stderr', new_callable=io.StringIO) as log:
            with self.assertRaisesRegex(ValueError, 'om-govr-aaaaaaaaaaaa-1.service'):
                m.back(state)
            control.assert_not_called()
            self.slice_view.return_value = 'Id=om-gov.slice\nActiveState=active\nJob=\nControlGroup=/om.slice/om-gov.slice\n'
            self.assertEqual(len(real_check(m.DATA)), 2)
            m.back(state)
        self.assertEqual(state['last'], ['back', 'done'])
        for name, raw in records.items():
            self.assertEqual((old / 'admin/ops' / name).read_bytes(), raw)
            self.assertRegex(log.getvalue(), 'Open admin operation left as it is: .*' + name[:-5])

    def test_a8_missing_role_warns_but_unsafe_role_still_refuses(self):
        import io
        import os
        m = self.move
        source = str(self.root / 'var/lib/ce-dev/admin/roles/director.json')
        with patch.object(m, 'DATA', self.root / 'var/lib/om'):
            current = m.DATA / 'admin/roles/director.json'
            current.parent.mkdir(parents=True)
            for kind in ('link', 'foreign', 'writable', 'missing'):
                state = dict(done=[], moves=[[str(m.DATA.with_name('ce-dev')), str(m.DATA)]],
                             reversing=['install'], fields={source: {'branch': ['old', 'new']}})
                current.unlink(missing_ok=True)
                if kind == 'link':
                    current.symlink_to('missing')
                elif kind != 'missing':
                    current.write_text('{"branch":"new"}')
                    current.chmod(0o666 if kind == 'writable' else 0o600)
                owner = os.geteuid() + 1 if kind == 'foreign' else os.geteuid()
                with self.subTest(kind=kind), patch.object(m.om_kit, 'PROTECTED_OWNER', owner), \
                        patch('sys.stderr', new_callable=io.StringIO) as log:
                    if kind != 'missing':
                        with self.assertRaisesRegex(ValueError, 'Untrusted role record'):
                            m.reverse_edits(state)
                    else:
                        m.reverse_edits(state)
                        self.assertIn('Left record as it is: ' + source, log.getvalue())
                        self.assertIn('back-edit:' + source, state['done'])
                        self.assertFalse(current.exists())

    def test_a8_current_role_fields_survive_interrupted_return_conflict_and_new_record(self):
        import io
        import json
        import om_admin_store as store
        m, state = self.move, self._a8_state()
        old = m.DATA.with_name('ce-dev')
        roles = m.DATA / 'admin/roles'
        roles.mkdir(parents=True)
        original = old / 'admin/roles'
        lead, director = 'lead-os.json', 'director.json'
        wk = str(self.root / 'worktrees/os/lead')
        state.update(branches=[[wk, 'orca/ce-lead', 'os/lead']],
                     moves=[[str(old), str(m.DATA), m.DATA.stat().st_dev, m.DATA.stat().st_ino]],
                     edits=[str(original / n) for n in (lead, director)])
        state['attempted'] += ['stop', 'backup', 'move:' + str(old)]
        for name, branch, folder in ((lead, 'orca/ce-lead', wk), (director, 'os/director', wk + '-director')):
            row = dict(role='director' if name == director else 'lead', project='os', state='running',
                       branch=branch, worktree=folder, cwd=str(old / 'logs'), history=[])
            path = roles / name
            store.write_atomic(path, store.canonical(row))
            key = str(original / name)
            m.once(state, 'edit:' + key, lambda: m.edit(state, key))
            fresh = json.loads(path.read_bytes())
            self.assertEqual(fresh['cwd'], str(m.DATA / 'logs'))
            fresh.update(run='run_after', generation=7, history=['retained'], terminal='term_retained')
            if name == director:
                fresh['branch'] = 'os/elsewhere'
            store.write_atomic(path, store.canonical(fresh))
        conflict = (roles / director).read_bytes()
        new = roles / 'lead-extra.json'
        new.write_bytes(store.canonical(dict(role='lead', project='extra', state='parked', branch='os/extra-lead')))
        new_bytes = new.read_bytes()
        state['attempted'].append('files')
        save = m.save
        def cut(st, step, outcome):
            if step == 'back-edit:' + str(original / lead) and outcome == 'done':
                raise InterruptedError('reverse write before checkpoint')
            save(st, step, outcome)
        with patch('sys.stderr', new_callable=io.StringIO) as log:
            with patch.object(m, 'save', side_effect=cut), self.assertRaises(InterruptedError):
                m.back(state)
            m.back(json.loads(m.JOURNAL.read_bytes()))
        restored = json.loads((original / lead).read_bytes())
        self.assertEqual((restored['branch'], restored['cwd']), ('orca/ce-lead', str(old / 'logs')))
        self.assertEqual((restored['run'], restored['generation'], restored['history'], restored['terminal']),
                         ('run_after', 7, ['retained'], 'term_retained'))
        self.assertEqual((original / director).read_bytes(), conflict)
        self.assertEqual((original / new.name).read_bytes(), new_bytes)
        for name in (director, new.name):
            self.assertIn(str(original / name), log.getvalue())
            self.assertIn(f'Left record as it is: {original / name}. Start Orca. The lead must check this seat afterwards.',
                          log.getvalue().splitlines())
        for call in m.run.call_args_list:
            if call.args[0] == 'tar':
                self.assertFalse(any('/roles/' in str(p) for p in call.args))

    def test_a8_drifted_settings_preserved_beside_restored_original(self):
        import io
        import json
        m, state = self.move, self._a8_state()
        old, new = self.root / 'etc/ce-dev', self.root / 'etc/om'
        new.mkdir()
        source = old / 'config.json'
        current = new / source.name
        original = json.dumps({'writable_profiles': ['.local/state/ce-dev/reports']}).encode()
        current.write_bytes(original)
        state.update(moves=[[str(old), str(new), new.stat().st_dev, new.stat().st_ino]], edits=[str(source)])
        state['attempted'] += ['stop', 'backup', 'move:' + str(old)]
        m.once(state, 'edit:' + str(source), lambda: m.edit(state, str(source)))
        current.write_bytes(b'{"writable_profiles": [], "new": true}')
        def system(*args, **kw):
            if args[0] == 'tar' and str(source).lstrip('/') in args:
                source.write_bytes(original)
            return ''
        with patch.object(m, 'run', side_effect=system), patch('sys.stderr', new_callable=io.StringIO) as log:
            m.back(state)
        self.assertEqual(source.read_bytes(), original)
        kept, = [p for p in old.iterdir() if p != source]
        self.assertTrue(json.loads(kept.read_bytes())['new'])
        self.assertIn(kept.name, log.getvalue())

    def test_a8_access_inputs_read_strictly_and_exact_config_checked_before_publication(self):
        import om_policy
        m = self.move
        ssh = self.root / 'sshd_config'
        inc = self.root / 'sshd_config.d'
        inc.mkdir()
        old = inc / '00-ce-dev.conf'
        new = inc / '00-om.conf'
        extra = inc / '10-other.conf'
        base = b'Port 22\nInclude /etc/ssh/sshd_config.d/*.conf\n'
        ssh.write_bytes(base)
        old.write_text('AllowUsers demo\n')
        state = dict(done=[], access=[[str(old), str(new)]])
        self.enterContext(patch.object(m, 'SSH', ssh))
        self.enterContext(patch.object(m, 'ACCESS', (str(old),)))
        self.enterContext(patch.object(m.om_kit, '_owned', side_effect=lambda p, d: p != extra and not p.is_symlink()))
        self.enterContext(patch.object(m, 'checked_dir'))
        self.enterContext(patch.object(m, 'run', return_value=''))
        policy = self.enterContext(patch.object(om_policy, 'sshd_violations', return_value=[]))

        for kind in ('listing', 'link', 'owner', 'missing'):
            with self.subTest(kind=kind):
                if kind == 'link':
                    extra.symlink_to(old)
                if kind == 'owner':
                    extra.write_text('X11Forwarding no\n')
                if kind == 'missing':
                    old.unlink()
                try:
                    with patch.object(pathlib.Path, 'iterdir', side_effect=PermissionError('unreadable')
                                      if kind == 'listing' else lambda: iter(sorted(inc.glob('*')))), \
                            self.assertRaises((ValueError, OSError)):
                        m.access(state)
                    self.assertFalse(new.exists())
                    self.assertFalse(m.JOURNAL.exists())
                    self.assertEqual(ssh.read_bytes(), base)
                finally:
                    extra.unlink(missing_ok=True)
                    old.write_text('AllowUsers demo\n')
        seen = {}
        def system(*args, **kwargs):
            if args[0] == 'sshd' and '-f' in args:
                candidate = pathlib.Path(args[args.index('-f') + 1])
                self.assertNotEqual(candidate, ssh)
                self.assertEqual(ssh.read_bytes(), base)
                self.assertEqual(candidate.read_text().count('Include ' + str(new) + '\n'), 1)
                self.assertNotIn(str(old), candidate.read_text())
                self.assertEqual(new.read_bytes(), old.read_bytes())
                seen[args[1]] = candidate.read_bytes()
            return 'policy'
        m.run.side_effect = system
        policy.return_value = ['missing restrictions']
        with self.assertRaisesRegex(ValueError, 'SSH policy'):
            m.access(state)
        self.assertEqual(ssh.read_bytes(), base)
        self.assertEqual(set(seen), {'-t', '-T'})
        policy.return_value = []
        seen.clear()
        m.access(state)
        self.assertEqual(seen, {'-t': ssh.read_bytes(), '-T': ssh.read_bytes()})

    def test_a8_start_ready_mixed_files_only_descends_into_real_project_directories(self):
        import json
        import os
        import om_start_ready
        home = self.root / 'home'
        folder = home / '.cache/ce-dev/claude-status/.start-ready'
        project = folder / 'sample'
        project.mkdir(parents=True)
        for name in ('.lock', 'start-ready.lock', 'delivery-pressure.json', 'delivery-refusals.json',
                     'delivery-weekly-counters.json', 'restart-issue-13.json', 'other-state'):
            (folder / name).write_bytes(b'not an issue record\n')
        valid = json.dumps(dict(schema=om_start_ready.RECORD_SCHEMA, project='sample', issue=13,
                                task_slug='issue-13', state='running'))
        def inspect():
            return self.move.check_stored_formats(str(home), var=self.root / 'var', pm_dir=self.root / 'pm',
                                                  tg_dir=self.root / 'telegram', hermes_home=self.root / 'hermes')
        for location in (folder, project):
            issue = location / 'issue-13.json'
            issue.write_text(valid)
            self.assertEqual(inspect(), [])
            bad = location / 'issue-14.json'
            bad.write_text('{"schema":"unknown"}')
            self.assertTrue(any('Unknown schema' in e and str(bad) in e for e in inspect()))
            bad.unlink()
            bad.symlink_to(issue)
            self.assertTrue(any(str(bad) in e for e in inspect()))
            bad.unlink()
        stray = folder / 'not-a-project'
        stray.symlink_to(project)
        self.assertTrue(any(str(stray) in e for e in inspect()))
        stray.unlink()
        os.mkfifo(stray)
        self.assertTrue(any(str(stray) in e for e in inspect()))

    def test_interrupted_ssh_publication_leaves_no_candidate_after_return(self):
        import copy
        import json
        import os
        m, template = self.move, self._a8_state()
        original = b'Port 22\nInclude /etc/ssh/sshd_config.d/*.conf\n'
        policy = b'AllowUsers demo\n'
        replace = os.replace
        for index, phase in enumerate(('access', 'prepare_files', 'return-explicit', 'return-original'), 1):
            with self.subTest(phase=phase):
                state = copy.deepcopy(template)
                ssh = self.root / phase / 'ssh/sshd_config'
                drops = ssh.with_name('sshd_config.d')
                drops.mkdir(parents=True)
                old, new = drops / '00-ce-dev.conf', drops / '00-om.conf'
                ssh.write_bytes(original)
                old.write_bytes(policy)
                (m.BASE / 'before.tar').write_bytes(b'archive')
                state.update(done=[], attempted=[], access=[[str(old), str(new)]], ledger={},
                             originals=[str(old)], targets=[str(new)])
                def system(*args, **kw):
                    if args[0] == 'tar':
                        self.assertIn(str(old).lstrip('/'), args)
                        old.write_bytes(policy)
                    return ''
                with patch.object(m, 'SSH', ssh), patch.object(m, 'checked_dir'), \
                        patch.object(m, 'records', return_value={}), patch.object(m, 'run', new=system):
                    pid = os.fork()
                    if pid == 0:
                        # An exception would run finally and remove the very file under test.
                        try:
                            publications = []
                            def interrupt(src, dst, **kw):
                                if dst == ssh or (dst == ssh.name and 'dst_dir_fd' in kw):
                                    publications.append(src)
                                    if len(publications) == index:
                                        os._exit(73)
                                return replace(src, dst, **kw)
                            with patch.object(os, 'replace', new=interrupt):
                                m.once(state, 'access', lambda: m.access(state))
                                m.once(state, 'files', lambda: m.prepare_files(state))
                                m.back(state)
                        finally:
                            os._exit(2)
                    self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 73)
                    self.assertEqual(len(list(ssh.parent.glob('.os-move-sshd_config*'))), 1)
                    pending = json.loads(m.JOURNAL.read_bytes())
                    with patch.object(m, 'boot_id', return_value='third'):
                        m.back(pending)
                self.assertEqual(pending['last'], ['back', 'done'])
                self.assertFalse(m.JOURNAL.exists())
                self.assertEqual(ssh.read_bytes(), original)
                self.assertEqual(old.read_bytes(), policy)
                self.assertFalse(new.exists())
                self.assertEqual(list(ssh.parent.glob('.os-move-sshd_config*')), [])

    def test_ssh_candidate_refuses_occupied_names_without_writing_through_them(self):
        import os
        m = self.move
        other = self.root / 'unrelated'
        other.write_text('keep')
        with patch.object(m, 'check_access'), patch.object(m, 'run'):
            for kind in ('link', 'fifo', 'directory'):
                ssh = self.root / kind / 'sshd_config'
                ssh.parent.mkdir()
                candidate = ssh.with_name('.os-move-sshd_config')
                with self.subTest(kind=kind), patch.object(m, 'SSH', ssh):
                    ssh.write_text('original')
                    if kind == 'link':
                        candidate.symlink_to(other)
                    elif kind == 'fifo':
                        os.mkfifo(candidate)
                    else:
                        candidate.mkdir()
                    before = candidate.lstat()
                    with self.assertRaisesRegex((OSError, ValueError), candidate.name):
                        m.publish_ssh('changed', 0o600)
                    self.assertTrue(os.path.samestat(before, candidate.lstat()))
                    self.assertEqual(ssh.read_text(), 'original')
                    self.assertFalse(ssh.is_symlink())
                    if kind == 'link':
                        self.assertEqual(os.readlink(candidate), str(other))
                    if kind == 'directory':
                        self.assertTrue(candidate.is_dir())
                    self.assertEqual(other.read_text(), 'keep')

    def test_a8_packaged_systemd_ssh_link_is_read_and_preserved_both_ways(self):
        import os
        import om_policy
        m = self.move
        folder = self.root / 'etc/ssh/sshd_config.d'
        folder.mkdir(parents=True)
        ssh = folder.parent / 'sshd_config'
        original = b'Include /etc/ssh/sshd_config.d/*.conf\n'
        ssh.write_bytes(original)
        old, new = folder / '00-ce-dev.conf', folder / '00-om.conf'
        old.write_text('AllowUsers demo\n')
        link = folder / '20-systemd-userdb.conf'
        target = self.root / 'usr/lib/systemd/sshd_config.d/20-systemd-userdb.conf'
        target.parent.mkdir(parents=True)
        target.write_bytes(b'# systemd user database\n')
        relative = '../../../usr/lib/systemd/sshd_config.d/20-systemd-userdb.conf'
        link.symlink_to(relative)
        inode = link.lstat().st_ino
        state = dict(done=[], access=[[str(old), str(new)]], moves=[], branches=[], accounts=[], edits=[])
        configs = []
        def system(*args, **kw):
            if args[:2] == ('sshd', '-T'):
                configs.append(pathlib.Path(args[args.index('-f')+1]).read_text())
            return ''
        with patch.object(m, 'SSH', ssh), patch.object(m.om_kit, 'PROTECTED_OWNER', os.getuid()), \
                patch.object(m, 'checked_dir') as checked, patch.object(m, 'run', side_effect=system), \
                patch.object(om_policy, 'sshd_violations', return_value=[]):
            inputs, _, _ = m.login_inputs(state)
            self.assertEqual(inputs[link][0], target.read_bytes())
            checked.assert_any_call(target.parent)
            m.once(state, 'access', lambda: m.access(state))
            self.assertEqual(configs[-1], ssh.read_text())
            self.assertIn('Include ' + str(link), configs[-1].splitlines())
            self.assertNotIn(str(target), configs[-1])
            self.assertEqual((link.lstat().st_ino, os.readlink(link)), (inode, relative))
            m.back(state)
        self.assertIn('Include ' + str(link), configs[-2].splitlines())
        self.assertEqual((link.lstat().st_ino, os.readlink(link)), (inode, relative))
        self.assertEqual(ssh.read_bytes(), original)
        self.assertFalse(new.exists())

    def test_a8_ssh_link_exception_rejects_other_names_targets_ownership_and_types(self):
        import os
        m = self.move
        for kind in ('other name', 'other spelling', 'outside', 'dangling', 'writable', 'link owner',
                     'target owner', 'linked parent', 'writable parent', 'target link', 'hard link',
                     'managed old', 'managed new'):
            with self.subTest(kind=kind):
                root = self.root / kind
                folder = root / 'etc/ssh/sshd_config.d'
                folder.mkdir(parents=True)
                old, new = folder / '00-ce-dev.conf', folder / '00-om.conf'
                old.write_text('AllowUsers demo\n')
                state = dict(access=[[str(old), str(new)]])
                link = folder / '20-systemd-userdb.conf'
                target = root / 'usr/lib/systemd/sshd_config.d' / link.name
                target.parent.mkdir(parents=True)
                relative = '../../../usr/lib/systemd/sshd_config.d/20-systemd-userdb.conf'
                target.write_bytes(b'# userdb\n')
                if kind == 'other name':
                    link = folder / '21-userdb.conf'
                elif kind == 'other spelling':
                    relative = './' + relative
                elif kind == 'outside':
                    relative = old.name
                elif kind == 'dangling':
                    target.unlink()
                elif kind == 'writable':
                    target.chmod(0o666)
                elif kind == 'linked parent':
                    target.parent.rename(root / 'other')
                    target.parent.symlink_to(root / 'other')
                elif kind == 'writable parent':
                    target.parent.chmod(0o777)
                elif kind == 'target link':
                    target.unlink()
                    target.symlink_to(old)
                elif kind == 'hard link':
                    os.link(target, root / 'second')
                elif kind == 'managed old':
                    old.unlink()
                    link = old
                elif kind == 'managed new':
                    link = new
                link.symlink_to(relative)
                real_lstat = os.lstat
                def metadata(path, **kw):
                    st = real_lstat(path, **kw)
                    if not isinstance(path, (str, pathlib.Path)):
                        return st
                    path = pathlib.Path(path)
                    foreign = (kind == 'link owner' and path == link) or (kind == 'target owner' and path == target)
                    fields = list(st)
                    fields[4] = 12345 if foreign else 0
                    if path in root.parents:
                        fields[0] &= ~0o022
                    return os.stat_result(fields)
                with patch.object(m, 'SSH', folder.parent / 'sshd_config'), patch.object(os, 'lstat', metadata), \
                        patch.object(pathlib.Path, 'lstat', metadata):
                    for undo in (False, True):
                        with self.assertRaises((ValueError, OSError)):
                            m.login_inputs(state, undo=undo)
                self.assertEqual(os.readlink(link), relative)

    def test_a8_same_boot_refusal_documented_with_restart_approval(self):
        text = (ROOT / 'docs/run/MAINTAIN.md').read_text().split('### Move the installed layout', 1)[1]
        for path in ('/run/om-hermes', '/run/om-secrets', '/run/om-owner-pts'):
            self.assertIn(path, text)
        self.assertIn('separately approved restart', ' '.join(text.split()))
        self.assertIn('Do not delete', text)
        self.assertIn('creators-off', text)

    def _a10_launcher(self, rel, *, starting=False):
        import om_auth
        home = self.root
        path = home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        lib = '/usr/local/lib/ce-dev' if starting else '/usr/local/lib/ce-devbox'
        with patch.object(om_auth, 'HOME', home), patch.object(om_auth, 'INSTALLED', pathlib.Path(lib)):
            om_auth.install_wrappers()
        # Starting ce_auth and current om_auth emit the same body except for the import and LIB.
        for name in self.move.move_agents.NEON_WRAPPERS:
            p = home / name
            raw = p.read_bytes().replace(b'from om_auth import', b'from ce_auth import')
            if not starting:
                raw = raw.replace(b'# Managed by omctl.', b'# Managed by ce-devbox.')
            p.write_bytes(raw)
        return path

    def test_a10_starting_writer_all_three_launcher_scopes(self):
        import os
        a = self.move.move_agents
        self._a10_launcher(a.NEON_WRAPPERS[0], starting=True)
        for rel in a.NEON_WRAPPERS:
            with self.subTest(rel=rel):
                path = self.root / rel
                original = path.read_bytes()
                scope = b"'org'" if rel.endswith('-org') else b"'account'"
                self.assertIn(b'neon_exec(' + scope, original)
                fields = {}
                a.neon_wrapper(self.root, rel, os.getuid(), fields, 'plan', self.fail)
                self.assertIn('neon_sha', fields, 'starting writer was skipped')
                a.neon_wrapper(self.root, rel, os.getuid(), fields, 'forward', self.fail)
                self.assertEqual(path.read_bytes(), original.replace(b'/ce-dev/', b'/om/').replace(
                    b'from ce_auth import', b'from om_auth import'))
                a.neon_wrapper(self.root, rel, os.getuid(), fields, 'back', self.fail)
                self.assertEqual(path.read_bytes(), original)
                self.assertEqual(path.stat().st_mode & 0o777, 0o700)
                for suffix in (b'# edited\n', b'#' * 600):
                    path.write_bytes(original + suffix)
                    with self.assertRaises(ValueError):
                        a.neon_wrapper(self.root, rel, os.getuid(), {}, 'plan', self.fail)

    def _a10_agent(self):
        import os
        m, state = self.move, self._a8_state()
        a = m.move_agents
        rel = a.NEON_WRAPPERS[0]
        path = self._a10_launcher(rel)
        fields = {}
        a.neon_wrapper(self.root, rel, os.getuid(), fields, 'plan', self.fail)
        state.update(uid=os.getuid(), agent_fields={rel: fields})
        state['attempted'].append('agents')
        return state, path

    def _a10_scan(self):
        errors = self.move.check_settings_paths(self.root, etc=self.root / 'etc', base=self.root)
        self.assertEqual(errors, [], 'a retained file blocked the next preflight')

    def test_a10_old_import_in_preserved_launcher_does_not_block_next_preflight(self):
        import json
        m = self.move
        state, path = self._a10_agent()
        original = path.read_bytes()
        edit = original + b'# edit after planning\n'
        path.write_bytes(edit)
        with self.assertRaisesRegex(ValueError, 'neon wrapper changed'):
            m.move_agents.main(state, 'forward')
        m.back(state)
        self.assertEqual(path.read_bytes(), original)
        closed, = self.root.glob('returned-*.json')
        kept = json.loads(closed.read_bytes())['aside']
        self.assertEqual(pathlib.Path(kept[0][1]).read_bytes(), edit)
        self._a10_scan()

    def test_a10_second_launcher_edit_after_parking_is_kept_separately(self):
        import json
        m = self.move
        state, path = self._a10_agent()
        original = path.read_bytes()
        m.move_agents.main(state, 'forward')
        first, second = original + b'# first\n', original + b'# second\n'
        path.write_bytes(first)
        park = m.move_aside
        class Cut(BaseException):
            pass
        def interrupt(*args, **kw):
            park(*args, **kw)
            raise Cut
        with patch.object(m, 'move_aside', side_effect=interrupt), self.assertRaises(Cut):
            m.back(state)
        self.assertFalse(path.exists())
        path.write_bytes(second)
        path.chmod(0o700)
        recovered = json.loads(m.JOURNAL.read_bytes())
        m.back(recovered)
        self.assertEqual(path.read_bytes(), original)
        self.assertCountEqual([pathlib.Path(row[1]).read_bytes() for row in recovered['aside']], [first, second])
        self._a10_scan()

    def _a10_cut_agent_return(self, state, path, original):
        import json
        import os
        m = self.move
        replace, rename = os.replace, m.om_manage._renameat2
        def cut(fn):
            def publish(src, dst, *args, **kw):
                if ((dst == path.name and str(src).startswith('.layout-')) or
                        (args and args[0] == path.name and str(dst).startswith('.layout-'))):
                    os._exit(73)
                return fn(src, dst, *args, **kw)
            return publish
        pid = os.fork()
        if pid == 0:
            try:
                with patch.object(os, 'replace', new=cut(replace)), \
                        patch.object(m.om_manage, '_renameat2', new=cut(rename)):
                    m.back(state)
            finally:
                os._exit(2)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 73)
        pending, = path.parent.glob('.layout-*')
        self.assertEqual(pending.read_bytes(), original)
        m.back(json.loads(m.JOURNAL.read_bytes()))
        self.assertEqual(path.read_bytes(), original)
        self._a10_scan()

    def test_a10_interrupted_missing_wrapper_return_then_fresh_scan(self):
        state, path = self._a10_agent()
        original = path.read_bytes()
        self.move.move_agents.main(state, 'forward')
        path.unlink()
        self._a10_cut_agent_return(state, path, original)

    def test_a10_interrupted_reverse_settings_write_then_fresh_scan(self):
        import os
        m, state = self.move, self._a8_state()
        a = m.move_agents
        path = self.root / a.CODEX_RUNTIME_CONFIG
        path.parent.mkdir(parents=True)
        original = b'[mcp_servers.ce-browser]\ncommand = "/usr/bin/python3"\nargs = ["-I", "/usr/local/lib/ce-dev/bin/ce-browser-mcp"]\n'
        path.write_bytes(original)
        fields = {}
        a.transform(path, self.root, original, fields, False, self.fail)
        state.update(uid=os.getuid(), agent_fields={a.CODEX_RUNTIME_CONFIG: fields})
        state['attempted'].append('agents')
        a.main(state, 'forward')
        self.assertNotEqual(path.read_bytes(), original)
        self._a10_cut_agent_return(state, path, original)

    def test_a10_browser_permissions_refused_before_reordering_can_change_the_wrong_rule(self):
        import copy
        a = self.move.move_agents
        for bucket in ('allow', 'ask', 'deny'):
            for namespace in ('ce-browser', 'om-browser'):
                with self.subTest(bucket=bucket, namespace=namespace):
                    original = {'permissions': {bucket: ['mcp__' + namespace + '__screenshot']}}
                    doc, fields = copy.deepcopy(original), {}
                    try:
                        a.claude(doc, self.root, fields, False, self.fail)
                    except ValueError as exc:
                        self.assertIn('permission', str(exc).lower())
                        self.assertEqual(doc, original)
                        continue
                    doc['permissions'][bucket].insert(0, 'mcp__om-browser__other')
                    a.claude(doc, self.root, fields, True, self.fail)
                    self.assertEqual(doc['permissions'][bucket][0], 'mcp__om-browser__other')
                    self.fail('browser permission accepted for a move that cannot safely reverse it')
        for _ in range(2):
            doc = {'permissions': {'deny': ['mcp__om-browser__later']}}
            a.claude(doc, self.root, {}, True, self.fail)
            self.assertEqual(doc['permissions']['deny'], ['mcp__om-browser__later'])

    def _a10_restore(self, *members):
        """Keep the real tar format and member selection, with all effects under this fixture."""
        import hashlib
        import tarfile
        m, state = self.move, self._a8_state()
        archive = self.root / 'before.tar'
        ledger = m.DATA.with_name('ce-dev') / 'install-files.json'
        self.enterContext(patch.object(m, 'LEDGER', str(ledger)))
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text('{}\n')
        state.update(originals=list(map(str, members)), reversing=['files'], aside=[], back_records={})
        names = [str(p).lstrip('/') for p in (*members, ledger)]
        subprocess.run(['tar', '--acls', '--xattrs', '-cpf', archive, '-C', '/', '--', *names], check=True)
        with tarfile.open(archive) as saved:
            self.assertTrue(set(names) <= set(saved.getnames()))
        state['backup'] = hashlib.sha256(archive.read_bytes()).hexdigest()
        self.enterContext(patch.object(m, 'records', return_value={}))
        read_members = m.restore_members
        self.archive_reads, self.extractions = [], []
        def read(*args):
            entries = read_members(*args)
            self.assertTrue(entries and all(v is not None for v in entries.values()))
            self.archive_reads.append(set(entries))
            return entries
        self.enterContext(patch.object(m, 'restore_members', new=read))
        def extract(*args, **kw):
            self.assertEqual(args[0], 'tar')
            self.assertIn('-xpf', args)
            selected = [str(n) for n in args[args.index('--') + 1:]]
            self.assertTrue(selected and set(selected) <= set(names))
            subprocess.run([*args[:args.index('-C')], '-C', self.root,
                            '--strip-components=' + str(len(self.root.parts) - 1), '--', *selected], check=True)
            self.assertTrue(self.archive_reads)
            self.extractions.append(selected)
            return ''
        self.enterContext(patch.object(m, 'run', side_effect=extract))
        return state, extract

    def _a10_copies(self, data):
        return [p for p in self.root.rglob('*') if not p.is_symlink() and p.is_file() and p.read_bytes() == data]

    def _a10_shell(self):
        import os
        import om_manage
        home = self.root / 'home/demo'
        home.mkdir(parents=True)
        shell = home / '.zshrc'
        with patch.object(om_manage, 'STATE', self.root / 'install-files.json'), \
                patch.object(om_manage, 'uidgid', return_value=(os.getuid(), os.getgid())):
            om_manage.managed_owner_write(shell, '# original\n')
        state, extract = self._a10_restore(shell)
        self.assertEqual(self.move.managed_name(str(shell)), str(shell))
        return shell, state, extract

    def test_a10_restore_keeps_changed_same_name_shell(self):
        shell, state, _ = self._a10_shell()
        edit = b'# saved after installation\n'
        shell.write_bytes(edit)
        self.move.restore(state)
        self.assertEqual(shell.read_bytes(), b'# original\n')
        self.assertIn(str(shell).lstrip('/'), self.extractions[0])
        self.assertEqual(len(self._a10_copies(edit)), 1)

    def test_a10_replay_immediately_after_saving_copy_association(self):
        import json
        m = self.move
        shell, state, _ = self._a10_shell()
        edit = b'# changed before the first copy\n'
        shell.write_bytes(edit)
        save = m.save
        def cut(current, step, outcome):
            save(current, step, outcome)
            if current.get('return_copies'):
                raise InterruptedError
        with patch.object(m, 'save', side_effect=cut), self.assertRaises(InterruptedError):
            m.once(state, 'back-restore', lambda: m.restore(state))
        pending = json.loads(m.JOURNAL.read_bytes())
        self.assertEqual(pending['last'], ['back-restore', 'pending'])
        self.assertNotIn('back-restore', pending['done'])
        row, = pending['return_copies']
        self.assertEqual(row[0], str(shell))
        copy = pathlib.Path(row[1])
        identity = copy.stat()
        self.assertEqual(copy.read_bytes(), edit)
        self.assertEqual(shell.read_bytes(), edit)
        self.assertEqual(self.extractions, [])
        m.once(pending, 'back-restore', lambda: m.restore(pending))
        self.assertEqual(pending['last'], ['back-restore', 'done'])
        self.assertEqual(pending['return_copies'], [row])
        self.assertEqual(self._a10_copies(edit), [copy])
        self.assertEqual(copy.stat().st_ino, identity.st_ino)
        self.assertEqual(shell.read_bytes(), b'# original\n')
        self.assertEqual(len(self.extractions), 1)

    def test_a10_restore_no_space_before_tar_and_second_edit_after_copy(self):
        import errno
        shell, state, _ = self._a10_shell()
        m = self.move
        first, second = b'# first edit\n', b'# later edit\n'
        shell.write_bytes(first)
        keep = m.keep_copy
        def full(copy, raw, notice):
            if raw == first:
                raise OSError(errno.ENOSPC, 'No space left')
            return keep(copy, raw, notice)
        with patch.object(m, 'keep_copy', side_effect=full), self.assertRaisesRegex(OSError, 'space'):
            m.restore(state)
        self.assertEqual(len(self.archive_reads), 1)
        self.assertEqual(self.extractions, [])
        self.assertEqual(shell.read_bytes(), first)
        with patch.object(m, 'run', side_effect=InterruptedError), self.assertRaises(InterruptedError):
            m.restore(state)
        self.assertTrue(any(p != shell for p in self._a10_copies(first)))
        shell.write_bytes(second)
        m.restore(state)
        self.assertEqual(len(self.extractions), 1)
        self.assertEqual(shell.read_bytes(), b'# original\n')
        for raw in (first, second):
            self.assertEqual(len(self._a10_copies(raw)), 1)

    def _a10_returned_child(self, replace_root):
        import json
        m = self.move
        old, new = self.root / 'etc/ce-dev', self.root / 'etc/om'
        old.mkdir(parents=True)
        child = old / 'AGENTS.md'
        child.write_bytes(b'original')
        info = old.stat()
        state, _ = self._a10_restore(child)
        pair = [str(old), str(new), info.st_dev, info.st_ino]
        state.update(moves=[pair], reversing=['files', 'move:' + str(old)])
        m.rename(old, new, *pair[2:])
        m.once(state, 'back-move:' + str(old), lambda: m.rename(new, old, *pair[2:]))
        if replace_root:
            old.rename(old.with_name('saved-root'))
            old.mkdir()
        else:
            child.rename(old / 'saved-child')
        child.write_bytes(b'new occupant')
        sibling = old / 'unselected'
        sibling.write_bytes(b'keep this')
        m.restore(json.loads(m.JOURNAL.read_bytes()))
        self.assertEqual(child.read_bytes(), b'original')
        self.assertIn(str(child).lstrip('/'), self.extractions[0])
        self.assertEqual(sibling.read_bytes(), b'keep this')
        self.assertEqual(len(self._a10_copies(b'new occupant')), 1)

    def test_a10_replaced_returned_root_before_restore(self):
        self._a10_returned_child(True)

    def test_a10_replaced_returned_child_before_restore(self):
        self._a10_returned_child(False)

    def test_a10_refuse_link_parent_without_touching_referent(self):
        m = self.move
        parent = self.root / 'etc/ce-dev'
        parent.mkdir(parents=True)
        leaf = parent / 'AGENTS.md'
        leaf.write_bytes(b'original')
        state, _ = self._a10_restore(leaf)
        other = parent.with_name('other')
        parent.rename(other)
        (other / leaf.name).write_bytes(b'outside')
        parent.symlink_to(other, target_is_directory=True)
        with patch.object(m, 'run') as run, self.assertRaises((ValueError, OSError)):
            m.restore(state)
        run.assert_not_called()
        self.assertEqual((other / leaf.name).read_bytes(), b'outside')

    def test_a10_missing_shared_parent_is_never_invented_by_tar(self):
        m = self.move
        shell, state, _ = self._a10_shell()
        m.check_return_parents(state)
        shell.parent.rename(shell.parent.with_name('displaced'))
        with self.assertRaisesRegex(ValueError, 'Missing shared return parent'):
            m.restore(state)
        self.assertFalse(shell.parent.exists())
        self.assertEqual(self.extractions, [])

    def test_a10_restore_release_absence_and_command_link_preserves_arrivals(self):
        import os
        m = self.move
        file = self.root / 'original'
        file.write_bytes(b'original')
        state, _ = self._a10_restore(file)
        file.unlink()
        release = self.root / 'release-lane.json'
        command = self.root / 'omctl'
        release.write_bytes(b'new release state')
        command.symlink_to('unrelated-target')
        state.update(reversing=['files', 'install'], release_state=[], entry='original-target')
        with patch.object(m, 'RELEASE_STATE', (str(release),)), patch.object(m, 'BIN', command):
            m.restore(state)
        self.assertFalse(release.exists())
        self.assertEqual(file.read_bytes(), b'original')
        self.assertEqual(len(self.extractions), 1)
        self.assertEqual(os.readlink(command), 'original-target')
        with self.subTest('release'):
            self.assertEqual(len(self._a10_copies(b'new release state')), 1)
        with self.subTest('command'):
            import json
            self.assertCountEqual([os.readlink(p) for p in self.root.rglob('*') if p.is_symlink()],
                                  ['original-target', 'unrelated-target'])
            saved = json.loads(m.JOURNAL.read_bytes())
            kept, = [row[1] for row in saved['aside'] if row[0] == str(command)]
            self.assertEqual(os.readlink(kept), 'unrelated-target')

    def test_a10_restore_preserves_metadata_only_change(self):
        import os
        shell, state, _ = self._a10_shell()
        os.setxattr(shell, 'user.layout-test', b'local')
        shell.chmod(0o600)
        self.move.restore(state)
        self.assertEqual(shell.stat().st_mode & 0o777, 0o644)
        self.assertEqual(len(self.extractions), 1)
        kept = [p for p in self._a10_copies(b'# original\n') if 'user.layout-test' in os.listxattr(p)]
        self.assertEqual(len(kept), 1)
        self.assertNotEqual(kept[0], shell)
        self.assertEqual(os.getxattr(kept[0], 'user.layout-test'), b'local')
        self.assertEqual(kept[0].stat().st_mode & 0o777, 0o600)

    def test_a10_two_real_unpacks_leave_each_hermes_tree_vacant_again(self):
        import json
        m = self.move
        name = '/home/ce-hermes'
        folder = self.root / name[1:]
        folder.mkdir(parents=True)
        data = folder / 'current'
        data.write_bytes(b'stock')
        state, extract = self._a10_restore(folder)
        data.write_bytes(b'live')
        state.update(hermes_backup=[str(folder)], originals=[], reversing=['install'])
        seen = []
        def unpack(*args, **kw):
            seen.append(folder.exists())
            extract(*args, **kw)
            if len(seen) < 3:
                data.write_bytes(f'partial {len(seen)}'.encode())
                raise InterruptedError
        with patch.object(m, 'HERMES_TREES', (str(folder),)), patch.object(m, 'run', side_effect=unpack):
            for _ in range(2):
                with self.assertRaises(InterruptedError):
                    m.once(state, 'back-restore', lambda: m.restore(state))
                state = json.loads(m.JOURNAL.read_bytes())
            m.once(state, 'back-restore', lambda: m.restore(state))
        self.assertEqual(data.read_bytes(), b'stock')
        self.assertEqual(seen, [False, False, False])
        self.assertEqual(len(self.extractions), 3)
        for content in (b'live', b'partial 1', b'partial 2'):
            self.assertEqual(len(self._a10_copies(content)), 1)

    def test_a10_backup_validates_even_the_cron_leaf_before_any_rename(self):
        m, state = self.move, self._a8_state()
        tree = self.root / 'home/ce-hermes'
        cron = tree / '.hermes/cron/jobs.json'
        cron.parent.mkdir(parents=True)
        cron.write_bytes(b'[]\n')
        ledger = self.root / 'install-files.json'
        ledger.write_bytes(b'{}\n')
        creator = m.TMPFILES / 'ce-admin.conf'
        creator.write_bytes(b'original')
        release = self.root / 'release-status'
        release.write_bytes(b'present')
        state.update(edits=[str(cron)], originals=[str(creator)], creators=[{str(creator): 'digest'}, {}])
        state.pop('backup')
        self.enterContext(patch.object(m, 'LEDGER', str(ledger)))
        self.enterContext(patch.object(m, 'HERMES_TREES', (str(tree),)))
        self.enterContext(patch.object(m, 'RELEASE_STATE', (str(release),)))
        self.enterContext(patch.object(m, 'check_backup_space', return_value=[]))
        self.enterContext(patch.object(m, 'verify_hermes_backup', return_value={}))
        # Use real archives. A tree can be present while its separately requested edit is missing.
        missing = True
        def create(*args, **kw):
            if '-cpf' in args:
                opts = ['--exclude=' + str(cron).lstrip('/')] if missing else []
                subprocess.run(['tar', *opts, '-cpf', self.root / 'before.tar', '-C', '/', '--',
                                *(str(p).lstrip('/') for p in (ledger, creator, release, tree))], check=True)
            return ''
        with patch.object(m, 'run', side_effect=create):
            with self.assertRaisesRegex(ValueError, 'Missing backup members.*jobs.json'):
                m.backup(state)
            self.assertNotIn('backup', state)
            self.assertTrue(creator.exists())
            missing = False
            m.backup(state)
        self.assertIn('backup', state)
        all_names, trees = m.restore_set(state)
        self.assertEqual(all_names, set(map(str, (tree, cron, creator, release, ledger))))
        self.assertEqual(trees, {str(tree)})
        from itertools import combinations
        steps = ('creators-off', 'files', 'edit:' + str(cron), 'install', 'hermes-config')
        for n in range(len(steps) + 1):
            for subset in combinations(steps, n):
                names, selected = m.restore_set(state, set(subset))
                self.assertLessEqual(names, all_names)
                self.assertLessEqual(selected, trees)
                m.restore_members(self.root / 'before.tar', m.archive_roots(names), selected)
        early = m.restore_set(state, {'creators-off', 'edit:' + str(cron)})
        self.assertEqual(early, ({str(creator), str(cron)}, set()))

    def _a10_preflight_errors(self):
        import os
        import pwd
        m = self.move
        self._a8_state()
        m.UNITS.mkdir()
        m.SSH.parent.mkdir()
        m.SSH.write_text('Include /etc/ssh/sshd_config.d/*.conf\n')
        settings = dict(home=str(self.root), linux_user=pwd.getpwuid(os.getuid()).pw_name)
        for name in ('hold', 'checked_dir', 'check_window', 'fresh_login', 'plan_files', 'role_plan'):
            self.enterContext(patch.object(m, name))
        for name in ('check_stored_formats', 'check_settings_paths', 'check_backup_space', 'paths'):
            self.enterContext(patch.object(m, name, return_value=[]))
        self.enterContext(patch.object(m, 'account', return_value=None))
        self.enterContext(patch.object(m.om_settings, 'load', return_value=settings))
        self.enterContext(patch.object(m.om_settings, 'check_not_invented'))
        self.enterContext(patch.object(m.om_kit, 'installed_release', return_value={
            'state': 'ok', 'version': '0.6.634', 'source_commit': 'b' * 40}))
        self.enterContext(patch.object(m.move_agents, 'main'))
        def errors():
            # No system installation in this fixture. Look for the specific collected error.
            with self.assertRaisesRegex(ValueError, 'Preflight refused') as exc:
                m.preflight({'commit': 'a' * 40})
            self.assertFalse(m.JOURNAL.exists())
            return str(exc.exception)
        return errors

    def test_a10_preflight_names_unrelated_disabled_unit(self):
        m = self.move
        errors = self._a10_preflight_errors()
        unit = m.UNITS / 'om-personal.service'
        unit.write_text('[Service]\nExecStart=/usr/bin/true\n')
        self.assertIn(unit.name, errors())
        self.assertTrue(unit.exists())

    def test_a10_browser_rules_stop_before_access_and_leave_original_bytes(self):
        import json
        m = self.move
        a = m.move_agents
        main = a.main
        errors = self._a10_preflight_errors()
        settings = self.root / a.CLAUDE
        settings.parent.mkdir(parents=True)
        with patch.object(a, 'main', new=main), patch.object(m, 'access') as access:
            for bucket in ('allow', 'ask', 'deny'):
                with self.subTest(bucket=bucket):
                    raw = json.dumps({'env': {'CLAUDE_CODE_TMPDIR': str(self.root / '.cache/ce-dev/claude')},
                                      'hooks': {'PreToolUse': list(a.old_hooks()[:2])},
                                      'permissions': {bucket: ['mcp__ce-browser__browser_read']}},
                                     indent=4).encode() + b'\n'
                    settings.write_bytes(raw)
                    self.assertIn('Browser permission rules prevent the move: ' + bucket + ' (1)', errors())
                    self.assertEqual(settings.read_bytes(), raw)
                    access.assert_not_called()

    def test_a10_unit_controls_registered_preview_and_optional(self):
        import om_core
        m = self.move
        self._a8_state()
        m.UNITS.mkdir()
        for unit in ('om-postgresql-dev.service', 'om-mariadb-dev.service', 'om-preview-demo.service'):
            (m.UNITS / unit).write_text('[Service]\nExecStart=/usr/bin/true\n')
        registry = self.root / 'om-preview-local'
        old = registry.with_name('ce-preview-local')
        old.mkdir()
        (old / 'demo.json').write_text('{"id":"demo"}\n')
        with patch.object(om_core, 'LOCAL_REG', registry):
            m.check_retirements()
            old.rename(registry)
            m.check_retirements(installed=True)
            (registry / 'demo.json').unlink()
            with self.assertRaisesRegex(ValueError, 'om-preview-demo.service'):
                m.check_retirements(installed=True)

    def test_a10_group_writable_restore_parent_refused_before_access(self):
        m = self.move
        errors = self._a10_preflight_errors()
        parent = self.root / 'managed'
        parent.mkdir()
        original = parent / 'config'
        original.write_bytes(b'unchanged')
        parent.chmod(0o775)
        m.plan_files.side_effect = lambda state, check: state.update(originals=[str(original)])
        with patch.object(m, 'access') as access:
            self.assertIn('Unsafe return parent: ' + str(parent), errors())
            access.assert_not_called()
        self.assertFalse(m.JOURNAL.exists())
        self.assertEqual(original.read_bytes(), b'unchanged')
        self.assertTrue((m.BASE / 'before.tar').read_bytes() == b'archive')

    def test_a10_each_command_parent_checked_before_access(self):
        import os
        m = self.move
        errors = self._a10_preflight_errors()
        for key in ('BIN', 'LINK'):
            folder = self.root / key
            folder.mkdir()
            folder.chmod(0o775)
            command = folder / getattr(m, key).name
            command.symlink_to('original')
            with self.subTest(key=key), patch.object(m, key, command), patch.object(m, 'access') as access:
                self.assertIn('Unsafe return parent: ' + str(folder), errors())
                access.assert_not_called()
                self.assertEqual(os.readlink(command), 'original')
                self.assertEqual((m.BASE / 'before.tar').read_bytes(), b'archive')
                self.assertFalse(m.JOURNAL.exists())

    def _a10_pair_before_final_publication(self, missing):
        m, state, original, old, other = self._a9_proved_login()
        publish, calls = m.publish_ssh, []
        def after_first(text, mode, current):
            publish(text, mode, current)
            calls.append(text)
            if len(calls) == 1:
                if missing:
                    old.unlink()
                else:
                    old.write_text('AllowUsers other\n')
        with patch.object(m, 'publish_ssh', side_effect=after_first), \
                self.assertRaisesRegex(ValueError, 'Login conflict'):
            m.back(state)
        self.assertEqual(len(calls), 1)
        self.assertEqual(m.SSH.read_text(), calls[0])
        self.assertNotEqual(m.SSH.read_bytes(), original)
        self.assertTrue(m.JOURNAL.exists())
        self.assertNotIn('back-restored', state['done'])
        old.write_text('AllowUsers demo\n')
        m.back(state)
        self.assertEqual(m.SSH.read_bytes(), original)
        self.assertFalse(m.JOURNAL.exists())

    def test_a10_changed_recorded_drop_blocks_final_publication(self):
        self._a10_pair_before_final_publication(False)

    def test_a10_missing_recorded_drop_blocks_final_publication(self):
        self._a10_pair_before_final_publication(True)

    def _a10_access_only_repair(self, *, missing=False, cut=None):
        import io
        import json
        import stat
        m, state, original, old, _ = self._a9_proved_login()
        state.update(done=['access'], attempted=['access'])
        partner = pathlib.Path(state['access'][0][1])
        expected, mode = old.read_bytes(), stat.S_IMODE(old.stat().st_mode)
        edit = b'# local change\n' + expected
        if missing:
            old.unlink()
        else:
            old.write_bytes(edit)
        keep, write = m.keep_copy, m.store.write_atomic
        class Cut(BaseException):
            pass
        def after_copy(copy, raw, notice):
            keep(copy, raw, notice)
            if cut == 'copy' and raw == edit:
                raise Cut
        def after_write(path, *args, **kwargs):
            write(path, *args, **kwargs)
            if cut == 'write' and path == old:
                raise Cut
        with patch('sys.stderr', new_callable=io.StringIO) as log:
            if cut:
                with patch.object(m, 'keep_copy', side_effect=after_copy), \
                        patch.object(m.store, 'write_atomic', side_effect=after_write), \
                        patch.object(m, 'publish_ssh') as publish, self.assertRaises(Cut):
                    m.back(state)
                publish.assert_not_called()
                self.assertEqual(old.read_bytes(), edit if cut == 'copy' else expected)
                self.assertEqual(partner.read_bytes(), expected)
                kept, = [p for p in self._a10_copies(edit) if p != old]
                saved = kept.stat()
                state = json.loads(m.JOURNAL.read_bytes())
            m.back(state)
        self.assertEqual(state['last'], ['back', 'done'])
        self.assertFalse(m.JOURNAL.exists())
        self.assertEqual(m.SSH.read_bytes(), original)
        self.assertEqual(old.read_bytes(), expected)
        self.assertEqual(stat.S_IMODE(old.stat().st_mode), mode)
        self.assertFalse(partner.exists())
        if not missing:
            copy, = self._a10_copies(edit)
            self.assertEqual(copy.parent, m.BASE)
            self.assertEqual(stat.S_IMODE(copy.stat().st_mode), 0o600)
            self.assertIn(str(old), log.getvalue())
            self.assertIn(str(copy), log.getvalue())
            if cut:
                self.assertEqual(copy.stat().st_ino, saved.st_ino)

    def test_a10_access_only_keeps_old_edit_and_recovers_from_partner(self):
        self._a10_access_only_repair()

    def test_a10_access_only_recovers_missing_old_file(self):
        self._a10_access_only_repair(missing=True)

    def test_a10_access_only_replays_after_copy(self):
        self._a10_access_only_repair(cut='copy')

    def test_a10_access_only_replays_after_write(self):
        self._a10_access_only_repair(cut='write')

    def _a10_unproved_partner(self, reason):
        m, state, original, old, _ = self._a9_proved_login()
        state.update(done=['access'], attempted=['access'])
        partner = pathlib.Path(state['access'][0][1])
        active = m.SSH.read_bytes()
        old.write_bytes(b'# owner edit\n')
        if reason == 'content':
            partner.write_bytes(b'# unknown\n')
        else:
            partner.chmod(state['ssh_inputs'][str(partner)][1] ^ 0o040)
        with patch.object(m, 'publish_ssh') as publish, self.assertRaisesRegex(ValueError, 'Login conflict'):
            m.back(state)
        publish.assert_not_called()
        self.assertEqual(m.SSH.read_bytes(), active)
        self.assertEqual(old.read_bytes(), b'# owner edit\n')
        self.assertTrue(partner.exists())

    def test_a10_access_only_partner_bytes_changed(self):
        self._a10_unproved_partner('content')

    def test_a10_access_only_partner_mode_changed(self):
        self._a10_unproved_partner('mode')

    def test_a10_parked_metadata_in_scanned_folder_does_not_block_next_start(self):
        import io
        import os
        m = self.move
        home = self.root / 'home/demo'
        file = home / '.local/bin/personal'
        file.parent.mkdir(parents=True)
        file.write_bytes(b'original\n')
        state, _ = self._a10_restore(file)
        state['home'] = str(home)
        edit = b'# preserved reference /usr/local/lib/ce-dev/lib\n'
        file.write_bytes(edit)
        os.setxattr(file, 'user.layout-test', b'keep')
        with patch('sys.stderr', new_callable=io.StringIO) as log:
            m.restore(state)
        self.assertEqual(file.read_bytes(), b'original\n')
        saved, = self._a10_copies(edit)
        self.assertEqual(os.getxattr(saved, 'user.layout-test'), b'keep')
        self.assertIn(str(file), log.getvalue())
        self.assertIn(str(saved), log.getvalue())
        self.assertEqual(m.check_settings_paths(home, etc=self.root / 'etc', base=self.root), [])

    def test_a10_late_unit_survives_installer_retirement(self):
        import om_install
        import om_release
        m = self.move
        self._a8_state()
        m.UNITS.mkdir()
        unit = m.UNITS / 'om-personal.timer'
        unit.write_text('[Timer]\nOnBootSec=5min\n')
        proof = {'commit': 'a' * 40, 'manifest_digest': 'b' * 64}
        def installer(log, *args):
            if 'apply' in args:
                om_install.cleanup_stale_units('dev', unit_dir=m.UNITS, templates=ROOT / 'kit/templates',
                                               preview_reg=self.root / 'previews')
        with patch.object(m, 'checked_dir'), patch.object(m.shutil, 'copytree', side_effect=lambda a, b, **kw: b.mkdir()), \
                patch.object(m.protected, 'verify_manifest_tree', return_value=(None, proof['manifest_digest'])), \
                patch.object(m.om_kit, '_save'), patch.object(om_release, '_in_layout_move', return_value=True), \
                patch.object(m, 'run_logged', side_effect=installer), patch.object(om_install, '_stop_and_disable_unit') as stop, \
                patch.object(m.om_manage, 'STATE', self.root / 'ledger'), \
                patch.object(m.om_kit, 'installed_release', return_value={'source_commit': proof['commit']}):
            try:
                m.install(proof)
            except ValueError as exc:
                self.assertIn(unit.name, str(exc))
            else:
                self.assertTrue(unit.exists(), 'installer removed a foreign unit')
                self.fail('late unit was not refused before invoking the installer')
            stop.assert_not_called()
        self.assertTrue(unit.exists())

    def test_a10_preflight_refuses_occupied_ssh_candidate(self):
        m = self.move
        errors = self._a10_preflight_errors()
        candidate = m.SSH.with_name('.os-move-sshd_config')
        candidate.write_bytes(b'other file')
        with self.subTest('regular'):
            self.assertIn(candidate.name, errors())
        candidate.unlink()
        candidate.symlink_to('missing')
        with self.subTest('dangling link'):
            self.assertIn(candidate.name, errors())
        self.assertTrue(candidate.is_symlink())

    def test_a10_publish_never_consumes_foreign_ssh_candidate(self):
        m = self.move
        self._a8_state()
        m.SSH.parent.mkdir()
        m.SSH.write_bytes(b'original')
        candidate = m.SSH.with_name('.os-move-sshd_config')
        for failure in (None, ValueError('invalid ssh policy')):
            with self.subTest(failure=failure), patch.object(m, 'check_access', side_effect=failure):
                candidate.write_bytes(b'foreign')
                info = candidate.stat()
                with self.assertRaises((ValueError, OSError)):
                    m.publish_ssh('changed', 0o600)
                self.assertTrue(candidate.exists(), 'foreign candidate disappeared')
                self.assertEqual(candidate.stat().st_ino, info.st_ino)
                self.assertEqual(candidate.read_bytes(), b'foreign')
                self.assertEqual(m.SSH.read_bytes(), b'original')

    def _a10_return_ssh_occupant(self, kind):
        import io
        import json
        import os
        m, state, original, old, other = self._a9_proved_login()
        candidate = m.SSH.with_name('.os-move-sshd_config')
        referent = self.root / 'unrelated'
        referent.write_text('keep')
        if kind == 'link':
            candidate.symlink_to(referent)
        elif kind == 'fifo':
            os.mkfifo(candidate)
        elif kind == 'directory':
            candidate.mkdir()
            (candidate / 'private').write_text('keep directory')
        else:
            candidate.write_text('keep occupant')
        before = candidate.lstat()
        with patch('sys.stderr', new_callable=io.StringIO) as messages:
            m.back(state)
        self.assertEqual(state['last'], ['back', 'done'])
        self.assertFalse(m.JOURNAL.exists())
        closed, = self.root.glob('returned-*.json')
        kept, = [pathlib.Path(row[1]) for row in json.loads(closed.read_bytes())['aside']
                 if row[0] == str(candidate)]
        self.assertIn(str(kept), messages.getvalue())
        self.assertIn(str(candidate), messages.getvalue())
        self.assertTrue(os.path.samestat(before, kept.lstat()))
        self.assertEqual(referent.read_text(), 'keep')
        self.assertFalse(os.path.lexists(candidate))
        self.assertFalse(m.SSH.is_symlink())
        self.assertEqual(m.SSH.read_bytes(), original)
        if kind == 'directory':
            self.assertEqual((kept / 'private').read_text(), 'keep directory')
        if kind == 'regular':
            self.assertEqual(kept.read_text(), 'keep occupant')

    def test_a10_ssh_return_keeps_link(self):
        self._a10_return_ssh_occupant('link')

    def test_a10_ssh_return_keeps_fifo(self):
        self._a10_return_ssh_occupant('fifo')

    def test_a10_ssh_return_keeps_directory(self):
        self._a10_return_ssh_occupant('directory')

    def test_a10_ssh_return_keeps_regular(self):
        self._a10_return_ssh_occupant('regular')

    def test_a10_busy_second_attempt_cannot_claim_first_archive(self):
        import copy
        import hashlib
        import json
        m, first = self.move, self._a8_state()
        first.pop('backup')
        archive = m.BASE / 'before.tar'
        archive.unlink()
        second = copy.deepcopy(first)
        def create(*args, **kw):
            if '-cpf' in args:
                ledger = self.root / m.LEDGER.lstrip('/')
                ledger.parent.mkdir(parents=True, exist_ok=True)
                ledger.write_bytes(b'{}\n')
                subprocess.run(['tar', '-cpf', archive, '-C', self.root, m.LEDGER.lstrip('/')], check=True)
            return ''
        with patch.object(m, 'check_backup_space', return_value=[]), patch.object(m, 'run', side_effect=create), \
                patch.object(m, 'verify_hermes_backup', return_value={}):
            m.once(first, 'backup', lambda: m.backup(first))
        first_backup = archive.read_bytes()
        mutation = m.mutate
        def interrupt(path, *args, **kw):
            mutation(path, *args, **kw)
            if path == m.JOURNAL:
                raise InterruptedError
        with patch.object(m, 'mutate', side_effect=interrupt), self.assertRaises(InterruptedError):
            m.finish_back(first, set(first['attempted']), False)
        closed, = self.root.glob('returned-*.json')
        self.assertEqual(closed.name, 'returned-' + first['backup_number'] + '.json')
        self.assertEqual(hashlib.sha256(archive.read_bytes()).hexdigest(), json.loads(closed.read_bytes())['backup'])
        sock = 'ce-owner-requests.socket'
        second.update(boot='second', active=[sock], units=[[sock, 'om-owner-requests.socket']])
        def system(*args, **kw):
            return self._service_row('ce-owner-requests@7.service') if '*' in args else ''
        with patch.object(m, 'HANDLER_WAIT', 0), patch.object(m, 'run', new=system), \
                patch.object(m, 'slice_inventory', new=self.real_inventory), \
                self.assertRaisesRegex(ValueError, 'Requests still busy'):
            m.forward(second, {})
        self.assertEqual(second['last'], ['back', 'done'])
        other, = set(self.root.glob('returned-*.json')) - {closed}
        self.assertNotIn('backup', json.loads(other.read_bytes()))
        self.assertFalse(other.with_name(other.stem.replace('returned-', 'before-') + '.tar').exists())
        self.assertEqual(archive.read_bytes(), first_backup)


    def _a11_stage(self, path, entry):
        # Give a fixed system name a real fixture entry, including dangling links.
        import os
        lstat = os.lstat
        def inspect(name, **kwargs):
            if name in (path, str(path)) and kwargs.get('dir_fd') is None:
                return lstat(entry)
            return lstat(name, **kwargs)
        return patch.object(os, 'lstat', new=inspect)

    def test_a11_stage_occupied(self):
        import om_machine_update as update
        m = self.move
        errors = self._a10_preflight_errors()
        engine = self.root / '.npm-global/ce-browser-engine'
        ident = update.engine_ident(*update.browser_engine_inputs(ROOT / 'kit'))
        names = [m.BIN.with_name('.omctl.new'), pathlib.Path('/etc/sudoers.d/.om-sudoers-check'),
                 engine / '.current.om-new', engine / ('.stage-' + ident)]
        for prefix, base in (('ce-hermes', 'ce-dev'), ('om-hermes', 'om')):
            home = pathlib.Path('/home') / prefix / '.hermes'
            names += [home / 'scripts/.om-digest.py.om-tmp', home / 'scripts/.ce-om-digest.py.om-tmp',
                      pathlib.Path('/var/lib') / base / 'hermes/env/.refused.json.new',
                      *(home / 'skins' / ('.' + p.name + '.om-new')
                        for p in (ROOT / 'kit/templates/hermes-seed/skins').glob('*.yaml'))]
        entry = self.root / 'occupied'
        for link in (False, True):
            if link:
                entry.symlink_to('missing')
            else:
                entry.write_bytes(b'keep')
            for path in names:
                with self.subTest(path=path, link=link), self._a11_stage(path, entry):
                    self.assertIn(str(path), errors())
                    self.assertEqual(entry.readlink() if link else entry.read_bytes(),
                                     pathlib.Path('missing') if link else b'keep')
            entry.unlink()

    def _a11_install(self, candidate, entry, after_staging=None):
        import om_release
        m = self.move
        self._a8_state()
        m.UNITS.mkdir()
        proof = {'commit': 'a' * 40, 'manifest_digest': 'b' * 64}
        with patch.object(m, 'checked_dir'), patch.object(m.shutil, 'copytree', side_effect=lambda a, b, **kw: b.mkdir()), \
                patch.object(m.protected, 'verify_manifest_tree', return_value=(None, proof['manifest_digest'])), \
                patch.object(m.om_kit, '_save', side_effect=after_staging), \
                patch.object(om_release, '_in_layout_move', return_value=True), \
                patch.object(m.om_settings, 'load', return_value={'home': str(self.root)}), \
                patch.object(m.om_kit, 'installed_release', return_value={'source_commit': proof['commit']}), \
                self._a11_stage(candidate, entry), patch.object(m, 'run_logged') as run:
            with self.assertRaises(ValueError) as raised:
                m.install(proof)
            self.assertIn(str(candidate), str(raised.exception))
            run.assert_not_called()

    def test_a11_sqlite_sidecars_follow_database_rule_only_for_regular_files(self):
        m = self.move
        orca = self.root / '.config/orca'
        runtime = (self.root / m.move_agents.CODEX_RUNTIME_CONFIG).parent
        data = b'helper = "/usr/local/lib/ce-dev/bin/tool"\n'
        skipped = set()
        for folder in (runtime, orca, self.root / '.config/another-app'):
            folder.mkdir(parents=True, exist_ok=True)
            for database in ('state_5.sqlite', 'thread_history_1.sqlite', 'other.db'):
                for suffix in ('', '-wal', '-shm', '-journal'):
                    path = folder / (database + suffix)
                    path.write_bytes(data)
                    skipped.add(path)
        def scan():
            return m.check_settings_paths(self.root, etc=self.root / 'etc', base=self.root)
        read = pathlib.Path.read_bytes
        def settings_only(path):
            self.assertNotIn(path, skipped, f'Database content read during planning: {path}')
            return read(path)
        with patch.object(pathlib.Path, 'read_bytes', new=settings_only):
            self.assertEqual(scan(), [])
            checked = [runtime / name for name in ('settings.toml', 'settings-wal', 'settings-shm',
                                                    'settings-journal', 'settings.log-wal', 'work.db-wal.txt')]
            for path in checked:
                path.write_bytes(data)
            link = orca / 'linked.db-wal'
            link.symlink_to('/usr/local/lib/ce-dev/bin/tool')
            self.assertCountEqual(scan(), [f'Unexpected old path/env in settings file: {p}' for p in (*checked, link)])
        self.assertTrue(link.is_symlink())
        for path in skipped:
            self.assertEqual(path.read_bytes(), data)

    def test_a11_hermes_pair_requires_both_files_and_matching_records(self):
        import hashlib
        import json
        m = self.move
        folder = self.root / 'etc/hermes'
        folder.mkdir(parents=True)
        pair = (folder / 'config.yaml', folder / '.env')
        ledger = self.root / 'install-files.json'
        records = {str(p): hashlib.sha256(p.name.encode()).hexdigest() for p in pair}
        def plan(entries):
            ledger.write_text(json.dumps(entries))
            state = dict(home=str(self.root), units=[], access=[], active=[], enabled=[])
            errors = []
            with patch.object(m, 'HERMES_FILES', tuple(map(str, pair))), \
                    patch.object(m.om_kit, '_owned', return_value=True), \
                    patch.object(m, 'Path', side_effect=lambda p: ledger if str(p) == m.LEDGER else pathlib.Path(p)), \
                    patch.object(m, 'exists', side_effect=lambda p: p.is_relative_to(self.root) and p.exists()):
                m.plan_files(state, lambda ok, reason: None if ok else errors.append(reason))
            self.assertFalse(m.JOURNAL.exists())
            self.assertEqual(json.loads(ledger.read_text()), entries)
            return errors
        self.assertEqual(plan({}), [])
        for path in pair:
            path.write_text(path.name)
        self.assertEqual(plan(records), [])
        for path in pair:
            partial = {key: value for key, value in records.items() if key != str(path)}
            with self.subTest(path=path, fault='unrecorded'):
                self.assertIn(f'Unrecorded managed Hermes file: {path}', plan(partial))
                self.assertEqual(path.read_text(), path.name)
            with self.subTest(path=path, fault='edited'):
                path.write_text('edited')
                self.assertIn(f'Managed file drift: {path}', plan(records))
                self.assertEqual(path.read_text(), 'edited')
            with self.subTest(path=path, fault='missing partner'):
                path.unlink()
                self.assertIn(f'Missing managed Hermes file: {path}', plan(partial))
                self.assertFalse(path.exists())
                path.write_text(path.name)

    def test_a11_two_older_engines_require_proof_before_pruning(self):
        import os
        import om_machine_update as update
        self.enterContext(patch.object(update, 'uidgid', return_value=(os.getuid(), os.getgid())))
        m = self.move
        engine = self.root / update.ENGINE_TREES.relative_to(update.HOME)
        def complete(version):
            package = '{"version": "' + version + '"}\n'
            lock = '{"lockfileVersion": 3, "version": "' + version + '"}\n'
            tree = engine / update.engine_ident(package, lock)
            tree.mkdir(parents=True)
            (tree / 'package.json').write_text(package)
            (tree / 'package-lock.json').write_text(lock)
            (tree / '.ce-complete').write_text(tree.name + '\n')
            return tree
        older, current = complete('1.0.0'), complete('2.0.0')
        (engine / 'current').symlink_to(current.name)
        release = update.engine_ident(*update.browser_engine_inputs(ROOT / 'kit'))
        self.assertFalse((engine / release).exists())
        m.check_staging(self.root)
        def refused(path):
            with self.assertRaises(ValueError) as error:
                m.check_staging(self.root)
            self.assertIn(str(path), str(error.exception))
        unrelated = engine / 'unrelated'
        unrelated.mkdir()
        refused(unrelated)
        unrelated.rmdir()
        for name in ('package.json', 'package-lock.json', '.ce-complete'):
            path = older / name
            saved = older / '.saved'
            path.rename(saved)
            with self.subTest(name=name, fault='missing'):
                refused(older)
            with self.subTest(name=name, fault='wrong contents'):
                path.write_bytes((current / name).read_bytes())
                refused(older)
                path.unlink()
            with self.subTest(name=name, fault='link to the correct bytes'):
                path.symlink_to(saved.name)
                refused(older)
                self.assertTrue(path.is_symlink())
                path.unlink()
            saved.rename(path)
        m.check_staging(self.root)
        self.assertEqual((engine / 'current').readlink(), pathlib.Path(current.name))

    def test_a11_engine_refuses_destructive_install_only_when_needed(self):
        import os
        import om_machine_update as update
        self.enterContext(patch.object(update, 'uidgid', return_value=(os.getuid(), os.getgid())))
        m = self.move
        engine = self.root / '.npm-global/ce-browser-engine'
        ident = update.engine_ident(*update.browser_engine_inputs(ROOT / 'kit'))
        target = engine / ident
        target.mkdir(parents=True)
        (target / 'mine').write_bytes(b'incomplete')
        with self.assertRaises(ValueError) as raised:
            m.check_staging(self.root)
        self.assertIn(str(target), str(raised.exception))
        (target / '.ce-complete').write_text(ident + '\n')
        package, lock = update.browser_engine_inputs(ROOT / 'kit')
        (target / 'package.json').write_text(package)
        (target / 'package-lock.json').write_text(lock)
        other = engine / 'unrelated'
        other.mkdir()
        (other / 'mine').write_bytes(b'keep')
        with self.assertRaises(ValueError) as raised:
            m.check_staging(self.root)
        self.assertIn(str(other), str(raised.exception))
        (engine / 'current').symlink_to(ident)
        m.check_staging(self.root)
        self.assertEqual((other / 'mine').read_bytes(), b'keep')
        self.assertEqual((target / 'mine').read_bytes(), b'incomplete')

    def test_a11_late_stage(self):
        m = self.move
        path = m.BIN.with_name('.omctl.new')
        self._a11_install(path, path, lambda *_: path.write_bytes(b'late file'))
        self.assertEqual(path.read_bytes(), b'late file')

    def test_a11_stage_before_access(self):
        m, state = self.move, self._a8_state()
        state.update(done=[], attempted=[])
        path = m.BIN.with_name('.omctl.new')
        path.symlink_to('missing')
        with patch.object(m, 'check_stored_formats', return_value=[]), \
                patch.object(m, 'check_settings_paths', return_value=[]), patch.object(m, 'access') as access:
            with self.assertRaises(ValueError) as raised:
                m.forward(state, {})
            self.assertIn(str(path), str(raised.exception))
            access.assert_not_called()
            self.assertFalse(m.JOURNAL.exists())
            self.assertTrue(path.is_symlink())

    def test_a11_interrupted_stage(self):
        import om_install
        target = self.root / '10-om-editor'
        entry = target.with_name('.om-sudoers-check')
        def interrupted(path, text, mode):
            self.assertEqual(path, entry)
            path.write_text(text)
            raise InterruptedError
        with patch.object(om_install, 'STATIC_DOCUMENTS', {str(target): 'staged'}), \
                patch.object(om_install, 'atomic', side_effect=interrupted), self.assertRaises(InterruptedError):
            om_install.write_sudoers(str(target))
        self._a11_install(pathlib.Path('/etc/sudoers.d') / entry.name, entry)
        self.assertEqual(entry.read_text(), 'staged')
        self.assertFalse(target.exists())

    def test_a11_late_hermes_stage(self):
        import om_hermes
        m = self.move
        path = pathlib.Path('/home/om-hermes/.hermes/scripts/.om-digest.py.om-tmp')
        entry = self.root / 'occupied'
        entry.write_bytes(b'keep')
        with self._a11_stage(path, entry), patch.object(m, 'exists', return_value=True), \
                patch.object(om_hermes, 'prepare_start') as prepare, self.assertRaises(ValueError) as raised:
            m.reconcile_hermes()
        self.assertIn(str(path), str(raised.exception))
        prepare.assert_not_called()
        self.assertEqual(entry.read_bytes(), b'keep')

    def _a11_ids(self, overrides):
        # Model root-owned fixture directories without chown. Only descriptors for
        # known directory inodes change. Files, links and the walk itself stay real.
        import os
        import stat
        folders = [self.root.parent, self.root, *(p for p in self.root.rglob('*') if p.is_dir())]
        by_inode = {(p.stat().st_dev, p.stat().st_ino): p for p in folders}
        fstat = os.fstat
        def inspect(fd):
            info = fstat(fd)
            folder = by_inode.get((info.st_dev, info.st_ino))
            if folder is None:
                return info
            uid, gid, mode = overrides.get(folder, (0, 0, 0o755))
            fields = list(info)
            fields[0] = stat.S_IFDIR | mode
            fields[4:6] = uid, gid
            return os.stat_result(fields)
        self.enterContext(patch.object(os, 'fstat', new=inspect))

    def _a11_return(self, *, grandparent=False, retry=False):
        import json
        m = self.move
        old, new = self.root / 'etc/ce-dev', self.root / 'etc/om'
        old.mkdir(parents=True)
        child = old / 'AGENTS.md'
        child.write_bytes(b'original')
        info = old.stat()
        state, _ = self._a10_restore(child)
        pair = [str(old), str(new), info.st_dev, info.st_ino]
        step = 'back-move:' + str(old)
        state.update(home=str(self.root / 'home/demo'), uid=1501, moves=[pair], reversing=['files', 'move:' + str(old)])
        m.rename(old, new, *pair[2:])
        m.once(state, step, lambda: m.rename(new, old, *pair[2:]))
        old.rename(old.with_name('saved-root'))
        old.mkdir()
        child.write_bytes(b'new occupant')
        bad = old.parent if grandparent else old
        bad.chmod(0o755)
        owners = {}
        self._a11_ids(owners)
        if retry:
            save = m.save
            def cut(state, label, outcome):
                save(state, label, outcome)
                if state.get('return_copies'):
                    raise InterruptedError
            with patch.object(m, 'save', side_effect=cut), self.assertRaises(InterruptedError):
                m.once(state, 'back-restore', lambda: m.restore(state))
            copy = pathlib.Path(state['return_copies'][0][1])
            self.assertEqual(copy.read_bytes(), b'new occupant')
        owners[bad] = (1501, 1501, 0o755)  # Even the configured user cannot own a system parent.
        state = json.loads(m.JOURNAL.read_bytes())
        self.assertIn(step, state['done'])
        with self.assertRaises(ValueError) as raised:
            m.once(state, 'back-restore', lambda: m.restore(state))
        self.assertIn(str(bad), str(raised.exception))
        self.assertEqual(self.extractions, [])
        self.assertEqual(child.read_bytes(), b'new occupant')
        state = json.loads(m.JOURNAL.read_bytes())
        self.assertEqual(state['last'], ['back-restore', 'pending'])
        if retry:
            self.assertEqual(copy.read_bytes(), b'new occupant')
            owners.clear()
            m.once(state, 'back-restore', lambda: m.restore(state))
            self.assertEqual(child.read_bytes(), b'original')
            self.assertEqual(self._a10_copies(b'new occupant'), [copy])
            self.assertIn('back-restore', state['done'])

    def test_a11_wrong_owner_after_back_move(self):
        self._a11_return()

    def test_a11_wrong_grandparent(self):
        self._a11_return(grandparent=True)

    def test_a11_repair_then_retry(self):
        self._a11_return(retry=True)

    def test_a11_root_local_above_owner_and_foreign_home_parent(self):
        m = self.move
        home = self.root / 'home/demo'
        local = home / '.local'
        folder = local / 'state/ce-dev'
        folder.mkdir(parents=True)
        state = dict(home=str(home), uid=1501, originals=[str(folder / 'record')], edits=[], accounts=[])
        owners = {p: (1501, 1501, 0o700) for p in (home, folder.parent, folder)}
        self._a11_ids(owners)
        m.check_return_parents(state)
        self.assertIn(str(folder), state['return_parents'])
        owners[local] = (1502, 1502, 0o755)
        with self.assertRaises(ValueError) as raised:
            m.check_return_parents(state)
        self.assertIn(str(local), str(raised.exception))

    def test_a11_runtime_group_must_match(self):
        import os
        m = self.move
        runtime = self.root / 'run'
        refresh = runtime / 'ce-admin/om-refresh'
        refresh.mkdir(parents=True)
        state = dict(home=str(self.root / 'home/demo'), uid=1501, gid=1503, accounts=[], edits=[],
                     originals=['/run/ce-admin/om-refresh/job'])
        owners = {refresh: (0, 1503, 0o770)}
        self._a11_ids(owners)
        original = os.open
        def redirect(name, flags, *args, **kwargs):
            if name == 'run' and kwargs.get('dir_fd') is not None:
                return original(runtime, flags)
            return original(name, flags, *args, **kwargs)
        with patch.object(os, 'open', new=redirect):
            owners[refresh] = (0, 1504, 0o770)
            with self.assertRaises(ValueError) as raised:
                m.check_return_parents(state)
            self.assertIn('/run/ce-admin/om-refresh', str(raised.exception))
            owners[refresh] = (0, 1503, 0o770)
            m.check_return_parents(state)

    def test_a11_neon_recovery_requires_outside_scan_callback(self):
        m = self.move
        state, path = self._a10_agent()
        original = path.read_bytes()
        edited = original + b'# owner edit\n'
        path.write_bytes(edited)
        issues = m.move_agents.main(state, 'back')
        self.assertTrue(issues, 'direct return parked a legacy launcher in the scan')
        self.assertEqual(path.read_bytes(), edited)
        self.assertFalse(state.get('aside'))
        m.back(state)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(len(self._a10_copies(edited)), 1)
        self._a10_scan()

    def test_a11_browser_rule_after_plan_blocks_forward_before_access(self):
        import json
        import os
        m, state = self.move, self._a8_state()
        a = m.move_agents
        settings = self.root / a.CLAUDE
        settings.parent.mkdir(parents=True)
        state.update(done=[], attempted=[], uid=os.getuid())
        clean = {'env': {'CLAUDE_CODE_TMPDIR': str(self.root / '.cache/ce-dev/claude')},
                 'hooks': {'PreToolUse': list(a.old_hooks()[:2])}}
        settings.write_text(json.dumps(clean) + '\n')
        settings.chmod(0o600)
        self.assertEqual(a.main(state, 'plan'), [])
        self.assertIn(a.CLAUDE, state['agent_fields'])
        with patch.object(m, 'check_stored_formats', return_value=[]), \
                patch.object(m, 'check_settings_paths', return_value=[]), patch.object(m, 'access') as access:
            for bucket in ('allow', 'ask', 'deny'):
                with self.subTest(bucket=bucket):
                    raw = json.dumps(dict(clean, permissions={bucket: ['mcp__ce-browser__browser_read']})).encode()
                    settings.write_bytes(raw)
                    with self.assertRaisesRegex(ValueError, 'Browser permission rules prevent the move: ' + bucket):
                        m.forward(state, {})
                    access.assert_not_called()
                    self.assertEqual(settings.read_bytes(), raw)
                    with patch.object(a, 'check_before_access', return_value=None):
                        control = dict(state, done=[], attempted=[])
                        m.forward(control, {})
                    access.assert_called_once_with(control)
                    access.reset_mock()

    def _a12_engine(self):
        import os
        import om_machine_update as update
        self.enterContext(patch.object(update, 'uidgid', return_value=(os.getuid(), os.getgid())))
        engine = self.root / update.ENGINE_TREES.relative_to(update.HOME)
        inputs = update.browser_engine_inputs(ROOT / 'kit')
        tree = engine / update.engine_ident(*inputs)
        tree.mkdir(parents=True)
        for name, text in zip(('package.json', 'package-lock.json'), inputs):
            (tree / name).write_text(text)
        (tree / '.ce-complete').write_text(tree.name + '\n')
        return tree, engine / 'current'

    def test_a12_e1_regular_selector_and_directory(self):
        tree, current = self._a12_engine()
        self.move.check_staging(self.root)
        for kind in ('file', 'directory'):
            current.mkdir() if kind == 'directory' else current.write_bytes(b'keep')
            with self.subTest(kind=kind):
                original = current.lstat()
                with self.assertRaises(ValueError) as exc:
                    self.move.check_staging(self.root)
                self.assertIn(str(current), str(exc.exception))
                self.assertEqual(current.lstat(), original)
                if current.is_file():
                    self.assertEqual(current.read_bytes(), b'keep')
            current.rmdir() if current.is_dir() else current.unlink()

    def test_a12_e2_foreign_selector(self):
        import os
        import om_machine_update as update
        tree, current = self._a12_engine()
        alias = current.parent / ('1' * 16)
        alias.symlink_to(tree.name)
        for target in ('../missing', '2' * 16, alias.name, str(tree), './' + tree.name, 'other'):
            current.symlink_to(target)
            with self.subTest(target=target):
                with self.assertRaises(ValueError) as exc:
                    self.move.check_staging(self.root)
                self.assertIn(str(current), str(exc.exception))
                self.assertEqual(os.readlink(current), target)
            current.unlink()
        current.symlink_to(tree.name)
        with patch.object(update, 'uidgid', return_value=(os.getuid() + 1, os.getgid())):
            with self.assertRaises(ValueError) as exc:
                self.move.check_staging(self.root)
            self.assertIn(str(current), str(exc.exception))

    def test_a12_e3_owned_selector_and_release(self):
        import om_machine_update as update
        tree, current = self._a12_engine()
        inputs = ('{}\n', '{"lockfileVersion":3}\n')
        prior = tree.with_name(update.engine_ident(*inputs))
        prior.mkdir()
        for name, text in zip(('package.json', 'package-lock.json'), inputs):
            (prior / name).write_text(text)
        (prior / '.ce-complete').write_text(prior.name + '\n')
        current.symlink_to(prior.name)
        self.move.check_staging(self.root)
        update._link(current, tree)
        self.move.check_staging(self.root)
        self.assertEqual(current.readlink(), pathlib.Path(tree.name))
        self.assertTrue(self.move.installer_engine(prior))

    def test_a12_e4_matching_marker_does_not_prove_the_requested_release(self):
        tree, current = self._a12_engine()
        current.symlink_to(tree.name)
        for name in ('package.json', 'package-lock.json'):
            path = tree / name
            saved = tree / '.saved'
            path.rename(saved)
            for fault in ('missing', 'wrong', 'linked'):
                if fault == 'wrong':
                    path.write_text('{}')
                if fault == 'linked':
                    path.symlink_to(saved.name)
                with self.subTest(name=name, fault=fault):
                    with self.assertRaises(ValueError) as exc:
                        self.move.check_staging(self.root)
                    self.assertIn(str(tree), str(exc.exception))
                path.unlink(missing_ok=True)
            saved.rename(path)

    def test_a12_selector_replaced_after_plan(self):
        tree, current = self._a12_engine()
        m, state = self.move, self._a8_state()
        current.symlink_to(tree.name)
        m.check_staging(self.root)
        current.unlink()
        current.write_bytes(b'new occupant')
        with patch.object(m, 'check_stored_formats', return_value=[]), \
                patch.object(m, 'check_settings_paths', return_value=[]), patch.object(m, 'access') as access:
            self.access = access
            self._a12_block(state, current)
        self.assertEqual(current.read_bytes(), b'new occupant')

    def test_a12_selector_arrives_during_install_staging(self):
        tree, current = self._a12_engine()
        self._a11_install(current, current, lambda *_: current.write_bytes(b'late'))
        self.assertEqual(current.read_bytes(), b'late')

    def _a12_plan(self, state, ledger):
        m = self.move
        with patch.object(m, 'Path', side_effect=lambda p: ledger if str(p) == '/var/lib/ce-dev/install-files.json' else pathlib.Path(p)):
            m.plan_files(state, m.require)

    def _a12_workspace(self, original, *, cut=None, deferred=False):
        import json
        import os
        import om_hermes_state as hs
        m = self.move
        old, new = self.root / 'home/ce-hermes', self.root / 'home/om-hermes'
        leaf = old / 'workspace/AGENTS.md'
        leaf.parent.mkdir(parents=True)
        sentinel = self.root / 'outside'
        sentinel.write_bytes(b'unchanged')
        if original == 'foreign':
            original = str(sentinel)
        if isinstance(original, bytes):
            leaf.write_bytes(original)
        elif original:
            leaf.symlink_to(original)
        def snapshot(path):
            if not os.path.lexists(path):
                return None
            st = path.lstat()
            return (os.readlink(path) if path.is_symlink() else path.read_bytes(), st.st_uid, st.st_gid, st.st_mode)
        before = snapshot(leaf)
        inode = leaf.lstat().st_ino if before else None
        state, extract = self._a10_restore(old)
        state.pop('reversing')
        state.update(boot=m.boot_id(), moves=[[str(old), str(new)]], hermes_backup=[str(old)])
        self.enterContext(patch.object(m, 'HERMES_TREES', (str(old), str(self.root / 'data'))))
        self.enterContext(patch.object(m, 'NEW', self.root / 'etc/om'))
        m.NEW.mkdir(parents=True)
        (m.NEW / 'AGENTS.md').write_bytes(b'authority')
        with patch.object(m, 'run', return_value=''):
            self._a12_plan(state, pathlib.Path(m.LEDGER))
        if deferred:
            state.update(active=['ce-hermes.service'], units=[['ce-hermes.service', 'om-hermes.service']])
        moved = new / 'workspace/AGENTS.md'
        save, create = m.save, os.symlink
        def checkpoint(s, step, outcome):
            save(s, step, outcome)
            if step == 'workspace' and (cut, outcome) in (('before', 'pending'), ('saved', 'done')):
                raise InterruptedError
        def link(target, name, **kw):
            if cut == 'inside':
                raise InterruptedError
            create(target, name, **kw)
            if cut == 'after':
                raise InterruptedError
        with patch.object(m, 'quiesce'), patch.object(m, 'backup'), patch.object(m, 'om_settings'), \
                patch.object(m, 'prepare_files'), patch.object(m, 'install', side_effect=lambda _: old.rename(new)), \
                patch.object(m, 'run', return_value=''), patch.object(m, 'service_barrier'), \
                patch.object(m, 'lift_and_start'), patch.object(m, 'save', side_effect=checkpoint), \
                patch.object(os, 'symlink', side_effect=link):
            if cut:
                with self.assertRaises(InterruptedError):
                    m.forward(state, {})
                state = json.loads(m.JOURNAL.read_bytes())
                self.assertEqual(state['last'], ['workspace', 'done' if cut == 'saved' else 'pending'])
            else:
                m.forward(state, {})
                self.assertEqual(bool(state.get('hermes_deferred')), deferred)
        expected = before
        if cut == 'inside':
            expected = None
        elif original in ('/etc/ce-dev/AGENTS.md', '/etc/ce-devbox/AGENTS.md') and cut != 'before':
            expected = (str(hs.AUTHORITY), *before[1:])
        elif before:
            self.assertEqual(moved.lstat().st_ino, inode)
        self.assertEqual(snapshot(moved), expected)
        if deferred or original is None:
            with patch.object(hs, 'WORKSPACE', moved.parent), patch.object(hs, 'HERMES_HOME', new / '.hermes'), \
                    patch.object(hs, '_seed_persona'), patch.object(hs, 'seed_digest_shim', return_value=[]), \
                    patch.object(hs, 'retire_historical_jobs'), patch.object(hs, 'seed_skins'), patch.object(subprocess, 'run'):
                hs.seed(ROOT / 'kit/templates/hermes-seed', self.root)
            self.assertEqual(os.readlink(moved), str(hs.AUTHORITY))
        self.assertIn('install', state['attempted'])
        state['reversing'] = state['attempted']
        new.rename(old)
        m.once(state, 'back-restore', lambda: m.restore(state))
        self.assertEqual(snapshot(leaf), before)
        self.assertEqual(sentinel.read_bytes(), b'unchanged')
        self.assertEqual(len(self.extractions), 1)

    def test_a12_l1_live_link(self):
        self._a12_workspace('/etc/ce-dev/AGENTS.md')

    def test_a12_l2_dead_link(self):
        self._a12_workspace('/etc/ce-devbox/AGENTS.md')

    def test_a12_l3_foreign_link(self):
        self._a12_workspace('foreign')

    def test_a12_l4_plain_file(self):
        self._a12_workspace(b'personal')

    def test_a12_l5_before_link_change(self):
        self._a12_workspace('/etc/ce-dev/AGENTS.md', cut='before')

    def test_a12_l6_between_unlink_and_creation(self):
        self._a12_workspace('/etc/ce-devbox/AGENTS.md', cut='inside')

    def test_a12_l7_after_creation(self):
        self._a12_workspace('/etc/ce-dev/AGENTS.md', cut='after')

    def test_a12_l7_after_completion(self):
        self._a12_workspace('/etc/ce-devbox/AGENTS.md', cut='saved')

    def test_a12_l8_deferred_build(self):
        self._a12_workspace('/etc/ce-devbox/AGENTS.md', deferred=True)

    def test_a12_l9_absent_until_seed(self):
        self._a12_workspace(None)

    def _a12_cap(self, committed=True):
        import json
        import os
        import om_browser_download_cap as cap
        m = self.move
        owned = m.om_kit._owned
        state = self._a8_state()
        state.update(done=[], attempted=[], ledger={})
        self.enterContext(patch.object(m, 'OLD', self.root / 'etc/ce-dev'))
        self.enterContext(patch.object(m, 'NEW', self.root / 'etc/om'))
        self.enterContext(patch.object(m.om_kit, '_owned', new=owned))
        self.enterContext(patch.object(m.om_kit, 'PROTECTED_OWNER', os.getuid()))
        self.enterContext(patch.object(m, 'LEDGER', str(self.root / 'ledger')))
        pathlib.Path(m.LEDGER).write_text('{}')
        m.OLD.mkdir(parents=True)
        m.UNITS.mkdir()
        self.mp = self.root / 'Downloads/ce-browser'
        self.mp.mkdir(parents=True)
        self.unit = r'home-demo-Downloads-ce\x2dbrowser.mount'
        self.record = m.OLD / 'browser-download-cap.json'
        self.image = self.root / '.ce-browser-downloads/downloads.img'
        self.marker = self.image.parent / cap.PRE_MIGRATION.name
        self.drops = tuple(m.UNITS / p.parent.name.replace('om-', 'ce-') / 'ce-download-cap.conf'
                           for p in cap.DROPIN_PATHS)
        new_drops = tuple(m.UNITS / p.parent.name / p.name for p in cap.DROPIN_PATHS)
        self.enterContext(patch.multiple(cap, IMAGE_PATH=self.root / '.om-browser-downloads/downloads.img',
                                         MOUNTPOINT=self.mp.with_name('om-browser'), DROPIN_PATHS=new_drops,
                                         UDEV_RULE_PATH=self.root / '90-om-browser-download-cap.rules',
                                         MOUNT_UNIT=self.unit.replace('-ce', '-om')))
        state.update(units=[[self.unit, cap.MOUNT_UNIT]], moves=[[str(self.mp), str(cap.MOUNTPOINT)]])
        self.mounted = committed
        self.active = committed
        self.enterContext(patch.object(os.path, 'ismount', side_effect=lambda p: self.mounted and pathlib.Path(p) == self.mp))
        def system(*args, **kw):
            if args[0] == 'systemd-escape':
                return self.unit if pathlib.Path(args[-1]) == self.mp else cap.MOUNT_UNIT
            return 'active' if self.active and args[-1] == self.unit else 'inactive'
        m.run.side_effect = system
        self.enterContext(patch.object(m, 'check_stored_formats', return_value=[]))
        self.enterContext(patch.object(m, 'check_settings_paths', return_value=[]))
        self.enterContext(patch.object(m, 'check_return_parents'))
        self.access = self.enterContext(patch.object(m, 'access'))
        if committed:
            state.update(active=[self.unit], download_mount=state['moves'][0].copy())
            self.image.parent.mkdir(mode=0o700)
            self.data = dict(schema=1, kind='ce-browser-download-cap', state='active', limit_bytes=cap.LIMIT_BYTES,
                             mountpoint=str(self.mp), image_path=str(self.image), mount_unit=self.unit, activated_at_unix=1)
            self.record.write_text(json.dumps(self.data))
            for drop in self.drops:
                drop.parent.mkdir()
                drop.write_text(cap.dropin_text(mountpoint=self.mp, mount_unit=self.unit))
        inspect = cap._inspect_dropins
        def fixture(*args, **kw):
            return inspect(*args, **dict(kw, trusted_uid=os.getuid(), boundary=self.root))
        self.enterContext(patch.object(cap, '_inspect_dropins', new=fixture))
        return state

    def _a12_block(self, state, path):
        with self.assertRaises(ValueError) as exc:
            self.move.forward(dict(state, done=[], attempted=[]), {})
        self.assertIn(str(path), str(exc.exception))
        self.access.assert_not_called()
        self.assertFalse(self.move.JOURNAL.exists())

    def test_a12_c1_preflight_rejects_uncapped_directory(self):
        errors = self._a10_preflight_errors()
        mp = self.root / 'Downloads/ce-browser'
        mp.mkdir(parents=True)
        unit = r'home-demo-Downloads-ce\x2dbrowser.mount'
        (self.move.UNITS / unit).touch()
        self.move.unit_pairs = lambda home: [(unit, unit.replace('-ce', '-om'))]
        self.move.paths.return_value = [(mp, mp.with_name('om-browser'))]
        self.assertIn(str(self.move.OLD / 'browser-download-cap.json'), errors())

    def test_a12_c1_saved_launch_refuses_before_access(self):
        state = self._a12_cap(False)
        self._a12_block(state, self.record)

    def test_a12_c1_real_start_check_requires_a_record_for_published_drops(self):
        import os
        import om_browser_download_cap as cap
        m, state = self.move, self._a12_cap(False)
        with patch.object(m, 'check_proof'), patch.object(m, 'read_sshd_backup', return_value=(b'', 0o600)), \
                patch.object(m, 'publish_ssh'):
            m.prepare_files(state)
        self.assertTrue(all(p.is_file() for p in cap.DROPIN_PATHS))
        import om_browser_launch as browser
        from functools import partial
        check = partial(cap.check_startup_mount, state_path=m.NEW / self.record.name, trusted_uid=os.getuid(), boundary=self.root)
        with patch.object(cap, 'check_startup_mount', new=check), patch.object(os, 'getresuid', return_value=(0, 0, 0)), \
                patch.object(browser, 'paths') as paths:
            paths.return_value.DOWNLOADS = cap.MOUNTPOINT
            with self.assertRaisesRegex(browser.Refusal, 'without committed activation state'):
                browser._manager_download_mount_check()

    def test_a12_c2_each_required_drop(self):
        state = self._a12_cap()
        for drop in self.drops:
            raw = drop.read_bytes()
            drop.unlink()
            with self.subTest(drop=drop):
                self._a12_block(state, drop)
            drop.write_bytes(raw)

    def test_a12_c3_drop_and_record_must_match(self):
        import json
        state = self._a12_cap()
        drop = self.drops[0]
        raw = drop.read_bytes()
        drop.write_bytes(raw + b'# change\n')
        with self.subTest(fault='drop'):
            self._a12_block(state, drop)
        drop.write_bytes(raw)
        for key, bad in (('kind', 'other'), ('schema', True), ('state', 'pending'), ('limit_bytes', 1),
                         ('mountpoint', '/elsewhere'), ('mount_unit', 'other.mount'), ('image_path', '/other'),
                         ('activated_at_unix', 0), ('activated_at_unix', float('inf')), ('extra', True)):
            with self.subTest(key=key, value=bad):
                self.record.write_text(json.dumps(dict(self.data, **{key: bad})))
                self._a12_block(state, self.record)

    def test_a12_c3_unsafe_record(self):
        state = self._a12_cap()
        saved = self.root / 'copy'
        self.record.rename(saved)
        for fault in ('link', 'hardlink', 'writable', 'oversize', 'corrupt'):
            if fault == 'link':
                self.record.symlink_to(saved)
            elif fault == 'hardlink':
                self.record.hardlink_to(saved)
            else:
                self.record.write_bytes(saved.read_bytes() if fault == 'writable' else b' ' * (17000 if fault == 'oversize' else 1))
                if fault == 'writable':
                    self.record.chmod(0o666)
            with self.subTest(fault=fault):
                self._a12_block(state, self.record)
            self.record.unlink()

    def test_a12_c4_mount_and_unit_must_both_be_live(self):
        state = self._a12_cap()
        for self.mounted, self.active in ((False, True), (True, False)):
            with self.subTest(mounted=self.mounted):
                self._a12_block(state, self.mp if self.active else self.unit)

    def test_a12_c5_interrupted_migration(self):
        state = self._a12_cap()
        self.marker.mkdir()
        self._a12_block(state, self.marker)

    def test_a12_complete_activation_reaches_access(self):
        state = self._a12_cap()
        self.move.forward(state, {})
        self.access.assert_called_once_with(state)

    def test_a12_saved_launch_rechecks_pair_against_both_ledgers(self):
        import hashlib
        import json
        m, state = self.move, self._a8_state()
        ledger = self.root / 'install-files.json'
        pair = (self.root / 'config.yaml', self.root / '.env')
        self.enterContext(patch.object(m, 'LEDGER', str(ledger)))
        self.enterContext(patch.object(m, 'HERMES_FILES', tuple(map(str, pair))))
        self.enterContext(patch.object(m, 'check_stored_formats', return_value=[]))
        self.enterContext(patch.object(m, 'check_settings_paths', return_value=[]))
        self.enterContext(patch.object(m, 'check_return_parents'))
        self.access = self.enterContext(patch.object(m, 'access'))
        initial = {str(p): hashlib.sha256(p.name.encode()).hexdigest() for p in pair}
        ledger.write_text(json.dumps(initial))
        for p in pair:
            p.write_text(p.name)
        self._a12_plan(state, ledger)
        for p in pair:
            for fault in ('missing', 'edited', 'ledger', 'both'):
                if fault == 'missing':
                    p.unlink()
                elif fault in ('edited', 'both'):
                    p.write_bytes(b'new')
                changed = {**initial, str(p): hashlib.sha256(b'new').hexdigest()}
                ledger.write_text(json.dumps(changed if fault in ('ledger', 'both') else initial))
                with self.subTest(path=p, fault=fault):
                    self._a12_block(state, p)
                p.write_text(p.name)

    def test_a12_guide_checks_backing_and_discard_both_ways(self):
        guide = (ROOT / 'docs/run/MAINTAIN.md').read_text().split('### Move the installed layout', 1)[1]
        section = guide.split('### Install a verified release', 1)[0]
        for phrase in ('before shutdown', 'after the move', 'after undo', 'downloads.img', 'discard_max_bytes',
                       'offset', '2,000,000,000', 'ext4', 'nodev', 'nosuid', 'noexec', 'nodiscard'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, section.lower())

    def test_a12_installer_destinations_and_staging_are_accounted_for(self):
        """Observe actual unit writes, retirement, alias staging and engine publication. External tools stay off."""
        import os
        import om_install as inst
        import om_machine_update as update
        import om_manage
        import om_release as release
        m = self.move
        units = self.root / 'units'
        units.mkdir()
        stale = units / 'om-unlisted.service'
        stale.touch()
        writes = set()
        with patch.object(release, 'visible_memory_gib', return_value=64), \
                patch.object(inst, 'visible_memory_gib', return_value=64), patch.object(inst, 'DEST', ROOT / 'kit'), \
                patch.object(inst, 'SYSTEMD_DIR', units), patch.object(m, 'UNITS', units), \
                patch.object(om_manage, 'STATE', self.root / 'inventory'), patch.object(inst, '_preview_dev_units', return_value=set()), \
                patch.object(inst, 'managed_write', side_effect=lambda p, *a, **kw: writes.add(str(p))), \
                patch.object(inst, 'run'), patch.object(inst, 'quiet'), patch.object(inst, 'reload_udev_rules'), \
                patch.object(inst, 'reconcile_browser_download_cap_loop_discard'), patch.object(inst, '_stop_and_disable_unit'):
            planned = set(release.generated_documents('dev')) | {str(inst.CERT_WINDOW)}
            with self.assertRaises(ValueError) as exc:
                m.check_retirements()
            self.assertIn(str(stale), str(exc.exception))
            inst.configure_units()
            self.assertFalse(stale.exists())
            m.check_retirements()
            self.assertIn(str(inst.NATIVE_MESSAGING_MANIFEST), writes)
            self.assertIn(str(inst.CERT_WINDOW), writes)
            self.assertFalse(writes - planned)
            self.assertEqual((writes | {'/etc/unplanned'}) - planned, {'/etc/unplanned'})
        tree, current = self._a12_engine()
        touched = []
        replace = os.replace
        def publish(src, dst):
            touched.append((src, dst, os.readlink(src)))
            replace(src, dst)
        with patch.object(os, 'replace', new=publish):
            update._link(current, tree)
        self.assertEqual(touched, [(current.with_name('.current.om-new'), current, tree.name)])
        for candidate in [touched[0][0], *(m.BIN.with_name('.' + name + '.new') for name in inst.ALIASES)]:
            candidate.touch()
            with self.assertRaises(ValueError) as exc:
                m.check_staging(self.root)
            self.assertIn(str(candidate), str(exc.exception))
            candidate.unlink()

    def test_a12_return_restores_the_selected_browser_manifest(self):
        import json
        import om_browser_native
        m = self.move
        settings = self.root / 'etc/ce-dev/browser.json'
        settings.parent.mkdir(parents=True)
        host = 'org.example.ce_browser'
        directory = self.root / 'native-messaging-hosts'
        directory.mkdir()
        selected = directory / (host + '.json')
        settings.write_text(json.dumps({'native_host': host}))
        selected.write_text(json.dumps({'name': host, 'path': '/usr/local/lib/ce-dev/bin/ce-browser-native'}))
        before = {path: (path.read_bytes(), path.stat().st_mode) for path in (settings, selected)}
        state, extract = self._a10_restore(settings, selected)
        new = pathlib.Path(m.managed_name(str(settings)))
        state['moves'] = [[str(settings.parent), str(new.parent)]]
        settings.parent.rename(new.parent)
        m.edit(state, str(settings))
        self.assertEqual(json.loads(new.read_bytes())['native_host'], om_browser_native.NAME)
        selected.unlink()
        new.parent.rename(settings.parent)
        m.restore(state)
        restored = directory / (json.loads(settings.read_bytes())['native_host'] + '.json')
        self.assertEqual(restored, selected)
        self.assertEqual({p: (p.read_bytes(), p.stat().st_mode) for p in (settings, restored)}, before)

    def _a13_roles(self, projects, *, retired=()):
        import om_admin_store as store
        m, state = self.move, self._a8_state()
        old, new = m.DATA.with_name('ce-dev'), m.DATA
        records = roles.RoleRecords(store.Store(old / 'admin'))
        folders = {}
        for project in projects:
            folder = self.root / 'worktrees' / project / 'lead'
            if project not in retired:
                folder.mkdir(parents=True)
            folders[project] = str(folder)
            records.change_locked('lead', project, lambda row: None, create={
                'role': 'lead', 'project': project, 'state': 'retired' if project in retired else 'parked',
                'worktree': str(folder), 'branch': 'orca/ce-lead', 'cwd': str(old / 'logs')})
        state.update(moves=[[str(old), str(new), old.stat().st_dev, old.stat().st_ino]])
        self.enterContext(patch.object(m, 'git', side_effect=lambda *a: '' if '--list' in a else 'orca/ce-lead'))
        m.role_plan(state)
        self.assertEqual(set(state['edits']), {str(records._path('lead', p)) for p in projects})
        old.rename(new)
        state['attempted'].append('move:' + str(old))
        return state, records, folders

    def test_a13_retired_role_uses_the_original_basename(self):
        import json
        m = self.move
        project = 'ce-theme'
        state, records, folders = self._a13_roles([project], retired=[project])
        self.assertEqual(state['records_without_folder'], [project])
        self.assertEqual(state['branches'], [])
        source = records._path('lead', project)
        current = m.DATA / 'admin/roles' / source.name
        m.once(state, 'edit:' + str(source), lambda: m.edit(state, str(source)))
        row = json.loads(current.read_bytes())
        self.assertEqual((row['project'], row['worktree'], row['branch']), (project, folders[project], 'orca/ce-lead'))
        self.assertEqual(row['cwd'], str(m.DATA / 'logs'))
        self.assertFalse(current.with_name('lead-om-theme.json').exists())

    def test_a13_role_names_collisions_and_return(self):
        import json
        import om_admin_store as store
        m = self.move
        projects = ['os', 'demo.ce-browser', 'demo.om-browser', 'ce-dev.team', 'om.team', 'ce-om-one', 'om-one']
        projects += [prefix + name for name in m.OWN_MANAGED for prefix in ('ce-', 'om-')]
        state, records, folders = self._a13_roles(projects)
        for source in state['edits']:
            m.once(state, 'edit:' + source, lambda: m.edit(state, source))
        state['reversing'] = state['attempted'].copy()
        for project in projects:
            path = m.DATA / 'admin/roles' / records._path('lead', project).name
            row = json.loads(path.read_bytes())
            with self.subTest(project=project, phase='forward'):
                self.assertEqual(row['project'], project)
                self.assertEqual(row['worktree'], folders[project])
                self.assertEqual(row['branch'], 'os/lead' if project == 'os' else f'os/{project}-lead')
                self.assertEqual(row['cwd'], str(m.DATA / 'logs'))
            store.write_atomic(path, store.canonical(dict(row, history=['new'])))
        m.reverse_edits(state)
        for project in projects:
            path = m.DATA / 'admin/roles' / records._path('lead', project).name
            row = json.loads(path.read_bytes())
            with self.subTest(project=project, phase='return'):
                self.assertEqual(row['branch'], 'orca/ce-lead')
                self.assertEqual(row['cwd'], str(m.DATA.with_name('ce-dev') / 'logs'))
                self.assertEqual(row['history'], ['new'])

    def test_a13_role_watch_and_reverse_use_only_root_relocation(self):
        import json
        import om_admin_store as store
        m = self.move
        state, records, folders = self._a13_roles(['ce-theme', 'om-theme'])
        source = records._path('lead', 'ce-theme')
        current = m.DATA / 'admin/roles' / source.name
        other = current.with_name('lead-om-theme.json')
        untouched = other.read_bytes()
        key = str(source)
        row = json.loads(current.read_bytes())
        row['branch'] = 'os/ce-theme-lead'
        store.write_atomic(current, store.canonical(row))
        state.update(fields={key: {'project': ['ce-theme'] * 2, 'branch': ['orca/ce-lead', row['branch']]}},
                     reversing=[*state['attempted'], 'edit:' + key])
        watched, _, _ = m.return_plan(state, set(state['reversing']))
        with self.subTest(phase='watch'):
            self.assertIn(current, watched)
        m.reverse_edits(state)
        self.assertEqual(json.loads(current.read_bytes())['branch'], 'orca/ce-lead')
        self.assertEqual(other.read_bytes(), untouched)

    def test_a13_door_entry_keeps_its_filename(self):
        import json
        m, state = self.move, self._a8_state()
        door = self.root / 'door.d'
        door.mkdir()
        path, other = door / 'demo.ce-theme.json', door / 'demo.om-theme.json'
        path.write_text(json.dumps({'socket': '/run/ce-browser-api/ui-tls.sock'}))
        other.write_bytes(path.read_bytes())
        original = other.read_bytes()
        m.edit(state, str(path))
        self.assertEqual(json.loads(path.read_bytes())['socket'], '/run/om-browser-api/ui-tls.sock')
        self.assertEqual(other.read_bytes(), original)

    def _a13_profile(self):
        import os
        import om_browser as browser
        m, state = self.move, self._a8_state()
        home = self.root
        data = home / '.local/share/ce-browser'
        profile = data / 'profiles' / browser.launch.OWNER
        profile.mkdir(parents=True)
        self.download = str(home / 'Downloads/ce-browser')
        self.destination = str(home / 'Downloads/om-browser')
        self.browser_paths = self.enterContext(patch.object(browser.launch, 'paths')).return_value
        self.browser_paths.DOWNLOADS = pathlib.Path(self.download)
        with patch.object(browser, 'uidgid', return_value=(os.getuid(), os.getgid())):
            browser.seed_profile(profile)
        lv = profile / 'Last Version'
        lv.write_text('154.0.8037.97\n')
        os.chmod(lv, 0o600)
        self.chromium_version = self.enterContext(patch.object(browser.launch, 'chromium_version', return_value=(154, 0, 8037, 97)))
        old = profile / 'Default/Preferences'
        new = data.with_name('om-browser') / old.relative_to(data)
        state.update(boot=m.boot_id(), owner=browser.launch.OWNER, uid=os.getuid(), gid=os.getgid(),
                     moves=[[str(data), str(data.with_name('om-browser'))]])
        self.enterContext(patch.object(m, 'backup'))
        self.enterContext(patch.object(m, 'om_settings'))
        self.enterContext(patch.object(m, 'prepare_files'))
        self.enterContext(patch.object(m, 'install'))
        self.enterContext(patch.object(m, 'restore'))
        return state, old, new

    def test_a13_seeded_download_and_save_as_round_trip(self):
        import om_browser as browser
        m = self.move
        state, old, new = self._a13_profile()
        before = old.read_bytes()
        m.forward(state, {})
        self.browser_paths.DOWNLOADS = pathlib.Path(self.destination)
        readback = browser.seeded_prefs(new.parent.parent)
        for field in ('download folder', 'save-as folder'):
            with self.subTest(field=field):
                self.assertEqual(readback[field], 'kept')
        self.assertTrue(new.read_bytes() == before.replace(self.download.encode(), self.destination.encode()))
        self.assertNotIn(str(old), state['edits'])
        m.back(state)
        self.browser_paths.DOWNLOADS = pathlib.Path(self.download)
        self.assertTrue(old.read_bytes() == before)
        self.assertEqual(browser.seeded_prefs(old.parent.parent)['save-as folder'], 'kept')

    def test_a13_preferences_only_two_members_keep_other_bytes(self):
        import json
        m = self.move
        state, old, new = self._a13_profile()
        sub = '/Résumé "file" /nested'
        def text(folder):
            return ('{\r\n "other": [{"download":{"default_directory":' + json.dumps(self.download) + '}}],'
                    '"do\\u0077nload" : { "default_\\u0064irectory" : ' + json.dumps(folder + sub) + ', "n":1.20e+2 },'
                    '"savefile":{"default_directory":' + json.dumps(self.download + '-other') + '},'
                    '"literal":"do not put this field in the journal" }\n').encode()
        old.write_bytes(text(self.download))
        m.forward(state, {})
        self.assertTrue(new.read_bytes() == text(self.destination))
        self.assertEqual(new.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(b'do not put this field', m.JOURNAL.read_bytes())
        m.back(state)
        self.assertTrue(old.read_bytes() == text(self.download))

    def test_a13_browser_rewrites_one_folder_and_adds_fields_before_return(self):
        import json
        m = self.move
        state, old, new = self._a13_profile()
        doc = json.loads(old.read_bytes())
        doc['savefile']['default_directory'] += '/one'
        old.write_text(json.dumps(doc))
        m.forward(state, {})
        doc = json.loads(new.read_bytes())
        self.assertTrue(doc['savefile']['default_directory'] == self.destination + '/one')
        doc['savefile']['default_directory'] = self.destination + '/two'
        doc['download']['prompt_for_download'] = True
        doc['fresh'] = {'key': [1, 2, 3]}
        new.write_text(json.dumps(doc, indent=3))
        m.back(state)
        doc['download']['default_directory'] = self.download
        doc['savefile']['default_directory'] = self.download + '/two'
        self.assertTrue(old.read_bytes() == json.dumps(doc, indent=3).encode())

    def test_a13_both_layout_owned_folders_return(self):
        import json
        m = self.move
        state, old, new = self._a13_profile()
        doc = {'download': {'default_directory': self.destination},
               'savefile': {'default_directory': self.download + '/reports'}}
        before = json.dumps(doc)
        old.write_text(before)
        m.forward(state, {})
        doc['savefile']['default_directory'] = self.destination + '/reports'
        self.assertTrue(json.loads(new.read_bytes()) == doc)
        m.back(state)
        self.assertTrue(old.read_text() == before.replace(self.destination, self.download))

    def test_a13_preferences_custom_missing_and_other_types_are_untouched(self):
        m = self.move
        state, old, new = self._a13_profile()
        raw = b'{"download":{"default_directory":false}, "savefile":{"other":7}}\n'
        old.write_bytes(raw)
        ino = old.stat().st_ino
        m.forward(state, {})
        self.assertTrue(new.read_bytes() == raw)
        self.assertEqual(new.stat().st_ino, ino)
        m.back(state)
        self.assertTrue(old.read_bytes() == raw)

    def test_a13_unsafe_preferences_do_not_touch_target_or_leak_contents(self):
        import io
        m = self.move
        state, old, new = self._a13_profile()
        outside = self.root / 'outside'
        old.rename(outside)
        before = outside.read_bytes()
        old.symlink_to(outside)
        with patch('sys.stderr', new_callable=io.StringIO) as log, self.assertRaises(ValueError) as exc:
            m.forward(state, {})
        self.assertIn('Preferences', str(exc.exception))
        self.assertTrue(outside.read_bytes() == before)
        self.assertNotIn('default_directory', log.getvalue() + str(exc.exception))
        self.assertFalse(new.exists())

    def test_a13_malformed_preferences_refuse_without_echo(self):
        import io
        m = self.move
        state, old, new = self._a13_profile()
        raw = b'{"download":{},"download":{"default_directory":"private-test-value"}}'
        old.write_bytes(raw)
        with patch('sys.stderr', new_callable=io.StringIO) as log, self.assertRaises(ValueError) as exc:
            m.forward(state, {})
        self.assertIn('Preferences', str(exc.exception))
        self.assertNotIn('private-test-value', str(exc.exception) + log.getvalue())
        self.assertTrue(old.read_bytes() == raw)
        self.assertFalse(new.exists())

    def test_a13_undo_after_preferences_effect_before_completion(self):
        import json
        import os
        m = self.move
        state, old, new = self._a13_profile()
        before = old.read_bytes()
        replace = os.replace
        def cut(src, dst, **kw):
            replace(src, dst, **kw)
            if pathlib.Path(dst).name == 'Preferences':
                raise InterruptedError
        with patch.object(os, 'replace', new=cut), self.assertRaises(InterruptedError):
            m.forward(state, {})
        self.assertTrue(old.read_bytes() == before.replace(self.download.encode(), self.destination.encode()))
        m.back(json.loads(m.JOURNAL.read_bytes()))
        self.assertTrue(old.read_bytes() == before)

    def test_a13_retry_interrupted_reverse_preserves_later_edit(self):
        import json
        import os
        m = self.move
        state, old, new = self._a13_profile()
        m.forward(state, {})
        replace = os.replace
        def cut(src, dst, **kw):
            replace(src, dst, **kw)
            if pathlib.Path(dst).name == 'Preferences':
                raise InterruptedError
        with patch.object(os, 'replace', new=cut), self.assertRaises(InterruptedError):
            m.back(state)
        doc = json.loads(old.read_bytes())
        self.assertTrue(doc['download']['default_directory'] == self.download)
        doc['download']['default_directory'] = '/another/folder'
        old.write_text(json.dumps(doc))
        m.back(json.loads(m.JOURNAL.read_bytes()))
        self.assertTrue(old.read_text() == json.dumps(doc))

    def test_a13_later_concurrent_profile_changes_do_not_trigger_whole_file_restore(self):
        import json
        m = self.move
        state, old, new = self._a13_profile()
        m.forward(state, {})
        doc = json.loads(new.read_bytes())
        del doc['savefile']
        doc['download']['default_directory'] = self.destination + '/fresh'
        latest = json.dumps(doc, separators=(',', ':')).encode()
        new.write_bytes(latest)
        m.back(state)
        self.assertTrue(old.read_bytes() == latest.replace(self.destination.encode(), self.download.encode()))

    def test_a13_profile_absence_is_preserved(self):
        m = self.move
        state, old, new = self._a13_profile()
        old.unlink()
        m.forward(state, {})
        self.assertFalse(new.exists())
        m.back(state)
        self.assertFalse(old.exists())

    def test_a13_role_clashing_basename_does_not_require_a_peer(self):
        import json
        m = self.move
        state, records, folders = self._a13_roles(['ce-dev-analysts'])
        source = records._path('lead', 'ce-dev-analysts')
        m.edit(state, str(source))
        current = m.DATA / 'admin/roles' / source.name
        self.assertEqual(json.loads(current.read_bytes())['branch'], 'os/ce-dev-analysts-lead')

    def test_a14_guide_keeps_unnamed_viewer_off_until_acceptance(self):
        section = (ROOT / 'docs/run/MAINTAIN.md').read_text().split('### Move the installed layout', 1)[1]
        section = ' '.join(section.split('### Install a verified release', 1)[0].split())
        self.assertIn('Keep the unnamed viewer disabled until the move is accepted', section)
        self.assertIn('before a planned return', section)
        self.assertIn('Never delay an emergency return', section)

    def test_a13_serve_refusal_in_planning_even_on_a_different_port(self):
        import json
        import om_browser_viewer as viewer
        errors = self._a10_preflight_errors()
        # Same command target and Web handler shape as the old unnamed viewer.
        with patch.object(viewer, 'TARGET', 'unix:/run/ce-browser-api/ui.sock'):
            target = viewer.serve_command(8443)[-1]
        handlers = {'/': {'Proxy': target}}
        config = {'Web': {'guest.example:8443': {'Handlers': handlers}}, 'TCP': {'8443': {'HTTPS': True}}}
        self.serve_capture.return_value = (0, json.dumps(config))
        result = errors()
        self.assertIn('Tailscale Serve', result)
        self.assertIn('/run/ce-browser-api/ui.sock', result)
        self.assertTrue(self.serve_capture.called)
        for call in self.serve_capture.call_args_list:
            self.assertEqual(call.args[0], ['tailscale', 'serve', 'status', '--json'])

    def test_a13_serve_changed_on_retry_blocks_access(self):
        import json
        m, state = self.move, self._a8_state()
        state.update(done=[], attempted=[])
        mapping = {'Proxy': 'unix:/run/ce-browser-api/ui.sock'}
        self.serve_capture.return_value = (0, json.dumps({'Web': {'guest:443': {'Handlers': {'/': mapping}}}}))
        with patch.object(m, 'check_stored_formats', return_value=[]), patch.object(m, 'check_settings_paths', return_value=[]), \
                patch.object(m, 'access') as access:
            with self.assertRaisesRegex(ValueError, 'Tailscale Serve'):
                m.forward(state, {})
            access.assert_not_called()
        self.assertFalse(m.JOURNAL.exists())

    def test_a13_unknown_serve_state_is_not_an_empty_config(self):
        errors = self._a10_preflight_errors()
        for result in ((1, 'private-test-value'), (0, 'unreadable'), (0, '[]')):
            with self.subTest(rc=result[0]):
                self.serve_capture.return_value = result
                message = errors()
                self.assertIn('Tailscale Serve', message)
                self.assertNotIn('private-test-value', message)

    def test_a13_serve_keeps_tcp_and_foreign_handlers(self):
        import json
        import om_browser_viewer as viewer
        errors = self._a10_preflight_errors()
        for config in ({}, {'TCP': {'443': viewer.forward_handler()}},
                       {'Web': {'guest:443': {'Handlers': {'/': {'Proxy': viewer.target()},
                                                           '/app': {'Proxy': 'unix:/run/other/ui.sock'}}}}}):
            with self.subTest(config=config):
                self.serve_capture.return_value = (0, json.dumps(config))
                self.assertNotIn('Tailscale Serve', errors())

    def test_a13_serve_does_not_block_undo(self):
        m, state = self.move, self._a8_state()
        self.serve_capture.side_effect = AssertionError('Serve queried on return')
        m.back(state)
        self.assertEqual(state['last'], ['back', 'done'])

    def test_a13_older_upgrade_copy_is_visible_and_retired_only_after_success(self):
        import json
        import os
        import om_browser_launch as browser
        data = self.root / 'data'
        previous = data / 'rollback/151.0.1.0-20260102T030405Z'
        previous.mkdir(parents=True)
        old = dict(schema=1, kind='ce-browser-rollback', from_version='151.0.1.0', to_version='152.0.1.0',
                   created_at='2026-01-02T03:04:05Z', created=1, files=1, bytes=4, excluded={}, roots=['profile'])
        (previous / 'rollback.json').write_text(json.dumps(old))
        (previous / 'profile').mkdir()
        (previous / 'profile/test').write_bytes(b'kept')
        profile = data / 'profiles/demo'
        profile.mkdir(parents=True)
        (profile / 'Last Version').write_text('152.0.1.0')
        with patch.multiple(browser, DATA=data, PROFILE=profile, SESSION=data / 'session'), \
                patch.object(os, 'sync'), patch.object(browser, 'notify'), patch.object(browser, 'log'):
            with self.subTest(phase='read'):
                self.assertEqual(browser.rollback_copies(), [(previous, old)])
                self.assertEqual(browser.rollback_status()['path'], str(previous))
            versions = (152, 0, 1, 0), (153, 0, 1, 0)
            with patch.object(browser, '_take_rollback', side_effect=OSError('no space')), self.assertRaises(browser.Refusal):
                browser.upgrade_rollback(*versions)
            self.assertEqual((previous / 'profile/test').read_bytes(), b'kept')
            made = pathlib.Path(browser.upgrade_rollback(*versions)['path'])
            with self.subTest(phase='retire'):
                self.assertFalse(previous.exists())
            with self.subTest(phase='write'):
                self.assertEqual(json.loads((made / 'rollback.json').read_bytes())['kind'], old['kind'])
            self.assertEqual(browser.rollback_status()['path'], str(made))

    def test_a13_preferences_refused_in_plan_without_a_journal(self):
        import json
        import os
        import pwd
        import om_browser_launch as browser
        m = self.move
        errors = self._a10_preflight_errors()
        user = pwd.getpwuid(os.getuid()).pw_name
        data = self.root / '.local/share/ce-browser'
        m.paths.return_value = [(data, data.with_name('om-browser'))]
        profile = data / 'profiles' / user
        pref = profile / 'Default/Preferences'
        pref.parent.mkdir(parents=True)
        marker = profile / browser.MARKER
        marker.write_text(json.dumps(dict(schema=1, kind='ce-browser-profile', profile=user)))
        self.assertNotIn(str(pref), errors())
        pref.write_bytes(b'{"private-test-value":')
        message = errors()
        self.assertIn(str(pref), message)
        self.assertNotIn('private-test-value', message)
        pref.write_bytes(b'{}')
        self.assertNotIn(str(pref), errors())
        marker.unlink()
        self.assertIn(str(pref), errors())
        self.assertTrue(pref.read_bytes() == b'{}')

    def test_a13_profile_changed_before_access_or_stop(self):
        import om_browser_launch as browser
        m = self.move
        state, old, new = self._a13_profile()
        marker = old.parent.parent / browser.MARKER
        with patch.object(m, 'access', side_effect=AssertionError('reached access')) as access, \
                patch.object(m, 'quiesce', side_effect=AssertionError('reached shutdown')) as stop, \
                patch.object(m, 'check_stored_formats', return_value=[]), \
                patch.object(m, 'check_settings_paths', return_value=[]):
            saved = marker.read_bytes()
            for done in ([], ['access', 'login']):
                for fault in ('marker', 'json'):
                    marker.write_bytes(b'{}' if fault == 'marker' else saved)
                    old.write_bytes(b'{}' if fault == 'marker' else b'not JSON')
                    with self.subTest(done=done, fault=fault):
                        attempt = dict(state, done=done.copy(), attempted=done.copy())
                        with self.assertRaisesRegex(ValueError, 'Preferences'):
                            m.forward(attempt, {})
                        access.assert_not_called()
                        stop.assert_not_called()
                        self.assertFalse(m.JOURNAL.exists())
                        self.assertFalse(new.exists())

    def _a13_bad_return(self, fault):
        import io
        import os
        import om_browser_launch as browser
        m = self.move
        state, old, new = self._a13_profile()
        m.forward(state, {})
        marker = new.parent.parent / browser.MARKER
        outside = self.root / 'not-preferences'
        outside.write_bytes(b'outside')
        if fault == 'link':
            new.unlink()
            new.symlink_to(outside)
        elif fault == 'large':
            new.write_bytes(b' ' * (m.om_manage.MAX_MANAGED_BYTES + 1))
        elif fault == 'marker':
            marker.unlink()
        elif fault == 'wrong marker':
            marker.write_bytes(b'{}')
        else:
            new.write_bytes(b'{"private-test-value":')
        before = os.readlink(new) if new.is_symlink() else new.read_bytes()
        identity = new.lstat().st_ino
        with patch('sys.stderr', new_callable=io.StringIO) as log:
            m.back(state)
        self.assertEqual(state['last'], ['back', 'done'])
        m.restore.assert_called_once()
        self.assertFalse(m.JOURNAL.exists())
        self.assertEqual(old.lstat().st_ino, identity)
        self.assertTrue((os.readlink(old) if old.is_symlink() else old.read_bytes()) == before)
        self.assertEqual(outside.read_bytes(), b'outside')
        lines = [line for line in log.getvalue().splitlines() if str(old) in line]
        self.assertEqual(len(lines), 1)
        self.assertIn('download', lines[0].lower())
        self.assertIn('save as', lines[0].lower())
        self.assertNotIn('private-test-value', log.getvalue())

    def test_a13_return_with_broken_preferences(self):
        self._a13_bad_return('json')

    def test_a13_return_with_oversized_preferences(self):
        self._a13_bad_return('large')

    def test_a13_return_with_link_in_place_of_preferences(self):
        self._a13_bad_return('link')

    def test_a13_return_with_missing_profile_marker(self):
        self._a13_bad_return('marker')

    def test_a13_return_with_changed_profile_marker(self):
        self._a13_bad_return('wrong marker')

    def test_a13_preferences_first_created_after_forward(self):
        import json
        m = self.move
        state, old, new = self._a13_profile()
        old.unlink()
        m.forward(state, {})
        doc = {'savefile': {'default_directory': self.destination + '/x', 'type': 1},
               'download': {'default_directory': '/elsewhere'}, 'fresh': 1}
        new.write_text(json.dumps(doc, indent=1))
        m.back(state)
        doc['savefile']['default_directory'] = self.download + '/x'
        self.assertTrue(old.read_text() == json.dumps(doc, indent=1))

    def _a13_browser_temp_cut(self, undo):
        import json
        import os
        m = self.move
        state, old, new = self._a13_profile()
        before = old.read_bytes()
        if undo:
            m.forward(state, {})
        replace = os.replace
        pid = os.fork()
        if pid == 0:
            try:
                def cut(src, dst, **kwargs):
                    if pathlib.Path(dst).name == 'Preferences':
                        os._exit(73)
                    return replace(src, dst, **kwargs)
                with patch.object(os, 'replace', new=cut):
                    if undo:
                        m.back(state)
                    else:
                        m.forward(state, {})
            finally:
                os._exit(2)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 73)
        pending = json.loads(m.JOURNAL.read_bytes())
        temp = pathlib.Path(pending['profile_temp'][0])
        self.assertTrue(temp.is_file())
        self.assertEqual(temp.parent, old.parent)
        m.back(pending)
        self.assertFalse(os.path.lexists(temp))
        self.assertTrue(old.read_bytes() == before)
        self.assertFalse(m.JOURNAL.exists())

    def test_a13_profile_cut_before_exchange_forward(self):
        self._a13_browser_temp_cut(False)

    def test_a13_profile_cut_before_exchange_reverse(self):
        self._a13_browser_temp_cut(True)

    def test_a13_bad_preferences_do_not_hide_a_writer_on_return(self):
        m = self.move
        state, old, new = self._a13_profile()
        m.forward(state, {})
        new.write_bytes(b'{')
        check = m.check_writers
        def writer(paths, **kwargs):
            if old.parent.parent in paths:
                raise ValueError('occupied profile')
            return check(paths, **kwargs)
        with patch.object(m, 'check_writers', new=writer), self.assertRaisesRegex(ValueError, 'occupied profile'):
            m.back(state)
        self.assertTrue(m.JOURNAL.exists())
        self.assertTrue(old.read_bytes() == b'{')
        m.restore.assert_not_called()

    def test_small_browser_never_ran_passes_with_one_line(self):
        import io
        import os
        import om_browser_launch as browser
        m, state = self.move, self._a8_state()
        state.update(owner=browser.OWNER, uid=os.getuid(), gid=os.getgid(), moves=[])
        with patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertIsNone(m.browser_rest(state, refuse=True))
        self.assertEqual(out.getvalue().strip(), 'Browser check: no browser profile found (never ran).')
        data = self.root / '.local/share/ce-browser'
        data.mkdir(parents=True)
        state['moves'] = [[str(data), str(data.with_name('om-browser'))]]
        with patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertIsNone(m.browser_rest(state, refuse=True))
        self.assertEqual(out.getvalue().strip(), 'Browser check: no browser profile found (never ran).')
        # Any profile or rollback artifact present without readable Last Version must refuse.
        profile = data / 'profiles' / browser.OWNER
        pref = profile / 'Default/Preferences'
        pref.parent.mkdir(parents=True)
        pref.write_bytes(b'{}')
        os.chmod(pref, 0o600)
        with self.assertRaisesRegex(ValueError, 'Last Version is missing or unreadable'):
            m.browser_rest(state, refuse=True)
        pref.unlink()
        rb = data / 'rollback/151.0.1.0-20260102T030405Z'
        rb.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, 'Last Version is missing or unreadable'):
            m.browser_rest(state, refuse=True)

    def test_small_planning_browser_refusals_one_by_one(self):
        import json
        import os
        import pwd
        import om_browser_launch as browser
        m = self.move
        errors = self._a10_preflight_errors()
        user = pwd.getpwuid(os.getuid()).pw_name
        data = self.root / '.local/share/ce-browser'
        m.paths.return_value = [(data, data.with_name('om-browser'))]
        profile = data / 'profiles' / user
        pref = profile / 'Default/Preferences'
        pref.parent.mkdir(parents=True)
        marker = profile / browser.MARKER
        lv = profile / 'Last Version'
        rb = data / 'rollback'

        def reset():
            marker.write_text(json.dumps(dict(schema=1, kind='ce-browser-profile', profile=user)))
            os.chmod(marker, 0o600)
            lv.write_text('154.0.8037.97\n')
            os.chmod(lv, 0o600)
            pref.write_bytes(json.dumps({'download': {'default_directory': str(self.root / 'Downloads/ce-browser')}}).encode())
            os.chmod(pref, 0o600)
            if rb.exists():
                for child in list(rb.iterdir()):
                    if child.is_dir() and not child.is_symlink():
                        child.rmdir()
                    else:
                        child.unlink()

        with patch.object(browser, 'chromium_version', return_value=(154, 0, 8037, 97)) as ver:
            reset()
            self.assertNotIn('Browser check refused', errors())
            self.assertNotIn('Chromium Preferences', errors())

            # 1. Wrong Chromium version (newer and older).
            for installed in ((155, 0, 0, 1), (153, 0, 0, 1)):
                with self.subTest(installed=installed):
                    ver.return_value = installed
                    self.assertIn('differs from Last Version', errors())
            ver.return_value = (154, 0, 8037, 97)

            # 2. Unreadable / corrupt Last Version.
            for raw_lv in (b'', b'154.0', b'\xff', b'154.0.8037.97 extra'):
                with self.subTest(raw_lv=raw_lv):
                    lv.write_bytes(raw_lv)
                    self.assertIn('Last Version is missing or unreadable', errors())
            reset()

            # 3. .partial in rollback folder.
            (rb / '.partial-154.0.8037.97-20260101T000000Z').mkdir(parents=True)
            self.assertIn('.partial', errors())
            reset()

            # 4. Bad marker: missing, restore_generation, and > 4096 chars.
            marker.unlink()
            self.assertIn('marker is missing or invalid', errors())
            reset()
            marker.write_text(json.dumps(dict(schema=1, kind='ce-browser-profile', profile=user, restore_generation='a' * 32)))
            os.chmod(marker, 0o600)
            self.assertIn('restore_generation', errors())
            reset()
            pad = ' ' * 4097
            marker.write_text(json.dumps(dict(schema=1, kind='ce-browser-profile', profile=user)) + pad)
            os.chmod(marker, 0o600)
            self.assertIn('exceeds 4096 characters', errors())
            reset()

            # 5. Preferences > 1 MiB (input, and written result expanding past 1 MiB via UTF-8 escaping).
            base = b'{"download":{"default_directory":' + json.dumps(str(self.root / 'Downloads/ce-browser')).encode() + b'},"pad":"'
            pref.write_bytes(base + b'a' * (browser.MAX_PREFERENCES_BYTES - len(base) + 1) + b'"}')
            os.chmod(pref, 0o600)
            self.assertIn('1 MiB', errors())
            sub = str(self.root / 'Downloads/ce-browser' / ('r' + '\u00e9'))
            prefix = ('{"download":{"default_directory":"' + sub + '"},"pad":"').encode('utf-8')
            suffix = b'"}'
            pref.write_bytes(prefix + b'a' * (browser.MAX_PREFERENCES_BYTES - len(prefix) - len(suffix)) + suffix)
            os.chmod(pref, 0o600)
            self.assertEqual(len(pref.read_bytes()), browser.MAX_PREFERENCES_BYTES)
            self.assertIn('written result exceeds 1 MiB', errors())
            reset()

            # 6. Odd download folders not in plain normal form.
            root_s = str(self.root)
            for odd_path in (
                root_s + '/Downloads/./ce-browser/reports',
                root_s + '/Downloads//ce-browser/reports',
                root_s + '/Downloads/ce-browser/',
                root_s + '/Downloads/x/../ce-browser',
                '~/Downloads/ce-browser',
                '//' + root_s.lstrip('/') + '/Downloads/ce-browser',
            ):
                with self.subTest(odd_path=odd_path):
                    pref.write_bytes(json.dumps({'download': {'default_directory': odd_path}}).encode())
                    os.chmod(pref, 0o600)
                    msg = errors()
                    self.assertIn('plain normal form', msg)
                    self.assertIn('download.default_directory', msg)

    def test_small_forward_refuses_before_stop(self):
        m = self.move
        state, old, new = self._a13_profile()
        self.chromium_version.return_value = (155, 0, 0, 1)
        with patch.object(m, 'quiesce', side_effect=AssertionError('should not stop')) as stop:
            with self.assertRaisesRegex(ValueError, 'differs from Last Version'):
                m.forward(state, {})
            stop.assert_not_called()
        self.assertFalse(new.exists())

    def test_small_forward_post_stop_refuses_with_automatic_undo(self):
        import io
        m = self.move
        state, old, new, events = self._small_browser_fixture('running')
        real_quiesce = m.quiesce
        real_back = m.back

        def stop_then_upgrade(st):
            real_quiesce(st)
            self.chromium_version.return_value = (155, 0, 0, 1)

        def trace_back(*args, **kwargs):
            events.append(('phase', 'auto-back'))
            return real_back(*args, **kwargs)

        with patch.object(m, 'quiesce', side_effect=stop_then_upgrade), \
                patch.object(m, 'back', side_effect=trace_back), \
                patch('sys.stderr', new_callable=io.StringIO) as err, \
                patch('sys.stdout', new_callable=io.StringIO) as out, \
                self.assertRaisesRegex(ValueError, 'differs from Last Version'):
            m.forward(state, {})
        self.assertFalse(new.exists())
        self.assertTrue(old.exists())
        self.assertFalse(m.JOURNAL.exists(), 'automatic undo finished despite wrong version')
        tail = self._small_events_after_last(events, ('phase', 'auto-back'))
        self.assertIn(('systemctl', 'disable', ['ce-browser.service']), tail)
        self.assertLess(tail.index(('systemctl', 'disable', ['ce-browser.service'])), tail.index(('guard', 'lift')))
        enabled = [u for ev in tail if ev[:2] == ('systemctl', 'enable') for u in ev[2]]
        started = [u for ev in tail if ev[:2] == ('systemctl', 'start') for u in ev[2]]
        self.assertNotIn('ce-browser.service', enabled)
        self.assertNotIn('ce-browser.service', started)
        self.assertIn('Browser check warning before start', err.getvalue())
        self.assertIn('browser left off and disabled (ce-browser.service)', err.getvalue())
        self.assertIn('/var/lib/os-move/browser-before-*', err.getvalue())
        self.assertIn('sudo omctl host browser stop apply', err.getvalue())
        self.assertIn('mail the lead', err.getvalue())
        self.assertIn('sudo systemctl enable ce-browser.service && sudo omctl host browser start apply', err.getvalue())
        self.assertIn('Summary: Browser check warning before start', out.getvalue())

    def test_small_back_preflight_refuses_twice_with_unchanged_journal_then_finishes(self):
        import os
        m = self.move
        state, old, new = self._a13_profile()
        m.forward(state, {})
        journal_before = m.JOURNAL.read_bytes()
        data_new = self.root / '.local/share/om-browser'

        # First --back: wrong version refuses before any change and leaves journal byte-for-byte identical.
        self.chromium_version.return_value = (155, 0, 0, 1)
        with self.assertRaisesRegex(ValueError, 'Nothing was changed.*leave the browser off.*Chromium version.*\\.partial.*repeat the same --back'):
            m.back(state)
        self.assertEqual(m.JOURNAL.read_bytes(), journal_before)
        self.assertTrue(new.exists())
        m.restore.assert_not_called()

        # Second --back: version fixed, but .partial exists -> still refuses and leaves journal byte-for-byte identical.
        self.chromium_version.return_value = (154, 0, 8037, 97)
        partial = data_new / 'rollback/.partial-154.0.8037.97-20260101T000000Z'
        partial.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, '\\.partial.*Nothing was changed.*repeat the same --back'):
            m.back(state)
        self.assertEqual(m.JOURNAL.read_bytes(), journal_before)
        self.assertTrue(new.exists())
        m.restore.assert_not_called()

        # Missing/unreadable Last Version also refuses before any change.
        partial.rmdir()
        lv = new.parent.parent / 'Last Version'
        saved_lv = lv.read_bytes()
        lv.write_bytes(b'broken')
        os.chmod(lv, 0o600)
        with self.assertRaisesRegex(ValueError, 'Last Version is missing or unreadable.*Nothing was changed'):
            m.back(state)
        self.assertEqual(m.JOURNAL.read_bytes(), journal_before)

        # Put right: the same --back finishes cleanly.
        lv.write_bytes(saved_lv)
        os.chmod(lv, 0o600)
        m.back(state)
        self.assertEqual(state['last'], ['back', 'done'])
        self.assertTrue(old.exists())
        m.restore.assert_called_once()

    def test_small_back_never_refuses_on_interrupted_forward(self):
        import io
        import json
        m = self.move
        state, old, new = self._a13_profile()
        with patch.object(m, 'install', side_effect=RuntimeError('boom')), self.assertRaises(RuntimeError):
            m.forward(state, {})
        interrupted = json.loads(m.JOURNAL.read_bytes())
        self.chromium_version.return_value = (155, 0, 0, 1)
        with patch('sys.stderr', new_callable=io.StringIO) as err, patch('sys.stdout', new_callable=io.StringIO) as out:
            m.back(interrupted)
        self.assertEqual(interrupted['last'], ['back', 'done'])
        self.assertIn('Browser check warning before start', err.getvalue())
        self.assertIn('Summary: Browser check warning before start', out.getvalue())

    def test_small_back_never_refuses_on_repeated_back(self):
        import io
        m = self.move
        state, old, new = self._a13_profile()
        m.forward(state, {})
        state['reversing'] = list(state['attempted'])
        state['last'] = ['back', 'reserved']
        self.chromium_version.return_value = (155, 0, 0, 1)
        with patch('sys.stderr', new_callable=io.StringIO) as err, patch('sys.stdout', new_callable=io.StringIO) as out:
            m.back(state)
        self.assertEqual(state['last'], ['back', 'done'])
        self.assertIn('Browser check warning before start', err.getvalue())
        self.assertIn('Summary: Browser check warning before start', out.getvalue())

    def test_small_forward_pre_start_reports_only_and_repeats_in_summary(self):
        import io
        m = self.move
        state, old, new = self._a13_profile()

        def upgrade_during_install(_proof):
            self.chromium_version.return_value = (155, 0, 0, 1)

        with patch.object(m, 'install', side_effect=upgrade_during_install), \
                patch('sys.stderr', new_callable=io.StringIO) as err, \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            m.forward(state, {})
        self.assertEqual(state['last'], ['forward', 'done'])
        self.assertIn('Browser check warning before start', err.getvalue())
        self.assertIn('differs from Last Version', err.getvalue())
        self.assertIn('/var/lib/os-move/browser-before-*', err.getvalue())
        self.assertIn('sudo omctl host browser stop apply', err.getvalue())
        self.assertIn('mail the lead', err.getvalue())
        self.assertIn('Summary: Browser check warning before start', out.getvalue())

    def test_small_return_leaves_odd_download_folder_unchanged_and_names_it(self):
        import io
        import json
        import os
        m = self.move
        state, old, new = self._a13_profile()
        m.forward(state, {})
        odd_save = self.destination.replace('/om-browser', '/./om-browser') + '/private-test-value'
        doc = {'download': {'default_directory': self.destination + '/ok'},
               'savefile': {'default_directory': odd_save}}
        new.write_text(json.dumps(doc))
        os.chmod(new, 0o600)
        with patch('sys.stderr', new_callable=io.StringIO) as err:
            m.back(state)
        self.assertEqual(state['last'], ['back', 'done'])
        after = json.loads(old.read_bytes())
        self.assertEqual(after['download']['default_directory'], self.download + '/ok')
        self.assertEqual(after['savefile']['default_directory'], odd_save)
        self.assertIn('Left odd folder (savefile.default_directory) unchanged in ' + str(old), err.getvalue())
        self.assertNotIn('private-test-value', err.getvalue())

    def test_small_guide_documents_no_updates_version_check_copy_and_manual_start(self):
        section = (ROOT / 'docs/run/MAINTAIN.md').read_text().split('### Move the installed layout', 1)[1]
        section = ' '.join(section.split('### Install a verified release', 1)[0].split())
        self.assertIn('No package updates from start until acceptance', section)
        self.assertIn('before starting the move and again before acceptance', section)
        self.assertIn('/var/lib/os-move/browser-before-', section)
        self.assertIn('first start afterwards is by hand', section)

    def test_small_mover_stays_within_3080_lines_and_keeps_rollback_exclusion(self):
        lines = (ROOT / 'tools/move-layout.py').read_text(encoding='utf-8').splitlines()
        self.assertLessEqual(len(lines), 3080)
        self.assertIn(str(self.root / '.local/share/ce-browser/rollback'),
                      self.move.backup_subtree_excludes(self.root))

    def _small_browser_fixture(self, mode='running', *, install_units=False):
        import os
        m = self.move
        state, old, new = self._a13_profile()
        m.UNITS.mkdir(parents=True, exist_ok=True)
        os.chmod(m.UNITS, 0o755)
        other_pairs = [
            ['ce-browser-display.service', 'om-browser-display.service'],
            ['ce-browser-session.service', 'om-browser-session.service'],
            ['ce-browser-controller.socket', 'om-browser-controller.socket'],
        ]
        other_old = [a for a, _ in other_pairs]
        if mode == 'running':
            state['units'] = [['ce-browser.service', 'om-browser.service'], *other_pairs]
            state['enabled'] = ['ce-browser.service', *other_old]
            state['active'] = ['ce-browser.service', *other_old]
        elif mode == 'only_enabled':
            state['units'] = [['ce-browser.service', 'om-browser.service'], *other_pairs]
            state['enabled'] = ['ce-browser.service', *other_old]
            state['active'] = list(other_old)
        elif mode == 'neither':
            state['units'] = list(other_pairs)
            state['enabled'] = list(other_old)
            state['active'] = list(other_old)
            install_units = True
        else:
            raise AssertionError(f'Unknown browser fixture mode: {mode}')
        if install_units:
            for name in ('ce-browser.service', 'om-browser.service'):
                unit_file = m.UNITS / name
                unit_file.write_text('[Unit]\nDescription=test\n')
                os.chmod(unit_file, 0o644)
        events = []

        def fake_run(*args, **kwargs):
            if args and args[0] == 'systemctl' and len(args) >= 2:
                events.append(('systemctl', args[1], list(args[2:])))
            return ''

        def fake_guard(st, phase):
            events.append(('guard', phase))

        self.enterContext(patch.object(m, 'run', side_effect=fake_run))
        self.enterContext(patch.object(m, 'start_guard', side_effect=fake_guard))
        return state, old, new, events

    def _small_events_after_last(self, events, marker):
        idx = max(i for i, ev in enumerate(events) if ev == marker)
        return events[idx + 1:]

    def _assert_small_browser_outcome(self, tail, *, unit, others, mode, fits, err_text, out_text, reason=None):
        enabled = [u for ev in tail if ev[:2] == ('systemctl', 'enable') for u in ev[2]]
        started = [u for ev in tail if ev[:2] == ('systemctl', 'start') for u in ev[2]]
        disabled = [u for ev in tail if ev[:2] == ('systemctl', 'disable') for u in ev[2]]
        self.assertIn(('guard', 'lift'), tail)
        if fits:
            self.assertEqual(disabled, [])
            expected_enabled = ([unit] if mode in ('running', 'only_enabled') else []) + others
            expected_started = ([unit] if mode == 'running' else []) + others
            self.assertEqual(enabled, expected_enabled)
            self.assertEqual(started, expected_started)
            self.assertNotIn('Browser check warning before start', err_text)
            self.assertNotIn('Summary: Browser check warning before start', out_text)
        else:
            disable_ev = ('systemctl', 'disable', [unit])
            self.assertIn(disable_ev, tail)
            self.assertLess(tail.index(disable_ev), tail.index(('guard', 'lift')))
            self.assertEqual(enabled, others)
            self.assertEqual(started, others)
            self.assertNotIn(unit, enabled)
            self.assertNotIn(unit, started)
            re_enable = f'sudo systemctl enable {unit} && sudo omctl host browser start apply'
            for text in (err_text, out_text):
                self.assertIn(f'browser left off and disabled ({unit})', text)
                self.assertIn(re_enable, text)
                if reason:
                    self.assertIn(reason, text)
            self.assertIn('Summary: Browser check warning before start', out_text)

    def _run_small_fix_forward(self, mode, fits):
        import io
        m = self.move
        state, _, _, events = self._small_browser_fixture(mode)
        other_new = ['om-browser-display.service', 'om-browser-session.service', 'om-browser-controller.socket']
        install_patch = (
            patch.object(m, 'install', side_effect=lambda _proof: setattr(self.chromium_version, 'return_value', (155, 0, 0, 1)))
            if not fits else patch.object(m, 'install')
        )
        with install_patch, patch('sys.stderr', new_callable=io.StringIO) as err, patch('sys.stdout', new_callable=io.StringIO) as out:
            m.forward(state, {})
        self.assertEqual(state['last'], ['forward', 'done'])
        tail = self._small_events_after_last(events, ('guard', 'services'))
        self._assert_small_browser_outcome(
            tail, unit='om-browser.service', others=other_new, mode=mode, fits=fits,
            err_text=err.getvalue(), out_text=out.getvalue(),
            reason=None if fits else 'differs from Last Version',
        )

    def test_small_fix_forward_running_fits(self):
        self._run_small_fix_forward('running', True)

    def test_small_fix_forward_running_mismatch(self):
        self._run_small_fix_forward('running', False)

    def test_small_fix_forward_only_enabled_fits(self):
        self._run_small_fix_forward('only_enabled', True)

    def test_small_fix_forward_only_enabled_mismatch(self):
        self._run_small_fix_forward('only_enabled', False)

    def test_small_fix_forward_neither_fits(self):
        self._run_small_fix_forward('neither', True)

    def test_small_fix_forward_neither_mismatch(self):
        self._run_small_fix_forward('neither', False)

    def _run_small_fix_back(self, mode, fits):
        import io
        m = self.move
        state, _, _, events = self._small_browser_fixture(mode)
        other_old = ['ce-browser-display.service', 'ce-browser-session.service', 'ce-browser-controller.socket']
        m.forward(state, {})
        events.clear()
        if not fits:
            state['reversing'] = list(state['attempted'])
            state['last'] = ['back', 'reserved']
            self.chromium_version.return_value = (155, 0, 0, 1)
        with patch('sys.stderr', new_callable=io.StringIO) as err, patch('sys.stdout', new_callable=io.StringIO) as out:
            m.back(state)
        self.assertEqual(state['last'], ['back', 'done'])
        tail = self._small_events_after_last(events, ('guard', 'services'))
        self._assert_small_browser_outcome(
            tail, unit='ce-browser.service', others=other_old, mode=mode, fits=fits,
            err_text=err.getvalue(), out_text=out.getvalue(),
            reason=None if fits else 'differs from Last Version',
        )

    def test_small_fix_back_running_fits(self):
        self._run_small_fix_back('running', True)

    def test_small_fix_back_running_mismatch(self):
        self._run_small_fix_back('running', False)

    def test_small_fix_back_only_enabled_fits(self):
        self._run_small_fix_back('only_enabled', True)

    def test_small_fix_back_only_enabled_mismatch(self):
        self._run_small_fix_back('only_enabled', False)

    def test_small_fix_back_neither_fits(self):
        self._run_small_fix_back('neither', True)

    def test_small_fix_back_neither_mismatch(self):
        self._run_small_fix_back('neither', False)

    def _run_small_fix_auto_undo(self, mode, fits):
        import io
        m = self.move
        state, old, new, events = self._small_browser_fixture(mode)
        other_old = ['ce-browser-display.service', 'ce-browser-session.service', 'ce-browser-controller.socket']
        real_back = m.back
        real_quiesce = m.quiesce

        def trace_back(*args, **kwargs):
            events.append(('phase', 'auto-back'))
            return real_back(*args, **kwargs)

        def stop_then_upgrade(st):
            real_quiesce(st)
            self.chromium_version.return_value = (155, 0, 0, 1)

        if fits:
            trigger = patch.object(m, 'backup', side_effect=RuntimeError('backup failed'))
            exc_type, exc_pattern = RuntimeError, 'backup failed'
        else:
            trigger = patch.object(m, 'quiesce', side_effect=stop_then_upgrade)
            exc_type, exc_pattern = ValueError, 'differs from Last Version'
        with trigger, patch.object(m, 'back', side_effect=trace_back), \
                patch('sys.stderr', new_callable=io.StringIO) as err, \
                patch('sys.stdout', new_callable=io.StringIO) as out, \
                self.assertRaisesRegex(exc_type, exc_pattern):
            m.forward(state, {})
        self.assertFalse(new.exists())
        self.assertTrue(old.exists())
        self.assertFalse(m.JOURNAL.exists())
        tail = self._small_events_after_last(events, ('phase', 'auto-back'))
        self._assert_small_browser_outcome(
            tail, unit='ce-browser.service', others=other_old, mode=mode, fits=fits,
            err_text=err.getvalue(), out_text=out.getvalue(),
            reason=None if fits else 'differs from Last Version',
        )

    def test_small_fix_auto_undo_running_fits(self):
        self._run_small_fix_auto_undo('running', True)

    def test_small_fix_auto_undo_running_mismatch(self):
        self._run_small_fix_auto_undo('running', False)

    def test_small_fix_auto_undo_only_enabled_fits(self):
        self._run_small_fix_auto_undo('only_enabled', True)

    def test_small_fix_auto_undo_only_enabled_mismatch(self):
        self._run_small_fix_auto_undo('only_enabled', False)

    def test_small_fix_auto_undo_neither_fits(self):
        self._run_small_fix_auto_undo('neither', True)

    def test_small_fix_auto_undo_neither_mismatch(self):
        self._run_small_fix_auto_undo('neither', False)

    def test_small_fix_check_exception_fails_closed_forward(self):
        import io
        m = self.move
        state, _, _, events = self._small_browser_fixture('running')
        other_new = ['om-browser-display.service', 'om-browser-session.service', 'om-browser-controller.socket']
        real_rest = m.browser_rest

        def explode_on_new(st, **kw):
            if kw.get('new_layout'):
                raise RuntimeError('unexpected forward boom')
            return real_rest(st, **kw)

        with patch.object(m, 'browser_rest', side_effect=explode_on_new), \
                patch('sys.stderr', new_callable=io.StringIO) as err, \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            m.forward(state, {})
        self.assertEqual(state['last'], ['forward', 'done'])
        tail = self._small_events_after_last(events, ('guard', 'services'))
        self._assert_small_browser_outcome(
            tail, unit='om-browser.service', others=other_new, mode='running', fits=False,
            err_text=err.getvalue(), out_text=out.getvalue(),
            reason='Browser check failed unexpectedly (RuntimeError: unexpected forward boom)',
        )

    def test_small_fix_check_exception_fails_closed_back(self):
        import io
        m = self.move
        state, _, _, events = self._small_browser_fixture('running')
        other_old = ['ce-browser-display.service', 'ce-browser-session.service', 'ce-browser-controller.socket']
        m.forward(state, {})
        events.clear()
        real_rest = m.browser_rest

        def explode_on_old(st, **kw):
            if not kw.get('new_layout'):
                raise RuntimeError('unexpected back boom')
            return real_rest(st, **kw)

        with patch.object(m, 'browser_rest', side_effect=explode_on_old), \
                patch('sys.stderr', new_callable=io.StringIO) as err, \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            m.back(state)
        self.assertEqual(state['last'], ['back', 'done'])
        tail = self._small_events_after_last(events, ('guard', 'services'))
        self._assert_small_browser_outcome(
            tail, unit='ce-browser.service', others=other_old, mode='running', fits=False,
            err_text=err.getvalue(), out_text=out.getvalue(),
            reason='Browser check failed unexpectedly (RuntimeError: unexpected back boom)',
        )

    def test_small_fix_disable_failure_keeps_guards_forward(self):
        m = self.move
        state, _, _, events = self._small_browser_fixture('running')
        base_run = m.run.side_effect

        def fail_disable(*args, **kwargs):
            if args[:3] == ('systemctl', 'disable', 'om-browser.service'):
                raise OSError('systemctl disable failed')
            return base_run(*args, **kwargs)

        with patch.object(m, 'run', side_effect=fail_disable), \
                patch.object(m, 'install', side_effect=lambda _proof: setattr(self.chromium_version, 'return_value', (155, 0, 0, 1))), \
                self.assertRaisesRegex(ValueError, 'Could not disable om-browser\\.service before lifting start guards.*guards left in place'):
            m.forward(state, {})
        tail = self._small_events_after_last(events, ('guard', 'services'))
        self.assertNotIn(('guard', 'lift'), tail)
        self.assertFalse(any(ev[:2] == ('systemctl', 'enable') for ev in tail))
        self.assertFalse(any(ev[:2] == ('systemctl', 'start') for ev in tail))
        self.assertNotEqual(state.get('last'), ['forward', 'done'])

    def test_small_fix_disable_failure_keeps_guards_and_back_is_repeatable(self):
        import io
        import json
        m = self.move
        state, _, _, events = self._small_browser_fixture('running')
        other_old = ['ce-browser-display.service', 'ce-browser-session.service', 'ce-browser-controller.socket']
        m.forward(state, {})
        events.clear()
        state['reversing'] = list(state['attempted'])
        state['last'] = ['back', 'reserved']
        self.chromium_version.return_value = (155, 0, 0, 1)
        base_run = m.run.side_effect
        should_fail = [True]

        def maybe_fail_disable(*args, **kwargs):
            if should_fail[0] and args[:3] == ('systemctl', 'disable', 'ce-browser.service'):
                raise OSError('systemctl disable failed')
            return base_run(*args, **kwargs)

        with patch.object(m, 'run', side_effect=maybe_fail_disable):
            with self.assertRaisesRegex(ValueError, 'Could not disable ce-browser\\.service before lifting start guards.*guards left in place.*repeat --back'):
                m.back(state)
            tail1 = self._small_events_after_last(events, ('guard', 'services'))
            self.assertNotIn(('guard', 'lift'), tail1)
            self.assertFalse(any(ev[:2] == ('systemctl', 'enable') for ev in tail1))
            self.assertFalse(any(ev[:2] == ('systemctl', 'start') for ev in tail1))
            should_fail[0] = False
            events.clear()
            reloaded = json.loads(m.JOURNAL.read_bytes())
            with patch('sys.stderr', new_callable=io.StringIO) as err, patch('sys.stdout', new_callable=io.StringIO) as out:
                m.back(reloaded)
        self.assertEqual(reloaded['last'], ['back', 'done'])
        self._assert_small_browser_outcome(
            events, unit='ce-browser.service', others=other_old, mode='running', fits=False,
            err_text=err.getvalue(), out_text=out.getvalue(), reason='differs from Last Version',
        )

    def test_small_fix_interrupted_between_disable_and_lift_then_back(self):
        import io
        import json
        m = self.move
        state, _, _, events = self._small_browser_fixture('running')
        other_old = ['ce-browser-display.service', 'ce-browser-session.service', 'ce-browser-controller.socket']
        m.forward(state, {})
        events.clear()
        state['reversing'] = list(state['attempted'])
        state['last'] = ['back', 'reserved']
        self.chromium_version.return_value = (155, 0, 0, 1)
        base_guard = m.start_guard.side_effect
        interrupt_lift = [True]

        def maybe_interrupt_lift(st, phase):
            if phase == 'lift' and interrupt_lift[0]:
                events.append(('guard', 'lift-interrupted'))
                raise RuntimeError('interrupted before lift')
            return base_guard(st, phase)

        with patch.object(m, 'start_guard', side_effect=maybe_interrupt_lift):
            with self.assertRaisesRegex(RuntimeError, 'interrupted before lift'):
                m.back(state)
            tail1 = self._small_events_after_last(events, ('guard', 'services'))
            self.assertIn(('systemctl', 'disable', ['ce-browser.service']), tail1)
            self.assertFalse(any(ev[:2] == ('systemctl', 'start') for ev in tail1))
            saved = json.loads(m.JOURNAL.read_bytes())
            self.assertNotIn('started_boot', saved)
            interrupt_lift[0] = False
            events.clear()
            with patch('sys.stderr', new_callable=io.StringIO) as err, patch('sys.stdout', new_callable=io.StringIO) as out:
                m.back(saved)
        self.assertEqual(saved['last'], ['back', 'done'])
        self._assert_small_browser_outcome(
            events, unit='ce-browser.service', others=other_old, mode='running', fits=False,
            err_text=err.getvalue(), out_text=out.getvalue(), reason='differs from Last Version',
        )

    def test_small_fix_forward_interrupted_between_disable_and_lift_then_back(self):
        import io
        import json
        m = self.move
        state, _, _, events = self._small_browser_fixture('running')
        other_old = ['ce-browser-display.service', 'ce-browser-session.service', 'ce-browser-controller.socket']
        base_guard = m.start_guard.side_effect
        interrupt_lift = [True]

        def maybe_interrupt_lift(st, phase):
            if phase == 'lift' and interrupt_lift[0]:
                events.append(('guard', 'lift-interrupted'))
                raise RuntimeError('interrupted before forward lift')
            return base_guard(st, phase)

        with patch.object(m, 'install', side_effect=lambda _proof: setattr(self.chromium_version, 'return_value', (155, 0, 0, 1))), \
                patch.object(m, 'start_guard', side_effect=maybe_interrupt_lift):
            with self.assertRaisesRegex(RuntimeError, 'interrupted before forward lift'):
                m.forward(state, {})
            tail1 = self._small_events_after_last(events, ('guard', 'services'))
            self.assertIn(('systemctl', 'disable', ['om-browser.service']), tail1)
            self.assertFalse(any(ev[:2] == ('systemctl', 'start') for ev in tail1))
            saved = json.loads(m.JOURNAL.read_bytes())
            self.assertNotEqual(saved.get('last'), ['forward', 'done'])
            interrupt_lift[0] = False
            events.clear()
            with patch('sys.stderr', new_callable=io.StringIO) as err, patch('sys.stdout', new_callable=io.StringIO) as out:
                m.back(saved)
        self.assertEqual(saved['last'], ['back', 'done'])
        tail2 = self._small_events_after_last(events, ('guard', 'services'))
        self._assert_small_browser_outcome(
            tail2, unit='ce-browser.service', others=other_old, mode='running', fits=False,
            err_text=err.getvalue(), out_text=out.getvalue(), reason='differs from Last Version',
        )

    def _run_small_fix_return_unchanged_preferences(self, cause):
        import io
        import json
        import os
        m = self.move
        state, _, new, events = self._small_browser_fixture('running')
        other_old = ['ce-browser-display.service', 'ce-browser-session.service', 'ce-browser-controller.socket']
        m.forward(state, {})
        if cause == 'unreadable':
            new.write_bytes(b'{broken')
            os.chmod(new, 0o600)
            expected_reason = 'Chromium Preferences left unchanged on return'
        else:
            odd_save = self.destination.replace('/om-browser', '/./om-browser') + '/private-test-value'
            new.write_text(json.dumps({
                'download': {'default_directory': self.destination + '/ok'},
                'savefile': {'default_directory': odd_save},
            }))
            os.chmod(new, 0o600)
            expected_reason = 'odd browser download folder (savefile.default_directory) left unchanged on return'
        with patch.object(m, 'restore', side_effect=RuntimeError('interrupted after browser folders')), \
                self.assertRaisesRegex(RuntimeError, 'interrupted after browser folders'):
            m.back(state)
        saved = json.loads(m.JOURNAL.read_bytes())
        self.assertIn('back-browser-folders', saved['done'])
        self.assertEqual(saved.get('browser_hold_back'), expected_reason)
        if cause == 'odd':
            self.assertNotIn('private-test-value', m.JOURNAL.read_text())
        events.clear()
        with patch.object(m, 'browser_folders', side_effect=AssertionError('browser_folders should not re-run')), \
                patch('sys.stderr', new_callable=io.StringIO) as err, \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            m.back(saved)
        self.assertEqual(saved['last'], ['back', 'done'])
        tail = self._small_events_after_last(events, ('guard', 'services'))
        self._assert_small_browser_outcome(
            tail, unit='ce-browser.service', others=other_old, mode='running', fits=False,
            err_text=err.getvalue(), out_text=out.getvalue(), reason=expected_reason,
        )
        if cause == 'odd':
            self.assertNotIn('private-test-value', err.getvalue())
            self.assertNotIn('private-test-value', out.getvalue())

    def test_small_fix_return_unreadable_preferences_holds_browser_across_interruption(self):
        self._run_small_fix_return_unchanged_preferences('unreadable')

    def test_small_fix_return_odd_folder_holds_browser_across_interruption(self):
        self._run_small_fix_return_unchanged_preferences('odd')


if __name__ == '__main__':
    unittest.main()
