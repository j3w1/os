"""Mocked synthetic tests. Live vault and kernel-context proofs are separate."""
import contextlib
import support
import copy
import io
import json
import os
import pathlib
import sys
import unittest
import tempfile
import stat
import struct
import subprocess
from unittest.mock import patch, Mock

import om_secrets as s
import om_context
import om_vault_api as vault_api


FIXED_DOMAINS = ('j3w1', 'providers', 'infrastructure-runtime', 'historical-exposure-review')


def catalog():
    main_domain = vault_api.DOMAINS[0]
    item = dict(domain=main_domain, project_id='00000000-0000-0000-0000-000000000001',
                environment='dev', path='/', key='FIXTURE', **{'class':'SYNTHETIC_FIXTURE'},
                admitted=True, purpose='Synthetic test', owner=support.c.OWNER, logical_id='fixture', recovery='fixture only')
    return {'schema_version':2,'endpoint':'https://app.infisical.com',
            'domains':{name:'00000000-0000-0000-0000-%012d'%(i+1) for i,name in enumerate((main_domain, *FIXED_DOMAINS))},
            'owner_recovery_project_id':'00000000-0000-0000-0000-000000000006',
            'aliases':{'fixture':{'secrets':{'FIXTURE':item},'runtime':{'APP_VALUE':'FIXTURE'}}}}


class SecretsTests(unittest.TestCase):
    def test_catalog_requires_exact_configured_vault_domains(self):
        import om_settings
        import om_vault_api

        alt = 'team-vault' if om_vault_api.DOMAINS[0] != 'team-vault' else 'other-vault'
        data = om_settings.fallback_values()
        data['secrets']['main_project'] = alt
        domains = om_settings.vault_domains(data)
        self.assertEqual(domains, (alt, *FIXED_DOMAINS))
        doc = catalog()
        doc['aliases'] = {}
        doc['domains'][alt] = doc['domains'].pop(om_vault_api.DOMAINS[0])
        with self.assertRaisesRegex(s.Refusal, 'Invalid domain identity boundary'):
            s.checked_catalog(doc)
        with patch.object(om_vault_api, 'DOMAINS', domains):
            self.assertIs(s.checked_catalog(doc), doc)
            invalid_domains = (
                {**doc['domains'], 'extra': '00000000-0000-0000-0000-000000000007'},
                {key: value for key, value in doc['domains'].items() if key != 'providers'},
                {**doc['domains'], 'providers': doc['domains']['j3w1']},
            )
            for invalid in invalid_domains:
                with self.subTest(domains=invalid):
                    with self.assertRaisesRegex(s.Refusal, 'Invalid domain identity boundary'):
                        s.checked_catalog(dict(doc, domains=invalid))

    def test_restricted_get_never_reads_config_or_authenticates(self):
        contexts = [
            ('OM Hermes SERVICE',1), ('OM Hermes TASK SANDBOX',1), ('OM Hermes CHAT',1),
            ('CE ADMIN AGENT — FULL OWNER PRIVILEGE',1), ('CE ADMIN AGENT — BROKEN (NNP set; sudo cannot work)',1),
            ('ORDINARY LOGIN SESSION — PRIVILEGES NOT TESTED',1), ('UNCLASSIFIED SESSION',0),
            ('RESTRICTED / UNCLASSIFIED',1), (om_context.ORCA_CONFINED,0)]
        for mode,nnp in contexts:
            with self.subTest(mode=mode), patch.object(s,'inspect',return_value={'mode':mode,'euid':1000,'no_new_privileges':nnp}), \
                    patch.object(s.os,'getuid',return_value=1000), patch.object(s.os,'geteuid',return_value=1000), \
                    patch.object(s.pwd,'getpwuid',return_value=Mock(pw_name=support.c.OWNER)), \
                    patch.object(s,'protected_json') as read, patch.object(s,'Client') as client, \
                    patch.dict(os.environ,{'OM_OWNER':'1','OM_ADMIN_AGENT':'0'},clear=True):
                with self.assertRaises(s.Refusal): s.execute('get','fixture','FIXTURE')
                read.assert_not_called();client.assert_not_called()

    def test_owner_context_uses_kernel_evidence(self):
        actual_mode=om_context.classify('0::/user.slice/user-1000.slice/session-123.scope',0,1000)
        with patch.object(s,'inspect',return_value={'mode':actual_mode,'euid':1000,'no_new_privileges':0}), \
                patch.object(s.os,'getuid',return_value=1000), patch.object(s.os,'geteuid',return_value=1000), \
                patch.object(s.pwd,'getpwuid',return_value=Mock(pw_name=support.c.OWNER)):
            s.owner_shell()

    def test_owner_agent_is_an_owner_context_by_kernel_evidence(self):
        # OM Hermes's owner executor (owner.exec): a om-admin unit, NNP 0, running as j3w1.
        agent=om_context.classify('0::/om.slice/om-workloads.slice/om-admin-fixture.service',0,1000)
        self.assertEqual(agent,'CE ADMIN AGENT — FULL OWNER PRIVILEGE')
        def guard(mode=agent,nnp=0,euid=1000,uid=1000,name=support.c.OWNER,error=False):
            facts={'mode':mode,'euid':euid,'no_new_privileges':nnp}
            if error:facts['error']='synthetic'
            with patch.object(s,'inspect',return_value=facts), \
                    patch.object(s.os,'getuid',return_value=uid), patch.object(s.os,'geteuid',return_value=1000), \
                    patch.object(s.pwd,'getpwuid',return_value=Mock(pw_name=name)):
                s.owner_shell()
        guard()
        for change in [{'nnp':1},{'euid':0},{'uid':0,'name':'root'},{'name':'om-hermes'},{'error':True},
                       {'mode':'CE ADMIN AGENT — BROKEN (NNP set; sudo cannot work)'}]:
            with self.subTest(change=change),self.assertRaises(s.Refusal):guard(**change)

    def test_metadata_never_constructs_client(self):
        for verb,args in [('status',()),('list',('fixture',)),('info',('fixture','FIXTURE'))]:
            with patch.object(s,'protected_json',return_value=catalog()), patch.object(s,'Client') as client, patch('sys.stdout',new_callable=io.StringIO):
                self.assertEqual(s.execute(verb,*args),0);client.assert_not_called()

    def test_info_preserves_reviewed_consumer_and_source_metadata(self):
        c=catalog();item=c['aliases']['fixture']['secrets']['FIXTURE']
        item.update(consumers=['fixture-consumer'],placements=['fixture-placement'],
                    source_reference='fixture-ledger',source_observed_utc='2026-01-01T00:00:00Z')
        with patch.object(s,'protected_json',return_value=c),patch.object(s,'Client') as client,patch('sys.stdout',new_callable=io.StringIO) as out:
            s.execute('info','fixture','FIXTURE')
            metadata=json.loads(out.getvalue())
            import om_vault_api as api
            target=api.canonical(item['domain'],item['environment'],item['path'],item['key'])
            self.assertEqual(metadata,{**item,'target':target,'target_ref':api.target_ref(target)});client.assert_not_called()

    def test_schema_five_status_reports_grants_without_authentication(self):
        import om_vault_api as api
        c=catalog();c['schema_version']=5
        c['domain_access']={api.DOMAINS[0]:{'environments':['dev'],'writable':True}}
        c['password_manager']={'project_id':'00000000-0000-0000-0000-000000000007','environments':['prod']}
        with patch.object(s,'protected_json',return_value=c),patch.object(s,'Client') as client,patch('sys.stdout',new_callable=io.StringIO) as out:
            self.assertEqual(s.execute('status'),0);client.assert_not_called()
            result=json.loads(out.getvalue())
            self.assertEqual(result['domain_access'],c['domain_access'])
            self.assertEqual(result['password_manager']['aliases'],['password-manager'])
            self.assertEqual(result['authentication'],'NOT_TESTED')

    def test_raw_get_literal_multiline(self):
        out=Mock();out.buffer=io.BytesIO()
        with patch.object(s,'owner_shell'), patch.object(s,'protected_json',return_value=catalog()), patch.object(s,'broker_values') as client, patch('sys.stdout',out), patch.object(s.resource,'setrlimit'):
            client.return_value={'value':'fixture\n${LITERAL}\n'}
            s.execute('get','fixture','FIXTURE')
            self.assertEqual(out.buffer.getvalue(),b'fixture\n${LITERAL}\n')

    def test_runtime_exact_allowlist_and_clean_environment(self):
        with patch.object(s,'protected_json',return_value=catalog()), patch.object(s,'broker_values') as client, patch.object(s.os,'execvpe') as execute, patch.object(s.resource,'setrlimit'), \
                patch.dict(os.environ,{'HOME':'/fixture','INFISICAL_TOKEN':'synthetic-auth','UNLISTED_TOKEN':'synthetic-other','LD_PRELOAD':'bad'},clear=True):
            client.return_value={'APP_VALUE':'synthetic-app'}
            s.execute('run','fixture',command=['/usr/bin/true'])
            self.assertEqual(execute.call_args.args,('/usr/bin/true',['/usr/bin/true'],{'HOME':'/fixture','PATH':'/usr/local/bin:/usr/bin','APP_VALUE':'synthetic-app'}))

    def test_collision_and_held_items_stop_before_network(self):
        for change in ['collision','held','historical','empty-allowlist']:
            c=catalog()
            if change=='held':c['aliases']['fixture']['secrets']['FIXTURE']['admitted']=False
            if change=='historical':c['aliases']['fixture']['secrets']['FIXTURE']['class']='HISTORICAL_EXPOSURE'
            if change=='empty-allowlist':c['aliases']['fixture']['runtime']={}
            with patch.object(s,'protected_json',return_value=c), patch.object(s,'Client') as client, patch.object(s.os,'execvpe') as launch, patch.dict(os.environ,{'APP_VALUE':'existing'} if change=='collision' else {},clear=True):
                with self.assertRaises(s.Refusal):s.execute('run','fixture',command=['true'])
                client.assert_not_called();launch.assert_not_called()

    def test_partial_fetch_failure_never_launches(self):
        c=catalog();c['aliases']['fixture']['secrets']['OTHER']=copy.deepcopy(c['aliases']['fixture']['secrets']['FIXTURE']);c['aliases']['fixture']['runtime']['OTHER']='OTHER'
        with patch.object(s,'protected_json',return_value=c),patch.object(s,'broker_values') as client,patch.object(s.os,'execvpe') as launch,patch.dict(os.environ,{},clear=True),patch.object(s.resource,'setrlimit'):
            client.side_effect=s.Refusal('outage')
            with self.assertRaises(s.Refusal):s.execute('run','fixture',command=['true'])
            launch.assert_not_called()

    def test_bad_bindings_and_auth_aliases_refused(self):
        for field,value in [('domain','owner-recovery'),('path','/../recovery'),('key','INFISICAL_TOKEN'),('owner','another-owner')]:
            c=catalog();c['aliases']['fixture']['secrets']['FIXTURE'][field]=value
            with self.subTest(field=field),self.assertRaises(s.Refusal):s.checked_catalog(c)
        c=catalog();c['aliases']['fixture']['runtime']={'INFISICAL_CLIENT_SECRET':'FIXTURE'}
        with self.assertRaises(s.Refusal):s.checked_catalog(c)
        with self.assertRaises(s.Refusal):json.loads('{"a":1,"a":2}',object_pairs_hook=s.no_duplicates)

    def test_client_forces_literal_shared_no_imports(self):
        client=s.Client('https://app.infisical.com');client.token='synthetic-session'
        item=catalog()['aliases']['fixture']['secrets']['FIXTURE']
        with patch.object(client,'request',return_value={'secret':{'secretKey':'FIXTURE','environment':'dev','type':'shared','secretValue':'${LITERAL}'}}) as request:
            self.assertEqual(client.fetch(item),'${LITERAL}')
            path=request.call_args.args[0]
            for flag in ['expandSecretReferences=false','includeImports=false','type=shared']:self.assertIn(flag,path)

    def test_missing_hidden_empty_or_wrong_target_refused(self):
        item=catalog()['aliases']['fixture']['secrets']['FIXTURE']
        for change in [{'secretValue':''},{'secretValueHidden':True},{'secretKey':'WRONG'},{'environment':'prod'},{'type':'personal'}]:
            client=s.Client('https://app.infisical.com');client.token='synthetic-session'
            body={'secretKey':'FIXTURE','environment':'dev','type':'shared','secretValue':'synthetic'};body.update(change)
            with patch.object(client,'request',return_value={'secret':body}),self.assertRaises(s.Refusal):client.fetch(item)

    def test_network_errors_do_not_expose_response_or_credentials(self):
        client=s.Client('https://app.infisical.com')
        with patch.object(client.opener,'open',side_effect=TimeoutError('synthetic-sensitive-error')):
            with self.assertRaises(s.Refusal) as caught:client.request('/fixture')
            self.assertNotIn('synthetic-sensitive-error',str(caught.exception))
        with self.assertRaises(s.Refusal):s.NoRedirect().redirect_request(None,None,None,None,None,None)

    def test_direct_module_entry_preserves_refusal(self):
        with patch.object(s,'require_host'),patch.object(s,'owner_shell',side_effect=s.Refusal('denied')),patch.object(s,'Client') as client,patch('sys.stderr',new_callable=io.StringIO) as err:
            self.assertEqual(s.main(['get','fixture','FIXTURE']),3);client.assert_not_called()
            self.assertIn('refused',err.getvalue())

    def test_response_shapes_and_duplicate_keys_fail_closed(self):
        for body in [b'null', b'[]', b'"synthetic"', b'{"a":1,"a":2}']:
            client=s.Client('https://app.infisical.com')
            response=Mock(); response.read.return_value=body
            context=Mock(); context.__enter__=Mock(return_value=response); context.__exit__=Mock(return_value=False)
            with patch.object(client.opener,'open',return_value=context),self.assertRaises(s.Refusal):
                client.request('/fixture')
        item=catalog()['aliases']['fixture']['secrets']['FIXTURE']
        for body in [None, [], 'synthetic']:
            client=s.Client('https://app.infisical.com');client.token='synthetic'
            with patch.object(client,'request',return_value={'secret':body}),self.assertRaises(s.Refusal):
                client.fetch(item)

    def test_real_parser_preserves_child_arguments(self):
        with patch.object(s,'require_host'),patch.object(s,'execute',return_value=0) as execute:
            self.assertEqual(s.main(['run','fixture','--','/usr/bin/env','--ignore-environment','literal value']),0)
            execute.assert_called_once_with('run','fixture',command=['/usr/bin/env','--ignore-environment','literal value'])
        with patch.object(s,'require_host'),patch.object(s,'execute') as execute,patch('sys.stderr',new_callable=io.StringIO):
            self.assertEqual(s.main(['run','fixture','true']),3);execute.assert_not_called()

    def test_file_mode_owner_link_and_size_checks(self):
        # Real fd traversal and synthetic file; only ownership/mode stat facts are substituted.
        with tempfile.TemporaryDirectory() as directory:
            p=pathlib.Path(directory)/'catalog.json';p.write_text('{"fixture":true}')
            real_fstat=os.fstat
            def facts(fd, fault=None):
                actual=real_fstat(fd)
                is_file=stat.S_ISREG(actual.st_mode)
                return Mock(st_uid=1 if fault=='owner' else 0,
                            st_mode=(stat.S_IFREG|0o644) if is_file else (stat.S_IFDIR|0o755),
                            st_gid=0,st_nlink=2 if is_file and fault=='hardlink' else 1)
            with patch.object(s.os,'fstat',side_effect=facts):
                self.assertEqual(s.protected_json(p),{'fixture':True})
                link=pathlib.Path(directory)/'link.json';link.symlink_to(p)
                with self.assertRaises(OSError):s.protected_json(link)
                with self.assertRaises(s.Refusal):s.protected_json(p,private=True)
            for fault in ['owner','hardlink']:
                with patch.object(s.os,'fstat',side_effect=lambda fd:facts(fd,fault)),self.assertRaises(s.Refusal):s.protected_json(p)
            p.write_bytes(b'x'*(1024*1024+1))
            with patch.object(s.os,'fstat',side_effect=facts),self.assertRaises(s.Refusal):s.protected_json(p)

    def test_exec_replacement_propagates_child_exit_and_signal(self):
        # Subprocess runs the real exec path with synthetic catalog and transport.
        script='''import om_secrets as s, sys
s.protected_json=lambda *a,**k: CATALOG
class FixtureClient:
 def __init__(self,*a):pass
 def fetch(self,item):return 'nonsecret'
s.broker_values=lambda *a,**k: {'APP_VALUE':'nonsecret'}
s.execute('run','fixture',command=sys.argv[1:])
'''.replace('CATALOG',repr(catalog()))
        py_path = str(pathlib.Path(s.__file__).parent)
        if os.environ.get('PYTHONPATH'):
            py_path = os.environ['PYTHONPATH'] + os.pathsep + py_path
        env = {'PATH': os.environ['PATH'], 'PYTHONPATH': py_path}
        for key in ('OM_C1_SETTINGS_FILE', 'OM_SETTINGS_PATH'):
            if key in os.environ:
                env[key] = os.environ[key]
        for command,expected in [(['/bin/sh','-c','exit 23'],23),(['/bin/sh','-c','kill -TERM $$'],-15)]:
            result=subprocess.run([sys.executable,'-c',script,*command],env=env,capture_output=True,timeout=10)
            self.assertEqual(result.returncode,expected);self.assertEqual(result.stdout,b'')


HYGIENE_SENTINEL = 'synthetic-chain-sentinel-4R'
#: Where an exception keeps what it was raised about: JSONDecodeError.doc, UnicodeError.object, OSError.filename...
EXCEPTION_FIELDS = ('args', 'doc', 'object', 'msg', 'reason', 'strerror', 'filename', 'filename2', 'fp', 'hdrs')


def exception_chain(error):
    """Every exception reachable from error through __context__ and __cause__ (a cycle visited once)."""
    seen, stack = [], [error]
    while stack:
        item = stack.pop()
        if item is None or any(item is e for e in seen):
            continue
        seen.append(item)
        stack += [item.__context__, item.__cause__]
    return seen


def assert_clean_chain(test, error, sentinel=HYGIENE_SENTINEL):
    """No exception reachable from error carries sentinel, in its text or in a structured field. A file object
    (HTTPError.fp) is read, because that is where an HTTP error keeps its body."""
    for item in exception_chain(error):
        fields = {name: getattr(item, name, None) for name in EXCEPTION_FIELDS}
        fields.update(vars(item))
        for name, value in fields.items():
            if hasattr(value, 'getvalue'):
                fields[name] = value.getvalue()
        test.assertNotIn(sentinel, str(item) + repr(item) + repr(fields), type(item).__name__)
        test.assertNotIn(sentinel.encode(), repr(fields).encode(), type(item).__name__)


class ExceptionHygiene(unittest.TestCase):
    """PM-7: a public refusal is raised outside the except that caught the original, so the original (a
    JSONDecodeError's doc, an HTTPError's body, a UnicodeError's object) is never its __context__ or __cause__."""

    def response(self, body):
        response = Mock()
        response.read.return_value = body
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        return response

    def assert_public(self, error):
        self.assertIsNone(error.__context__, 'the original exception is still attached')
        self.assertIsNone(error.__cause__)
        assert_clean_chain(self, error)

    def test_send_attaches_nothing_from_the_vault_or_the_network(self):
        import urllib.error
        client = s.Client('https://app.infisical.com')
        client.token = 'synthetic-session'
        body = ('{"secret":{"secretValue":"' + HYGIENE_SENTINEL + '"},BROKEN').encode()
        cases = [
            ('malformed', dict(return_value=self.response(body)), s.VaultLost),
            ('oversized', dict(return_value=self.response(b'"' + HYGIENE_SENTINEL.encode() * 60000)), s.VaultLost),
            ('http error', dict(side_effect=urllib.error.HTTPError('https://app.infisical.com/x', 400, HYGIENE_SENTINEL, {},
                                                                    io.BytesIO(body))), s.VaultStatus),
            ('timeout', dict(side_effect=TimeoutError(HYGIENE_SENTINEL)), s.VaultLost),
            ('reset', dict(side_effect=urllib.error.URLError(ConnectionResetError(HYGIENE_SENTINEL))), s.VaultLost),
            ('redirect', dict(side_effect=s.Refusal(HYGIENE_SENTINEL)), s.Refusal),
        ]
        for name, opened, kind in cases:
            with self.subTest(name), patch.object(client.opener, 'open', **opened), self.assertRaises(kind) as caught:
                client.send('PATCH', '/api/v4/secrets/PASSWORD', {'secretValue': 'synthetic-request'})
            self.assert_public(caught.exception)

    def test_request_attaches_nothing_from_the_vault(self):
        client = s.Client('https://app.infisical.com')
        for name, opened in (('malformed', dict(return_value=self.response(('{"accessToken":"' + HYGIENE_SENTINEL
                                                                             + '",').encode()))),
                             ('timeout', dict(side_effect=TimeoutError(HYGIENE_SENTINEL))),
                             ('not utf-8', dict(return_value=self.response(b'\xff' + HYGIENE_SENTINEL.encode())))):
            with self.subTest(name), patch.object(client.opener, 'open', **opened), self.assertRaises(s.Refusal) as caught:
                client.request('/api/v1/auth/universal-auth/login', {'clientId': 'x', 'clientSecret': 'y'})
            self.assert_public(caught.exception)

    def test_a_failed_sign_in_keeps_its_bare_status_and_is_tried_once(self):
        import urllib.error
        auth = {'clientId': HYGIENE_SENTINEL, 'clientSecret': HYGIENE_SENTINEL}
        body = ('{"message":"' + HYGIENE_SENTINEL + '"}').encode()
        refused = urllib.error.HTTPError('https://app.infisical.com/x', 403, HYGIENE_SENTINEL, {}, io.BytesIO(body))
        for name, opened, reason in (('blocked', dict(side_effect=refused), '403'),
                                     ('timeout', dict(side_effect=TimeoutError(HYGIENE_SENTINEL)), 'no answer'),
                                     ('no token', dict(return_value=self.response(b'{}')), 'no answer')):
            client = s.Client('https://app.infisical.com')
            with self.subTest(name), patch.object(s, 'protected_json', return_value=auth), \
                    patch.object(client.opener, 'open', **opened) as sent:
                for _ in range(3):
                    with self.assertRaises(s.SignInFailed) as caught:
                        client.authenticate()
                    self.assertEqual((caught.exception.reason, str(caught.exception)),
                                     (reason, 'Vault sign-in failed (' + reason + ').'))
                    self.assert_public(caught.exception)
                self.assertEqual((sent.call_count, client.token), (1, None))

    def test_the_last_sign_in_is_recorded_once_per_change_and_never_a_value(self):
        import om_password_manager as pm
        auth = {'clientId': HYGIENE_SENTINEL, 'clientSecret': HYGIENE_SENTINEL}
        with tempfile.TemporaryDirectory() as folder, patch.object(pm, 'STATE', pathlib.Path(folder)), \
                patch.object(s, 'protected_json', return_value=auth):
            os.chmod(folder, 0o700)
            def sign_in(**opened):
                client = s.Client('https://app.infisical.com')
                with patch.object(client.opener, 'open', **opened), contextlib.suppress(s.SignInFailed):
                    client.authenticate()
                text = (pathlib.Path(folder) / pm.SIGN_IN).read_text()
                self.assertNotIn(HYGIENE_SENTINEL, text)
                return json.loads(text)
            with patch.object(pm, 'write_private', wraps=pm.write_private) as written:
                for _ in range(2):
                    self.assertEqual(sign_in(side_effect=TimeoutError(HYGIENE_SENTINEL))['failed'], 'no answer')
                self.assertEqual(written.call_count, 1, 'an unchanged state is not written again')
                good = ('{"accessToken":"' + HYGIENE_SENTINEL + '"}').encode()
                self.assertIsNone(sign_in(return_value=self.response(good))['failed'])
                (pathlib.Path(folder) / pm.SIGN_IN).write_text('{')
                self.assertEqual(sign_in(side_effect=TimeoutError())['failed'], 'no answer', 'a broken record is replaced')
        with patch.object(pm, 'STATE', pathlib.Path('/nonexistent')):
            s.record_sign_in('403')              # a record that cannot be kept never fails the request

    def test_every_vault_request_carries_the_clients_own_name(self):
        """The vault's front answers Python's default name with 403 (error 1010), so no call may send it."""
        client = s.Client('https://app.infisical.com')
        for call in (lambda: client.request('/x'), lambda: client.send('GET', '/x')):
            with patch.object(client.opener, 'open', return_value=self.response(b'{}')) as sent:
                call()
            self.assertEqual(sent.call_args.args[0].get_header('User-agent'), s.USER_AGENT)
        self.assertNotIn('python', s.USER_AGENT.lower())

    def test_broker_values_never_attach_the_broker_answer(self):
        for answer in (('{"ok":true,"values":{"value":"' + HYGIENE_SENTINEL + '"},').encode(),
                       b'\xff{"ok":true,"values":{"value":"' + HYGIENE_SENTINEL.encode() + b'"}}'):
            with self.subTest(answer=answer[:12]), patch.object(s, 'exchange', return_value=answer), \
                    self.assertRaises(s.Refusal) as caught:
                s.broker_values('get', 'fixture', ['value'], 'FIXTURE')
            self.assert_public(caught.exception)


class FakeConnection:
    """The broker socket as exchange() meets it: root peer, the answer in chunks."""

    def __init__(self, answer):
        self.answer, self.sent = answer, b''

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def settimeout(self, seconds):
        pass

    def connect(self, path):
        pass

    def getsockopt(self, *args):
        return struct.pack('3i', 1, 0, 0)

    def sendall(self, data):
        self.sent += data

    def shutdown(self, how):
        pass

    def recv(self, size):
        chunk, self.answer = self.answer[:size], self.answer[size:]
        return chunk


class PasswordManagerClient(unittest.TestCase):
    """PES #149: the client's response bound follows om_pm_api.MAX_RESPONSE for pm.* only, and main() hands every
    Password Manager verb (and get, list and info on a reserved alias) to om_pm_cli; catalog aliases are unchanged."""

    def test_the_response_bound_is_raised_for_pm_requests_only(self):
        import om_pm_api
        self.assertEqual(s.response_limit(b'{"operation":"pm.tree","alias":"password-manager"}'),
                         om_pm_api.MAX_RESPONSE)
        for payload in (b'{"operation":"get","alias":"fixture","name":"FIXTURE"}', b'{"operation":"runtime"}',
                        b'not json', b'[]', b'{"operation":7}'):
            with self.subTest(payload=payload):
                self.assertEqual(s.response_limit(payload), s.RESPONSE_LIMIT)
        big = b'x' * (s.RESPONSE_LIMIT + 1)
        with patch.object(s.socket, 'socket', return_value=FakeConnection(big)):
            self.assertEqual(s.exchange(b'{"operation":"pm.audit","alias":"password-manager"}'), big)
        with patch.object(s.socket, 'socket', return_value=FakeConnection(big)), self.assertRaises(s.Refusal):
            s.exchange(b'{"operation":"get","alias":"fixture","name":"FIXTURE"}')
        with patch.object(s.socket, 'socket', return_value=FakeConnection(b'x' * (om_pm_api.MAX_RESPONSE + 1))), \
                self.assertRaises(s.Refusal):
            s.exchange(b'{"operation":"pm.tree","alias":"password-manager"}')

    def test_main_routes_password_manager_verbs_to_their_cli(self):
        import om_pm_cli
        with patch.object(s, 'require_host'), patch.object(om_pm_cli, 'main', return_value=0) as pm, \
                patch.object(s, 'execute', return_value=0) as execute:
            for argv in (['tree', 'password-manager'], ['default', 'password-manager', 'X', 'e0000000000000001', 'apply'],
                         ['sync', 'on', 'password-manager', 'github.com'], ['adopt', 'apply'],
                         ['get', 'password-manager', 'EXAMPLE_DEMO_PASSWORD', '--entry', 'e0000000000000001'],
                         ['list', 'password-manager-dev'], ['info', 'password-manager', 'EXAMPLE_DEMO']):
                with self.subTest(argv=argv):
                    self.assertEqual(s.main(argv), 0)
                    self.assertEqual(pm.call_args.args, (argv[0], argv[1:]))
            execute.assert_not_called()
            pm.reset_mock()
            for argv in (['get', 'fixture', 'FIXTURE'], ['list', 'fixture'], ['info', 'fixture', 'FIXTURE']):
                with self.subTest(argv=argv):
                    self.assertEqual(s.main(argv), 0)
                    self.assertEqual(execute.call_args.args, tuple(argv))
            pm.assert_not_called()

    def test_an_explained_refusal_prints_its_text_and_others_stay_generic(self):
        import om_pm_cli
        for error, text in ((s.Explained('Use --stdin.'), 'Use --stdin.'),
                            (s.Refusal('synthetic-internal'), 'Secrets operation refused or unavailable'),
                            (s.Coded('busy'), s.MESSAGES['busy'])):
            with self.subTest(error=type(error).__name__), patch.object(s, 'require_host'), \
                    patch.object(om_pm_cli, 'main', side_effect=error), patch('sys.stderr', new_callable=io.StringIO) as err:
                self.assertEqual(s.main(['tree', 'password-manager']), 3)
                self.assertTrue(err.getvalue().startswith(text))
                self.assertNotIn('synthetic-internal', err.getvalue())

    def test_a_password_manager_get_is_the_brokers_to_refuse_not_the_owner_guard(self):
        """OD4: agents read Password Manager values; the catalog get keeps its owner guard (above)."""
        import om_pm_cli
        c = catalog()
        c['schema_version'] = 4
        c['domains'] = dict(c['domains'])
        with patch.object(s, 'owner_shell', side_effect=AssertionError('owner guard on a reserved alias')), \
                patch.object(s, 'protected_json', return_value=c), \
                patch.object(om_pm_cli, 'execute', return_value=0) as execute:
            self.assertEqual(s.execute('get', 'password-manager', 'EXAMPLE_DEMO_PASSWORD'), 0)
        self.assertEqual(execute.call_args.args[0], 'get')
        with patch.object(s, 'owner_shell', side_effect=s.Refusal('restricted')), \
                patch.object(s, 'protected_json') as read, self.assertRaises(s.Refusal):
            s.execute('get', 'fixture', 'FIXTURE')
        read.assert_not_called()


if __name__=='__main__':unittest.main()
