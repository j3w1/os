"""Where Orca creates worktrees, and the check of a profile's own default."""
import contextlib
import hashlib
import io
import json
import os
import pathlib
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import support
from support import ROOT
import om_core
import om_orca as orca
import om_orca_status_prune as saved
import om_policy as p


def save_profile(folder,settings,repos=()):
    """The database Orca loads, in its own shape. Returns its path."""
    db=folder/'profile-state.db'
    db.with_suffix('.db.authority').write_bytes(b'sqlite\n')
    with contextlib.closing(sqlite3.connect(db)) as store,store:
        store.executescript('''
            PRAGMA user_version = 3;
            CREATE TABLE IF NOT EXISTS profile_state_documents (domain TEXT PRIMARY KEY, payload TEXT,
                domain_version INTEGER, revision INTEGER, content_hash TEXT);
            CREATE TABLE IF NOT EXISTS profile_state_document_parts_meta (domain TEXT PRIMARY KEY,
                domain_version INTEGER, legacy_revision INTEGER, content_hash TEXT);
        ''')
        for domain,doc in (('settings',settings),('repos',list(repos))):
            payload=json.dumps(doc)
            store.execute('REPLACE INTO profile_state_documents VALUES (?, ?, 1, 1, ?)',
                          (domain,payload,hashlib.sha256(payload.encode()).hexdigest()))
    return db


class OrcaWorkspaceWritabilityTests(unittest.TestCase):
    """Mocked. Approving a home entry in the workspace doctor does not grant the
    hardened unit write access: ~/orca is an approved entry and stays read-only to
    orca-serve, so a workspaceDir there cannot be written."""

    def setUp(self):self.cfg={'repos':['demo'],'writable_profiles':['.cache']}

    def test_registered_project_is_writable(self):
        self.assertTrue(p.confined_can_write('/home/j3w1/dev/demo',self.cfg,pathlib.Path('/home/j3w1')))
        self.assertTrue(p.confined_can_write('/home/j3w1/worktrees/demo/task',self.cfg,pathlib.Path('/home/j3w1')))

    def test_orca_workspace_root_is_not_writable(self):
        self.assertFalse(p.confined_can_write('/home/j3w1/orca/workspaces',self.cfg,pathlib.Path('/home/j3w1')))

    def test_documented_base_is_usable_even_though_the_base_itself_is_root_owned(self):
        """~/dev and ~/worktrees are deliberately root-owned 0755 so an agent cannot
        invent top-level projects. Requiring the root itself to be writable would fail
        the documented, correct setting."""
        home=pathlib.Path('/home/j3w1')
        self.assertFalse(p.confined_can_write('/home/j3w1/worktrees',self.cfg,home))
        self.assertTrue(p.orca_workspace_root_ok('/home/j3w1/worktrees',self.cfg,home))
        self.assertFalse(p.orca_workspace_root_ok('/home/j3w1/orca/workspaces',self.cfg,home))

    def test_trusted_orca_needs_no_write_set_and_confined_workers_keep_theirs(self):
        home=pathlib.Path('/home/j3w1')
        self.assertEqual(p.orca_dropins(self.cfg,home),{})
        self.assertFalse(p.confined_can_write(home/'.orca',self.cfg,home))
        self.assertFalse(p.confined_can_write(home/'orca',self.cfg,home))

    def roots_for(self,settings,make=(),repos=(),stale=None,damage=None):
        """Settings values use {home}; the fixture substitutes the temporary HOME so the
        write set and the configured roots are expressed against the same root."""
        with tempfile.TemporaryDirectory() as t:
            home=pathlib.Path(t);prof=home/'.config/orca/profiles/local-default';prof.mkdir(parents=True)
            def fill(v):return v.format(home=home) if isinstance(v,str) else v
            s={k:(fill(v) if not isinstance(v,dict) else {h:{kk:fill(vv) for kk,vv in o.items()} for h,o in v.items()})
               for k,v in settings.items()}
            save_profile(prof,s,[{k:fill(v) for k,v in r.items()} for r in repos])
            if stale:(prof/'orca-data.json').write_text(json.dumps({'settings':{'workspaceDir':fill(stale)},'repos':[]}))
            if damage:damage(prof)
            for rel in make:(home/rel.format(home='')).mkdir(parents=True,exist_ok=True)
            for rel in make:(home/rel.format(home='')/'stranded').write_text('x')
            with patch.object(orca,'HOME',home),patch.object(orca,'config',return_value=self.cfg), \
                 patch.object(om_core,'uidgid',return_value=(os.getuid(),os.getgid())), \
                 patch.object(saved,'_as_owner',support.SAVED_PROFILE_SEAM):
                return [dict(r,path=r['path'].replace(str(home),'{home}')) for r in orca.workspace_roots()]

    def test_the_database_value_wins_over_the_old_settings_file(self):
        """#1307: Orca loads profile-state.db; the orca-data.json beside it is an old copy."""
        roots=self.roots_for({'workspaceDir':'{home}/orca/workspaces'},stale='{home}/worktrees',
                             repos=({'kind':'git','path':'{home}/dev/demo'},))
        self.assertEqual([(r['path'],r['usable'],r['reachable']) for r in roots],[('{home}/orca/workspaces',False,True)])
        roots=self.roots_for({'workspaceDir':'{home}/worktrees'},stale='{home}/orca/workspaces')
        self.assertEqual([(r['path'],r['usable']) for r in roots],[('{home}/worktrees',True)])

    def test_an_unreadable_database_never_falls_back_to_the_old_file(self):
        def legacy(prof):(prof/'profile-state.db.authority').write_bytes(b'legacy\n')
        def gone(prof):(prof/'profile-state.db').unlink()
        for damage in (legacy,gone):
            with self.subTest(damage=damage.__name__):
                self.assertEqual(self.roots_for({'workspaceDir':'{home}/worktrees'},stale='{home}/worktrees',
                                                damage=damage),[])

    def test_host_override_takes_priority_over_the_client_default(self):
        """Orca resolves hostSettingOverrides[host].defaultWorktreeLocation ?? workspaceDir.
        Reading workspaceDir alone reports a value that does not govern the host."""
        roots=self.roots_for({'workspaceDir':'{home}/orca/workspaces',
                              'hostSettingOverrides':{'forge':{'defaultWorktreeLocation':'{home}/worktrees'}}})
        by={r['path']:r for r in roots}
        self.assertIn('{home}/worktrees',by)
        self.assertTrue(by['{home}/worktrees']['usable'])
        self.assertIn('host override',by['{home}/worktrees']['source'])

    def test_blank_override_falls_back_to_the_client_default(self):
        roots=self.roots_for({'workspaceDir':'{home}/worktrees',
                              'hostSettingOverrides':{'forge':{'defaultWorktreeLocation':'   '}}})
        self.assertEqual([r['path'] for r in roots],['{home}/worktrees'])
        self.assertEqual(roots[0]['source'],'client default')

    def test_stranded_content_in_an_unwritable_root_is_observed(self):
        """The only server-observable FAIL: content actually exists somewhere the unit
        cannot write, which is evidence rather than inference about a remote setting."""
        roots=self.roots_for({'workspaceDir':'{home}/orca/workspaces'},make=('orca/workspaces',))
        self.assertFalse(roots[0]['usable'])
        self.assertTrue(roots[0]['in_use'])

    def test_unused_bad_root_is_not_reported_as_in_use(self):
        roots=self.roots_for({'workspaceDir':'{home}/orca/workspaces'})
        self.assertFalse(roots[0]['usable'])
        self.assertFalse(roots[0]['in_use'],'nothing is stranded there, so it must not read as evidence')

    def test_explicit_per_repo_base_makes_the_client_default_unreachable(self):
        """createManagedWorktree resolves `repo.worktreeBasePath ?? settings.workspaceDir`
        (out/main/index.js: WOe/GOe), so an explicit base shadows the default entirely."""
        roots=self.roots_for({'workspaceDir':'{home}/orca/workspaces'},
                             repos=({'kind':'git','path':'{home}/dev/demo','worktreeBasePath':'{home}/worktrees'},))
        self.assertFalse(roots[0]['reachable'])

    def test_a_git_repo_without_a_base_keeps_the_default_reachable(self):
        roots=self.roots_for({'workspaceDir':'{home}/orca/workspaces'},
                             repos=({'kind':'git','path':'{home}/dev/demo','worktreeBasePath':'{home}/worktrees'},
                                    {'kind':'git','path':'{home}/dev/other'}))
        self.assertTrue(roots[0]['reachable'],'one repo still falls back, so the default is live')

    def test_a_folder_repo_never_makes_the_default_reachable(self):
        """A folder-backed repo checks nothing out: its create path only stamps the
        default into orcaCreationWorkspaceLayout metadata (out/main/index.js: CEa)."""
        roots=self.roots_for({'workspaceDir':'{home}/orca/workspaces'},
                             repos=({'kind':'folder','path':'{home}/dev/theme'},))
        self.assertFalse(roots[0]['reachable'])

    def test_an_unknown_repo_kind_counts_as_git(self):
        """Absence of evidence must not read as proof that the default is inert."""
        roots=self.roots_for({'workspaceDir':'{home}/orca/workspaces'},repos=({'path':'{home}/dev/demo'},))
        self.assertTrue(roots[0]['reachable'])

    def test_a_registry_with_no_git_repo_reaches_nothing(self):
        """Observed state, not speculation: `orca repo add` setting no base path is what
        makes the default live again, and that is when the warning is actionable."""
        self.assertFalse(orca.default_root_reachable({'repos':[]}))
        self.assertFalse(orca.default_root_reachable({}))


class OrcaWorkspaceVerdictTests(unittest.TestCase):
    """Mocked. One grading authority for the doctor and the console: a second copy of
    the rule would drift from the first, exactly as the write set would."""

    def root(self,**kw):
        r={'profile':'local-default','path':'/home/j3w1/orca/workspaces','source':'client default',
           'usable':False,'in_use':False,'reachable':False}
        r.update(kw);return r

    def test_stranded_content_still_fails(self):
        level,check,detail=orca.workspace_verdict([self.root(in_use=True)])
        self.assertEqual(level,'FAIL');self.assertEqual(check,'orca-workspace-writable')

    def test_a_reachable_unwritable_default_is_still_a_warning(self):
        level,_,detail=orca.workspace_verdict([self.root(reachable=True)])
        self.assertEqual(level,'WARN')
        self.assertIn('worktree-base-path',detail,'the warning must name the supported repair')

    def test_an_inert_default_is_info_not_warn(self):
        """Orca exposes no supported writer for a headless profile's own client
        default, so a root nothing can reach must not warn forever."""
        level,_,detail=orca.workspace_verdict([self.root()])
        self.assertEqual(level,'INFO')
        self.assertIn('no supported way',detail)

    def test_the_inert_verdict_never_claims_the_root_became_writable(self):
        _,_,detail=orca.workspace_verdict([self.root()])
        self.assertIn('outside the approved worktree layout',detail)
        self.assertIn('/home/j3w1/orca/workspaces',detail)

    def test_a_missing_reachable_field_is_a_malformed_payload(self):
        r=self.root();del r['reachable']
        with self.assertRaises(KeyError):orca.workspace_verdict([r])

    def test_no_roots_never_claims_the_database_was_unreadable(self):
        """The list is also empty when the database was read and names no folder."""
        detail=orca.workspace_verdict([])[2]
        self.assertIn('names no worktree folder',detail);self.assertIn('could not be read',detail)

    def test_usable_roots_pass_and_no_roots_are_not_tested(self):
        self.assertEqual(orca.workspace_verdict([self.root(usable=True)])[0],'PASS')
        self.assertEqual(orca.workspace_verdict([])[0],'NOT_TESTED')

    def test_the_doctor_does_not_re_derive_the_grade(self):
        text=(ROOT/'kit/lib/om_doctor.py').read_text()
        self.assertIn('orca_workspace_verdict(roots,HOME)',text)
        self.assertNotIn("r['usable'] and r['in_use']",text)


class OrcaSettingsWriteSurfaceTests(unittest.TestCase):
    """Mocked against the documented finding, not the binary: docs/agents/ORCA.md once told the
    operator to clear the leftover from the browser-hosted client, whose settings never
    leave the viewer's localStorage. A repair that cannot work must not be documented."""

    def test_docs_do_not_claim_the_browser_client_can_write_it(self):
        text=(ROOT/'docs/agents/ORCA.md').read_text()
        self.assertNotIn('Clear it from a client backed by *this* profile',text)
        self.assertIn('localStorage',text)

    def test_docs_name_the_checked_surfaces(self):
        text=(ROOT/'docs/agents/ORCA.md').read_text()
        for surface in ('settings.update','ipcMain','agent-context'):
            self.assertIn(surface,text,'the limitation must be shown, not asserted')

    def test_docs_name_the_supported_repair_for_a_reachable_default(self):
        text=(ROOT/'docs/agents/ORCA.md').read_text()
        self.assertIn('orca project setup-update',text);self.assertIn('--worktree-base-path',text)

    def test_status_renders_every_workspace_root_without_a_key_error(self):
        """Regression: the renderer still read `writable` after the field became `usable`,
        so `om-orca status` died with KeyError before printing any policy state."""
        roots=[{'profile':'p','path':'/home/j3w1/orca/workspaces','source':'client default',
                'usable':False,'in_use':False,'reachable':False},
               {'profile':'p','path':'/nope','source':'client default','usable':False,
                'in_use':True,'reachable':True}]
        st={'service':{'ActiveState':'active'},'errors':[],'context':None,'inspected':True,'detail':'',
            'pending_activation':None,'workspace_roots':roots,'scope':'s'}
        buf=io.StringIO()
        with patch.object(orca,'status',return_value=st),patch.object(orca,'require_host'), \
             contextlib.redirect_stdout(buf):
            self.assertEqual(orca.main(['status']),0)
        out=buf.getvalue()
        self.assertIn('WORKSPACE ROOT INERT',out)
        self.assertIn('WORKSPACE ROOT OUTSIDE LAYOUT',out)


class OrcaWorkspaceDefaultTests(unittest.TestCase):
    """Mocked. Orca accepts a new worktree folder only from its own Settings, so the command reads Orca's
    database, never writes, and never reports success for a value Orca does not have."""

    OLD='{home}/orca/workspaces'
    NEW='{home}/worktrees'

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.home=pathlib.Path(self.tmp.name)
        self.cfg={'repos':['demo'],'writable_profiles':['.cache']}
        self.profiles=self.home/'.config/orca/profiles'
        self.index=self.home/'.config/orca/orca-profile-index.json'
        for name,value in (('HOME',self.home),('PROFILES',self.profiles),('PROFILE_INDEX',self.index)):
            self.enterContext(patch.object(orca,name,value))
        self.enterContext(patch.object(orca,'config',return_value=self.cfg))
        self.enterContext(patch.object(orca,'require_host'))
        self.enterContext(patch.object(om_core,'uidgid',return_value=(os.getuid(),os.getgid())))
        self.enterContext(patch.object(saved,'_as_owner',support.SAVED_PROFILE_SEAM))

    def fill(self,v):return v.format(home=self.home)

    def write_profile(self,name='local-default',workspace=None,stale=None):
        """Orca's database, and beside it the old settings file with its own value. Returns the folder."""
        d=self.profiles/name;d.mkdir(parents=True,exist_ok=True)
        save_profile(d,{'workspaceDir':self.fill(workspace or self.OLD)})
        (d/'orca-data.json').write_text(json.dumps({'settings':{'workspaceDir':self.fill(stale or self.OLD)}}))
        return d

    def index_names(self,profile_id):
        self.index.parent.mkdir(parents=True,exist_ok=True)
        self.index.write_text(json.dumps({'schemaVersion':1,'activeProfileId':profile_id}))

    def check(self,target=None,**kw):
        buf=io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc=orca.set_workspace_default(self.fill(target or self.NEW),**kw)
        return rc,buf.getvalue()

    def contents(self,folder):return {f.name:f.read_bytes() for f in folder.iterdir()}

    def test_an_unwritable_target_is_refused(self):
        """Pointing the default at a root outside the layout moves the fault instead of removing it."""
        self.write_profile()
        with self.assertRaises(ValueError) as e:self.check(target=self.OLD)
        self.assertIn('outside the approved worktree layout',str(e.exception))

    def test_a_relative_or_traversing_target_is_refused(self):
        self.write_profile()
        for bad in ('worktrees','/home/j3w1/worktrees/../orca/workspaces'):
            with self.subTest(bad=bad),self.assertRaises(ValueError):
                orca.set_workspace_default(bad)

    def test_orcas_value_decides_and_not_the_old_file(self):
        d=self.write_profile(workspace=self.NEW,stale=self.OLD);before=self.contents(d)
        rc,out=self.check()
        self.assertEqual(rc,0);self.assertIn('nothing to change',out)
        self.assertEqual(self.contents(d),before)

    def test_another_value_in_orca_is_never_a_success_and_nothing_is_written(self):
        """The old file already says the wanted folder: #1307's false success."""
        d=self.write_profile(workspace=self.OLD,stale=self.NEW);before=self.contents(d)
        for argv in (['orca-default',self.fill(self.NEW)],['orca-default',self.fill(self.NEW),'apply']):
            with self.subTest(argv=argv),self.assertRaises(ValueError) as e:orca.main(argv)
            for part in ('Nothing was changed',repr(self.fill(self.OLD)),repr(self.fill(self.NEW)),
                         'Orca Settings > General > Workspace folder','"Workspace directory"'):
                self.assertIn(part,str(e.exception))
        self.assertEqual(self.contents(d),before)

    def test_an_unproved_database_is_refused(self):
        """Every file says the wanted folder, so only the refusal keeps this from passing."""
        def legacy(d):(d/'profile-state.db.authority').write_bytes(b'legacy\n')
        def gone(d):(d/'profile-state.db').unlink()
        def symlink(d):
            (d/'profile-state.db').rename(self.home/'elsewhere.db')
            (d/'profile-state.db').symlink_to(self.home/'elsewhere.db')
        for name,damage in enumerate((legacy,gone,symlink)):
            with self.subTest(damage=damage.__name__):
                d=self.write_profile(str(name),workspace=self.NEW,stale=self.NEW);damage(d)
                with self.assertRaises(ValueError) as e:self.check(profile=str(name))
                self.assertIn('cannot read the settings of Orca profile',str(e.exception))

    def test_a_foreign_owned_database_is_refused(self):
        db=self.write_profile(workspace=self.NEW)/'profile-state.db'
        self.assertEqual(saved._workspace_settings(db)['settings']['workspaceDir'],self.fill(self.NEW))
        with patch.object(saved,'_sqlite_authority'),patch.object(saved.os,'getuid',return_value=os.getuid()+1), \
             self.assertRaisesRegex(ValueError,'unsafe Orca database file'):
            saved._workspace_settings(db)

    def test_root_reads_in_a_child_of_the_owner(self):
        self.write_profile(workspace=self.NEW);run=saved.subprocess.run
        def owner_child(argv,**kwargs):
            self.assertEqual((kwargs.pop('user'),kwargs.pop('group'),kwargs.pop('extra_groups')),
                             (os.getuid(),os.getgid(),()))
            return run(argv,**kwargs)
        with patch.object(saved.os,'geteuid',return_value=0), \
             patch.object(saved.subprocess,'run',side_effect=owner_child) as child:
            self.assertEqual(self.check()[0],0)
        child.assert_called_once()

    # --- profile discovery ----------------------------------------------------------

    def test_a_single_profile_needs_no_index(self):
        self.write_profile()
        self.assertEqual(orca.profile_path().parent.name,'local-default')

    def test_the_index_picks_among_several(self):
        self.write_profile('one');self.write_profile('two');self.index_names('two')
        self.assertEqual(orca.profile_path().parent.name,'two')

    def test_several_profiles_without_an_index_refuse(self):
        self.write_profile('one');self.write_profile('two')
        with self.assertRaises(ValueError) as e:orca.profile_path()
        self.assertIn('--profile',str(e.exception))

    def test_an_index_naming_a_missing_profile_refuses(self):
        """Disagreement between the index and the listing is not a tie to break."""
        self.write_profile('one');self.index_names('gone')
        with self.assertRaises(ValueError) as e:orca.profile_path()
        self.assertIn('no orca-data.json',str(e.exception))

    def test_an_explicit_profile_overrides_the_index(self):
        self.write_profile('one');self.write_profile('two');self.index_names('two')
        self.assertEqual(orca.profile_path('one').parent.name,'one')

    def test_a_fresh_orca_with_only_the_database_is_found(self):
        """Orca 1.4.321 creates profile-state.db for a new profile and never an orca-data.json."""
        (self.write_profile('fresh',workspace=self.NEW)/'orca-data.json').unlink()
        self.assertEqual(self.check()[0],0)
        self.index_names('fresh')
        self.assertEqual(self.check()[0],0)
        self.write_profile('old');self.index.unlink()
        with self.assertRaises(ValueError) as e:orca.profile_path()
        self.assertIn('fresh, old',str(e.exception))

    def test_an_unknown_explicit_profile_refuses(self):
        self.write_profile('one')
        with self.assertRaises(ValueError):orca.profile_path('nope')


class OrcaWorkspaceDefaultCliTests(unittest.TestCase):
    """Mocked. One positional serves `pair desktop` and `orca-default PATH`;
    a path read as a pairing kind, or a stray argument silently ignored, is how a
    shared positional goes wrong."""

    def run_cli(self,argv):
        with patch.object(orca,'require_host'),patch.object(orca,'set_workspace_default') as m, \
             patch.object(orca,'management',lambda:contextlib.nullcontext()),patch.object(orca,'lifecycle_guard'):
            rc=orca.main(argv)
        return rc,m

    def test_the_verb_passes_its_path_and_flags_through(self):
        rc,m=self.run_cli(['orca-default','/home/j3w1/worktrees','--profile','p','apply'])
        m.assert_called_once_with('/home/j3w1/worktrees',profile='p')

    def test_a_missing_path_is_an_error_not_a_default(self):
        with patch.object(orca,'require_host'),self.assertRaises(SystemExit):
            orca.main(['orca-default'])

    def test_pair_still_takes_only_its_own_vocabulary(self):
        with patch.object(orca,'require_host'),self.assertRaises(SystemExit):
            orca.main(['pair','/home/j3w1/worktrees'])

    def test_other_verbs_reject_a_stray_positional(self):
        with patch.object(orca,'require_host'),self.assertRaises(SystemExit):
            orca.main(['stop','/home/j3w1/worktrees'])


if __name__ == '__main__':
    unittest.main()
