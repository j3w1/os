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
        for word in ('/ce_stop', '/os_stop'):
            user = {'id': 42, 'is_bot': False}
            body = {'message_id': 1, 'date': 1, 'from': user, 'chat': {'type': 'private', 'id': 42},
                    'text': word, 'entities': [{'type': 'bot_command', 'offset': 0, 'length': len(word)}]}
            update = {'message': body, 'update_id': 1}
            self.assertEqual(relay.classify_update(update, 42, set()), 'om-command')
            self.assertEqual(relay.om_command(body), 'os_stop')
            self.assertEqual(relay.classify_update(update, 43, set()), 'drop')
            self.assertIsNone(relay.om_command(dict(body, entities=[])))
            self.assertIsNone(relay.om_command(dict(body, forward_date=1)))

    def test_both_reviewed_manifest_paths(self):
        for folder in ('.ce', '.om'):
            path = ROOT / folder / 'deploy.yaml'
            self.assertEqual(om_preview.manifest_path(path), path)
        with self.assertRaises(ValueError):
            om_preview.manifest_path(ROOT / 'deploy.yaml')

    def test_standing_branches_never_become_jobs_or_remote_refs(self):
        for project, branch in [('os', 'os/lead'), ('demo', 'os/demo-lead')]:
            self.assertEqual(roles.placement('lead', project)['branch'], branch)
        for branch in ('os/director', 'os/lead', 'os/demo-lead', 'os/any'):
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
MIGRATION = {'ce-dev', 'ce-editor', 'ce-owner', 'ce-dev-stage-d', 'ce-browser-downloads', 'ce_browser',
             'ce-browser', 'ce-hermes', 'ce-secrets', 'ce-om-digest', 'ce-browser-api', 'ce-dev-'}
PROBES = {'CE-EXAMPLE', 'CE-Browser', 'CE-CSRF', 'CE_STATE_DIR', 'CE-started', 'CE_SETTINGS',
          'ce-edge-1', 'ce-edge-old', 'ce-edge/v2', 'ce-work-board/v9', 'ce-director-tmp'}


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
            allowed = EXTERNAL | FORMATS | {'ce-edge-route', 'ce-edge-'}
            if rel == 'tools/move-layout.py':
                allowed |= MIGRATION | {'ce-monitor', 'ce-om-projection', 'ce-om-projection-inputs'}
            if rel == 'tools/move_agents.py':
                allowed |= {'ce-dev', 'ce-browser', 'ce-browser-mcp'}
            if rel in ('kit/lib/om_agent_questions.py', 'tests/test_agent_questions.py'):
                # Previously shipped hook bytes and the removed managed marker.
                allowed |= {'CE_DEV_OWNER_SESSION', 'CE_AGENT_UNIT', 'CE_CONTEXT', 'ce-agent-question-hook',
                            'ce-devbox-managed-question-hook', 'ce-dev'}
            if rel == 'tests/test_agent_questions.py':
                allowed |= {'ce-devbox-managed-question-hook-extra'}
            if rel == 'kit/lib/om_install.py':
                allowed |= {'ce-dev'}  # Old standard temporary folder and policy pointer.
            if rel in ('kit/lib/om_admin.py', 'kit/lib/om_hermes_state.py', 'kit/lib/om_hermes_update.py',
                       'tests/test_hermes.py', 'tests/test_hermes_update.py', 'tests/test_admin.py',
                       'tests/hermes_pristine_fixture.py'):
                allowed |= {'ce_delivery'}  # Retired extension key in the gateway's saved record.
            if rel == 'docs/browser/BROWSER-UI.md':
                allowed |= {'ce-edge-1'}  # Example of an invalid suffixed gateway identity.
            if rel == 'kit/lib/ce_release.py' or rel == 'SHA256SUMS':
                allowed |= {'ce_release'}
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


class MoveTests(unittest.TestCase):
    def setUp(self):
        self.move = support.tool('move-layout')
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(self.move, 'BASE', self.root))
        self.enterContext(patch.object(self.move, 'JOURNAL', self.root / 'move.json'))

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
                  'branch:folder', 'edit:settings', 'files', 'mount', 'install', 'compatibility', 'enable', 'start']
        for point in points:
            for phase in ('pending', 'done'):
                for resume in (True, False):
                    with self.subTest(point=point, phase=phase, resume=resume), ExitStack() as stack:
                        state = dict(commit='a' * 40, original_login=[pid, started], approved=m.today(),
                                     done=[], moves=[[str(original), str(target), info.st_dev, info.st_ino]],
                                     accounts=[['group', 'old', 'new', 2], ['user', 'old', 'new', 3]],
                                     branches=[['folder', 'old', 'new']], edits=['settings'], records={},
                                     active=['old.mount'], enabled=[], targets=[], units=[['old.mount', 'new.mount']],
                                     access=[], home=str(self.root), download_mount=['old', 'new'])
                        actions = {key: Mock() for key in (
                            'backup', 'access', 'quiesce', 'account_move', 'branch', 'edit', 'prepare_files',
                            'install', 'compatibility', 'control', 'check_access', 'run', 'restore')}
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
                        state = json.loads(m.JOURNAL.read_bytes())
                        if resume:
                            cycle()
                            self.assertEqual(state['last'], ['forward', 'done'])
                            self.assertEqual((target / 'proof').read_bytes(), b'keep')
                            actions['install'].assert_called_once()
                        m.back(state)
                        self.assertEqual(mounts, {'old'})
                        self.assertFalse(target.exists())
                        self.assertEqual((original / 'proof').read_bytes(), b'keep')

    def test_no_login_proof_means_no_old_file_is_removed(self):
        m = self.move
        state = dict(done=[], commit='a' * 40)
        with patch.object(m, 'backup'), patch.object(m, 'access'), patch.object(m, 'quiesce') as stop:
            m.forward(state, {})
            stop.assert_not_called()
            self.assertEqual(state['done'], ['backup', 'access'])

    def test_busy_download_mount_stops_before_renames_and_hermes_slice_is_managed(self):
        m = self.move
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
        record = roles / 'lead-sample.json'
        row = dict(role='lead', project='sample', state='retired', terminal=None, pending=None,
                   worktree=str(self.root / 'worktrees/sample/lead'), branch='orca/ce-lead')
        record.write_text(json.dumps(row))
        original = record.read_bytes()
        state = dict(home=str(self.root), edits=[])
        with patch.object(m, 'ROLES', roles), patch.object(m.om_kit, '_owned', return_value=True), \
                patch.object(m, 'OLD', self.root), patch.object(m, 'git') as git_step:
            m.role_plan(state)
            self.assertEqual(state['records_without_folder'], ['sample'])
            self.assertEqual(state['branches'], [])
            self.assertEqual(record.read_bytes(), original)
            for change in (dict(state='running'), dict(terminal='term_active'), dict(state='unknown')):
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
        path.write_text('{"custom":"/usr/local/lib/ce-dev/unknown"}')
        with self.assertRaisesRegex(ValueError, 'Agent fields') as error:
            a.main(dict(home=str(self.root), uid=os.getuid()), 'plan')
        self.assertNotIn('unknown', str(error.exception))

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


if __name__ == '__main__':
    unittest.main()
