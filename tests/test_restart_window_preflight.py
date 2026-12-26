"""Read-only restart preflight against the maintenance suite's Orca fixture."""
import pathlib
import tempfile
import unittest
from unittest.mock import patch

import support  # noqa: F401
import ce_orca_maintenance as om
from test_orca_maintenance import FOREGROUND_JOBS, Harness, stat_line


class WindowPreflight(Harness):
    def read(self, *words):
        if words[:2] == ('diagnostics', 'memory'):
            return {'ok': True, '_meta': {'runtimeId': 'runtime-a'},
                    'result': {'worktrees': getattr(self, 'diagnostics', [])}}
        reply = self.orca(*words)
        reply['_meta'] = {'runtimeId': 'runtime-a'}
        if words[:2] == ('terminal', 'list'):
            reply['result']['hostScope'] = {'hostIds': ['local'], 'omittedHostIds': []}
        return reply

    def status(self):
        with patch.object(om, 'owner_reader', return_value=self.read), \
                patch.object(om, '_store', return_value=self.store), \
                patch.object(om, 'not_running', return_value=False), \
                patch.object(om, 'holds', return_value=[]), \
                patch.object(om, '_inspect_maint_pod_hold', return_value={'state': 'none'}), \
                patch('ce_orca.policy_state', return_value={'state': 'CURRENT'}), \
                patch('ce_orca_update.discover', return_value={'version': 'v1'}), \
                patch('ce_orca_update.public_state', return_value={}), \
                patch.object(om, '_version', return_value='v1'):
            return om.status_step({})['data']['inventory']

    def pane(self, handle, **fields):
        self.orca.terminal(handle)
        self.orca.terminals[-1].update(incarnationId='inc-' + handle, executionHostId='local')
        self.orca.terminals[-1].update(fields)

    def test_all_blockers_even_beyond_summary_without_opening_sleeping_tabs(self):
        self.pane('term_sleep', connected=False, incarnationId=None, ptyId=None, writable=False)
        self.pane('term_orphan', orphaned=True)
        self.pane('term_busy')
        self.pane('term_worker')
        self.orca.busy.add('term_busy')
        self.orca.workers = [
            {'agentTerminalHandle': handle, 'dispatchId': 'ctx_' + str(i), 'terminalState': 'active'}
            for i, handle in enumerate(['term_worker', 'term_gone', 'term_worker', 'term_sleep'])]
        inv = self.status()
        probes = [c[3] for c in self.orca.calls if c[:2] in (('terminal', 'show'), ('terminal', 'wait'))]
        self.assertEqual(probes, ['term_busy', 'term_busy'])
        self.assertTrue(inv['complete'], inv['unknown'])
        self.assertFalse(om.safe(inv))
        for handle in ('term_sleep', 'term_orphan', 'term_busy', 'term_worker', 'term_gone'):
            self.assertIn(handle, ' '.join(inv['busy']))
        self.assertEqual(inv['active_dispatches'], [
            {'dispatchId': w['dispatchId'], 'agentTerminalHandle': w['agentTerminalHandle']}
            for w in self.orca.workers])
        self.assertFalse(self.dispatched)

    def test_partial_terminal_list_never_proves_a_worker_is_gone(self):
        self.orca.truncated = True
        self.orca.workers = [{'dispatchId': 'ctx_live', 'agentTerminalHandle': 'term_present'}]
        inv = self.status()
        self.assertFalse(inv['complete'])
        self.assertEqual(inv['active_dispatches'][0]['dispatchId'], 'ctx_live')
        self.assertNotIn('has no observed terminal', ' '.join(inv['busy']))

    def test_restored_tabs_stay_asleep_with_no_active_worker(self):
        # Dec 17 A2, A3 and C1 had one connected seat and these exited tabs.
        for count in (26, 15):
            with self.subTest(disconnected=count):
                self.orca.terminals.clear()
                self.orca.calls.clear()
                self.pane('term_live')
                for i in range(count):
                    self.pane(f'term_sleep_{i}', connected=False, incarnationId=None, ptyId=None,
                              writable=False, verdict='exited', agentIdentity='claude' if i < 6 else None)
                inv = self.status()
                self.assertTrue(inv['complete'])
                self.assertEqual(len(inv['busy']), count)
                self.assertEqual(len(set(inv['busy'])), count)
                self.assertFalse(any('term_sleep_' in str(call) for call in self.orca.calls))

    def test_duplicate_handle_cannot_be_probed(self):
        self.pane('term_dup')
        self.pane('term_dup')
        self.assertFalse(self.status()['complete'])
        self.assertFalse(any(c[:2] == ('terminal', 'show') for c in self.orca.calls))

    def test_unknown_dispatch_identity_holds_even_with_known_pane(self):
        self.pane('term_worker')
        self.orca.workers = [{'agentTerminalHandle': 'term_worker'}]
        inv = self.status()
        self.assertFalse(inv['complete'])
        self.assertIn('dispatch', ' '.join(inv['unknown']).lower())

    def test_foreground_command_is_named_on_its_exact_pane(self):
        for leaf in ('one', 'two'):
            self.pane('term_' + leaf, agentIdentity=None, worktreeId='tree',
                      tabId='tab', leafId=leaf, ptyId='pty-' + leaf)
        self.diagnostics = [{'worktreeId': 'tree', 'sessions': [
            {'sessionId': 'pty-one', 'paneKey': 'tab:one', 'pid': 10},
            {'sessionId': 'pty-two', 'paneKey': 'tab:two', 'pid': 11}]}]
        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / 'cg').mkdir()
        (root / 'cg' / 'cgroup.procs').write_text('10\n11\n12\n')
        for pid, name, tty, fg, session in [(10, 'zsh', 34816, 10, 10), (11, 'zsh', 34817, 12, 11),
                                            (12, 'make', 34817, 12, 11)]:
            (root / str(pid)).mkdir()
            (root / str(pid) / 'stat').write_text(stat_line(pid, name, pid, tty, fg, session))
        with patch.object(om, 'foreground_jobs', side_effect=lambda **kw: FOREGROUND_JOBS(root / 'cg', root, **kw)):
            inv = self.status()
            self.assertTrue(inv['complete'], inv['unknown'])
            self.assertTrue(any('term_two' in job and 'make' in job for job in inv['busy']), inv)
            self.assertNotIn('term_two', ' '.join(inv['idle']))
            self.assertIn('term_one', ' '.join(inv['idle']))
            self.diagnostics[0]['sessions'].append(dict(self.diagnostics[0]['sessions'][1]))
            ambiguous = self.status()
            self.assertFalse(ambiguous['complete'])
            self.assertIn('make', ' '.join(ambiguous['busy']))

    def test_runtime_change_stops_probes(self):
        self.pane('term_live')
        original = self.read

        def changed(*words):
            reply = original(*words)
            if words[:2] == ('orchestration', 'worker-list'):
                reply['_meta']['runtimeId'] = 'runtime-b'
            return reply

        self.read = changed
        self.assertFalse(self.status()['complete'])
        self.assertFalse(any(c[:2] == ('terminal', 'show') for c in self.orca.calls))

    def test_idle_remains_idle(self):
        self.pane('term_idle')
        inv = self.status()
        self.assertTrue(om.safe(inv), inv)
        self.assertEqual(inv['active_dispatches'], [])
        self.assertIn('term_idle', inv['idle'][0])


if __name__ == '__main__':
    unittest.main()
