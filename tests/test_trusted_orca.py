"""PES #158 migration, compatibility and retained-boundary fixtures; no live units."""
import contextlib
import dataclasses
import hashlib
import io
import json
import os
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import support
import om_context as context
import om_core as c
import om_browser_instances as I
import om_orca as orca
import om_settings
import om_manage
import om_policy as policy
import om_pm_api as pm
import om_secrets_broker as broker
import om_browser_ctl.peers as peers

# Reviewed 4.6.5 units with #194's independently reviewed MAIN process-view additions:
# PrivatePIDs for browser/display/session and the browser profile-check condition.
# All other boundaries retain their original pins; compare MAIN renders exactly.
UNCHANGED_UNITS = {
    # #681 MAIN state-gated download-mount-check and mandatory bind (mount unit dependency moves to committed drop-ins, msg_cfc65b06041e).
    'kit/templates/om-browser.service': '56c3f319af43a7678be30f85329e3f047710ac09edf1c3f69766510ed69706ba',
    # #787: Files Evidence adds one read-only reports bind to each controller's render.
    'kit/templates/om-browser-controller.service': 'a9455ce34e02e921fa71fd7b77513b4c0ad3155a39c1dabd6d4f9a8ced52e7c4',
    'kit/templates/om-browser-display.service': '9c13f799e61fd9bc58174cb2a45177c773f5e91a1947bf32bc2e8a337937d5a5',
    'kit/templates/om-browser-session.service': '226773d97cd1738a98cfd922096014a4114d176bb8eaf051db4ade00cc47c1a5',
    'kit/templates/om-secrets-broker@.service': '1d76c5ffb72a4b134f73a4c11d3432c1e780a0d5b32789730e7dc2e2b3e0aad2',
    # Reviewed round 5: ExecStopPost gets an isolated environment and the sealed home.
    'kit/templates/om-hermes.service': '17eafef74c5a66d5a02405bfa6bd7154097e637051602014ba54cdc5dc8c25cb',
    'kit/templates/om-hermes-broker@.service': '25aaf18eb46675837314b71d47d368f50361c87aec0ab69a70a5e036ca188626',
    'kit/templates/om-hermes-env.service': '4eb42a008de7bc9e7f34611e0d78c1d3385e06c80fef6bc4ba4126013d9c43e9',
    'kit/templates/om-gov-admission@.service': '5fac12bf4753220a395f19a7fefaaa02ddee34ed0b00de919e5e0b75711e0d76',
    'kit/templates/om-gov-credential@.service': '84e6e3a97349bd2b57dcd2fb165cf57cf460140e50ba84db49dcaf7ab97fd3a1',
    'kit/templates/om-telegram-relay.service': 'f01f731ad6c143933acb4fd3a0556bd573143aa1f1f68b117f440ef347bad6dd',
}


class RetainedBoundaryTests(unittest.TestCase):
    def test_independent_units_keep_reviewed_bytes(self):
        fb = om_settings.fallback_values()
        fb_home = pathlib.Path(fb['home'])
        fb_main = dataclasses.replace(
            I.MAIN,
            data=fb_home / '.local/share/om-browser',
            state=fb_home / '.local/state/om-browser',
            downloads=fb_home / 'Downloads/om-browser',
        )
        with patch.object(om_settings, 'core_snapshot', lambda: fb):
            for path, digest in UNCHANGED_UNITS.items():
                with self.subTest(path=path):
                    text = (support.ROOT / path).read_text()
                    if path.startswith('kit/templates/om-browser'):
                        text = I.render(text, fb_main)
                    else:
                        text = om_settings.render_unit_template(text)
                    self.assertEqual(hashlib.sha256(text.encode()).hexdigest(), digest)
        # Also verify active deployment settings substitute cleanly on both browser and non-browser units.
        active_browser = I.render((support.ROOT / 'kit/templates/om-browser.service').read_text(), I.MAIN)
        self.assertIn(f'{c.HOME}/Downloads/om-browser', active_browser)
        active_audit = om_settings.render_unit_template(
            (support.ROOT / 'kit/templates/om-project-audit.service').read_text()
        )
        self.assertIn(f'User={c.OWNER}', active_audit)
        active_relay = om_settings.render_unit_template(
            (support.ROOT / 'kit/templates/om-telegram-relay.service').read_text()
        )
        self.assertIn('User=om-telegram', active_relay)
        self.assertNotIn(f'User={c.OWNER}', active_relay)

    def test_old_and_new_orca_are_agents_without_owner_default_or_audience_shortcuts(self):
        cgroup='0::/om.slice/om-workloads.slice/orca-serve.service'
        for nnp,mode in ((0,context.ORCA_OWNER),(1,context.ORCA_CONFINED)):
            with self.subTest(nnp=nnp):
                self.assertEqual(context.classify(cgroup,nnp,1000),mode)
                data=['Uid: 1000 1000 1000 1000\nNoNewPrivs: '+str(nnp),cgroup]
                with patch.object(broker.pathlib.Path,'read_text',side_effect=data), \
                     patch.object(broker.pwd,'getpwnam',return_value=Mock(pw_uid=1000)):
                    facts=broker.facts(123,1000)
                self.assertEqual(pm.principal(facts['mode'],cgroup),pm.ORCA_AGENT)
                self.assertNotIn(pm.ORCA_AGENT,pm.OWNERS)
                self.assertNotIn(pm.ORCA_AGENT,pm.OPERATIONS['pm.confirm'][2])
                self.assertIn(pm.ORCA_AGENT,pm.OPERATIONS['pm.propose'][2])
                self.assertEqual(broker.audiences(mode),broker.CODING_ONLY)
                self.assertEqual(peers.principal_of({'uids':[1000]*4,'no_new_privileges':nnp,
                                                   'cgroup':cgroup},{c.OWNER:1000}), 'orca_agent')
        for fake in ('0::/user.slice/orca-serve.service',
                     '0::/om.slice/om-workloads.slice/other.service/orca-serve.service'):
            self.assertNotEqual(context.classify(fake,0,1000),context.ORCA_OWNER)


class ExecutionDiagnosticsTests(unittest.TestCase):
    def test_exit_guidance_tracks_orca_and_preserves_other_contexts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=pathlib.Path(tmp);proc=root/'123';(proc/'ns').mkdir(parents=True)
            (proc/'cwd').symlink_to(root);(proc/'ns/mnt').symlink_to('fixture-namespace')
            (proc/'mountinfo').write_text('')
            for nnp,cgroup in ((0,'/om.slice/om-workloads.slice/orca-serve.service'),
                               (1,'/om.slice/om-workloads.slice/orca-serve.service'),
                               (0,'/user.slice/session-1.scope'),(1,'/om.slice/om-agent-fixture.service')):
                with self.subTest(nnp=nnp,cgroup=cgroup):
                    (proc/'status').write_text('Name: fixture\nUid: 1000 1000 1000 1000\nNoNewPrivs: '+str(nnp)+'\n')
                    (proc/'cgroup').write_text('0::'+cgroup)
                    facts=context.inspect(123,root)
                    self.assertNotIn('error',facts)
                    hint=facts['exit_hint']
                    if 'orca-serve' in cgroup:
                        self.assertIn('close this Orca terminal shell',hint)
                        self.assertIn('does not return to an owner SSH session',hint)
                        self.assertNotIn('return to the outer shell',hint)
                        self.assertIn('remains confined' if nnp else 'trusted-owner execution',hint)
                    else:
                        self.assertEqual(hint,'Run exit or press Ctrl+D to return to the outer shell. This does not remove restrictions in-place.'
                                         if nnp else 'No nested OS sandbox established; exit may close this SSH session.')

    def test_pending_marker_does_not_override_observed_trust_or_generation(self):
        st={'inspected':True,'service':{'ActiveState':'active','InvocationID':'inv1'},'context':{'no_new_privileges':0},
            'namespace_init':None,'namespace_problem':None,
            'pending_activation':{'staged_at':'2026-10-17T00:00:00','generation':'new'}}
        matching={'state':'CURRENT','disk':'new','expected':'new','active':True,
                  'running':{'generation':'new','active':True,'invocation_id':'inv1'}}
        with patch.object(orca,'policy_state',return_value=matching),patch('om_orca_update.verify_policy_files'):
            notice=orca.pending_notice(st)
        self.assertIn('STALE ACTIVATION MARKER',notice);self.assertIn('no restart is needed',notice)
        self.assertIn('reconcile apply',notice)
        self.assertNotIn('still uses the previous policy',notice)
        # Fallback MainPID context (server_pid failed) must never read as stale or trusted.
        with patch.object(orca,'policy_state',return_value=matching):
            fallback=orca.pending_notice(dict(st,namespace_init='unknown',namespace_problem='no Orca child'))
        self.assertNotIn('STALE ACTIVATION MARKER',fallback)
        self.assertIn('could not be inspected',fallback)
        # Invocation switch between status and policy_state must not read as stale.
        switched={'state':'CURRENT','disk':'new','expected':'new','active':True,
                  'running':{'generation':'new','active':True,'invocation_id':'inv2'}}
        mismatched={'state':'CURRENT','disk':'other','expected':'other','active':True,
                    'running':{'generation':'other','active':True,'invocation_id':'inv1'}}
        for bad in (switched, mismatched, {'state':'CURRENT'}, {'state':'NOT_TESTED'}):
            with self.subTest(policy=bad), patch.object(orca,'policy_state',return_value=bad):
                notice=orca.pending_notice(st)
            self.assertNotIn('STALE ACTIVATION MARKER',notice)
            self.assertIn('live marker retirement is blocked',notice)
            self.assertNotIn('still uses the previous policy',notice)
        with patch.object(orca,'policy_state',return_value=switched):
            self.assertIn('report different InvocationIDs',orca.pending_notice(st))
        with patch.object(orca,'policy_state',return_value=dict(matching,state='PENDING_ACTIVATION')):
            self.assertIn('PENDING ACTIVATION',orca.pending_notice(st))
        st['context']={'no_new_privileges':1}
        self.assertIn('PENDING ACTIVATION',orca.pending_notice(st))
        st['context']={'error':'not visible'}
        self.assertIn('could not be inspected',orca.pending_notice(st))
        st['service']['ActiveState']='inactive'
        self.assertIn('next start',orca.pending_notice(st))

    def test_doctor_separates_loaded_policy_pending_runtime_and_failed_activation(self):
        import om_doctor
        base={'inspected':True,'errors':[],'detail':'','scope':orca.SCOPE}
        rows=om_doctor.orca_execution_rows(base)
        self.assertEqual(rows[0][:2],('PASS','orca-owner-runtime'))
        self.assertIn('trusted-owner',rows[0][2])
        pending=dict(base,limitations=['ACTIVATION PENDING: old runtime has NNP=1.'])
        self.assertEqual(om_doctor.orca_execution_rows(pending)[1][:2],('WARN','orca-running-owner'))
        failed=dict(base,errors=['Running Orca process is still confined.'])
        self.assertEqual(om_doctor.orca_execution_rows(failed)[0][0],'FAIL')
        unknown=dict(base,inspected=False,detail='cannot inspect')
        self.assertEqual(om_doctor.orca_execution_rows(unknown)[0][0],'NOT_TESTED')

    def test_preflight_reports_the_actual_trusted_or_pending_orca_context(self):
        import om_preflight
        for mode,note in ((context.ORCA_OWNER,'Owner sudo; real HOME'),
                          (context.ORCA_CONFINED,'Privilege escalation disabled by NNP')):
            with patch.object(context,'inspect',return_value={'mode':mode,'local_privilege_note':note}), \
                 patch.object(om_preflight,'capture',return_value=(1,'')), \
                 patch.object(om_preflight.shutil,'disk_usage',return_value=Mock(total=0)):
                rows=om_preflight.checks('dev',offline=True)
            row=next(row for row in rows if row['check']=='execution-context')
            self.assertEqual(row,{'status':'PASS','check':'execution-context','detail':mode+'; '+note})


class TrustMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        root=pathlib.Path(self.temp.name);self.home=root/'home';self.home.mkdir()
        self.drop=root/'dropins';self.drop.mkdir();self.unit=root/'orca-serve.service'
        self.unit.write_bytes(orca.unit_text().encode())
        self.backup=root/'rollback';self.pending=root/'pending.json'
        app=root/'opt/current/AppRun';app.parent.mkdir(parents=True);app.write_text('fixture')
        self.cfg={'repos':['demo'],'writable_profiles':['.cache']}
        fixed=pathlib.Path('/home/j3w1')
        frozen=(support.ROOT/'tests/fixtures/orca-4.6.5/10-om-security.conf').read_text()
        self.assertEqual(hashlib.sha256(frozen.encode()).hexdigest(),
                         'db4f59b0d0dd16edab4363a16a7e91032219c6f9263734ccc975487dd39393d7')
        self.old={policy.INVARIANT_FILE:frozen,
                  policy.RUNTIME_FILE:('[Service]\nBindPaths='+str(fixed/'.local/state/ce-devbox/orca-bin')+':'+
                                       str(fixed/'.local/bin')+'\n'+''.join('ReadWritePaths='+str(fixed/p)+'\n'
                                       for p in ('.orca','.local/share/pki','.local/state/ce-devbox/orca-bin'))),
                  policy.PROJECT_FILE:'[Service]\n'+''.join('ReadWritePaths='+v+'\n'
                                                           for v in policy.agent_paths(self.cfg,self.home))}
        for name,text in self.old.items():(self.drop/name).write_text(text)
        self.unrelated=self.drop/'90-owner.conf';self.unrelated.write_text('[Service]\nLimitNOFILE=1048576\n')
        self.commands=[]
        stack=contextlib.ExitStack();self.addCleanup(stack.close)
        stack.enter_context(patch('om_orca_window._service',return_value={'ActiveState':'inactive','MainPID':'0','ControlGroup':''}))
        stack.enter_context(patch('om_orca_window._write_once'))
        self.ledger=root/'install-files.json'
        stack.enter_context(patch.object(om_manage,'STATE',self.ledger))
        stack.enter_context(patch.object(om_manage,'ROLLBACK',self.backup))
        for name,value in (('HOME',self.home),('DROP',self.drop),('UNIT',self.unit),('ROLLBACK',self.backup),
                           ('PENDING',self.pending),('ORCA_ROOT',root/'opt')):
            stack.enter_context(patch.object(orca,name,value))
        stack.enter_context(patch.object(orca,'require_host'))
        stack.enter_context(patch.object(orca,'_guard'))
        stack.enter_context(patch.object(orca,'config',return_value=self.cfg))
        stack.enter_context(patch.object(orca,'management',return_value=contextlib.nullcontext()))
        stack.enter_context(patch.object(orca,'lock',return_value=contextlib.nullcontext()))
        stack.enter_context(patch.object(orca,'lifecycle_guard'))
        stack.enter_context(patch.object(orca,'user_dir',side_effect=lambda p:p.mkdir(parents=True,exist_ok=True)))
        stack.enter_context(patch.object(orca,'uidgid',return_value=(os.getuid(),os.getgid())))
        stack.enter_context(patch.object(orca,'run',side_effect=lambda a,**kw:self.commands.append(a)))
        stack.enter_context(patch.object(orca,'capture',side_effect=lambda a,**kw:self.commands.append(a) or (0,'active')))
        self.real_status=orca.status
        self.status=stack.enter_context(patch.object(orca,'status',return_value={'inspected':True,'errors':[],'detail':''}))
        self.output=stack.enter_context(contextlib.redirect_stdout(io.StringIO()))

    def test_stock_unit_is_adopted_and_next_release_changes_without_replace(self):
        with patch.object(om_manage,'confirm',side_effect=AssertionError('CE output asked for REPLACE')):
            orca.stage()
            old=self.unit.read_text()
            self.assertEqual(json.loads(self.ledger.read_text())[str(self.unit)],hashlib.sha256(old.encode()).hexdigest())
            new=old+'# next reviewed release\n'
            with patch.object(orca,'_unit_template',return_value=new):orca.stage()
        self.assertEqual(self.unit.read_text(),new)
        self.assertEqual(json.loads(self.ledger.read_text())[str(self.unit)],hashlib.sha256(new.encode()).hexdigest())

    def test_forward_and_prior_start_do_not_mutate_project_policy(self):
        import om_orca_update as update
        native_atomic = orca._native_atomic
        native_unlink = pathlib.Path.unlink
        for expected in ('v1.4.248', 'v1.4.230'):
            with self.subTest(expected=expected):
                effects = []
                def policy_path(path):
                    path = pathlib.Path(path)
                    return path in (self.unit, self.ledger) or path.parent == self.drop or path.is_relative_to(self.backup)
                def write(path, text, mode=0o644):
                    if policy_path(path): effects.append(('write', str(path)))
                    return native_atomic(path, text, mode)
                def unlink(path, *args, **kwargs):
                    if policy_path(path): effects.append(('unlink', str(path)))
                    return native_unlink(path, *args, **kwargs)
                def command(argv, **kwargs):
                    if argv[:2] == ['systemctl', 'daemon-reload']:
                        effects.append(('daemon-reload', 'orca-serve.service'))
                journal = {'id': 'a' * 32, 'policy': {}, 'old_invocation': 'old', 'previous': 'v1.4.230'}
                # Native observation/start ports are synthetic. Reconcile,
                # project-policy generation and managed_write are REAL here.
                with patch.object(update, 'assert_policy'), patch.object(update, 'authorize_start'), \
                        patch.object(update, 'revoke_start'), patch.object(update, 'checked_command'), \
                        patch.object(update, 'health', return_value={'server': 'PASS'}), \
                        patch.object(orca, 'record_generation'), \
                        patch.object(orca, 'capture', return_value=(3, 'inactive')), \
                        patch.object(orca, 'run', side_effect=command), \
                        patch.object(orca, '_native_atomic', side_effect=write), \
                        patch.object(om_manage, 'atomic', side_effect=write), \
                        patch.object(pathlib.Path, 'unlink', autospec=True, side_effect=unlink):
                    update.start_and_validate(journal, expected)
                self.assertEqual(effects, [], 'post-stop forward/prior start must only verify project policy')

    def test_real_unit_hand_edit_requires_replace_and_keeps_policy_and_ledger(self):
        orca.stage();before=self.ledger.read_bytes()
        self.unit.write_text('owner unit edit\n')
        with patch.object(om_manage,'confirm',side_effect=ValueError('needs REPLACE')) as confirm, \
             contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(ValueError,'needs REPLACE'):orca.stage()
        self.assertEqual(confirm.call_args.args[1],'REPLACE')
        self.assertEqual(self.unit.read_text(),'owner unit edit\n')
        self.assertEqual(self.ledger.read_bytes(),before)

    def test_pre_reconcile_config_recognises_previous_generated_projects(self):
        previous=dict(self.cfg)
        orca.remember_legacy_project_policy(previous)
        self.cfg['repos']=['demo','new-repo'];self.cfg['writable_profiles']=['.cache','evidence']
        with patch.object(orca,'confirm',side_effect=AssertionError('CE config change asked for REPLACE')):
            orca.stage()
        self.assertFalse((self.drop/policy.PROJECT_FILE).exists())

    def test_pre_reconcile_provenance_survives_failed_stage_and_config_changed_retry(self):
        previous=dict(self.cfg)
        orca.remember_legacy_project_policy(previous)
        before=self.ledger.read_bytes()
        self.cfg['repos']=['demo','new-repo'];self.cfg['writable_profiles']=['.cache','evidence']
        self.status.return_value={'inspected':True,'errors':['bad policy'],'detail':''}
        with self.assertRaisesRegex(ValueError,'Trusted-owner policy rejected'):orca.stage()
        self.assertEqual(self.ledger.read_bytes(),before)
        self.assertEqual((self.drop/policy.PROJECT_FILE).read_text(),self.old[policy.PROJECT_FILE])
        self.assertEqual(self._integrity(),([],False),'the restored file and record agree')
        self.status.return_value={'inspected':True,'errors':[],'detail':''}
        with patch.object(orca,'confirm',side_effect=AssertionError('retry lost CE provenance')):orca.stage()
        self.assertFalse((self.drop/policy.PROJECT_FILE).exists())
        self.assertNotIn(str(self.drop/policy.PROJECT_FILE),json.loads(self.ledger.read_text()))
        self.assertEqual(self._integrity(),([],False))

    def _integrity(self):
        """The real om_kit.integrity over this fixture's ledger and an empty, owned installed tree."""
        import os
        import om_kit
        installed=pathlib.Path(self.temp.name)/'installed';installed.mkdir(exist_ok=True)
        (installed/om_kit.MANIFEST_FILE).write_text('{}')
        with patch.object(om_kit,'INSTALL_FILES',self.ledger),patch.object(om_kit,'INSTALLED_OWNER',os.getuid()):
            return om_kit.integrity(root=installed)

    def test_retired_project_record_leaves_with_its_file_and_integrity_stays_clean(self):
        other=self.home/'generated.conf';other.write_text('unrelated generated\n')
        other_digest=hashlib.sha256(other.read_bytes()).hexdigest()
        self.ledger.write_text(json.dumps({str(other):other_digest})+'\n')
        orca.remember_legacy_project_policy(dict(self.cfg))
        project=str(self.drop/policy.PROJECT_FILE)
        self.assertIn(project,json.loads(self.ledger.read_text()))
        self.cfg['repos']=['demo','new-repo']
        with patch.object(orca,'confirm',side_effect=AssertionError('CE output asked for REPLACE')), \
             patch.object(om_manage,'confirm',side_effect=AssertionError('CE output asked for REPLACE')):
            orca.stage()
            ledger=json.loads(self.ledger.read_text())
            self.assertFalse([n for n in policy.RETIRED_ORCA_DROPINS if str(self.drop/n) in ledger])
            self.assertEqual(ledger[str(other)],other_digest)
            self.assertEqual(ledger[str(self.unit)],hashlib.sha256(self.unit.read_bytes()).hexdigest())
            self.assertEqual(self._integrity(),([],False))
            orca.stage()    # a rerun after success finds nothing retired left to record
        self.assertEqual(self._integrity(),([],False))
        # The check is live: a real edit of a recorded file is still reported.
        self.unit.write_text('owner unit edit\n')
        self.assertEqual(self._integrity(),(['Managed configuration changed: '+str(self.unit)],False))

    def test_edited_project_list_is_never_adopted(self):
        path=self.drop/policy.PROJECT_FILE;path.write_text('owner project edit\n')
        orca.remember_legacy_project_policy(self.cfg)
        self.assertFalse(self.ledger.exists())
        with patch.object(orca,'confirm',side_effect=ValueError('needs REPLACE')), \
             contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(ValueError,'needs REPLACE'):orca.stage()
        self.assertEqual(path.read_text(),'owner project edit\n')
        self.assertEqual(self.commands,[])

    def test_pre_reconcile_adoption_refuses_symlinked_dropin_directory(self):
        link=self.home/'redirected-dropins';link.symlink_to(self.drop,target_is_directory=True)
        before=(self.drop/policy.PROJECT_FILE).read_bytes()
        with patch.object(orca,'DROP',link),self.assertRaisesRegex(ValueError,'directory symlink'):
            orca.remember_legacy_project_policy(self.cfg)
        self.assertEqual((self.drop/policy.PROJECT_FILE).read_bytes(),before)
        self.assertFalse(self.ledger.exists());self.assertEqual(self.commands,[])

    def test_stage_removes_only_legacy_policy_with_rollback_and_no_tool_or_session_changes(self):
        local=self.home/'.local/bin';local.mkdir(parents=True)
        tool=local/'codex';tool.write_text('owner command')
        login=self.home/'.local/state/codex/auth.json';login.parent.mkdir(parents=True);login.write_text('fixture login')
        with patch.object(orca,'confirm',side_effect=AssertionError('known generated policy asked for REPLACE')):
            orca.stage()
        for name,text in self.old.items():
            self.assertFalse((self.drop/name).exists())
            self.assertEqual(next(self.backup.glob('orca-*/'+name)).read_text(),text)
        self.assertEqual(self.unrelated.read_text(),'[Service]\nLimitNOFILE=1048576\n')
        self.assertEqual(tool.read_text(),'owner command');self.assertEqual(login.read_text(),'fixture login')
        self.assertFalse((self.home/'.local/state/om/orca-bin').exists())
        self.assertTrue(self.pending.is_file())
        self.assertFalse(any(a[:2] in (['systemctl','restart'],['systemctl','start'],['systemctl','stop']) for a in self.commands))
        self.status.assert_called_with(check_running=False)

    def test_failed_effective_validation_restores_removed_files_and_keeps_evidence(self):
        self.status.return_value={'inspected':True,'errors':['NoNewPrivileges=yes'],'detail':''}
        with self.assertRaisesRegex(ValueError,'Trusted-owner policy rejected'):orca.stage()
        for name,text in self.old.items():self.assertEqual((self.drop/name).read_text(),text)
        self.assertTrue(list(self.backup.glob('orca-*')))
        self.assertFalse(self.pending.exists())
        self.assertFalse(self.ledger.exists(),'a failed stage must also roll back provenance adoption')
        self.assertEqual(self.commands[-1],['systemctl','daemon-reload'])

    def test_unknown_edited_legacy_file_requires_replace_before_any_effect(self):
        path=self.drop/policy.INVARIANT_FILE;path.write_text('owner edit')
        with contextlib.redirect_stderr(io.StringIO()),patch.object(orca,'confirm',side_effect=ValueError('needs REPLACE')):
            with self.assertRaisesRegex(ValueError,'needs REPLACE'):orca.stage()
        self.assertEqual(path.read_text(),'owner edit');self.assertEqual(self.commands,[])
        self.assertFalse(self.pending.exists())

    def test_symlinked_policy_is_refused_without_following_or_replacing_it(self):
        path=self.drop/policy.PROJECT_FILE;path.unlink();path.symlink_to(self.unrelated)
        with self.assertRaisesRegex(ValueError,'symlink'):orca.stage()
        self.assertTrue(path.is_symlink())
        self.assertEqual(self.unrelated.read_text(),'[Service]\nLimitNOFILE=1048576\n')
        self.assertEqual(self.commands,[])

    def test_missing_legacy_pts_state_is_a_noop_for_the_fixed_orca_unit(self):
        import os
        import om_owner_pts as pts
        absent=self.home/'no-legacy-pts'
        with patch.object(pts,'BASE',absent),patch.object(pts,'TRUSTED_UID',os.getuid()), \
             patch.object(pts,'unmount',side_effect=AssertionError('nothing to unmount')):
            pts.cleanup('orca-serve.service')
        self.assertFalse(absent.exists())
        self.assertEqual(self.commands,[])

    def test_activation_cleans_only_the_retired_orca_pts_after_start(self):
        self.pending.write_text('{"generation":"new"}')
        events=[]
        self.status.side_effect=lambda **kw:events.append('verify-live' if kw.get('allow_pending') is False else 'preflight') or {'inspected':True,'errors':[]}
        def run(cmd,**kwargs):
            self.commands.append(cmd)
            if 'cleanup' in cmd:
                self.assertFalse(self.pending.exists());events.append('cleanup')
        with patch.object(orca,'run',side_effect=run), \
             patch.object(orca,'latest_ready',side_effect=lambda:events.append('ready') or {}), \
             patch.object(orca,'record_generation',side_effect=lambda action:events.append('record')):
            orca.activate_now()
        self.assertEqual(events,['preflight','ready','verify-live','record','cleanup'])
        restart=self.commands.index(['systemctl','restart','orca-serve.service'])
        cleanup=next(i for i,cmd in enumerate(self.commands) if 'cleanup' in cmd)
        self.assertGreater(cleanup,restart)
        self.assertEqual(self.commands[cleanup],['/usr/bin/nsenter','--mount=/proc/1/ns/mnt','--',
                         '/usr/bin/python3','-I','/usr/local/lib/om/bin/om-owner-pts',
                         'cleanup','orca-serve.service'])

    def test_failed_legacy_pts_cleanup_warns_after_verified_activation(self):
        for error in (ValueError('legacy state retained'),subprocess.CalledProcessError(1,['cleanup']),OSError('unmount refused')):
            with self.subTest(error=type(error).__name__):
                self.pending.write_text('{"generation":"new"}')
                def run(cmd,**kwargs):
                    if 'cleanup' in cmd:raise error
                with patch.object(orca,'run',side_effect=run),patch.object(orca,'record_generation') as record, \
                     patch.object(orca,'latest_ready',return_value={'runtimeId':'verified'}):
                    self.assertEqual(orca.activate_now(),{'runtimeId':'verified'})
                self.assertFalse(self.pending.exists());record.assert_called_once_with('restart')
        self.assertIn('Orca activation verified; legacy PTY cleanup failed',self.output.getvalue())
        self.assertIn('Inspect: sudo ls -la /run/om-owner-pts/orca-serve.service',self.output.getvalue())

    def test_failed_trusted_activation_keeps_pending_generation(self):
        self.pending.write_text('{"generation":"new"}')
        self.status.side_effect=[{'inspected':True,'errors':[],'detail':''},
                                 {'inspected':True,'errors':['still confined'],'detail':''}]
        with patch.object(orca,'latest_ready',return_value={}),patch.object(orca,'record_generation') as record:
            with self.assertRaisesRegex(ValueError,'activation not verified'):orca.activate_now()
        self.assertTrue(self.pending.exists());record.assert_not_called()
        self.assertFalse(any('cleanup' in cmd for cmd in self.commands))

    def test_stale_pending_marker_proof_and_reconcile_paths(self):
        import om_core, om_orca_update as update, om_orca_window, syslog
        gen='c14bb8916127d723'; inv='inv1'
        marker={'schema_version':1,'staged_at':'2026-11-28T08:59:11','generation':gen}
        good_st={'inspected':True,'errors':[],'service':{'ActiveState':'active','InvocationID':inv},
                 'context':{'no_new_privileges':0},'namespace_init':None,'namespace_problem':None,
                 'pending_activation':marker,'scope':orca.SCOPE}
        good_pol={'state':'CURRENT','disk':gen,'expected':gen,'active':True,
                  'running':{'generation':gen,'active':True,'invocation_id':inv}}
        self.assertEqual(orca.stale_pending_marker(good_st,good_pol),marker)
        for label,st,pol in [
            ('unknown',dict(good_st,pending_activation={'state':'unknown'}),good_pol),
            ('inactive',dict(good_st,service={'ActiveState':'inactive','InvocationID':inv}),good_pol),
            ('uninspected',dict(good_st,inspected=False),good_pol),
            ('errors',dict(good_st,errors=['bad']),good_pol),
            ('server-unknown',dict(good_st,namespace_init='unknown'),good_pol),
            ('namespace-problem',dict(good_st,namespace_problem='no Orca child'),good_pol),
            ('inv-missing',dict(good_st,service={'ActiveState':'active'}),good_pol),
            ('inv-empty',dict(good_st,service={'ActiveState':'active','InvocationID':''}),
             dict(good_pol,running={'generation':gen,'active':True,'invocation_id':''})),
            ('inv-switch',good_st,dict(good_pol,running={'generation':gen,'active':True,'invocation_id':'inv2'})),
            ('nnp-1',dict(good_st,context={'no_new_privileges':1}),good_pol),
            ('nnp-bool',dict(good_st,context={'no_new_privileges':False}),good_pol),
            ('ctx-err',dict(good_st,context={'no_new_privileges':0,'error':'EACCES'}),good_pol),
            ('pending',good_st,dict(good_pol,state='PENDING_ACTIVATION')),
            ('not-tested',good_st,dict(good_pol,state='NOT_TESTED')),
            ('drift',good_st,dict(good_pol,state='DRIFT')),
            ('running-mismatch',good_st,dict(good_pol,running={'generation':'other','active':True,'invocation_id':inv})),
            ('disk-mismatch',good_st,dict(good_pol,disk='other')),
            ('expected-mismatch',good_st,dict(good_pol,expected='other')),
            ('running-missing',good_st,{'state':'CURRENT'}),
            ('policy-inactive',good_st,dict(good_pol,active=False)),
        ]:
            with self.subTest(proof=label):
                self.assertIsNone(orca.stale_pending_marker(st,pol))

        # Real status() fallback MainPID context when server_pid fails is rejected even with NNP=0 and matching InvocationID.
        self.pending.write_text(json.dumps(marker))
        props=f'LoadState=loaded\nActiveState=active\nInvocationID={inv}\nMainPID=4242\nNoNewPrivileges=no'
        with patch.object(orca,'status',self.real_status), \
             patch.object(orca,'capture',return_value=(0,props)), \
             patch.object(orca,'orca_runtime_violations',return_value=[]), \
             patch.object(update,'server_pid',side_effect=ValueError('no Orca child')), \
             patch('om_context.inspect',return_value={'pid':4242,'euid':os.getuid(),'no_new_privileges':0}):
            real_fallback=orca.status()
        self.assertEqual(real_fallback['service']['InvocationID'],inv)
        self.assertEqual(real_fallback['namespace_init'],'unknown')
        self.assertIsNone(orca.stale_pending_marker(real_fallback,good_pol))

        # Malformed non-object generation records produce existing start-time fallback or NOT_TESTED without AttributeError.
        gen_file=pathlib.Path(self.temp.name)/'orca-generation.json'
        facts={'InvocationID':inv,'ActiveState':'active','MainPID':'4242','ActiveEnterTimestampMonotonic':'10000000'}
        for raw in ('[]','[1]','"bad"','123','true','null','{"invocation_id":"inv1","generation":123}'):
            with self.subTest(malformed_generation=raw):
                gen_file.write_text(raw)
                with patch.object(orca,'GENERATION',gen_file), \
                     patch.object(orca,'_policy_mtime_monotonic',return_value=5.0), \
                     patch.object(orca,'disk_generation',return_value=gen):
                    rg=orca.running_generation(facts)
                self.assertEqual((rg['generation'],rg['basis']),(gen,'start-time'))
                with patch.object(orca,'GENERATION',gen_file), \
                     patch.object(orca,'_policy_mtime_monotonic',return_value=20.0), \
                     patch.object(orca,'disk_generation',return_value=gen):
                    rg=orca.running_generation(facts)
                self.assertEqual((rg['generation'],rg['basis']),(None,None))

        lock_file=str(pathlib.Path(self.temp.name)/'orca.lock')
        real_lstat=pathlib.Path.lstat
        root_owned=lambda st: os.stat_result([st[0],st[1],st[2],st[3],0,0,*st[6:]])
        self.pending.write_text(json.dumps(marker))
        self.status.return_value=good_st
        with patch.object(orca,'policy_state',return_value=good_pol) as pol_mock, \
             patch.object(om_core,'config',return_value=self.cfg), \
             patch.object(update,'HOME',self.home), \
             patch.object(update,'capture',return_value=(0,'')) as dropin_cap, \
             patch.object(pathlib.Path,'lstat',autospec=True,
                          side_effect=lambda p: root_owned(real_lstat(p)) if (p==self.unit or p.parent==self.drop) else real_lstat(p)), \
             patch.object(orca,'maintenance_hold',return_value={'line':'fixture'}), \
             patch.object(syslog,'openlog'), patch.object(syslog,'syslog') as log:
            with patch.object(orca,'management') as mgmt:
                out=io.StringIO()
                with contextlib.redirect_stdout(out):self.assertEqual(orca.main(['reconcile']),0)
                self.assertIn('PLAN ONLY',out.getvalue());self.assertIn(gen,out.getvalue())
                self.assertIn('reconcile apply',out.getvalue())
                out=io.StringIO()
                with contextlib.redirect_stdout(out):self.assertEqual(orca.main(['status']),0)
                self.assertIn('STALE ACTIVATION MARKER',out.getvalue())
                self.assertIn('reconcile apply',out.getvalue())
            self.assertTrue(self.pending.exists());mgmt.assert_not_called();log.assert_not_called()

            # Loaded overrides block the offer in status and plan and leave the marker on apply.
            dropin_cap.return_value=(0,'/etc/systemd/system/orca-serve.service.d/99-override.conf')
            for action in ('status','reconcile'):
                out=io.StringIO()
                with contextlib.redirect_stdout(out):self.assertEqual(orca.main([action]),0)
                self.assertIn('loaded drop-ins could not be verified',out.getvalue())
                self.assertNotIn('reconcile apply',out.getvalue())
            with patch.object(update,'LOCK',lock_file), patch.object(orca,'management',update.management), \
                 patch.object(orca,'write_policy') as wp, \
                 self.assertRaisesRegex(ValueError,'Unexpected or unreadable Orca service drop-ins'):
                orca.main(['reconcile','apply'])
            self.assertTrue(self.pending.exists());wp.assert_not_called();log.assert_not_called()
            dropin_cap.return_value=(0,'')

            with patch.object(update,'LOCK',lock_file), patch.object(orca,'management',update.management), \
                 patch.object(orca,'_policy_check',side_effect=ValueError('final policy check refused')), \
                 self.assertRaisesRegex(ValueError,'final policy check refused'):
                orca.main(['reconcile','apply'])
            self.assertTrue(self.pending.exists());log.assert_not_called()

            with patch.object(update,'LOCK',lock_file), patch.object(orca,'management',update.management), \
                 patch.object(update,'lock',wraps=update.lock) as lock_spy, \
                 patch.object(orca,'write_policy',side_effect=AssertionError('must not rewrite policy')), \
                 patch.object(orca,'confirm',side_effect=AssertionError('must not ask DRAINED')), \
                 patch.object(orca,'owner_admin',side_effect=AssertionError('must not require owner_admin')):
                out=io.StringIO()
                with contextlib.redirect_stdout(out):self.assertEqual(orca.main(['reconcile','apply']),0)
            self.assertFalse(self.pending.exists())
            lock_spy.assert_called_once_with(lock_file)
            log.assert_called_once();self.assertIn(gen,log.call_args.args[1]);self.assertIn(gen,out.getvalue())
            self.assertFalse(any(a[:2] in (['systemctl','restart'],['systemctl','stop'],['systemctl','start']) for a in self.commands))

            for label,raw,st,pol,exc in [
                ('pending',json.dumps({'generation':gen}),good_st,dict(good_pol,state='PENDING_ACTIVATION'),ValueError),
                ('mismatch',json.dumps({'generation':'old-gen'}),good_st,good_pol,ValueError),
                ('server-unknown',json.dumps({'generation':gen}),dict(good_st,namespace_init='unknown'),good_pol,ValueError),
                ('inv-switch',json.dumps({'generation':gen}),good_st,dict(good_pol,running={'generation':gen,'active':True,'invocation_id':'inv2'}),ValueError),
                ('nnp-1',json.dumps({'generation':gen}),dict(good_st,context={'no_new_privileges':1}),good_pol,ValueError),
                ('ctx-err',json.dumps({'generation':gen}),dict(good_st,context={'error':'EACCES'}),good_pol,ValueError),
                ('not-tested',json.dumps({'generation':gen}),good_st,dict(good_pol,state='NOT_TESTED'),ValueError),
                ('malformed','{"generation":',good_st,good_pol,om_orca_window.Unknown),
            ]:
                with self.subTest(refuse=label):
                    self.pending.write_text(raw);self.status.return_value=st;pol_mock.return_value=pol;log.reset_mock()
                    with patch.object(orca,'write_policy') as wp, self.assertRaises(exc):
                        orca.reconcile(apply=True)
                    self.assertTrue(self.pending.exists());wp.assert_not_called();log.assert_not_called()

    def test_stale_record_needs_start_time_proof_to_offer_live_retirement(self):
        import om_orca_update as update
        marker={'generation':'staged'}
        inv='live-invocation'
        gen_file=pathlib.Path(self.temp.name)/'orca-generation.json'
        gen_file.write_text(json.dumps({'generation':marker['generation'],'invocation_id':'old-invocation'}))
        self.pending.write_text(json.dumps(marker))
        self.status.return_value={'inspected':True,'errors':[],'scope':orca.SCOPE,
                                  'service':{'ActiveState':'active','InvocationID':inv},
                                  'context':{'no_new_privileges':0},'pending_activation':marker}
        facts={'InvocationID':inv,'ActiveState':'active','ActiveEnterTimestampMonotonic':'10000000'}
        with patch.object(orca,'GENERATION',gen_file), \
             patch.object(orca,'_service_facts',return_value=facts), \
             patch.object(orca,'disk_generation',return_value=marker['generation']), \
             patch.object(orca,'expected_generation',return_value=marker['generation']), \
             patch.object(orca,'_policy_mtime_monotonic',return_value=20.0) as written, \
             patch.object(orca,'maintenance_hold',return_value={'line':'fixture'}), \
             patch.object(update,'verify_policy_files') as verify, \
             patch.object(orca,'write_policy') as write:
            reason='recorded policy generation belongs to a different InvocationID'
            for action in ('status','reconcile'):
                out=io.StringIO()
                with contextlib.redirect_stdout(out):self.assertEqual(orca.main([action]),0)
                self.assertIn(reason,out.getvalue())
                self.assertNotIn('reconcile apply',out.getvalue())
            with self.assertRaisesRegex(ValueError,reason):
                orca.main(['reconcile','apply'])
            self.assertTrue(self.pending.exists())
            verify.assert_not_called()
            write.assert_not_called()

            written.return_value=5.0
            self.assertEqual(orca.running_generation()['basis'],'start-time')
            self.assertIn('reconcile apply',orca.pending_notice(self.status.return_value))
            verify.assert_called_once_with()


class AdministrationContextTests(unittest.TestCase):
    def test_public_self_disruption_refuses_before_confirmation_and_side_effects(self):
        for argv in (['stop','apply'],['restart','apply'],['activate','apply'],
                     ['pair','mobile','apply'],['pair-complete','apply']):
            for cg,nnp in (('/om.slice/om-workloads.slice/orca-serve.service',0),
                           ('/om.slice/om-workloads.slice/orca-serve.service',1),
                           ('/om.slice/om-workloads.slice/om-agent-fixture.service',1)):
                with self.subTest(argv=argv,cgroup=cg,nnp=nnp), \
                     patch.object(orca,'require_host'),patch('om_orca_update.require_host'), \
                     patch.object(context,'inspect',return_value={'no_new_privileges':nnp,'cgroup':cg}), \
                     patch.object(orca,'pending',return_value={'generation':'new'}), \
                     patch.object(orca,'confirm') as confirm,patch.object(orca,'run') as run, \
                     patch.object(orca,'atomic') as write,patch.object(orca,'management') as manage, \
                     patch.object(orca,'activate_now') as activate:
                    with self.assertRaisesRegex(ValueError,'separate owner administration shell'):orca.main(argv)
                    for operation in (confirm,run,write,manage,activate):operation.assert_not_called()

    def test_external_owner_administration_keeps_the_existing_drained_lifecycle(self):
        def activate(action, window=None):
            window()
            return {}
        def unit(action, runner=None, window=None, **kwargs):
            window()
            runner(['systemctl', action, 'orca-serve.service'])
            return {'changed': True, 'window': None}
        for action in ('stop','restart','activate'):
            with self.subTest(action=action),patch.object(orca,'require_host'),patch('om_orca_update.require_host'), \
                 patch.object(context,'inspect',return_value={'no_new_privileges':0,'cgroup':'/user.slice/session-1.scope'}), \
                 patch('om_orca_update.os.uname',return_value=Mock(machine='x86_64')), \
                 patch.object(orca,'pending',return_value={'generation':'new'}), \
                 patch.object(orca,'management',return_value=contextlib.nullcontext()),patch.object(orca,'lifecycle_guard'), \
                 patch.object(orca,'capture',return_value=(0,'active')),patch.object(orca,'confirm') as confirm, \
                 patch.object(orca,'run') as run,patch.object(orca,'activate_now',side_effect=activate) as activated, \
                 patch('om_orca_window.unit',side_effect=unit), \
                 patch('om_orca_window.owner_drained',return_value={'kind':'owner_drained'}) as owner, \
                 patch('om_orca_window.step',return_value=None) as window, \
                 contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(orca.main([action,'apply']),0)
                self.assertEqual(confirm.call_args.args[1],'DRAINED')
                owner.assert_called_once_with('host orca '+action+' apply')     # the DRAINED becomes an Orca window
                self.assertEqual(window.call_args.args[:2],({'kind':'owner_drained'},'stop' if action=='stop' else 'restart'))
                if action=='stop':run.assert_called_once_with(['systemctl','stop','orca-serve.service'])
                else:
                    self.assertEqual(activated.call_args.args,(action,))
                    self.assertTrue(callable(activated.call_args.kwargs['window']))

    def test_read_only_desktop_pairing_still_runs_inside_orca(self):
        ready={'pairing':{'available':True,'scope':'runtime','url':'fixture'}}
        with patch.object(orca,'require_host'),patch.object(orca,'owner_admin') as guard, \
             patch.object(orca,'latest_ready',return_value=ready),contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(orca.main(['pair','desktop']),0)
        guard.assert_not_called()


class RollbackGuideTests(unittest.TestCase):
    def test_previous_release_rollback_stops_before_install_and_starts_afterwards(self):
        for path in ('docs/agents/ORCA.md','docs/run/MAINTAIN.md'):
            text=(support.ROOT/path).read_text()
            text=text[text.index('Rollback to the reviewed 4.6.5' if path.endswith('ORCA.md') else '## Roll back'):]
            text=text[:text.find('\n## ',1)] if '\n## ' in text[1:] else text
            # Root installs only the commit the checkout is at, and an older checkout is offered PULL.
            commands=['sudo omctl host orca stop apply',
                      'git -C ~/dev/os switch --detach PREVIOUS_REVIEWED_FULL_COMMIT',
                      'sudo omctl host update apply --no-pull --commit PREVIOUS_REVIEWED_FULL_COMMIT',
                      'sudo omctl host orca start apply',
                      'git -C ~/dev/os switch main']
            positions=[text.index(command) for command in commands]
            self.assertEqual(positions,sorted(positions))
            self.assertNotIn('host update apply --commit',text)
            for precondition in ('outside Orca','/run/om-owner-pts/orca-serve.service','~/.local/bin','/usr','HOME',
                                 'as yourself','clean','unused','installs nothing'):
                self.assertIn(precondition,text)
        self.assertIn('om-owner-pts cleanup orca-serve.service',text if path.endswith('ORCA.md') else
                      (support.ROOT/'docs/agents/ORCA.md').read_text())


if __name__=='__main__':unittest.main()
