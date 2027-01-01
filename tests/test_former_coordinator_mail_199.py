"""OS Watch reports unread mail in the former terminals of a running coordinator (#199)."""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import support  # noqa: F401
import ce_admin_store as st
import ce_core as c
import ce_coordinator_launch as launch
import ce_monitor as mon
import ce_roles_thin as roles
from test_replaced_mail_176 import NOW, FakeNative, _letter, _msg


class FormerCoordinatorMailTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.tmp = pathlib.Path(tmp).resolve()
        self.enterContext(patch.object(c, 'HOME', self.tmp))
        self.enterContext(patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())))
        self.enterContext(patch.object(roles, 'CLAUDE_STATUS_DIR', self.tmp / 'status'))
        self.database = self.tmp / 'orca.db'
        with contextlib.closing(sqlite3.connect(self.database)) as conn, conn:
            conn.execute('CREATE TABLE runs (id TEXT PRIMARY KEY, coordinator_handle TEXT, coordinator_pane_key TEXT, '
                         'legacy INTEGER, created_at TEXT)')
        self.enterContext(patch('ce_core._open_orca_db_ro', side_effect=self.open_database))
        self.store = st.Store(self.tmp / 'admin', self.tmp / 'anchor/instance')
        self.store.init()
        self.monitor = mon.Monitor(root=self.tmp / 'monitor', store=self.store)
        self.worktrees, self.terminals, self.starts = [], [], 0
        self.enterContext(patch.object(mon.Monitor, '_watch_pane_inventory',
                                       side_effect=lambda _native: (self.worktrees, self.terminals)))
        self.watch = {'rows': {}, 'seen': {}}

    def open_database(self, _path):
        conn = sqlite3.connect(self.database)
        conn.row_factory = sqlite3.Row
        return conn

    def folder(self, task='issue-7'):
        return str(self.tmp / 'worktrees/os' / task)

    def receipt(self, handle, *, task='issue-7', objective='issue-7', run=None):
        """The launch receipt of one coordinator tab; each one is a minute newer than the one before."""
        record = {
            'schema': launch.COORDINATOR_RECORD_SCHEMA, 'role': 'coordinator',
            'route': {'agent': 'claude', 'model': 'claude-opus-5-6', 'effort': 'medium'},
            'placement': ['gen', None, None],
            'terminal': {'handle': handle, 'incarnationId': 'inc-' + handle, 'worktreeId': 'wt-' + task,
                         'worktreePath': self.folder(task), 'tabId': 'tab-' + handle, 'leafId': 'leaf', 'ptyId': 'pty-' + handle},
            'pty': {'tty': 1, 'dev': 2, 'ino': 3, 'session': {'pid': 100, 'start_ticks': '10'}},
            'parent': {'pid': 99, 'start_ticks': '9'}, 'process': {'pid': 101, 'start_ticks': '11'},
            'executable': '/usr/bin/claude', 'boot_id': 'boot-1', 'nonce': 'a' * 32, 'exception_card': None,
            **({'objective': objective} if objective else {}), **({'run': run} if run else {}),
        }
        self.assertTrue(launch._valid_coordinator_record(record))
        path = launch.coordinator_status_path(self.folder(task), handle)
        roles.write_status_file(path, json.dumps(record).encode())
        self.starts += 1
        os.utime(path, (NOW + 60 * self.starts,) * 2)
        return path

    def open_tab(self, handle, *runs, task='issue-7'):
        """An open agent tab, and the Runs that name it, oldest first."""
        path, pane = self.folder(task), 'tab-' + handle + ':leaf'
        self.terminals.append({
            'handle': handle, 'executionHostId': 'local', 'connected': True, 'orphaned': False, 'worktreePath': path,
            'worktreeId': 'wt-' + task, 'incarnationId': 'inc-' + handle, 'tabId': 'tab-' + handle, 'leafId': 'leaf'})
        tree = next((row for row in self.worktrees if row['path'] == path), None)
        if tree is None:
            self.worktrees.append(tree := {'hostId': 'local', 'path': path, 'worktreeId': 'wt-' + task, 'agents': []})
        tree['agents'].append({'paneKey': pane, 'address': handle, 'hasLivePty': True})
        with contextlib.closing(sqlite3.connect(self.database)) as conn, conn:
            for run in runs:
                count = conn.execute('SELECT count(*) FROM runs').fetchone()[0]
                conn.execute('INSERT INTO runs VALUES (?, ?, ?, 0, ?)', (run, handle, pane, f'2026-12-27 10:{count:02}:00'))

    def sweep(self, mailboxes, *, standing=(), quiet=()):
        """One look of OS Watch; returns the new mails and the mailboxes that were read."""
        native = FakeNative({box: {'ok': True, 'result': {'messages': messages}} for box, messages in mailboxes.items()})
        queued = []

        def save(section, key, value=None, mark=None, stale_marks=(), *, before_replace=None):
            self.watch[section].pop(key, None)
            if value is not None:
                self.watch[section][key] = value
                queued.append(value)

        with patch.object(roles.RoleRecords, 'inspect_rows', return_value={'ok': True, 'rows': list(standing)}), \
             patch.object(self.monitor, '_director_mail_runs', return_value=('run_director', 'run_director')):
            self.problem = self.monitor.replaced_seat_mail_watch(
                native, self.watch, save, _letter, set(quiet), now=NOW,
                former_coordinators=self.monitor._former_coordinator_terminals(native))
        self.assertTrue(all(call[:3] == ('orchestration', 'inbox', '--terminal') for call in native.calls))
        return queued, [call[3] for call in native.calls]

    def test_inventory_gap_keeps_two_failed_former_terminal_reads(self):
        self.receipt('term_old', run='run_job')
        self.receipt('term_new', run='run_job')
        self.open_tab('term_new', 'run_job')
        bad = {'term_old': None}
        self.assertEqual(self.sweep(bad)[0], [])
        self.assertEqual(self.sweep(bad)[0], [])
        with patch.object(mon.Monitor, '_watch_pane_inventory', return_value=None):
            self.assertEqual(self.sweep(bad), ([], []))
        queued, read = self.sweep(bad)
        self.assertEqual(read, ['term_old'])
        self.assertEqual(queued, [])
        self.assertIn('term_old unreadable three times', self.problem)

    def test_a_resumed_coordinator_hears_once_of_mail_in_its_former_terminal(self):
        self.receipt('term_old', run='run_job')
        self.receipt('term_new', run='run_job')
        self.open_tab('term_new', 'run_job')
        old = {'term_old': [_msg('m1'), _msg('m2', handled=True)], 'term_new': [_msg('m3')]}
        queued, read = self.sweep(old)
        self.assertEqual(read, ['term_old'])                    # Neither its own terminal nor its Run is a former one.
        self.assertEqual([mail['to'] for mail in queued], ['run:run_job'])
        self.assertIn('Replaced mailbox term_old has 1 unread', queued[0]['body'])
        self.assertIn('orca orchestration inbox --terminal term_old', queued[0]['body'])
        for secret in ('TOP SECRET SUBJECT', 'PRIVATE BODY CONTENT', 'PRIVATE SENDER'):
            self.assertNotIn(secret, json.dumps(queued))
        self.assertEqual(self.sweep(old)[0], [])

    def test_the_report_goes_to_the_run_that_orca_names_not_to_the_one_in_the_receipt(self):
        self.receipt('term_old', run='run_first')
        self.receipt('term_new', run='run_first')
        self.open_tab('term_new', 'run_first', 'run_second')    # One tab, two Runs: the newer one is read.
        self.receipt('term_old2', task='issue-8', objective='issue-8')
        self.receipt('term_new2', task='issue-8', objective='issue-8')      # Written before the Run was made.
        self.open_tab('term_new2', 'run_eight', task='issue-8')
        queued, _ = self.sweep({'term_old': [_msg('m1')], 'term_old2': [_msg('m2')]})
        self.assertEqual(sorted(mail['to'] for mail in queued), ['run:run_eight', 'run:run_second'])

    def test_only_the_newest_eight_former_terminals_are_read(self):
        for number in range(11):
            self.receipt(f'term_old{number}')
        self.receipt('term_new')
        self.open_tab('term_new', 'run_job')
        self.assertEqual(self.sweep({})[1], [f'term_old{number}' for number in range(10, 2, -1)])

    def test_another_job_an_old_receipt_or_a_broken_one_is_left_out(self):
        self.receipt('term_other', objective='issue-6')         # The same folder, but an earlier job.
        self.receipt('term_elsewhere', task='issue-8')          # The same job name, but another folder.
        self.receipt('term_legacy', objective=None)
        broken = self.receipt('term_broken')
        broken.write_text('{', encoding='utf-8')
        self.receipt('term_old')
        self.receipt('term_new')
        self.open_tab('term_new', 'run_job')
        self.assertEqual(self.sweep({})[1], ['term_old'])

        # The running coordinator's own receipt names no job, so none of the others is proved to be its former one.
        self.receipt('term_new', objective=None)
        self.assertEqual(self.sweep({})[1], [])

    def test_a_terminal_that_is_still_open_is_no_former_one(self):
        self.receipt('term_beside')
        self.receipt('term_old')
        self.receipt('term_new')
        self.open_tab('term_beside')
        self.open_tab('term_new', 'run_job')
        self.assertEqual(self.sweep({})[1], ['term_old'])

    def test_without_a_running_coordinator_or_a_complete_list_nothing_is_read(self):
        self.receipt('term_old')
        self.receipt('term_new')
        self.assertEqual(self.sweep({'term_old': [_msg('m1')]}), ([], []))      # No tab is open.
        self.open_tab('term_new', 'run_job')
        self.assertEqual(self.sweep({})[1], ['term_old'])
        self.assertEqual(self.sweep({}, quiet=['run_job']), ([], []))
        self.terminals[0]['connected'] = False
        self.assertEqual(self.sweep({})[1], [])
        self.terminals[0]['connected'] = True
        for failure in ({'return_value': None}, {'side_effect': OSError('Orca does not answer')}):
            with self.subTest(failure), patch.object(mon.Monitor, '_watch_pane_inventory', **failure):
                self.assertEqual(self.sweep({}), ([], []))

    def test_orca_is_not_asked_before_a_folder_holds_two_receipts(self):
        self.receipt('term_new')
        self.receipt('term_elsewhere', task='issue-8')
        self.open_tab('term_new', 'run_job')
        with patch.object(mon.Monitor, '_watch_pane_inventory', side_effect=AssertionError('no need to ask Orca')):
            self.assertEqual(self.sweep({}), ([], []))

    def test_no_link_is_followed_and_a_receipt_that_vanishes_costs_no_other(self):
        self.receipt('term_old')
        vanishing = self.receipt('term_vanishing')
        new = self.receipt('term_new')
        self.open_tab('term_new', 'run_job')
        real = roles.read_status_entry

        def read(directory, name):
            record = real(directory, name)
            if name == vanishing.name:
                vanishing.unlink()
            return record

        with patch.object(roles, 'read_status_entry', side_effect=read):
            self.assertEqual(self.sweep({})[1], ['term_old'])
        self.assertFalse(vanishing.exists())

        linked = self.receipt('term_linked')
        linked.rename(self.tmp / 'elsewhere')
        linked.symlink_to(self.tmp / 'elsewhere')
        self.assertEqual(self.sweep({})[1], ['term_old'])
        new.parent.rename(self.tmp / 'moved')
        new.parent.symlink_to(self.tmp / 'moved')
        self.receipt('term_a', task='issue-9')
        self.receipt('term_b', task='issue-9')                  # So Orca is asked at all.
        self.assertEqual(self.sweep({})[1], [])

    def test_the_mailboxes_of_standing_seats_come_first(self):
        self.receipt('term_old')
        self.receipt('term_new')
        self.open_tab('term_new', 'run_job')
        lead = {'role': 'lead', 'project': 'os', 'state': 'running', 'run': 'run_lead', 'terminal': 'term_lead',
                'runtime_history': [{'prior': {'run': 'run_lead-old', 'terminal': 'term_lead-old'}}]}
        self.assertEqual(self.sweep({}, standing=[lead])[1], ['run:run_lead-old', 'term_lead-old', 'term_old'])


if __name__ == '__main__':
    unittest.main()
