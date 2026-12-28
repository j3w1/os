"""Synthetic local configuration transactions, with ownership policy mocked separately."""
import support
import copy
import json
import os
import pathlib
import stat
import tempfile
import unittest
from unittest.mock import Mock,patch
import om_secrets as s
import om_secrets_setup as setup
import om_settings
from test_secrets import catalog

MAIN = om_settings.core_snapshot()['secrets']['main_project']


class SetupTests(unittest.TestCase):
    def test_plan_never_writes_or_starts_service(self):
        data={'catalog':catalog(),'bootstrap':{'clientId':'synthetic','clientSecret':'synthetic'}}
        with patch.object(setup,'bundle',return_value=data),patch.object(s,'protected_json',side_effect=FileNotFoundError),patch.object(setup,'directory') as d,patch.object(setup,'run') as run,patch('builtins.print'):
            self.assertEqual(setup.configure('/synthetic',False),0)
            d.assert_not_called();run.assert_not_called()

    def test_apply_readback_and_retry_marker(self):
        data={'catalog':catalog(),'bootstrap':{'clientId':'synthetic','clientSecret':'synthetic'}}
        with tempfile.TemporaryDirectory() as tmp:
            p=pathlib.Path(tmp)
            real=os.fstat
            def protected(path,private=False):return json.loads(pathlib.Path(path).read_text())
            def stat_root(fd):
                st=real(fd)
                return Mock(st_uid=0,st_mode=st.st_mode,st_nlink=st.st_nlink)
            with patch.object(s,'CONFIG',p/'catalog.json'),patch.object(s,'BOOTSTRAP',p/'bootstrap.json'),patch.object(setup,'bundle',return_value=data),patch.object(s,'protected_json',side_effect=protected),patch.object(setup,'directory',side_effect=lambda create:os.open(p,os.O_RDONLY|os.O_DIRECTORY)),patch.object(setup.os,'fstat',side_effect=stat_root),patch.object(setup,'run') as run,patch('builtins.print'):
                mask=os.umask(0o077)
                try:self.assertEqual(setup.configure('/synthetic',True),0)
                finally:os.umask(mask)
                self.assertEqual(protected(p/'catalog.json'),data['catalog'])
                self.assertEqual(stat.S_IMODE((p/'bootstrap.json').stat().st_mode),0o600)
                self.assertEqual(stat.S_IMODE((p/'catalog.json').stat().st_mode),0o644)
                # Both sockets: the broker's and the Telegram relay's confirmations (PES #149), each enabled and checked.
                self.assertEqual([c.args[0] for c in run.call_args_list],
                                 [['systemctl','enable','--now','om-secrets-broker.socket'],
                                  ['systemctl','is-active','--quiet','om-secrets-broker.socket'],
                                  ['systemctl','enable','--now','om-secrets-relay.socket'],
                                  ['systemctl','is-active','--quiet','om-secrets-relay.socket']])
                (p/'.configure.pending').write_text('{}')
                run.reset_mock()
                with self.assertRaises(FileExistsError):setup.configure('/synthetic',True)
                run.assert_not_called()

    def test_auth_replacement_refused_before_any_write(self):
        data={'catalog':catalog(),'bootstrap':{'clientId':'synthetic','clientSecret':'new'}}
        with patch.object(setup,'bundle',return_value=data),patch.object(s,'protected_json',side_effect=[catalog(),{'clientId':'synthetic','clientSecret':'old'}]),patch.object(setup,'directory') as directory:
            with self.assertRaises(s.Refusal):setup.configure('/synthetic',True)
            directory.assert_not_called()

    def test_activation_failure_retains_durable_marker(self):
        data={'catalog':catalog(),'bootstrap':{'clientId':'synthetic','clientSecret':'synthetic'}}
        for fail_at in (1,2):
            with self.subTest(fail_at=fail_at),tempfile.TemporaryDirectory() as tmp:
                p=pathlib.Path(tmp);events=[];real_stat=os.fstat;real_sync=os.fsync
                def protected(path,private=False):return json.loads(pathlib.Path(path).read_text())
                def stat_root(fd):
                    st=real_stat(fd)
                    return Mock(st_uid=0,st_mode=st.st_mode,st_nlink=st.st_nlink)
                def sync(fd):
                    if stat.S_ISDIR(real_stat(fd).st_mode):
                        events.append(('directory_sync',(p/'.configure.pending').exists(),(p/'bootstrap.json').exists()))
                    real_sync(fd)
                calls=[]
                def activate(argv):
                    calls.append(argv)
                    self.assertTrue((p/'.configure.pending').exists())
                    self.assertIn(('directory_sync',True,False),events)
                    if len(calls)==fail_at:raise OSError('synthetic activation failure')
                with patch.object(s,'CONFIG',p/'catalog.json'),patch.object(s,'BOOTSTRAP',p/'bootstrap.json'),patch.object(setup,'bundle',return_value=data),patch.object(s,'protected_json',side_effect=protected),patch.object(setup,'directory',side_effect=lambda create:os.open(p,os.O_RDONLY|os.O_DIRECTORY)),patch.object(setup.os,'fstat',side_effect=stat_root),patch.object(setup.os,'fsync',side_effect=sync),patch.object(setup,'run',side_effect=activate),patch('builtins.print'):
                    with self.assertRaises(OSError):setup.configure('/synthetic',True)
                    self.assertTrue((p/'.configure.pending').exists())
                    self.assertEqual(protected(p/'catalog.json'),data['catalog'])
                    self.assertEqual(len(calls),fail_at)
                    with self.assertRaises(FileExistsError):setup.configure('/synthetic',True)
                    self.assertEqual(len(calls),fail_at)

    def test_new_directories_ignore_umask_without_changing_existing_ancestors(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=pathlib.Path(tmp);p.chmod(0o755);real=os.fstat
            def stat_root(fd):
                st=real(fd)
                # /tmp's writable mode is outside this isolated fixture's policy.
                mode=st.st_mode if st.st_ino in {x.stat().st_ino for x in [p,*p.glob('**/*')]} else stat.S_IFDIR|0o755
                return Mock(st_uid=0,st_mode=mode)
            with patch.object(s,'CONFIG',p/'new'/'nested'/'catalog.json'),patch.object(setup.os,'fstat',side_effect=stat_root):
                mask=os.umask(0o077)
                try:fd=setup.directory(True);os.close(fd)
                finally:os.umask(mask)
                self.assertEqual(stat.S_IMODE((p/'new').stat().st_mode),0o755)
                self.assertEqual(stat.S_IMODE((p/'new'/'nested').stat().st_mode),0o755)
                p.chmod(0o700)
                with self.assertRaises(s.Refusal):setup.directory(True)
                self.assertEqual(stat.S_IMODE(p.stat().st_mode),0o700)

    def test_adoption_starts_after_a_new_binding_only_and_never_fails_it(self):
        # PES #149 R1: a new binding is adopted into the local store at once; the same binding again starts nothing.
        boot={'clientId':'synthetic','clientSecret':'synthetic'}
        project='00000000-0000-0000-0000-0000000000a7'
        def reader(current):
            return lambda path,private=False:copy.deepcopy(boot if path==s.BOOTSTRAP else current)
        bound=catalog();bound['schema_version']=4;bound['password_manager']={'project_id':project,'environments':['prod']}
        for current,with_dev,apply,starts in ((catalog(),False,True,True),(bound,False,True,False),(bound,True,True,True),
                                              (catalog(),False,False,False)):
            with self.subTest(apply=apply,with_dev=with_dev,bound='password_manager' in current), \
                    patch.object(s,'protected_json',side_effect=reader(current)), \
                    patch.object(setup,'transact',return_value={'catalog_changes':True}), \
                    patch.object(setup,'run') as run,patch('builtins.print') as printed:
                self.assertEqual(setup.bind_password_manager(project,with_dev,apply),0)
                self.assertEqual(run.call_args_list,[unittest.mock.call(['systemctl','start','om-pm-adopt.service'],timeout=1000)]
                                 if starts else [])
                summary=json.loads(printed.call_args.args[0])
                self.assertEqual(summary['adoption'],{'unit':'om-pm-adopt.service','ok':True} if starts else None)
        import subprocess
        for error,detail in ((subprocess.CalledProcessError(1,['systemctl']),'exit 1'),(OSError('synthetic: no systemctl'),'OSError'),(FileNotFoundError(2,'missing'),'FileNotFoundError'),
                             (subprocess.TimeoutExpired(['systemctl'],1000),'TimeoutExpired')):
            with self.subTest(error=type(error).__name__),patch.object(setup,'run',side_effect=error):
                self.assertEqual(setup.start_adoption(),{'unit':'om-pm-adopt.service','ok':False,'detail':detail})

    def test_setup_bundle_rejects_unknown_fields(self):
        for data in [[],{'catalog':catalog(),'bootstrap':{},'command':'id'},{'catalog':catalog(),'bootstrap':{'clientId':'synthetic','clientSecret':''}}]:
            with patch.object(s,'protected_json',return_value=data),self.assertRaises(s.Refusal):setup.bundle('/synthetic')


class DomainGrantTests(unittest.TestCase):
    def test_schema_five_exact_validation_and_older_schemas_unchanged(self):
        from test_vault import granted
        base=granted()
        self.assertIs(s.checked_catalog(base),base)
        for version in (2,3,4):
            old=catalog();old['schema_version']=version
            before=copy.deepcopy(old)
            self.assertIs(s.checked_catalog(old),old);self.assertEqual(old,before)
            old['domain_access']={}
            with self.assertRaises(s.Refusal):s.checked_catalog(old)
        changes=[lambda c:c['domain_access'].update({'owner-recovery':{'environments':['dev'],'writable':True}}),
                 lambda c:c['domain_access'].update({'unknown':{'environments':['dev'],'writable':True}}),
                 lambda c:c['domain_access'].update({MAIN:{'environments':[],'writable':True}})]
        for field,value in [('environments',['dev','dev']),('environments',['bad environment']),
                            ('environments',['ENV']),('environments',['a'*33]),('environments',['env'+str(i) for i in range(9)]),
                            ('environments','dev'),('environments',[None]),('writable',1),('reference','x'*257),
                            ('reference','bad\x00text'),('unexpected','field')]:
            changes.append(lambda c,f=field,v=value:c['domain_access'][MAIN].update({f:v}))
        for change in changes:
            with self.subTest(change=changes.index(change)):
                current=copy.deepcopy(base);change(current)
                with self.assertRaises(s.Refusal):s.checked_catalog(current)
        base['domain_access'][MAIN]['reference']='Member observed in synthetic fixture'
        self.assertIs(s.checked_catalog(base),base)
        base.pop('domain_access');self.assertIs(s.checked_catalog(base),base)

    def test_domain_plan_migrates_two_through_four_and_keeps_bootstrap_and_all_metadata(self):
        boot={'clientId':'synthetic','clientSecret':'synthetic'}
        for version in (2,3,4):
            current=catalog();current['schema_version']=version
            if version==4:
                current['password_manager']={'project_id':'00000000-0000-0000-0000-000000000007','environments':['prod']}
            with self.subTest(version=version),patch.object(s,'protected_json',side_effect=[current,boot]), \
                    patch.object(setup,'transact',return_value={'catalog_changes':True}) as transact,patch('builtins.print') as printed:
                self.assertEqual(setup.bind_domain(MAIN,['dev','prod'],True,'fixture readback',False),0)
                data,apply=transact.call_args.args
                self.assertFalse(apply);self.assertEqual(data['bootstrap'],boot)
                self.assertEqual({k:v for k,v in data['catalog'].items() if k not in ('schema_version','domain_access')},
                                 {k:v for k,v in current.items() if k!='schema_version'})
                self.assertEqual(data['catalog']['schema_version'],5)
                self.assertFalse(json.loads(printed.call_args.args[0])['bootstrap_changed'])

    def test_domain_apply_previous_copy_exact_readback_and_unchanged_bootstrap(self):
        boot={'clientId':'synthetic','clientSecret':'synthetic'}
        with tempfile.TemporaryDirectory() as tmp:
            p=pathlib.Path(tmp);current=catalog();current['schema_version']=4
            (p/'catalog.json').write_text(json.dumps(current));(p/'bootstrap.json').write_text(json.dumps(boot))
            (p/'bootstrap.json').chmod(0o600)
            before=(p/'bootstrap.json').read_bytes();inode=(p/'bootstrap.json').stat().st_ino
            real=os.fstat
            def stat_root(fd):
                st=real(fd);return Mock(st_uid=0,st_mode=st.st_mode,st_nlink=st.st_nlink)
            def protected(path,private=False):return json.loads(pathlib.Path(path).read_text())
            with patch.object(s,'CONFIG',p/'catalog.json'),patch.object(s,'BOOTSTRAP',p/'bootstrap.json'), \
                    patch.object(s,'protected_json',side_effect=protected),patch.object(setup,'directory',side_effect=lambda create:os.open(p,os.O_RDONLY|os.O_DIRECTORY)), \
                    patch.object(setup.os,'fstat',side_effect=stat_root),patch.object(setup,'run'),patch('builtins.print'):
                self.assertEqual(setup.bind_domain(MAIN,['dev'],True,apply=True),0)
                after=protected(p/'catalog.json');self.assertEqual(after['schema_version'],5)
                self.assertEqual(after['domain_access'],{MAIN:{'environments':['dev'],'writable':True}})
                previous=list(p.glob('.catalog.previous.*.json'));self.assertEqual(len(previous),1)
                self.assertEqual(json.loads(previous[0].read_text()),current)
                self.assertEqual((p/'bootstrap.json').read_bytes(),before);self.assertEqual((p/'bootstrap.json').stat().st_ino,inode)
                self.assertFalse((p/'.configure.pending').exists())

    def test_domain_refusals_do_not_transact(self):
        for domain,envs,writable in [('owner-recovery',['dev'],True),('unknown',['dev'],True),
                                     (MAIN,[],True),(MAIN,['dev','dev'],True),
                                     (MAIN,['../prod'],True),(MAIN,['dev'],'yes')]:
            with self.subTest(domain=domain,envs=envs),patch.object(s,'protected_json',side_effect=[catalog(),{'clientId':'synthetic','clientSecret':'synthetic'}]), \
                    patch.object(setup,'transact') as transact:
                with self.assertRaises(s.Refusal):setup.bind_domain(domain,envs,writable,apply=True)
                transact.assert_not_called()

    def test_password_manager_rebind_does_not_downgrade_schema_five_or_drop_grants(self):
        from test_vault import granted
        current=granted();boot={'clientId':'synthetic','clientSecret':'synthetic'}
        with patch.object(s,'protected_json',side_effect=[current,boot]),patch.object(setup,'transact',return_value={'catalog_changes':True}) as transact,patch('builtins.print'):
            setup.bind_password_manager('00000000-0000-0000-0000-000000000007',False,False)
            updated=transact.call_args.args[0]['catalog']
            self.assertEqual(updated['schema_version'],5);self.assertEqual(updated['domain_access'],current['domain_access'])
            self.assertEqual(s.pm_binding(updated,'password-manager'),('00000000-0000-0000-0000-000000000007','prod'))

    def test_domain_cli_requires_root_and_routes_flags(self):
        argv=['domain',MAIN,'--environments','dev,prod','--writable','yes','--reference','fixture','apply']
        with patch.object(setup,'require_host'),patch.object(setup.os,'getuid',return_value=0),patch.object(setup.os,'geteuid',return_value=0),patch.object(setup,'bind_domain',return_value=0) as bind:
            self.assertEqual(setup.main(argv),0);bind.assert_called_once_with(MAIN,['dev','prod'],True,'fixture',True)
        with patch.object(setup,'require_host'),patch.object(setup.os,'getuid',return_value=1000),patch.object(setup,'bind_domain') as bind,patch('builtins.print'):
            self.assertEqual(setup.main(argv),3);bind.assert_not_called()

if __name__=='__main__':unittest.main()
