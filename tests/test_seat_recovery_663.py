"""Regression tests for #663: automatic seat recovery, Analyst provider_session/--resume,
duplicate/reserved-worktree tab cleanup, unified BACK/FRESH/HELD report, and dropped-objective ask settlement.
"""
from __future__ import annotations

import support  # noqa: F401
import errno
import json
import os
import pathlib
import re
import sys
import tempfile
import types
import time
import unittest
from unittest.mock import Mock, patch

import ce_pod_reads as pod_reads  # noqa: E402
from test_seat_report import CoordinatorRegistry, OrcaRuns  # noqa: E402


BOOT_1165 = '12345678-1234-4234-8234-123456789abc'
RUNTIME_1165 = '1f720fbd-de0e-4cb9-af55-7d49155b31c3'
DIRECTOR_HANDLE_1165 = 'term_dir-new'
PANE_READ_1165 = ['terminal', 'show', '--terminal', DIRECTOR_HANDLE_1165, '--environment', 'local', '--json']
RUN_READ_1165 = ['orchestration', 'run-show', '--id', 'run_dir', '--environment', 'local', '--full', '--json']
CURRENT_READ_1165 = ['orchestration', 'run-current', '--from', DIRECTOR_HANDLE_1165, '--environment', 'local',
                     '--full', '--json']


def director_record_1165(**changes):
    """A settled, running Director record as the launcher writes it."""
    import ce_roles_thin as rt

    route, session = rt.default_route('director'), '11111111-2222-4333-8444-555555555555'
    return dict(rt.placement('director'), schema=rt.SCHEMA, state='running', host='local', boot_id=BOOT_1165,
                requested_route=route, effective_route=route, terminal=DIRECTOR_HANDLE_1165, incarnation='inc-new',
                pane_key='tab-new:leaf-new', run='run_dir', run_generation=1, orca_runtime=RUNTIME_1165,
                provider_session=session, requested_provider_session=session, status_nonce='a' * 32,
                pending=None, **changes)


def director_process_1165(record):
    """What the process census reads for that Director while its provider is live."""
    import ce_roles_thin as rt

    return {'process': {'pid': 912, 'start_ticks': '12'}, 'handle': record['terminal'],
            'pane_key': 'tab-new:leaf-new', 'argv': rt.provider_argv(record), 'scope': ['none']}


def no_coordinators_1166(argv):
    """What Orca and Pod answer a coordinator recovery while no objective is open, or None for any other command."""
    scope = {'totalCount': 0, 'truncated': False, 'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}
    answer = {'worktree list': dict(scope, worktrees=[]),
              'orchestration worker-list': {'workers': [], 'scope': {'source': 'all'}, 'page': {
                  'limit': 100, 'total': 0, 'hasMore': False, 'nextCursor': None}}}.get(' '.join(argv[1:3]))
    if answer is not None:
        return 0, json.dumps({'id': 'req-1', 'ok': True, '_meta': {'runtimeId': RUNTIME_1165}, 'result': answer}).encode(), b''
    if argv[-3:] == ['status', '--all', '--json']:
        return 0, json.dumps({'schema': pod_reads.SCHEMA, 'objectives': []}).encode(), b''
    return None


def director_replies_1165(record, *, pane=None, run=None, current=None):
    """Orca's replies for that Director in their native shapes, keyed by exact argv; `current=False` is no Run."""
    bound = {'id': 'run_dir', 'objective': 'Director', 'coordinator_handle': DIRECTOR_HANDLE_1165,
             'consumer_generation': 1, 'legacy': 0}
    reply = lambda **result: {'id': 'req-1', 'ok': True, '_meta': {'runtimeId': RUNTIME_1165}, 'result': result}
    return {
        tuple(PANE_READ_1165): reply(terminal=dict({
            'handle': DIRECTOR_HANDLE_1165, 'ptyId': 'pty-new', 'incarnationId': 'inc-new', 'connected': True,
            'orphaned': False, 'executionHostId': 'local', 'worktreePath': record['worktree'],
            'tabId': 'tab-new', 'leafId': 'leaf-new', 'agentIdentity': 'claude', 'title': 'Director'}, **(pane or {}))),
        tuple(RUN_READ_1165): reply(run=dict(bound, **(run or {}))),
        tuple(CURRENT_READ_1165): reply(run=None if current is False else dict(bound, **(current or {}))),
    }


def one_route_1304(rt, record=None, *, before=None, **held):
    """The pass's one recovery route: it brings `record` back in term_dir-new, or holds the Director with `held`."""
    item = {'role': 'director', 'project': 'os', 'status': 'back', 'code': 'reconciled_rebound',
            'fenced': True, 'associated': True, 'handle': 'term_dir-new'}

    def recover(*_args, **_options):
        if before:
            before()
        return {'items': [dict(role='director', project='os', status='held', **held) if held else item]}

    return patch.multiple(rt, recover_standing_roles=recover), patch.object(
        rt.RoleRecords, 'get', side_effect=lambda *_a, **_k: dict(record or {}, terminal='term_dir-new', run='run_dir'))


class ManifestReconcileAndUnifiedReportTests(unittest.TestCase):
    """#663 Items 1 & 4 + a1.2/a1.3/a1.4/a1.6: real manifest writers, real resume-all contract, bounded report."""

    def test_reconcile_manifest_entries_matches_exact_old_handle_for_rebound_director_and_skips_historical(self):
        import ce_admin_store as st
        import ce_orca_resume as resume

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / 'orca-resume'
            root.mkdir(mode=0o700)
            # Capture a real manifest via capture() + ready='rt-after' (non-lead entries carry only handle).
            intent = {
                'id': 'win-000000000002',
                'live_handles': ['term_dir-old', 'term_an-old'],
                'old_runtime': 'rt-old',
            }
            older_intent = {
                'id': 'win-000000000001',
                'live_handles': ['term_dir-ancient'],
                'old_runtime': 'rt-older',
            }
            with patch.object(resume, '_directory', side_effect=lambda p, **kw: os.open(p, os.O_RDONLY | os.O_DIRECTORY)), \
                 patch.object(resume, '_OWNER_UID', os.getuid()):
                resume.capture({'id': 'win-000000000001'}, older_intent, root=root)
                m1 = resume.load('win-000000000001', root=root)
                # Give historical manifest a typed director entry with matching role/worktree but DIFFERENT handle (a2.8)
                m1['entries'][0].update(
                    kind='director', project='os',
                    worktree='/home/j3w1/worktrees/os/director',
                )
                m1['seal'] = st.digest([resume._entry_binding(e) for e in m1['entries']])
                m1['ready'] = 'rt-old'
                resume.save(m1, root=root)

                resume.capture({'id': 'win-000000000002'}, intent, root=root)
                m2 = resume.load('win-000000000002', root=root)
                m2['ready'] = 'rt-after'
                resume.save(m2, root=root)

                summary = {
                    'roles': {'items': [
                        {'role': 'director', 'project': 'os', 'label': 'Director',
                         'worktree': '/home/j3w1/worktrees/os/director',
                         'status': 'back', 'fenced': True, 'associated': True, 'code': 'reconciled_rebound',
                         'handle': 'term_dir-new', 'old_handle': 'term_dir-old'},
                    ]},
                    'analysts': {'items': [
                        {'workspace_instance_id': 'inst-1', 'label': 'analyst os/sample-plan',
                         'status': 'held', 'code': 'no_restored_tab', 'message': 'No live pane.',
                         'old_handle': 'term_an-old'},
                    ]},
                    'coordinators': {'items': []},
                }
                # No manifest_id filter: proves broad role/worktree fallback does NOT certify m1 (a2.8).
                res = resume.reconcile_manifest_entries(summary, root=root)
                self.assertTrue(res['ok'], res)
                self.assertEqual(res['updated'], 2)
                after2 = resume.load('win-000000000002', root=root)
                after1 = resume.load('win-000000000001', root=root)

            by_h2 = {e['handle']: e for e in after2['entries']}
            self.assertEqual(by_h2['term_dir-old']['state'], 'verified')
            self.assertEqual(by_h2['term_dir-old']['recovered_handle'], 'term_dir-new')
            # Manual hold disposition preserved; diagnostic stored in hold_reason and detail (a10.3/a11.6)
            self.assertEqual(by_h2['term_an-old']['state'], 'held')
            self.assertEqual(by_h2['term_an-old']['reason'], 'manual_resume')
            self.assertEqual(by_h2['term_an-old']['hold_reason'], 'no_restored_tab')
            self.assertEqual(by_h2['term_an-old']['detail'], 'No live pane.')
            self.assertFalse(resume.owed(after2))
            # Historical manifest untouched.
            self.assertEqual(after1['entries'][0]['reason'], 'manual_resume')

    def test_format_seat_recovery_report_includes_back_fresh_held_cleanup_errors_and_bounds_length(self):
        import ce_orca_maintenance as om

        # 1) BACK + FRESH + HELD
        summary = {
            'ok': False,
            'roles': {'items': [
                {'label': 'Director', 'status': 'back', 'fenced': True, 'associated': True,
                 'code': 'fenced_session_resumed', 'handle': 'term_d1'},
                {'label': 'theme lead', 'status': 'held', 'code': 'run_generation_changed',
                 'message': 'Run generation moved ahead.', 'fallback': 'sudo omctl tasks roles lead theme reconcile apply --json'},
            ]},
            'analysts': {'items': []},
            'coordinators': {'items': [
                {'label': 'coordinator os/issue-663', 'status': 'fresh',
                 'code': 'resumed_via_pod_resume', 'handle': 'term_c1'},
            ]},
        }
        text = om.format_seat_recovery_report(summary)
        self.assertIn('1 BACK, 1 FRESH, 1 HELD', text)
        self.assertIn('- BACK Director', text)
        self.assertIn('- FRESH coordinator os/issue-663', text)
        self.assertIn('- HELD theme lead (run_generation_changed)', text)

        # 2) Coordinator errors alone produce non-empty report with exact details (a1.6/a2.8)
        cleanup_err = {
            'ok': False,
            'roles': {'items': []}, 'analysts': {'items': []},
            'coordinators': {'ok': False, 'items': [], 'errors': ['coordinators: lead_not_running']},
            'manifest_reconcile': {'ok': False, 'updated': 0, 'error': 'OSError'},
        }
        err_text = om.format_seat_recovery_report(cleanup_err)
        self.assertIn('manifest_reconcile', err_text)
        self.assertIn('lead_not_running', err_text)

        # 3) 25 held rows stay bounded under the 2400-char ce_owner_requests limit (a1.6)
        many_held = {
            'ok': False,
            'roles': {'items': [
                {'label': f'lead project-{i:02d}', 'status': 'held', 'code': 'rebind_session_mismatch',
                 'message': 'Session mismatch after restart; inspect pane before recovery.',
                 'fallback': f'sudo omctl tasks roles lead project-{i:02d} reconcile apply --json'}
                for i in range(25)
            ]},
            'analysts': {'items': []}, 'coordinators': {'items': []},
        }
        bounded = om.format_seat_recovery_report(many_held)
        self.assertLessEqual(len(bounded), 2400)
        self.assertIn('more; run sudo omctl tasks roles report --json', bounded)

    def test_resume_boot_owed_analyst_only_persists_once_and_builds_full_fallback_without_collapsing_conflicts(self):
        import ce_admin_store as st
        import ce_coordinator_launch as cl
        import ce_core as c
        import ce_orca_maintenance as om
        import ce_orca_resume as resume
        import ce_roles_thin as rt

        with tempfile.TemporaryDirectory() as tmp:
            store = st.Store(pathlib.Path(tmp) / 'admin')
            store.root.mkdir(parents=True, mode=0o700)
            state_box = {'mode': 'normal', 'epoch': 1}
            store.foreign = lambda: False
            store.state = lambda: dict(state_box)
            store.update_state = lambda fn: fn(state_box)

            unique_rec = {
                'workspace_instance_id': 'inst-unique',
                'studied_repo': 'os',
                'task_slug': 'sample-plan',
                'dispatcher_role': 'lead',
                'analyst_scope': 'cross-repo',
                'route': {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'xhigh'},
                'provider_session': '12345678-1234-4123-8123-123456789abc',
                'terminal': {'handle': 'term_an-unique'},
            }
            # Even if initial scan sees 1 record for inst-race, relink conflict must stay unbound (a3.5)
            race_rec = dict(unique_rec, workspace_instance_id='inst-race', terminal={'handle': 'term_an-r1'})
            relink_out = {
                'ok': False,
                'items': [
                    {'workspace_instance_id': 'inst-unique', 'label': 'analyst os/sample-plan',
                     'status': 'held', 'code': 'boot_id_mismatch', 'message': 'Prior boot.'},
                    {'workspace_instance_id': 'inst-race', 'label': 'analyst inst-race',
                     'status': 'held', 'code': 'conflicting_analyst_records', 'message': 'Multiple records.'},
                ],
                'errors': [],
            }
            adapter = Mock()
            adapter.call = None
            captured_summaries = []
            notice_mock = Mock(return_value={'state': 'sent'})
            # 1a) Default native=None readiness check on Analyst-only boot raises NoReadiness -> deferred without notice (a4.5)
            import ce_orca as orca_mod
            with patch.object(st, 'boot_id', return_value='boot-now'), \
                 patch.object(rt.RoleRecords, 'rows', return_value=[]), \
                 patch.object(resume, '_check_stage_d_fence'), \
                 patch.object(resume, '_manifests', return_value=[]), \
                 patch.object(orca_mod, 'latest_ready', side_effect=orca_mod.NoReadiness('not ready')), \
                 patch.object(cl, 'scan_folder_analyst_records',
                              return_value={'ok': True, 'records': [unique_rec], 'errors': []}), \
                 patch.object(om, '_seat_recovery_notice', notice_mock):
                def_ready = resume.resume_boot_owed(
                    store, native=None, manifest_root=store.root / 'orca-resume',
                    use_management_lock=False,
                )
            self.assertEqual(def_ready['status'], 'deferred')
            self.assertNotIn('boot_resume', state_box)
            self.assertEqual(notice_mock.call_count, 0)

            # 1b) Independent incomplete-inventory deferral: cleanup-only AND analyst-only (a4.2/a4.5)
            #     Verify BOTH confirmed cleanup closes AND confirmed Analyst relinks are reconciled into
            #     the ready manifest BEFORE deferral (a5.1/a6.2), and ENOSPC write failures are preserved (a6.1).
            m_root = store.root / 'orca-resume'
            m_root.mkdir(mode=0o700)
            with patch.object(resume, '_directory', side_effect=lambda p, **kw: os.open(p, os.O_RDONLY | os.O_DIRECTORY)), \
                 patch.object(resume, '_OWNER_UID', os.getuid()):
                resume.capture({'id': 'win-000000000009'},
                               {'id': 'win-000000000009',
                                'live_handles': ['term_dead-deferred', 'term_an-unique'],
                                'old_runtime': 'rt-old'},
                               root=m_root)
                m_def = resume.load('win-000000000009', root=m_root)
                m_def['ready'] = 'rt-after'
                resume.save(m_def, root=m_root)

                analysts_back = {'ok': False, 'items': [
                    {'workspace_instance_id': 'inst-unique', 'label': 'analyst os/sample-plan',
                     'status': 'back', 'code': 'relinked', 'handle': 'term_an-relinked'},
                ], 'errors': [{'code': 'terminal_list_incomplete'}]}
                for analyst_ret in (
                    analysts_back,
                    {'ok': False, 'items': [], 'errors': [{'code': 'terminal_list_incomplete'}]},
                ):
                    with patch.object(st, 'boot_id', return_value='boot-now'), \
                         patch.object(rt.RoleRecords, 'rows', return_value=[]), \
                         patch.object(resume, '_check_stage_d_fence'), \
                         patch.object(cl, 'scan_folder_analyst_records',
                                      return_value={'ok': True, 'records': [unique_rec], 'errors': []}), \
                         patch.object(cl, 'relink_restored_analysts', return_value=analyst_ret), \
                         patch.object(om, '_seat_recovery_notice', notice_mock):
                        deferred = resume.resume_boot_owed(
                            store, native=adapter, manifest_root=m_root,
                            use_management_lock=False,
                        )
                    self.assertEqual(deferred['status'], 'deferred')
                    self.assertIs(state_box['boot_resume']['completed'], False)
                    self.assertEqual(notice_mock.call_count, 0)
                    self.assertTrue(deferred['manifest_reconcile']['ok'])
                    if analyst_ret.get('items'):
                        self.assertEqual(deferred['analysts']['items'][0]['handle'], 'term_an-relinked')
                    self.assertIs(deferred['analysts']['ok'], False)
                    self.assertEqual(deferred['analysts']['errors'][0]['code'], 'terminal_list_incomplete')
                m_after_def = resume.load('win-000000000009', root=m_root)

                # Deferred manifest write error (e.g. ENOSPC) is preserved alongside confirmed results (a6.1)
                with patch.object(st, 'boot_id', return_value='boot-now'), \
                     patch.object(rt.RoleRecords, 'rows', return_value=[]), \
                     patch.object(resume, '_check_stage_d_fence'), \
                     patch.object(resume, 'reconcile_manifest_entries', side_effect=OSError(errno.ENOSPC, 'No space left')), \
                     patch.object(cl, 'scan_folder_analyst_records',
                                  return_value={'ok': True, 'records': [unique_rec], 'errors': []}), \
                     patch.object(cl, 'relink_restored_analysts',
                                  return_value=analysts_back), \
                     patch.object(om, '_seat_recovery_notice', notice_mock):
                    def_err = resume.resume_boot_owed(
                        store, native=adapter, manifest_root=m_root,
                        use_management_lock=False,
                    )
            by_h_def = {e['handle']: e for e in m_after_def['entries']}
            self.assertEqual(by_h_def['term_dead-deferred']['state'], 'held')  # Recovery closes no tab that is no seat's own.
            self.assertEqual(by_h_def['term_an-unique']['state'], 'verified')
            self.assertEqual(by_h_def['term_an-unique']['recovered_handle'], 'term_an-relinked')
            self.assertEqual(def_err['status'], 'deferred')
            self.assertEqual(def_err['manifest_reconcile'], {'ok': False, 'updated': 0, 'error': 'OSError'})
            self.assertIs(def_err['analysts']['ok'], False)
            self.assertEqual(def_err['analysts']['errors'][0]['code'], 'terminal_list_incomplete')
            self.assertEqual(notice_mock.call_count, 0)
            self.assertIs(state_box['boot_resume']['completed'], False)

            # 1c) Explicit retry=True with transient incomplete list keeps manual readback (a5.3)
            #     and does NOT persist completed (a4.3)
            with patch.object(st, 'boot_id', return_value='boot-now'), \
                 patch.object(rt.RoleRecords, 'rows', return_value=[]), \
                 patch.object(resume, '_check_stage_d_fence'), \
                 patch.object(resume, '_manifests', return_value=[]), \
                 patch.object(cl, 'scan_folder_analyst_records',
                              return_value={'ok': True, 'records': [unique_rec], 'errors': []}), \
                 patch.object(cl, 'relink_restored_analysts',
                              return_value={'ok': False, 'items': [], 'errors': [{'code': 'terminal_list_incomplete'}]}), \
                 patch.object(om, '_seat_recovery_notice', notice_mock):
                retried = resume.resume_boot_owed(
                    store, native=adapter, retry=True, manifest_root=store.root / 'orca-resume',
                    use_management_lock=False,
                )
            self.assertIs(state_box['boot_resume']['completed'], False)
            self.assertIn('terminal_list_incomplete', retried.get('report', ''))
            self.assertEqual(notice_mock.call_count, 0)

            # 1d) Analyst-only deferred attempt followed by complete Analyst-only inventory in the SAME boot
            #     completes, and the next call returns already_ran (a5.4). The pass sends no message itself.
            with patch.object(st, 'boot_id', return_value='boot-now'), \
                 patch.object(rt.RoleRecords, 'rows', return_value=[]), \
                 patch.object(resume, '_check_stage_d_fence'), \
                 patch.object(resume, '_manifests', return_value=[]), \
                 patch.object(resume, 'reconcile_manifest_entries', return_value={'ok': True, 'updated': 0}), \
                 patch.object(cl, 'scan_folder_analyst_records',
                              return_value={'ok': True, 'records': [unique_rec], 'errors': []}), \
                 patch.object(cl, 'relink_restored_analysts', return_value={'ok': True, 'items': [
                     {'workspace_instance_id': 'inst-unique', 'label': 'analyst os/sample-plan',
                      'status': 'back', 'code': 'relinked', 'handle': 'term_an-new'},
                 ], 'errors': []}), \
                 patch.object(om, '_seat_recovery_notice', notice_mock):
                an_done = resume.resume_boot_owed(
                    store, native=adapter, manifest_root=store.root / 'orca-resume',
                    use_management_lock=False,
                )
                self.assertEqual(an_done['status'], 'completed')
                an_repeat = resume.resume_boot_owed(
                    store, native=adapter, manifest_root=store.root / 'orca-resume',
                    use_management_lock=False,
                )
            self.assertEqual(an_repeat['status'], 'already_ran')
            self.assertEqual(notice_mock.call_count, 0)
            state_box.pop('boot_resume', None)
            notice_mock.reset_mock()

            # 2) Legacy Director (project=None) BACK + HELD lookup + notice delivered once on real completion (a4.2/a4.6)
            legacy_dir = {'role': 'director', 'project': None, 'state': 'running',
                          'boot_id': 'boot-old', 'terminal': 'term_dir-legacy'}
            # First test HELD/owed lookup for legacy Director (a4.6)
            held_route, held_record = one_route_1304(rt, code='rebind_pane_unverified', message='absent')
            owed_summaries = []
            with patch.object(st, 'boot_id', return_value='boot-now'), \
                 patch.object(rt.RoleRecords, 'rows', return_value=[legacy_dir]), \
                 held_route, held_record, \
                 patch.object(resume, '_check_stage_d_fence'), \
                 patch.object(resume, '_manifests', return_value=[]), \
                 patch.object(resume, 'reconcile_manifest_entries',
                              side_effect=lambda s, **kw: (owed_summaries.append(s), {'ok': True, 'updated': 0})[1]), \
                 patch.object(cl, 'scan_folder_analyst_records', return_value={'ok': True, 'records': [], 'errors': []}), \
                 patch.object(cl, 'relink_restored_analysts', return_value={'ok': True, 'items': [], 'errors': []}), \
                 patch.object(om, '_seat_recovery_notice', notice_mock):
                owed_run = resume.resume_boot_owed(
                    store, native=adapter, retry=True, manifest_root=store.root / 'orca-resume',
                    use_management_lock=False,
                )
            self.assertEqual(owed_run['status'], 'completed')
            self.assertEqual(owed_summaries[0]['roles']['items'][0]['status'], 'held')
            self.assertEqual(owed_summaries[0]['roles']['items'][0]['old_handle'], 'term_dir-legacy')
            state_box.pop('boot_resume', None)
            notice_mock.reset_mock()

            back_route, back_record = one_route_1304(rt)
            # Now test BACK lookup + Analyst fallback + notice delivered + second call returns already_ran
            with patch.object(st, 'boot_id', return_value='boot-now'), \
                 patch.object(rt.RoleRecords, 'rows', return_value=[legacy_dir]), \
                 back_route, back_record, \
                 patch.object(resume, '_check_stage_d_fence'), \
                 patch.object(resume, '_manifests', return_value=[]), \
                 patch.object(resume, 'reconcile_manifest_entries',
                              side_effect=lambda s, **kw: (captured_summaries.append(s), {'ok': True, 'updated': 0})[1]), \
                 patch.object(cl, 'scan_folder_analyst_records',
                              return_value={'ok': True, 'records': [unique_rec, race_rec], 'errors': []}), \
                 patch.object(cl, 'relink_restored_analysts', return_value=relink_out), \
                 patch.object(om, '_seat_recovery_notice', notice_mock):
                first = resume.resume_boot_owed(
                    store, native=adapter, manifest_root=store.root / 'orca-resume',
                    use_management_lock=False,
                )
            # Even when manifests/roles/analysts are now empty, second same-boot call returns already_ran (NOT noop; a3.3)
            with patch.object(st, 'boot_id', return_value='boot-now'), \
                 patch.object(rt.RoleRecords, 'rows', return_value=[]), \
                 patch.object(resume, '_check_stage_d_fence'), \
                 patch.object(resume, '_manifests', return_value=[]), \
                 patch.object(cl, 'scan_folder_analyst_records', return_value={'ok': True, 'records': [], 'errors': []}):
                second = resume.resume_boot_owed(
                    store, native=adapter, manifest_root=store.root / 'orca-resume',
                    use_management_lock=False,
                )
        self.assertEqual(first['status'], 'completed')
        self.assertEqual(second['status'], 'already_ran')
        self.assertEqual(notice_mock.call_count, 0)
        # Legacy Director (project=None) carried old_handle into manifest reconciliation (a3.4)
        self.assertEqual(captured_summaries[0]['roles']['items'][0]['old_handle'], 'term_dir-legacy')
        by_inst = {i['workspace_instance_id']: i for i in first['analysts']['items']}
        # Unique lead-dispatched Analyst gets exact installed command vector (a3.7)
        expected_fb = (
            f"{c.INSTALLED}/bin/ce-coordinator-launch start --role analyst "
            f"--repo os --task sample-plan --dispatcher lead --analyst-scope cross-repo "
            f"--resume claude claude-opus-5-5 xhigh"
        )
        self.assertEqual(by_inst['inst-unique'].get('fallback'), expected_fb)
        # Conflicting Analyst stays unbound even when earlier scan saw 1 record (a3.5)
        self.assertNotIn('old_handle', by_inst['inst-race'])
        self.assertNotIn('fallback', by_inst['inst-race'])

    def test_a10_stopped_administration_and_adopted_role_deferral(self):
        import ce_admin_store as st
        import ce_coordinator_launch as cl
        import ce_orca_maintenance as om
        import ce_orca_resume as resume
        import ce_orca_status_prune as saved_profile
        import ce_roles_thin as rt

        with tempfile.TemporaryDirectory() as tmp:
            store = st.Store(pathlib.Path(tmp) / 'admin')
            store.root.mkdir(parents=True, mode=0o700)
            state_box = {'mode': 'normal', 'epoch': 1}
            store.foreign = lambda: False
            store.state = lambda: dict(state_box)
            store.update_state = lambda fn: fn(state_box)

            # Administration stops during the first list of the Director's recovery -> fenced, nothing closed, nothing started (a10.2)
            dead = {'handle': 'term_dead-fence', 'connected': False, 'orphaned': False, 'tabId': 't-df',
                    'executionHostId': 'local', 'worktreePath': '/home/j3w1/worktrees/os/director', 'incarnationId': None,
                    'title': 'Director'}
            prior_dir = {'role': 'director', 'project': 'os', 'branch': rt.DIRECTOR_BRANCH, 'state': 'running',
                         'boot_id': 'boot-old', 'terminal': 'term_dir-old', 'incarnation': 'inc-old'}
            close_calls = []

            def fake_orca_stop(*words, write=False, **kw):
                if words[:2] == ('terminal', 'list'):
                    state_box['mode'] = 'stopped'
                    return {'ok': True, '_meta': {'runtimeId': 'rt-1'},
                            'result': {'terminals': [dead], 'truncated': False, 'totalCount': 1,
                                       'hostScope': {'hostIds': ['local'], 'omittedHostIds': []}}}
                if words[:2] == ('terminal', 'show'):
                    found = dead
                    return {'ok': True, '_meta': {'runtimeId': 'rt-1'}, 'result': {'terminal': found}}
                if words[:2] == ('terminal', 'close'):
                    close_calls.append(words)
                    return {'ok': True, '_meta': {'runtimeId': 'rt-1'}, 'result': {'closed': True}}
                raise AssertionError(f'unexpected {words}')

            import types
            adapter = types.SimpleNamespace(orca=Mock(side_effect=fake_orca_stop), call=None)
            nobody = patch.object(cl, 'recover_restored_coordinators', return_value={
                'ok': True, 'state': 'ran', 'items': [], 'errors': []})
            with patch.object(st, 'boot_id', return_value='boot-now'), \
                 patch.object(rt.RoleRecords, 'rows', return_value=[prior_dir]), \
                 patch.object(rt.RoleRecords, 'inspect_rows', return_value={'ok': True, 'rows': [prior_dir], 'errors': []}), \
                 patch.object(saved_profile, 'owner_saved_panes', return_value={'conversations': {}}), \
                 patch.object(rt, '_launch_role') as start, \
                 patch.object(resume, '_check_stage_d_fence'), \
                 patch.object(resume, '_manifests', return_value=[]):
                fenced = resume.resume_boot_owed(
                    store, native=adapter, retry=True, manifest_root=store.root / 'orca-resume',
                    use_management_lock=False,
                )
            self.assertEqual(fenced['status'], 'fenced')
            self.assertEqual(fenced['reason'], 'administration_stopped')
            self.assertEqual(close_calls, [])
            start.assert_not_called()
            state_box['mode'] = 'normal'

            # Adopted Director + incomplete Analyst inventory still defers without persisting completed (a10.5)
            state_box.pop('boot_resume', None)
            notice_spy = Mock(return_value={'state': 'sent'})
            route, record = one_route_1304(rt)
            with patch.object(st, 'boot_id', return_value='boot-now'), \
                 patch.object(rt.RoleRecords, 'rows', return_value=[prior_dir]), \
                 route, record, nobody, \
                 patch.object(resume, '_check_stage_d_fence'), \
                 patch.object(resume, '_manifests', return_value=[]), \
                 patch.object(resume, 'reconcile_manifest_entries', return_value={'ok': True, 'updated': 0}), \
                 patch.object(cl, 'scan_folder_analyst_records', return_value={'ok': True, 'records': [], 'errors': []}), \
                 patch.object(cl, 'relink_restored_analysts',
                              return_value={'ok': False, 'items': [], 'errors': [{'code': 'terminal_list_incomplete'}]}), \
                 patch.object(om, '_seat_recovery_notice', notice_spy):
                def_adopted = resume.resume_boot_owed(
                    store, native=adapter, manifest_root=store.root / 'orca-resume',
                    use_management_lock=False,
                )
            self.assertEqual(def_adopted['status'], 'deferred')
            self.assertEqual(len(def_adopted['resumed']), 1)
            self.assertIs(state_box.get('boot_resume', {}).get('pending_full_recovery'), True)
            self.assertIs(state_box.get('boot_resume', {}).get('completed'), False)
            self.assertEqual(notice_spy.call_count, 0)

    def test_a11_role_only_retry_and_cli_deferred(self):
        import types
        import ce_admin_store as st
        import ce_coordinator_launch as cl
        import ce_orca
        import ce_orca_maintenance as om
        import ce_orca_resume as resume
        import ce_roles_thin as rt

        with tempfile.TemporaryDirectory() as tmp:
            store = st.Store(pathlib.Path(tmp) / 'admin')
            store.root.mkdir(parents=True, mode=0o700)
            state_box = {'mode': 'normal', 'epoch': 1}
            store.foreign = lambda: False
            store.state = lambda: dict(state_box)
            store.update_state = lambda fn: fn(state_box)

            # 4) Role-only adoption (updates boot_id to current_boot) + incomplete Analyst inventory -> deferred with role_items reconciled,
            #    then next automatic pass retries (NOT noop!) and completes (a11.4/a11.6)
            for sole_analyst in ({'ok': False, 'items': [], 'errors': [{'code': 'terminal_list_incomplete'}]},):
                state_box.clear()
                state_box.update(mode='normal', epoch=1)
                role_rows = [{'role': 'director', 'project': 'os', 'state': 'running',
                              'boot_id': 'boot-old', 'terminal': 'term_dir-old'}]

                route, record = one_route_1304(
                    rt, before=lambda: role_rows[0].update(boot_id=BOOT_1165, terminal='term_dir-new'))

                from ce_admin_fam_pod import Native as PodNative
                reconciled_payloads = []
                notice_m = Mock(return_value={'state': 'sent'})
                seen_orca_argvs = []
                ad_role = PodNative('os')
                director = director_record_1165()
                director_replies = director_replies_1165(director)
                registry = CoordinatorRegistry(tempfile.mkdtemp(dir=tmp))
                registry.register('run_dir', 'term_dir-new')

                def _stub_call_4a(argv, **kw):
                    if tuple(argv[1:]) in director_replies:
                        seen_orca_argvs.append(list(argv[1:]))
                        return (0, json.dumps(director_replies[tuple(argv[1:])]).encode('utf-8'), b'')
                    if 'resume-all' in argv:
                        return (0, json.dumps({'ok': True, 'repository': 'os', 'results': []}).encode('utf-8'), b'')
                    if answer := no_coordinators_1166(argv):
                        return answer
                    raise AssertionError(f'unexpected Native.call argv: {argv!r}')

                ad_role.call = _stub_call_4a
                with patch.object(st, 'boot_id', return_value=BOOT_1165), \
                     patch.object(rt.RoleRecords, 'rows', side_effect=lambda: [dict(r) for r in role_rows]), \
                     route, record, \
                     patch.object(resume, '_check_stage_d_fence'), \
                     patch.object(resume, '_manifests', return_value=[]), \
                     patch.object(resume, 'reconcile_manifest_entries',
                                  side_effect=lambda s, **kw: (reconciled_payloads.append(s), {'ok': True, 'updated': 1})[1]), \
                     patch.object(cl, 'scan_folder_analyst_records', return_value={'ok': True, 'records': [], 'errors': []}), \
                     patch.object(cl, 'relink_restored_analysts', return_value=sole_analyst), \
                     patch.object(om, '_seat_recovery_notice', notice_m):
                    first_pass = resume.resume_boot_owed(
                        store, native=ad_role, manifest_root=store.root / 'orca-resume',
                        use_management_lock=False,
                    )
                self.assertEqual(first_pass['status'], 'deferred')
                self.assertEqual(reconciled_payloads[0]['roles']['items'][0]['old_handle'], 'term_dir-old')
                self.assertEqual(notice_m.call_count, 0)

                # Next automatic pass sees pending_full_recovery=True (even though role boot_id is now boot-now) and completes!
                second_reconcile_payloads = []
                with patch.object(st, 'boot_id', return_value=BOOT_1165), \
                     one_route_1304(rt)[0], record, \
                     patch.object(rt.RoleRecords, 'rows', side_effect=lambda: [dict(r) for r in role_rows]), \
                     patch.object(resume, '_check_stage_d_fence'), \
                     patch.object(resume, '_manifests', return_value=[]), \
                     patch.object(resume, 'reconcile_manifest_entries',
                                  side_effect=lambda s, **kw: (second_reconcile_payloads.append(s), {'ok': True, 'updated': 0})[1]), \
                     patch.object(cl, 'scan_folder_analyst_records', return_value={'ok': True, 'records': [], 'errors': []}), \
                     patch.object(cl, 'relink_restored_analysts', return_value={'ok': True, 'items': [], 'errors': []}), \
                     patch.object(om, '_seat_recovery_notice', notice_m):
                    second_pass = resume.resume_boot_owed(
                        store, native=ad_role, manifest_root=store.root / 'orca-resume',
                        use_management_lock=False,
                    )
                self.assertEqual(second_pass['status'], 'completed')
                self.assertEqual(notice_m.call_count, 0)
                # The role was proved again in this pass: it is in the report, the saved result and the manifest.
                self.assertEqual([item['status'] for item in second_reconcile_payloads[0]['roles']['items']], ['back'])
                self.assertIn('BACK Director', second_pass.get('report', ''))
                self.assertEqual(len(state_box['boot_resume']['resumed']), 1)

            # 4b) Carried role receipt must NOT settle a later same-boot sealed manual hold or claim BACK when unverified (a13.1)
            state_box.clear()
            state_box.update(mode='normal', epoch=1)
            later_m_root = store.root / 'orca-resume-later-hold'
            later_m_root.mkdir(parents=True, mode=0o700, exist_ok=True)
            role_rows_later = [{'role': 'director', 'project': 'os', 'state': 'running',
                                'boot_id': 'boot-old', 'terminal': 'term_dir-old'}]

            route, record = one_route_1304(
                rt, before=lambda: role_rows_later[0].update(boot_id='boot-now', terminal='term_dir-new'))

            ad_later_p1 = types.SimpleNamespace(orca=Mock(), call=None)
            ad_later_p2 = types.SimpleNamespace(
                orca=Mock(return_value={'ok': False, 'error': 'not_found'}),
                call=None,
            )
            with patch.object(resume, '_directory', side_effect=lambda p, **kw: os.open(p, os.O_RDONLY | os.O_DIRECTORY)), \
                 patch.object(resume, '_OWNER_UID', os.getuid()), \
                 patch.object(st, 'boot_id', return_value='boot-now'), \
                 patch.object(rt.RoleRecords, 'rows', side_effect=lambda: [dict(r) for r in role_rows_later]), \
                 route, record, \
                 patch.object(resume, '_check_stage_d_fence'), \
                 patch.object(cl, 'scan_folder_analyst_records', return_value={'ok': True, 'records': [], 'errors': []}), \
                 patch.object(cl, 'relink_restored_analysts',
                              return_value={'ok': False, 'items': [], 'errors': [{'code': 'terminal_list_incomplete'}]}), \
                 patch.object(om, '_seat_recovery_notice', return_value={'state': 'sent'}):
                p1_later = resume.resume_boot_owed(
                    store, native=ad_later_p1, manifest_root=later_m_root,
                    use_management_lock=False,
                )
            self.assertEqual(p1_later['status'], 'deferred')
            # Same-boot Orca restart creates a later sealed ready manual hold for term_dir-new
            with patch.object(resume, '_directory', side_effect=lambda p, **kw: os.open(p, os.O_RDONLY | os.O_DIRECTORY)), \
                 patch.object(resume, '_OWNER_UID', os.getuid()):
                resume.capture(
                    {'id': 'win-000000000099'},
                    {'id': 'win-000000000099', 'live_handles': ['term_dir-new'], 'old_runtime': 'rt-mid'},
                    root=later_m_root,
                )
                m_later = resume.load('win-000000000099', root=later_m_root)
                m_later['ready'] = 'rt-after-restart'
                resume.save(m_later, root=later_m_root)

                with patch.object(st, 'boot_id', return_value='boot-now'), \
                     patch.object(rt.RoleRecords, 'rows', side_effect=lambda: [dict(r) for r in role_rows_later]), \
                     patch.object(resume, '_check_stage_d_fence'), \
                     patch.object(cl, 'scan_folder_analyst_records', return_value={'ok': True, 'records': [], 'errors': []}), \
                     patch.object(cl, 'relink_restored_analysts', return_value={'ok': True, 'items': [], 'errors': []}), \
                     patch.object(om, '_seat_recovery_notice', return_value={'state': 'sent'}):
                    p2_later = resume.resume_boot_owed(
                        store, native=ad_later_p2, manifest_root=later_m_root,
                        use_management_lock=False,
                    )
                self.assertEqual(p2_later['status'], 'waiting')     # Orca did not answer.
                saved_later = resume.load('win-000000000099', root=later_m_root)
                self.assertEqual(saved_later['entries'][0]['state'], 'held')
                self.assertEqual(saved_later['entries'][0]['reason'], 'manual_resume')
                self.assertNotIn('recovered_handle', saved_later['entries'][0])
                _, manual_holds_later = resume.settlement(root=later_m_root)
                self.assertEqual([label for label, _ in manual_holds_later], ['term_dir-new (manual_resume)'])
                self.assertNotIn('BACK Director', p2_later.get('report', ''))
                self.assertIn('HELD Director', p2_later.get('report', ''))
                self.assertEqual(state_box['boot_resume']['resumed'], [])
                self.assertEqual(state_box['boot_resume']['owed'][0]['old_handle'], 'term_dir-new')

            # 5) Explicit retry=True with Analyst-only incomplete inventory returns deferred, structured error,
            #    formatted report, and CLI output + exit 1 (a11.5/a12.5)
            state_box.clear()
            state_box.update(mode='normal', epoch=1)
            with patch.object(st, 'boot_id', return_value='boot-now'), \
                 patch.object(rt.RoleRecords, 'rows', return_value=[]), \
                 patch.object(resume, '_check_stage_d_fence'), \
                 patch.object(resume, '_manifests', return_value=[]), \
                 patch.object(cl, 'scan_folder_analyst_records', return_value={'ok': True, 'records': [], 'errors': []}), \
                 patch.object(cl, 'relink_restored_analysts',
                              return_value={'ok': False, 'items': [], 'errors': [{'code': 'terminal_list_incomplete'}]}), \
                 patch.object(om, '_seat_recovery_notice', return_value={'state': 'sent'}):
                retry_def = resume.resume_boot_owed(
                    store, native=ad_role, retry=True, manifest_root=store.root / 'orca-resume',
                    use_management_lock=False,
                )
            self.assertEqual(retry_def['status'], 'deferred')
            self.assertEqual(retry_def['analysts']['errors'][0]['code'], 'terminal_list_incomplete')
            self.assertIn('terminal_list_incomplete', retry_def.get('report', ''))
            import contextlib
            import io
            import ce_stage_d
            import ce_orca_window
            cli_buf = io.StringIO()
            with patch.object(ce_orca, 'require_host'), \
                 patch.object(ce_orca, 'management', contextlib.nullcontext), \
                 patch.object(ce_stage_d, 'assert_no_hold'), \
                 patch.object(ce_orca_window, 'ready_owed'), \
                 patch.object(ce_orca_window, '_service', return_value={'InvocationID': '1' * 32}), \
                 patch('ce_orca_restart.record_pass'), \
                 patch.object(resume, 'resume_boot_owed', return_value=retry_def), \
                 patch.object(resume, 'settlement', return_value=([], [])), \
                 patch('sys.stdout', cli_buf):
                rc_cli = ce_orca.main(['resume-owed', 'apply'])
            self.assertEqual(rc_cli, 1)
            self.assertIn('terminal_list_incomplete', cli_buf.getvalue())

            # 6) Independent downstream effect-fence transitions: stop inside scan_folder_analyst_records for analyst,
            #    inside relink for manifest, and inside reconcile for notice (a11.6/a12.3)
            for stop_at in ('analyst', 'manifest', 'notice'):
                state_box.clear()
                state_box.update(mode='normal', epoch=1)
                calls_seen = []

                def _scan_fn(*a, **kw):
                    if stop_at == 'analyst':
                        state_box['mode'] = 'stopped'
                    return {'ok': True, 'records': [], 'errors': []}

                def _relink_fn(*a, **kw):
                    calls_seen.append('analyst')
                    if stop_at == 'manifest':
                        state_box['mode'] = 'stopped'
                    return {'ok': True, 'items': [], 'errors': []}

                def _reconcile_fn(*a, **kw):
                    calls_seen.append('manifest')
                    if stop_at == 'notice':
                        state_box['mode'] = 'stopped'
                    return {'ok': True, 'updated': 0}

                def _notice_fn(*a, **kw):
                    calls_seen.append('notice')
                    return {'state': 'sent'}

                with patch.object(st, 'boot_id', return_value='boot-now'), \
                     patch.object(rt.RoleRecords, 'rows', return_value=[]), \
                     patch.object(resume, '_check_stage_d_fence'), \
                     patch.object(resume, '_manifests', return_value=[]), \
                     patch.object(cl, 'scan_folder_analyst_records', side_effect=_scan_fn), \
                     patch.object(cl, 'relink_restored_analysts', side_effect=_relink_fn), \
                     patch.object(resume, 'reconcile_manifest_entries', side_effect=_reconcile_fn), \
                     patch.object(om, '_seat_recovery_notice', side_effect=_notice_fn):
                    res_f = resume.resume_boot_owed(
                        store, native=ad_role, retry=True, manifest_root=store.root / 'orca-resume',
                        use_management_lock=False,
                    )
                self.assertEqual(res_f['status'], 'fenced', stop_at)
                self.assertEqual(res_f['reason'], 'administration_stopped', stop_at)
                self.assertNotIn(stop_at, calls_seen, stop_at)


class AnalystProviderSessionAndResumeTests(unittest.TestCase):
    """#663 Item 2 + a1.5: Analyst records keep provider_session and --resume uses O_NOFOLLOW status lookup."""

    def test_analyst_launch_record_stores_provider_session(self):
        import ce_coordinator_launch as cl

        session = '12345678-1234-4123-8123-123456789abc'
        nonce = session.replace('-', '')
        fp = {
            'analysts_project_id': 'proj-1',
            'workspace_id': 'ws-1',
            'workspace_instance_id': 'inst-1',
            'workspace_selector': 'id:ws-1',
            'project': 'os',
            'task': 'seat-resume-design',
            'placement': ['inst-1', 'proj-1', 'ws-1'],
            'topic': 'seat-resume-design',
        }
        binding = {'handle': 'term_an1', 'incarnationId': 'inc1', 'worktreeId': 'ws-1',
                   'worktreePath': '/home/j3w1/.local/share/ce-dev-analysts', 'tabId': 't1', 'leafId': 'l1'}
        route = {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'high'}
        projection = {'status_task': 'seat-resume-design', 'status_nonce': nonce}
        rec = cl._analyst_launch_record(
            binding, {'pid': 1234, 'start_ticks': '999'}, route, projection, fp,
            dispatcher_role='director', analyst_scope='single-repo',
            run_binding=('run_abc123', 1), objective_id='obj-1', topic_title=None,
        )
        self.assertEqual(rec.get('provider_session'), session)
        self.assertEqual(cl._analyst_record_session(rec), session)

    def test_analyst_resume_session_allows_positive_fnf_and_refuses_dangling_symlink_eloop(self):
        import ce_coordinator_launch as cl
        import ce_core as c
        import ce_roles_thin as rt

        session = '12345678-1234-4123-8123-123456789abc'
        nonce = session.replace('-', '')
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            claude_dir = home / '.claude'
            analysts_root = str(home / '.local/share/ce-dev-analysts')
            proj_dir = claude_dir / 'projects' / re.sub(r'[^A-Za-z0-9]', '-', analysts_root)
            proj_dir.mkdir(parents=True)
            transcript = proj_dir / f'{session}.jsonl'
            transcript.write_text('{"type":"user","message":"hello"}\n')
            fake_proc = home / 'proc'
            fake_proc.mkdir()

            fp = {'analysts_root': analysts_root, 'project': 'os', 'task': 'sample-plan'}
            route = {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'xhigh'}
            prior = {
                'route': route,
                'provider_session': session,
                'projection': {'status_task': 'sample-plan', 'status_nonce': nonce},
            }
            status_file = home / 'status.json'
            # 1) Genuine FileNotFoundError from no-follow read_status_file -> allowed
            with patch.object(c, 'HOME', home), \
                 patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                 patch.object(c, 'env_values', return_value={'CLAUDE_CONFIG_DIR': str(claude_dir)}), \
                 patch.object(rt, 'status_path', return_value=status_file), \
                 patch.object(rt, 'read_status_file', side_effect=FileNotFoundError('missing')), \
                 patch('ce_orca_proc.session_file', return_value=transcript), \
                 patch.object(cl, 'PROC', fake_proc), \
                 patch.object(rt, 'agent_executable', return_value=sys.executable):
                got_session, got_proj = cl._analyst_resume_session(prior, fp, route)
            self.assertEqual(got_session, session)
            self.assertEqual(got_proj['status_nonce'], nonce)

            # 2) Dangling symlink (ELOOP from O_NOFOLLOW) -> MUST refuse (a1.5)
            with patch.object(c, 'HOME', home), \
                 patch.object(c, 'uidgid', return_value=(os.getuid(), os.getgid())), \
                 patch.object(c, 'env_values', return_value={'CLAUDE_CONFIG_DIR': str(claude_dir)}), \
                 patch.object(rt, 'status_path', return_value=status_file), \
                 patch.object(rt, 'read_status_file', side_effect=OSError(errno.ELOOP, 'Too many levels of symbolic links')), \
                 patch('ce_orca_proc.session_file', return_value=transcript), \
                 patch.object(cl, 'PROC', fake_proc), \
                 patch.object(rt, 'agent_executable', return_value=sys.executable):
                with self.assertRaises(cl.Refused):
                    cl._analyst_resume_session(prior, fp, route)


class CarriedStandingRoles1165Tests(unittest.TestCase):
    """#1165 Part 1a: what an earlier pass of one boot recorded is proved again before any role counts as BACK."""

    def setUp(self):
        import ce_admin
        import ce_admin_store as st
        import ce_coordinator_launch as cl
        import ce_orca_maintenance as om
        import ce_orca_resume as resume
        import ce_roles_thin as rt

        self.resume, self.om, self.rt = resume, om, rt
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.store = st.Store(self.root / 'admin', anchor=self.root / 'anchor')
        self.store.root.mkdir(parents=True, mode=0o700)
        self.manifests = self.store.root / 'orca-resume'
        self.manifests.mkdir(mode=0o700)
        self.state = {'mode': 'normal', 'epoch': 1}
        self.store.foreign = lambda: False
        self.store.state = lambda: dict(self.state)
        self.store.update_state = lambda change: change(self.state)
        self.registry = CoordinatorRegistry(self.root)
        self.process = Mock(return_value=None)
        self.analysts = {'ok': True, 'items': [], 'errors': []}
        for context in (
            self.registry.reader(),
            patch.object(ce_admin.c, 'config', return_value={'repos': ('os', 'pod')}),
            patch.object(ce_admin, 'POLICY', self.root / 'admin.json'),
            patch.object(st, 'boot_id', return_value=BOOT_1165),
            patch.object(rt, 'standing_role_process', self.process),
            patch.object(resume, '_directory', side_effect=lambda p, **kw: os.open(p, os.O_RDONLY | os.O_DIRECTORY)),
            patch.object(resume, '_OWNER_UID', os.getuid()),
            patch.object(ce_admin.c, 'uidgid', return_value=(os.getuid(), os.getgid())),
            patch.object(resume, '_check_stage_d_fence'),
            patch.object(cl, 'scan_folder_analyst_records', return_value={'ok': True, 'records': [], 'errors': []}),
        ):
            self.enterContext(context)
        self.relink = self.enterContext(patch.object(cl, 'relink_restored_analysts',
                                                     side_effect=lambda **kw: self.analysts))
        self.notice = self.enterContext(patch.object(om, '_seat_recovery_notice', return_value={'state': 'sent'}))
        self.enterContext(patch.object(cl, 'recover_restored_coordinators', side_effect=lambda *_a, **_k: {
            'ok': True, 'state': 'ran', 'items': [], 'errors': []}))
        self.calls = []

    def live(self, *, registered=True, **replies):
        """The Director as it runs now: its protected record, its process, and what Orca answers."""
        record = director_record_1165()
        self.rt.RoleRecords(self.store).change('director', None, lambda row: None, create=record)
        self.process.return_value = director_process_1165(record)
        if registered:
            self.registry.register('run_dir', DIRECTOR_HANDLE_1165)
        self.replies = director_replies_1165(record, **replies)
        return record

    def marker(self, **buckets):
        self.state['boot_resume'] = dict(
            {'boot_id': BOOT_1165, 'completed': False, 'pending_full_recovery': True, 'trigger': 'no_manifest',
             'resumed': [], 'owed': [], 'skipped': [], 'coordinators_owed': []}, **buckets)

    def saved(self, **changes):
        """A receipt row from an earlier pass. Its terminal, Run and flags are all out of date on purpose."""
        return dict({'role': 'director', 'project': 'os', 'code': 'run_holder_missing',
                     'terminal': 'term_dir-mid', 'run': 'run_before', 'old_handle': 'term_dir-old',
                     'fenced': True, 'associated': True, 'message': 'before', 'command': 'before'}, **changes)

    def sealed(self, *handles, window='win-000000000416'):
        self.resume.capture({'id': window}, {'id': window, 'live_handles': list(handles), 'old_runtime': 'rt-old'},
                            root=self.manifests)
        manifest = self.resume.load(window, root=self.manifests)
        manifest['ready'] = 'rt-after-restart'
        self.resume.save(manifest, root=self.manifests)

    def entries(self, window='win-000000000416'):
        return {row['handle']: row for row in self.resume.load(window, root=self.manifests)['entries']}

    def relaunched(self, **live):
        """A Director from the boot before, which this boot's first pass launches again in DIRECTOR_HANDLE_1165."""
        record = self.live(**live)
        records = self.rt.RoleRecords(self.store)
        records.change('director', None, lambda row: row.update(
            boot_id='0' * 8 + BOOT_1165[8:], terminal='term_dir-old'))

        def recover(store, adapter, *, only, effect_check, **_):
            item = dict(role=only[0], project=only[1], status='held', code='role_create_unverified', message='Lost reply.')
            if only[0] == 'director':
                saved = records.change('director', None, lambda row: row.update(record))
                item = self.rt.proved_role_item(adapter, dict(item, status='back', code='started', message=''), {}, saved,
                                                fallback='', records=records, effect_check=effect_check)
            return {'items': [item]}

        return record, self.enterContext(patch.object(self.rt, 'recover_standing_roles', side_effect=recover))

    def run_pass(self, **kwargs):
        from ce_admin_fam_pod import Native

        def call(argv, **_):
            self.calls.append(list(argv[1:]))
            if 'resume-all' in argv:
                return 0, json.dumps({'ok': True, 'repository': 'os', 'results': []}).encode(), b''
            if 'run-use' in argv:  # These replies never change, so this Orca binds no Run.
                return 1, json.dumps({'id': 'req-1', 'ok': False, '_meta': {'runtimeId': RUNTIME_1165},
                                      'error': {'code': 'run_use_refused', 'message': 'Refused'}}).encode(), b''
            if answer := no_coordinators_1166(argv):
                return answer
            return 0, json.dumps(self.replies[tuple(argv[1:])]).encode(), b''

        native = Native('os')
        native.call = call
        return self.resume.resume_boot_owed(self.store, native=native, manifest_root=self.manifests,
                                            use_management_lock=False, **kwargs)

    def test_waiting_seat_with_only_run_missing_is_rechecked_on_next_pass(self):
        record = self.live()
        waiting = dict(role='director', project=record['project'], runtime=RUNTIME_1165)
        self.marker(waiting_seats=[waiting])
        item = dict(waiting, status='held', code='run_holder_missing', fenced=True, associated=False)
        with patch.object(self.rt, 'recover_standing_roles', return_value={'items': [item]}):
            first = self.run_pass()
        self.assertEqual([row['code'] for row in first['owed']], ['run_holder_missing'])
        self.assertIs(self.state['boot_resume']['completed'], False)
        self.assertEqual(self.run_pass()['resumed'][0]['terminal'], record['terminal'])

    def test_a_waiting_seat_preserves_an_unconfirmed_run_write_for_explicit_retry(self):
        desk = self.desk()
        waiting = dict(role='director', project='os', runtime=RUNTIME_1165)
        self.marker(waiting_seats=[waiting])
        item = dict(waiting, status='held', code='run_holder_missing', fenced=True, associated=False, bind_unproved=True)
        with patch.object(self.rt, 'recover_standing_roles', return_value={'items': [item]}):
            self.run_desk(desk)
        self.run_desk(desk)
        self.assertFalse(desk.uses())

    def test_orca_default_effort_is_launch_drift_for_the_retained_standing_session(self):
        record = director_record_1165()
        route = record['effective_route']
        pane = {'worktreePath': record['worktree']}
        argv = ['claude', '--plugin-dir', '/fixture/orca-agent-view', '--dangerously-skip-permissions',
                '--effort', 'high', '--resume', record['provider_session']]
        with patch('ce_orca_restart._current_claude_session', return_value=record['provider_session']):
            self.rt.require_exit_session(None, RUNTIME_1165, pane, argv, {}, record, route)
            self.assertTrue(self.rt._standing_launch_drifted(record, pane, argv, proc=self.root / 'proc'))

    def test_fence_publication_holds_changed_runtime_or_pane_without_retry(self):
        rt, record = self.rt, self.live()
        record['pending'] = dict(kind='fence_in_place', stage='launching', boot_id=BOOT_1165, runtime=RUNTIME_1165,
                                 terminal=record['terminal'], incarnation=record['incarnation'], pane_key=record['pane_key'],
                                 status_nonce=record['status_nonce'], attempt='a' * 24, pty='pty-1')
        for runtime, pty, code in (('another', 'pty-1', 'rebind_runtime_changed'),
                                   (RUNTIME_1165, 'pty-2', 'rebind_attempt_changed')):
            desk = OrcaRuns(self.registry, runtime)
            pane = desk.pane(record['terminal'], record['worktree'], incarnationId=record['incarnation'],
                             tabId='tab-new', leafId='leaf-new', ptyId=pty)
            with self.subTest(code=code), patch.object(rt, '_fence_pane', return_value=dict(pane, ptyId='pty-1')), \
                    self.assertRaises(rt.RoleProblem) as problem:
                rt._finish_role_fence(rt.RoleRecords(self.store), desk, record, RUNTIME_1165,
                                      effect_check=lambda: None, proc=self.root / 'proc')
            self.assertEqual((problem.exception.code, problem.exception.outcome), (code, 'held'))

    def restored_desk(self, record):
        desk = OrcaRuns(self.registry, RUNTIME_1165)
        pane = desk.pane(record['terminal'], record['worktree'], incarnationId=record['incarnation'],
                         tabId='tab-new', leafId='leaf-new')
        desk.run(record['run'], record['terminal'], 1)
        desk.before['worktree', 'show'] = lambda _: desk.reply(worktree=dict(
            path=record['worktree'], id=pane['worktreeId'], hostId='local', isMainWorktree=False,
            branch=record['branch'], instanceId='instance'))
        self.enterContext(patch.object(self.rt, '_retained_session_file', return_value=True))
        return desk

    def check_director_guard_refusal(self, *, reassociate):
        import ce_admin

        rt, desk = self.rt, self.desk()
        records = rt.RoleRecords(self.store)
        records.change('lead', 'pod', lambda _: None, create=dict(director_record_1165(), **rt.placement('lead', 'pod')))
        refused = ce_admin.Refusal('identity_epoch_changed', 'Epoch changed.')
        check = Mock(side_effect=[None, refused] if reassociate else [refused])
        res = rt.recover_standing_roles(self.store, desk, proc=self.root / 'proc',
                                        effect_check=check, fence_in_place=True)
        self.assertEqual(check.call_count, 2 if reassociate else 1, res)
        self.assertEqual([i['role'] for i in res['items'] if i['role'] == 'lead'], [], res)
        self.assertEqual(res.get('fenced'), refused.code, res)
        self.assertFalse(desk.uses())

    def test_refusal_adopting_director_stops_before_the_next_role(self):
        self.check_director_guard_refusal(reassociate=False)

    def test_refusal_reassociating_director_stops_before_the_next_role(self):
        self.check_director_guard_refusal(reassociate=True)

    def test_refusal_in_director_exit_guard_stops_before_the_next_role(self):
        import ce_admin

        rt, record = self.rt, self.live()
        desk = self.restored_desk(record)
        self.process.side_effect = rt.RoleProblem('held', 'rebind_launch_unverified', 'Missing fence.')
        records = rt.RoleRecords(self.store)
        records.change('lead', 'pod', lambda _: None, create=dict(director_record_1165(), **rt.placement('lead', 'pod')))
        check = Mock(side_effect=ce_admin.Refusal('administration_stopped', 'Stopped.'))
        result = rt.recover_standing_roles(self.store, desk, proc=self.root / 'proc',
                                            effect_check=check, fence_in_place=True)
        check.assert_called_once()
        self.assertEqual(result.get('fenced'), 'administration_stopped', result)
        self.assertEqual([i['role'] for i in result['items'] if i['role'] == 'lead'], [])
        self.assertIsNone(records.get('director')['pending'])
        self.assertFalse(any(call[:2] == ('terminal', 'send') for call in desk.calls))

    def test_refusal_while_publishing_a_relaunched_director_preserves_the_attempt(self):
        import ce_admin

        rt, record = self.rt, self.live()
        desk = self.restored_desk(record)
        pending = dict(kind='fence_in_place', stage='launching', runtime=RUNTIME_1165, boot_id=BOOT_1165,
                       terminal=record['terminal'], incarnation=record['incarnation'], pane_key=record['pane_key'],
                       status_nonce=record['status_nonce'], attempt='a' * 24, pty='pty-1')
        records = rt.RoleRecords(self.store)
        records.change('director', None, lambda row: row.update(pending=pending))
        check = Mock(side_effect=ce_admin.Refusal('identity_epoch_changed', 'Epoch changed.'))
        result = rt.recover_standing_roles(self.store, desk, proc=self.root / 'proc',
                                            effect_check=check, fence_in_place=True)
        check.assert_called_once()
        self.assertEqual(result.get('fenced'), 'identity_epoch_changed', result)
        self.assertEqual(records.get('director')['pending'], pending)

    def test_waiting_role_fence_code_alone_stops_boot_recovery_without_adding_debt(self):
        record = self.live()
        waiting = [dict(role='director', project=record['project'], runtime=RUNTIME_1165)]
        self.marker(waiting_seats=waiting)
        with patch.object(self.rt, '_reconcile_reopened', return_value=dict(ok=False, code='administration_stopped')):
            out = self.run_pass()
        self.assertEqual((out['status'], out.get('reason'), out['owed']), ('fenced', 'administration_stopped', []))
        self.assertEqual(self.state['boot_resume']['waiting_seats'], waiting)
        self.relink.assert_not_called()
        self.notice.assert_not_called()

    def test_analyst_waiting_identity_survives_unreadable_inventory(self):
        waiting = [dict(role='analyst', project='workspace-123')]
        self.marker(waiting_seats=waiting)
        self.analysts = dict(ok=False, items=[], errors=[dict(code='terminal_list_incomplete')])
        self.assertEqual(self.run_pass()['status'], 'deferred')
        self.assertEqual(self.state['boot_resume']['waiting_seats'], waiting)

    def test_waiting_director_survives_incomplete_inventory_and_retries_this_boot(self):
        record = self.live()
        waiting = [{'role': 'director', 'project': record['project'], 'runtime': RUNTIME_1165}]
        self.marker(waiting_seats=waiting)
        with patch.object(self.rt, 'recover_standing_roles', return_value={'items': [
                dict(waiting[0], status='held', code='terminal_list_incomplete', waiting=True)]}):
            self.assertEqual(self.run_pass()['status'], 'waiting')
        self.assertEqual(self.state['boot_resume']['waiting_seats'], waiting)
        with patch.object(self.rt, 'recover_standing_roles', return_value={'items': [
                dict(waiting[0], status='back', code='reconciled_live', fenced=True, associated=True,
                     handle=record['terminal'])]}) as recover:
            out = self.run_pass()
        recover.assert_called_once()
        self.assertEqual(out['resumed'][0]['terminal'], record['terminal'])
        self.assertFalse(self.state['boot_resume'].get('waiting_seats'))

    def test_normal_exit_then_delayed_launch_is_reconciled_once_in_its_own_pane(self):
        import shlex

        rt, record = self.rt, self.live()
        self.process.side_effect = rt.RoleProblem('held', 'rebind_launch_unverified', 'Missing fence.')
        desk, sent = OrcaRuns(self.registry), []
        pane = desk.pane(record['terminal'], record['worktree'], incarnationId='inc-new',
                         tabId='tab-new', leafId='leaf-new')
        desk.run(record['run'], record['terminal'], 1)
        desk.before['terminal', 'wait'] = lambda _: desk.reply(wait={'satisfied': True})
        desk.before['terminal', 'read'] = lambda _: desk.reply(terminal={
            'handle': pane['handle'], 'source': 'screen', 'limited': False, 'truncated': False,
            'tail': ['─' * 40, '❯', '─' * 40, 'status']})
        desk.before['worktree', 'show'] = lambda _: desk.reply(worktree=dict(
            path=record['worktree'], id=pane['worktreeId'], hostId='local', isMainWorktree=False,
            branch=record['branch'], instanceId='instance'))
        records = rt.RoleRecords(self.store)

        def send(words):
            sent.append(words[words.index('--text') + 1])
            pending = records.get_locked('director')['pending']
            self.assertEqual((pending['boot_id'], pending['runtime'], pending['incarnation']),
                             (BOOT_1165, RUNTIME_1165, 'inc-new'))
            return desk.refuse('timeout')

        desk.before['terminal', 'send'] = send
        old = dict(pid=6789, start_ticks='22')
        shell = dict(pid=3456, start_ticks='9', session=3456)
        with patch.object(rt, '_retained_session_file', return_value=True), \
                patch.object(rt, '_reopened_provider', return_value=(old, ['claude', '--resume', record['provider_session']])), \
                patch('ce_orca_restart._current_claude_session', return_value=record['provider_session']), \
                patch.object(rt, 'require_idle_shell', return_value=shell), \
                patch.object(rt, '_is_trusted_shell', return_value=True), patch.object(rt, '_read_bounded_nul_words', return_value=['-zsh']), \
                patch.object(rt, '_prove_session_absent', return_value=True), \
                patch.object(rt, '_rebind_live_process', return_value=old) as live:
            recover = lambda: rt.recover_standing_roles(self.store, desk, proc=self.root / 'proc',
                                                         effect_check=lambda: None, fence_in_place=True, start='5' * 32)
            self.assertFalse(recover()['ok'])
            self.assertFalse(recover()['ok'])
            self.assertEqual(sent, ['/exit'])
            live.return_value = None
            pane['agentIdentity'] = None
            self.assertFalse(recover()['ok'])
            self.assertEqual(len(sent), 2)
            argv = shlex.split(sent[-1])
            self.assertEqual(argv[argv.index('--resume') + 1], record['provider_session'])
            self.assertTrue(json.loads(argv[argv.index('--settings') + 1])['hooks'])
            pane['agentIdentity'] = 'claude'
            self.process.side_effect = None
            self.process.return_value = dict(director_process_1165(record), argv=argv[argv.index(rt.agent_executable('claude')):])
            result = recover()
            self.assertTrue(result['ok'], result)
            self.assertEqual(len(sent), 2)
            self.assertIsNone(records.get('director')['pending'])

    def test_pending_launch_must_prove_runtime_boot_and_exact_incarnation(self):
        record = self.live()
        desk = OrcaRuns(self.registry)
        desk.pane(record['terminal'], record['worktree'], incarnationId='inc-new', tabId='tab-new', leafId='leaf-new')
        desk.run(record['run'], record['terminal'], 1)
        records = self.rt.RoleRecords(self.store)
        pending = dict(kind='fence_in_place', stage='launching', boot_id=BOOT_1165, runtime=RUNTIME_1165,
                       terminal=record['terminal'], incarnation='inc-new', pane_key='tab-new:leaf-new',
                       status_nonce=record['status_nonce'], attempt='a' * 24, pty='pty-1')
        for change in ({'runtime': 'another'}, {'boot_id': 'another'}, {'incarnation': 'prior'}, {'runtime': None}):
            with self.subTest(change=change), patch.object(self.rt, '_retained_session_file', return_value=True):
                saved = records.change('director', None, lambda row: row.update(pending=dict(pending, **change)))
                with self.assertRaises(self.rt.RoleProblem):
                    self.rt.fence_in_place_standing_role(records, desk, saved, effect_check=lambda: None,
                                                         expected_runtime=RUNTIME_1165, proc=self.root / 'proc')
                self.assertEqual(records.get('director', None), saved)
                self.assertFalse(desk.uses())

    def test_only_the_proved_shell_may_keep_the_handle_never_the_session(self):
        record = director_record_1165()
        shell = dict(pid=321, start_ticks='44')
        entry = dict(row=shell, holds_handle=True, holds_session=False)
        with patch.object(self.rt, '_known_session_identities', return_value=set()), \
                patch.object(self.rt, '_scan_owner_processes', return_value=[entry]):
            self.assertTrue(self.rt._prove_session_absent(record, shell=shell))
            self.assertFalse(self.rt._prove_session_absent(record, shell=dict(shell, start_ticks='45')))
            entry['holds_session'] = True
            self.assertFalse(self.rt._prove_session_absent(record, shell=shell))

    def test_an_unreadable_census_does_not_authorize_exit_of_an_already_fenced_provider(self):
        record = director_record_1165()
        argv = self.rt.provider_argv(record)
        with patch.object(self.rt, '_reopened_provider', return_value=({'pid': 912, 'start_ticks': '12'}, argv)):
            self.assertFalse(self.rt._standing_launch_drifted(record, {}, argv, proc=self.root / 'proc'))
            self.assertTrue(self.rt._standing_launch_drifted(
                record, {}, ['claude', '--resume', record['provider_session']], proc=self.root / 'proc'))

    def test_orca_uuid_alone_cannot_authorize_exit(self):
        record = dict(director_record_1165(), orca_session_id=RUNTIME_1165)
        pane = director_replies_1165(record)[tuple(PANE_READ_1165)]['result']['terminal']
        with patch.object(self.rt, 'orca_pane_identity', return_value={'session': RUNTIME_1165}), \
                patch.object(self.rt, '_rebind_claude_status', return_value=None), \
                patch('ce_orca_restart._current_claude_session', return_value=None), \
                self.assertRaises(self.rt.RoleProblem):
            self.rt.require_exit_session(None, RUNTIME_1165, pane, ['claude'], {'pid': 12, 'start_ticks': '5'},
                                         record, record['effective_route'])

    def test_owed_role_is_promoted_from_its_current_binding_and_settles_its_captured_entry(self):
        for transient in (False, True):
            with self.subTest(transient=transient):
                self.setUp()
                self.live()
                self.sealed('term_dir-old')
                self.marker(owed=[self.saved()])
                if transient:
                    self.analysts = {'ok': False, 'items': [], 'errors': [{'code': 'terminal_list_incomplete'}]}
                with patch.object(self.resume, 'reconcile_manifest_entries',
                                  side_effect=self.resume.reconcile_manifest_entries) as reconcile:
                    out = self.run_pass()
                self.assertEqual((out['status'], out['owed']), ('deferred' if transient else 'completed', []), out)
                row = out['resumed'][0]
                self.assertEqual((row['terminal'], row['run'], row['old_handle']),
                                 (DIRECTOR_HANDLE_1165, 'run_dir', 'term_dir-old'))
                fed = reconcile.call_args.args[0]['roles']['items']
                self.assertEqual([(item['status'], item['old_handle'], item['handle']) for item in fed],
                                 [('back', 'term_dir-old', DIRECTOR_HANDLE_1165)])
                entry = self.entries()['term_dir-old']
                self.assertEqual((entry['state'], entry['recovered_handle']), ('verified', DIRECTOR_HANDLE_1165))
                self.assertIn('BACK Director', out['report'])
                self.assertIs(self.state['boot_resume']['completed'], not transient)

    def test_owed_role_stays_owed_until_every_live_fact_agrees(self):
        for live, process, code in (
            ({'pane': {'worktreePath': '/elsewhere'}}, True, 'terminal_worktree_mismatch'),
            ({'run': {'coordinator_handle': 'term_other'}}, True, 'run_holder_mismatch'),
            ({'current': False}, True, 'run_current_mismatch'),
            ({'registered': False}, True, 'run_handle_unregistered'),
        ):
            with self.subTest(code=code):
                self.setUp()
                self.live(**live)
                if process is None:
                    self.process.return_value = None
                self.sealed('term_dir-old')
                self.marker(owed=[self.saved()])
                out = self.run_pass()
                self.assertEqual((out['resumed'], [row['code'] for row in out['owed']]), ([], [code]))
                self.assertEqual(out['owed'][0]['old_handle'], 'term_dir-old')
                self.assertIn(f'HELD Director ({code})', out['report'])
                self.assertIs(self.state['boot_resume']['completed'], False)
                self.assertEqual(self.entries()['term_dir-old']['state'], 'held')

    def test_resumed_role_is_held_when_its_terminal_is_not_on_the_retained_run(self):
        """Lead condition 3 on approved edit 4: run-current is on a different Run, on none, or unreadable."""
        unreadable = {'id': 'req-1', 'ok': False, '_meta': {'runtimeId': RUNTIME_1165},
                      'error': {'code': 'runtime_unavailable', 'message': 'Orca offline'}}
        for current, code in (({'id': 'run_other'}, 'run_current_mismatch'), (False, 'run_current_mismatch'),
                              (unreadable, 'run_current_unverified')):
            with self.subTest(current=current):
                self.setUp()
                self.live(**({'current': current} if current is not unreadable else {}))
                if current is unreadable:
                    self.replies[tuple(CURRENT_READ_1165)] = unreadable
                self.marker(resumed=[self.saved(code='reconciled_rebound', terminal=DIRECTOR_HANDLE_1165, run='run_dir')])
                out = self.run_pass()
                self.assertEqual((out['resumed'], [row['code'] for row in out['owed']]), ([], [code]))
                self.assertNotIn('BACK Director', out['report'])
                self.assertIn(f'HELD Director ({code})', out['report'])
                self.assertIs(self.state['boot_resume']['completed'], False)

    def test_held_live_lead_names_the_run_gap_and_reconcile_command(self):
        record = self.live()
        lead = dict(record, **self.rt.placement('lead', 'pod'))
        self.rt.RoleRecords(self.store).change('lead', 'pod', lambda row: None, create=lead)
        self.rt.RoleRecords(self.store).change('director', None, lambda row: row.update(state='parked'))
        self.replies = director_replies_1165(lead, current=False)
        self.marker(resumed=[self.saved(role='lead', project='pod', terminal=lead['terminal'], run=lead['run'])])
        with patch.object(self.rt, '_check_role_process'):
            out = self.run_pass()
        self.assertEqual(out['resumed'], [])
        self.assertEqual(out['owed'][0]['code'], 'run_current_mismatch')
        self.assertIn('HELD pod lead (run_current_mismatch)', out['report'])
        self.assertIn('The provider is running, but its retained Run is unverified.', out['report'])
        self.assertIn('The role terminal is on a different Run, or on none.', out['report'])
        self.assertIn('Fix: sudo omctl tasks roles lead pod reconcile apply --json', out['report'])
        self.assertFalse(any('run-use' in call for call in self.calls))

    def test_missing_provider_proof_does_not_claim_a_live_seat(self):
        self.live()
        self.process.return_value = None
        self.marker(resumed=[self.saved()])
        out = self.run_pass()
        self.assertIn('HELD Director (retained_session_unproved)', out['report'])
        self.assertIn('The exact retained provider session file is unavailable.', out['report'])
        self.assertNotIn('prior boot recovery', out['report'])
        self.assertNotIn('The provider is running', out['report'])
        self.assertIn('Fix: sudo omctl tasks roles director bring-back apply --json', out['report'])

    def test_launch_still_owed_keeps_its_own_reason_and_bring_back_command(self):
        record, _ = self.relaunched(current=False)
        self.rt.RoleRecords(self.store).change('lead', 'pod', lambda row: None, create=dict(
            record, **self.rt.placement('lead', 'pod'), boot_id='0' * 8 + BOOT_1165[8:],
            terminal='term_lead-old', run='run_pod'))
        self.sealed('term_dir-old')
        out = self.run_pass()
        lead = next(line for line in out['report'].splitlines() if 'HELD pod lead' in line)
        self.assertIn('Lost reply.', lead)
        self.assertIn('Fix: sudo omctl tasks roles lead pod bring-back apply --json', lead)
        self.assertNotIn('The provider is running', lead)

    def test_settling_the_last_owed_role_rewrites_the_pending_marker(self):
        for state in ('parked', 'retired'):
            with self.subTest(state=state):
                self.setUp()
                self.live()
                self.rt.RoleRecords(self.store).change('director', None, lambda row: row.update(state=state))
                self.marker(owed=[self.saved()])
                self.analysts = {'ok': False, 'items': [], 'errors': [{'code': 'terminal_list_incomplete'}]}
                out = self.run_pass()
                self.assertEqual((out['status'], out['resumed'], out['owed']), ('deferred', [], []))
                marker = self.state['boot_resume']
                self.assertEqual((marker['owed'], marker['resumed'], marker['pending_full_recovery']), ([], [], True))

    def test_role_launched_without_its_run_is_owed_and_read_again_on_the_next_pass(self):
        record = self.live(current=False)
        records = self.rt.RoleRecords(self.store)
        records.change('director', None, lambda row: row.update(
            boot_id='0' * 8 + BOOT_1165[8:], terminal='term_dir-old'))

        def lifecycle(action, role, project=None, **kwargs):
            if action == 'reconcile':
                return {'ok': False, 'code': 'no_live_pane'}
            return {'ok': True, 'code': 'started', 'record': records.change('director', None, lambda row: row.update(record))}

        with patch.object(self.rt, 'lifecycle', side_effect=lifecycle), \
             patch.object(self.resume, 'check_no_restored_role_session'):
            first = self.run_pass()
        self.assertEqual((first['resumed'], first['owed'][0]['code'], first['owed'][0]['old_handle']),
                         ([], 'run_current_mismatch', 'term_dir-old'))
        self.assertIs(self.state['boot_resume']['completed'], False)
        self.replies = director_replies_1165(record)
        second = self.run_pass()
        self.assertEqual((second['owed'], second['resumed'][0]['old_handle']), ([], 'term_dir-old'))
        self.assertIs(self.state['boot_resume']['completed'], True)

    def desk(self, holder=None, *, generation=1):
        """The live Director on a changing Orca: its terminal is back and its retained Run has this holder."""
        record = self.live(registered=False)
        desk = OrcaRuns(self.registry, RUNTIME_1165)
        desk.pane(DIRECTOR_HANDLE_1165, record['worktree'], incarnationId='inc-new', ptyId='pty-new', tabId='tab-new',
                  leafId='leaf-new', title='Director')
        desk.run('run_dir', holder, generation, 'tab-new:leaf-new' if holder else None)
        return desk

    def run_desk(self, desk, **kwargs):
        native = types.SimpleNamespace(orca=desk.orca, call=lambda *_a, **_kw: (0, b'{"ok": true, "results": []}', b''))
        return self.resume.resume_boot_owed(self.store, native=native, manifest_root=self.manifests,
                                            use_management_lock=False, **kwargs)

    def owed_proof(self, code):
        """What the pass that adopted the Director left: the recovery itself is done and only its proof is owed."""
        self.marker(pending_full_recovery=False, owed=[self.saved(
            code=code, terminal=DIRECTOR_HANDLE_1165, run='run_dir', associated=False)])

    def test_an_owed_role_gets_its_run_back_on_the_boot_that_already_adopted_it(self):
        """#1165 a4.4: the retry binds the Run itself. Adoption for a prior boot no longer applies to this record."""
        for holder, code in ((None, 'run_holder_missing'), (DIRECTOR_HANDLE_1165, 'run_handle_unregistered')):
            with self.subTest(code=code):
                self.setUp()
                desk = self.desk(holder)
                self.sealed('term_dir-old')
                self.owed_proof(code)
                out = self.run_desk(desk)
                self.assertEqual((len(desk.uses()), out['owed'], [row['role'] for row in out['resumed']]), (1, [], ['director']))
                self.assertIs(self.state['boot_resume']['completed'], True)
                self.assertEqual(self.entries()['term_dir-old']['state'], 'verified')
                self.assertEqual(self.rt.RoleRecords(self.store).get('director')['run_generation'], 2)

    def test_a_bind_orca_took_without_effect_is_repeated_only_by_an_explicit_retry(self):
        desk = self.desk(DIRECTOR_HANDLE_1165)
        self.owed_proof('run_handle_unregistered')

        def unregistered(_words):
            desk.runs['run_dir']['consumer_generation'] += 1
            return desk.reply(run=dict(desk.runs['run_dir']))

        desk.before[('orchestration', 'run-use')] = unregistered
        for _ in range(3):
            out = self.run_desk(desk)
            self.assertEqual(([row['code'] for row in out['owed']], len(desk.uses())), (['run_handle_unregistered'], 1))
        desk.before.clear()
        self.assertEqual((self.run_desk(desk, retry=True)['owed'], len(desk.uses())), ([], 2))

    def test_a_role_launched_on_this_boot_gets_its_missing_registration(self):
        self.relaunched(registered=False)
        desk = self.desk_for_launch()
        out = self.run_desk(desk)
        self.assertEqual((out['owed'], [row['code'] for row in out['resumed']], len(desk.uses())), ([], ['started'], 1))

    def desk_for_launch(self):
        desk = OrcaRuns(self.registry, RUNTIME_1165)
        desk.pane(DIRECTOR_HANDLE_1165, self.rt.placement('director')['worktree'], incarnationId='inc-new', tabId='tab-new',
                  leafId='leaf-new')
        desk.run('run_dir', DIRECTOR_HANDLE_1165, 1, 'tab-new:leaf-new')
        return desk

    def test_boot_brings_coordinators_back_under_its_own_authority_and_stops_with_them(self):
        """#1166: the boot pass recovers coordinators itself, and a stop inside that leaves the boot unfinished."""
        for fenced in (None, 'administration_stopped'):
            with self.subTest(fenced=fenced):
                self.setUp()
                held = {'label': 'coordinator pod/issue-9', 'status': 'held', 'code': 'run_not_found', 'fenced': False,
                        'associated': False}
                answer = {'ok': False, 'state': 'ran', 'items': [held], 'errors': [], **({'fenced': fenced} if fenced else {})}
                self.sealed('term_dir-old')
                self.owed_proof('run_holder_missing')
                self.state['boot_resume']['pending_full_recovery'] = True
                with patch('ce_coordinator_launch.recover_restored_coordinators', return_value=answer) as recover:
                    out = self.run_desk(self.desk(), retry=True)
                recover.call_args.kwargs['effect_check']()
                self.assertEqual(out['coordinators'], answer)
                self.assertEqual((out['status'], out.get('reason')), ('fenced', fenced) if fenced else ('completed', None))
                if not fenced:
                    self.assertIn('HELD coordinator pod/issue-9 (run_not_found)', out['report'])

    def test_a_stop_before_the_bind_fences_the_pass_and_leaves_the_run_alone(self):
        desk = self.desk()
        self.owed_proof('run_holder_missing')
        before = dict(self.state['boot_resume'])
        desk.before[('orchestration', 'run-current')] = lambda _words: self.state.update(mode='stopped')
        out = self.run_desk(desk)
        self.assertEqual((out['status'], out['reason'], desk.uses()), ('fenced', 'administration_stopped', []))
        self.assertEqual(self.state['boot_resume'], before)

    def prior_boot(self, desk):
        """The live Director as its record says before this boot's first pass: a binding from the boot before."""
        record = self.rt.RoleRecords(self.store).change('director', None, lambda row: row.update(
            boot_id='0' * 8 + BOOT_1165[8:], terminal='term_dir-old', incarnation='inc-old', orca_runtime='rt-old',
            provider_process={'pid': 5, 'start_ticks': '5'}))
        self.enterContext(patch.object(self.rt, '_check_role_process'))
        self.enterContext(patch.object(self.rt, '_present_live_role'))
        return record

    def test_a_pass_stopped_between_adoption_and_its_run_is_finished_by_the_next_one(self):
        """#1178 a9.3: adoption already published this boot, so only the record's history says the Run is owed."""
        finished = {'boot_id': BOOT_1165, 'completed': True, 'ran_at': 1.0, 'trigger': 'no_manifest', 'resumed': [],
                    'owed': [self.saved(code='role_pending', terminal='term_dir-old')], 'skipped': [], 'coordinators_owed': []}
        for adoption, receipt in (({}, None), ({'retry': True}, finished)):
            for retry in (False, True):
                with self.subTest(receipt=bool(receipt), retry=retry):
                    self.setUp()
                    desk = self.desk()
                    self.prior_boot(desk)
                    self.sealed('term_dir-old')
                    if receipt:
                        self.state['boot_resume'] = {**receipt, 'owed': [
                            {key: value for key, value in row.items() if key not in ('fenced', 'associated')}
                            for row in receipt['owed']]}
                    before = self.state.get('boot_resume')

                    def stop(_words):
                        self.state['mode'] = 'stopped'

                    desk.before[('orchestration', 'run-current')] = stop
                    stopped = self.run_desk(desk, **adoption)
                    self.assertEqual((stopped['status'], desk.uses(), self.state.get('boot_resume')), ('fenced', [], before))
                    record = self.rt.RoleRecords(self.store).get('director')
                    self.assertEqual((record['boot_id'], record['terminal']), (BOOT_1165, DIRECTOR_HANDLE_1165))

                    desk.before.clear()
                    self.state['mode'] = 'normal'
                    out = self.run_desk(desk, retry=retry)
                    self.assertEqual((out['status'], len(desk.uses()), out['owed']), ('completed', 1, []), out)
                    self.assertEqual([(row['role'], row['old_handle'], row['associated']) for row in out['resumed']],
                                     [('director', 'term_dir-old', True)])
                    self.assertEqual(self.entries()['term_dir-old']['state'], 'verified')
                    self.assertEqual((self.run_desk(desk)['status'], len(desk.uses())), ('already_ran', 1))

    def test_a_coordinator_back_row_from_an_older_receipt_is_not_believed_without_its_proofs(self):
        """#1178 a9.12: the old pass carried resume-all's idle row, which never said fenced or associated."""
        old = {'ok': True, 'state': 'ran', 'errors': [], 'items': [{
            'label': 'coordinator os/issue-9', 'status': 'back', 'code': 'already_live_idle',
            'handle': 'term_coord-9', 'old_handle': 'term_coord-9'}]}
        record = self.live()
        self.sealed('term_coord-9')
        self.owed_proof('run_holder_missing')
        self.state['boot_resume'].update(coordinators=old, analysts={}, report='before')
        out = self.run_pass()
        self.assertNotIn('issue-9', out['report'])          # Only what this pass proved is named.
        self.resume.reconcile_manifest_entries({'coordinators': old}, root=self.manifests)
        self.assertEqual((self.entries()['term_coord-9']['state'], record['role']), ('held', 'director'))
        for proof, status in (({'fenced': True}, 'held'), ({'fenced': True, 'associated': True}, 'back')):
            item = dict(old['items'][0], **proof)
            self.assertEqual(self.resume.recovery_items({'coordinators': {'items': [item]}})[0]['status'], status)

    def test_a_proof_whose_manifest_cannot_be_written_is_settled_by_the_next_pass(self):
        record, _ = self.relaunched(current=False)
        self.sealed('term_dir-old')
        self.run_pass()
        self.replies = director_replies_1165(record)
        with patch.object(self.resume, 'save', side_effect=OSError('full disk')):
            out = self.run_pass()
        self.assertEqual((out['owed'], self.entries()['term_dir-old']['state']), ([], 'held'))
        self.assertEqual(self.run_pass()['owed'], [])
        self.assertEqual(self.entries()['term_dir-old']['state'], 'verified')

    def test_an_explicit_retry_of_a_missing_proof_is_a_full_recovery(self):
        self.relaunched(current=False)
        self.run_pass()
        self.run_pass(retry=True)
        self.assertEqual(self.relink.call_count, 2)

    def test_a_role_that_loses_its_proof_leaves_its_captured_entry_held_until_it_is_back(self):
        """#1178 a2.5: the entry an earlier pass verified follows the demotion and the later promotion."""
        incomplete = {'ok': False, 'items': [], 'errors': [{'code': 'terminal_list_incomplete'}]}
        for transient in (True, False):
            with self.subTest(transient=transient):
                self.setUp()
                record, _ = self.relaunched()
                self.sealed('term_dir-old', 'term_other')
                complete, self.analysts = self.analysts, incomplete
                self.assertEqual(self.run_pass()['status'], 'deferred')
                entry = self.entries()['term_dir-old']
                self.assertEqual((entry['state'], entry['recovered_handle']), ('verified', DIRECTOR_HANDLE_1165))

                self.replies = director_replies_1165(record, current=False)
                self.analysts = incomplete if transient else complete
                held = self.run_pass()
                self.assertEqual((held['resumed'], [row['code'] for row in held['owed']]), ([], ['run_current_mismatch']))
                entries = self.entries()
                entry = entries['term_dir-old']
                self.assertEqual((entry['state'], entry['reason'], entry['hold_reason']),
                                 ('held', 'manual_resume', 'run_current_mismatch'))
                self.assertNotIn('recovered_handle', entry)
                self.assertNotIn('hold_reason', entries['term_other'])

                self.replies, self.analysts = director_replies_1165(record), complete
                self.assertEqual(self.run_pass()['owed'], [])
                entry = self.entries()['term_dir-old']
                self.assertEqual((entry['state'], entry['recovered_handle']), ('verified', DIRECTOR_HANDLE_1165))

    def test_a_role_proved_live_again_settles_a_later_capture_of_its_tab(self):
        """A Director that kept its terminal, captured again by a later restart of this boot, and proved again now."""
        first, later = 'win-000000000416', 'win-000000000417'
        self.live()
        self.sealed(DIRECTOR_HANDLE_1165, window=first)
        self.marker(owed=[self.saved(old_handle=DIRECTOR_HANDLE_1165)])
        self.analysts = {'ok': False, 'items': [], 'errors': [{'code': 'terminal_list_incomplete'}]}
        self.assertEqual(self.run_pass()['owed'], [])
        self.assertEqual(self.entries(first)[DIRECTOR_HANDLE_1165]['state'], 'verified')
        self.sealed(DIRECTOR_HANDLE_1165, window=later)
        self.assertEqual([row['terminal'] for row in self.run_pass()['resumed']], [DIRECTOR_HANDLE_1165])
        for window in (first, later):
            entry = self.entries(window)[DIRECTOR_HANDLE_1165]
            self.assertEqual((entry['state'], entry['recovered_handle']), ('verified', DIRECTOR_HANDLE_1165))

    def test_a_receipt_that_could_not_be_read_at_first_still_names_the_role_that_is_owed(self):
        """#1178 a4.1: the receipt read under the management lock decides, not the failed read before it."""
        record, _ = self.relaunched(current=False)
        self.sealed('term_dir-old')
        self.run_pass()
        read = self.store.state
        for proved in (False, True):
            with self.subTest(proved=proved):
                if proved:
                    self.replies = director_replies_1165(record)
                failures = [OSError('read_eagain')]

                def state():
                    if failures:
                        raise failures.pop()
                    return read()

                # The held captured entry keeps the pass going although the first read saw no owed role.
                with patch.object(self.store, 'state', state):
                    out = self.run_pass()
                self.assertEqual(failures, [])
                marker = self.state['boot_resume']
                self.assertEqual((out['status'], len(marker['resumed']), len(marker['owed'])),
                                 ('completed', int(proved), int(not proved)))
                self.assertIs(marker['completed'], proved)
        self.assertEqual(self.run_pass()['status'], 'already_ran')

    def test_an_explicit_retry_keeps_the_owed_role_of_a_receipt_it_could_not_read_at_first(self):
        """#1178 a4.1: the full recovery an explicit retry runs carries what the receipt under the lock still owes."""
        self.relaunched(current=False)
        self.run_pass()
        read, failures = self.store.state, [OSError('read_eagain')]

        def state():
            if failures:
                raise failures.pop()
            return read()

        with patch.object(self.store, 'state', state):
            out = self.run_pass(retry=True)
        self.assertEqual((self.relink.call_count, [row['role'] for row in out['owed']]), (2, ['director']))
        self.assertEqual([row['role'] for row in self.state['boot_resume']['owed']], ['director'])

    def test_an_unread_receipt_is_never_reported_as_nothing_owed(self):
        """#1178 a4.1: with nothing else to recover, the receipt read under the lock still names what is owed."""
        self.relaunched(current=False)
        self.run_pass()
        read, failures = self.store.state, [OSError('read_eagain')]

        def state():
            if failures:
                raise failures.pop()
            return read()

        with patch.object(self.store, 'state', state):
            out = self.run_pass()
        self.assertEqual([row['role'] for row in out['owed']], ['director'])
        self.assertEqual([row['role'] for row in self.run_pass()['owed']], ['director'])

    def test_a_demotion_whose_manifest_could_not_be_written_is_settled_by_the_next_pass(self):
        """#1178 a4.2: the receipt already says owed, so the entry that still says verified is what brings it back."""
        incomplete = {'ok': False, 'items': [], 'errors': [{'code': 'terminal_list_incomplete'}]}
        for transient in (True, False):
            with self.subTest(transient=transient):
                self.setUp()
                record, _ = self.relaunched()
                self.sealed('term_dir-old', 'term_other')
                complete, self.analysts = self.analysts, incomplete
                self.run_pass()
                self.assertEqual(self.entries()['term_dir-old']['state'], 'verified')

                self.replies = director_replies_1165(record, current=False)
                self.analysts = incomplete if transient else complete
                with patch.object(self.resume, 'save', side_effect=OSError('full disk')):
                    failed = self.run_pass()
                self.assertEqual([row['code'] for row in failed['owed']], ['run_current_mismatch'])
                self.assertEqual([row['role'] for row in self.state['boot_resume']['owed']], ['director'])
                self.assertEqual(self.entries()['term_dir-old']['state'], 'verified')

                later = 'win-000000000417'
                self.sealed('term_dir-old', window=later)
                captured = self.entries(later)
                self.assertEqual([row['role'] for row in self.run_pass()['owed']], ['director'])
                entries = self.entries()
                self.assertEqual((entries['term_dir-old']['state'], entries['term_dir-old']['reason']),
                                 ('held', 'manual_resume'))
                self.assertNotIn('recovered_handle', entries['term_dir-old'])
                self.assertNotIn('hold_reason', entries['term_other'])
                self.assertEqual(self.entries(later), captured)

    def test_a_promotion_fenced_before_its_receipt_is_taken_back_when_the_proof_is_gone(self):
        """#1178 a4.3: the manifest says verified and the receipt owed; the next pass settles them either way."""
        for fence, reason in (({'mode': 'stopped'}, 'administration_stopped'), ({'epoch': 2}, 'identity_epoch_changed')):
            for proved in (False, True):
                with self.subTest(reason=reason, proved=proved):
                    self.setUp()
                    record, _ = self.relaunched(current=False)
                    self.sealed('term_dir-old')
                    self.run_pass()
                    before, reconcile = self.state['boot_resume'], self.resume.reconcile_manifest_entries

                    def reconcile_then_fence(*args, **kwargs):
                        out = reconcile(*args, **kwargs)
                        self.state.update(fence)
                        return out

                    self.replies = director_replies_1165(record)
                    with patch.object(self.resume, 'reconcile_manifest_entries', side_effect=reconcile_then_fence):
                        fenced = self.run_pass()
                    self.assertEqual((fenced['status'], fenced['reason']), ('fenced', reason))
                    self.assertEqual(self.state['boot_resume'], before)
                    self.assertEqual(self.entries()['term_dir-old']['state'], 'verified')

                    self.state['mode'] = 'normal'
                    if not proved:
                        self.replies = director_replies_1165(record, current=False)
                    out = self.run_pass()
                    self.assertEqual((len(out['resumed']), len(out['owed'])), (int(proved), int(not proved)))
                    entry = self.entries()['term_dir-old']
                    self.assertEqual((entry['state'], entry.get('recovered_handle')),
                                     ('verified', DIRECTOR_HANDLE_1165) if proved else ('held', None))

    def test_a_role_still_back_settles_an_entry_that_was_left_held(self):
        """#1178 a4.2: the same repair the other way, when the promotion's manifest could not be written."""
        self.relaunched()
        self.sealed('term_dir-old')
        self.analysts = {'ok': False, 'items': [], 'errors': [{'code': 'terminal_list_incomplete'}]}
        with patch.object(self.resume, 'save', side_effect=OSError('full disk')):
            self.assertEqual(self.run_pass()['owed'], [])
        self.assertEqual(self.entries()['term_dir-old']['state'], 'held')
        self.assertEqual(self.run_pass()['owed'], [])
        self.assertEqual(self.entries()['term_dir-old']['state'], 'verified')

    def test_a_role_that_owes_a_launch_does_not_leave_its_captured_entry_verified(self):
        """#1178 a4.2: a role that owes a launch keeps its own reason, and its entry follows it too."""
        record, _ = self.relaunched(current=False)
        self.rt.RoleRecords(self.store).change('lead', 'pod', lambda row: None, create=dict(
            record, **self.rt.placement('lead', 'pod'), terminal='term_lead-old'))
        self.sealed('term_lead-old')
        self.run_pass()
        manifest = self.resume.load('win-000000000416', root=self.manifests)
        manifest['entries'][0].update(state='verified', reason='resumed', recovered_handle='term_lead-new')
        self.resume.save(manifest, root=self.manifests)
        lead = self.saved(role='lead', project='pod', code='role_create_unverified', message='Lost reply.',
                          old_handle='term_lead-old', capture='win-000000000416')
        for key in ('terminal', 'run', 'fenced', 'associated'):
            lead.pop(key)
        self.state['boot_resume']['owed'] = [row for row in self.state['boot_resume']['owed'] if row['role'] != 'lead'] + [lead]
        out = self.run_pass()
        self.assertIn(('lead', 'role_create_unverified', 'term_lead-old'),
                      [(row['role'], row['code'], row['old_handle']) for row in out['owed']])
        entry = self.entries()['term_lead-old']
        self.assertEqual((entry['state'], entry['hold_reason']), ('held', 'role_create_unverified'))

    def test_an_entry_held_for_two_claims_is_not_settled_by_the_role_alone(self):
        """#1178 a4.2: a contested terminal is an outcome of its own, not a save that went missing."""
        self.live()
        self.sealed('term_dir-old')
        director = self.saved(code='started', terminal=DIRECTOR_HANDLE_1165, capture='win-000000000416')
        self.resume.reconcile_manifest_entries({
            'roles': {'items': [self.resume._boot_role_item(director, owed=False)]},
            'coordinators': {'items': [{'label': 'coordinator', 'status': 'back', 'old_handle': 'term_dir-old'}]},
        }, root=self.manifests)
        contested = self.entries()
        self.assertEqual(contested['term_dir-old']['hold_reason'], 'ambiguous_handle')
        self.marker(resumed=[director], pending_full_recovery=False, owed=[
            self.saved(role='lead', project='pod', old_handle='term_lead-old', capture=None)])
        claim = {'label': 'coordinator', 'status': 'back', 'old_handle': 'term_dir-old', 'fenced': True, 'associated': True}
        with patch('ce_coordinator_launch.recover_restored_coordinators',
                   return_value={'ok': True, 'state': 'ran', 'items': [claim], 'errors': []}):
            out = self.run_pass()
        self.assertEqual([row['role'] for row in out['resumed']], ['director'])
        self.assertEqual(self.entries(), contested)

    def test_a_promoted_entry_drops_the_reason_it_was_held_for(self):
        """#1178 a4.4"""
        record, _ = self.relaunched(current=False)
        self.sealed('term_dir-old')
        self.run_pass()
        entry = self.entries()['term_dir-old']
        self.assertEqual((entry['state'], entry['hold_reason']), ('held', 'run_current_mismatch'))
        self.assertTrue(entry['detail'])
        self.replies = director_replies_1165(record)
        self.run_pass()
        entry = self.entries()['term_dir-old']
        self.assertEqual((entry['state'], entry['reason']), ('verified', 'started'))
        self.assertNotIn('hold_reason', entry)
        self.assertNotIn('detail', entry)

    def test_an_unproved_role_captured_again_by_a_later_restart_is_not_back(self):
        self.live(current=False)
        self.sealed(DIRECTOR_HANDLE_1165)
        self.marker(owed=[self.saved()])
        out = self.run_pass()
        self.assertEqual((out['resumed'], out['owed'][0]['code']), ([], 'run_current_mismatch'))
        self.assertEqual(self.entries()[DIRECTOR_HANDLE_1165]['state'], 'held')


class ProvedRecoveryOutcomes1165Tests(unittest.TestCase):
    """#1165 Part 1a: the report, the verdict and the manifests count the same proved seats."""

    def summary(self, roles, coordinators=()):
        return {'ok': True, 'roles': {'items': list(roles)}, 'analysts': {'items': []},
                'coordinators': {'items': list(coordinators)}}

    def test_a_standing_role_without_both_proofs_is_held_everywhere(self):
        import ce_orca_maintenance as om

        director = {'role': 'director', 'label': 'Director', 'status': 'back', 'code': 'reconciled_live'}
        for proof, code in (({}, 'unfenced'), ({'fenced': True}, 'unassociated'),
                            ({'fenced': True, 'associated': False}, 'unassociated'),
                            ({'fenced': False, 'associated': True}, 'unfenced')):
            with self.subTest(proof=proof):
                summary = self.summary([dict(director, **proof)])
                report = om.format_seat_recovery_report(summary)
                self.assertIn('0 BACK, 1 HELD', report)
                self.assertIn(f'HELD Director ({code})', report)

    def test_a_shortened_report_still_names_the_held_seat_and_the_error(self):
        import ce_orca_maintenance as om

        summary = self.summary(
            [{'label': 'Director', 'status': 'held', 'code': 'run_holder_missing'}],
            [{'label': f'coordinator {n}', 'status': 'back', 'handle': f'term_c{n}', 'fenced': True, 'associated': True}
             for n in range(80)])
        summary['dead_rows'] = {'ok': False, 'state': 'failed', 'error': 'prune failed'}
        report = om.format_seat_recovery_report(summary, max_chars=400)
        self.assertIn('HELD Director (run_holder_missing)', report)
        self.assertIn('prune failed', report)

    def test_manifests_hold_unproved_and_contested_seats_and_keep_the_manual_disposition(self):
        import ce_orca_maintenance as om
        import ce_orca_resume as resume

        back = {'label': 'coordinator', 'status': 'back', 'code': 'already_live_idle'}
        held = {'role': 'lead', 'label': 'pod lead', 'status': 'held', 'code': 'run_holder_missing'}
        unproved = {'role': 'director', 'label': 'Director', 'status': 'back', 'code': 'reconciled_live'}
        cases = (
            # captured handle, its entry before, the summary, expected hold code, expected report count
            ('term_old', {}, self.summary([dict(unproved, old_handle='term_old', handle='term_new')]),
             'unfenced', '0 BACK, 1 HELD'),
            ('term_shared', {}, self.summary([dict(held, old_handle='term_shared')],
                                             [dict(back, old_handle='term_shared', handle='term_shared')]),
             'ambiguous_handle', '0 BACK, 2 HELD'),
            ('term_b', {}, self.summary([dict(held, old_handle='term_a', handle='term_c')],
                                        [dict(back, old_handle='term_b', handle='term_c')]),
             'ambiguous_handle', '0 BACK, 2 HELD'),
            ('term_c', {'state': 'verified', 'disposition': 'duplicate', 'recovered_handle': 'term_c'},
             self.summary([dict(held, old_handle='term_a', handle='term_c')],
                          [dict(back, old_handle='term_b', handle='term_c')]),
             'ambiguous_handle', '0 BACK, 2 HELD'),
            ('term_lead', {'state': 'verified', 'recovered_handle': 'term_lead'},
             self.summary([dict(held, old_handle='term_lead')]), 'run_holder_missing', '0 BACK, 1 HELD'),
        )
        for number, (handle, before, summary, code, count) in enumerate(cases):
            with self.subTest(number=number), tempfile.TemporaryDirectory() as tmp, \
                 patch.object(resume, '_directory', side_effect=lambda p, **kw: os.open(p, os.O_RDONLY | os.O_DIRECTORY)), \
                 patch.object(resume, '_OWNER_UID', os.getuid()):
                root = pathlib.Path(tmp) / 'orca-resume'
                root.mkdir(mode=0o700)
                window = 'win-000000000310'
                resume.capture({'id': window}, {'id': window, 'live_handles': [handle], 'old_runtime': 'rt-old'}, root=root)
                manifest = resume.load(window, root=root)
                manifest['ready'] = 'rt-after-restart'
                manifest['entries'][0].update(before)
                resume.save(manifest, root=root)
                resume.reconcile_manifest_entries(summary, root=root)
                entry = resume.load(window, root=root)['entries'][0]
                self.assertEqual((entry['state'], entry['reason'], entry['hold_reason']), ('held', 'manual_resume', code))
                self.assertNotIn('recovered_handle', entry)
                self.assertNotIn('disposition', entry)
                self.assertIn(count, om.format_seat_recovery_report(summary))


if __name__ == '__main__':
    unittest.main()
