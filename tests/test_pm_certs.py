"""Private-host certificate exceptions in the Password Manager (PES #149 R12 c, PR B): the store's ledger, the broker's
pm.cert, pm.cert_check and pm.cert_window, and the one policy file the broker writes.

Mocked: a temporary state folder stands in for /var/lib/ce-secrets-broker and a temporary folder for
/etc/ce-dev/browser-policies (test_pm_store's StoreCase); peers are classified from synthetic /proc facts. Hosts
are private examples (192.168.99.20, fd00::5, nas.lan); certificates are synthetic digests.

What must hold: an exception names a private host of its account's origins and a leaf's SHA-256; accept and revoke are
ordinary writes for the owners, the agents and the controller, never a Default change; a check spans both partitions;
the window opens only for a host and leaf the ledger holds, holds exactly one key for one host, is written atomically
root 0644 and is closed again, at the latest by the first broker request after CERT_WINDOW_S; the broker writes no other
file there.
"""
import support  # noqa: F401  (first: guards pwd and the network)
import json
import os
import pathlib
import socket
import stat
import time
import unittest
from unittest.mock import patch

import ce_password_manager as pm
import ce_pm_api as api
import ce_pm_store as pms
import ce_secrets as s
import ce_secrets_broker as b
from test_pm_store import (NOW, PRINCIPALS, PROD, PW1, DEV, Fixtures, StoreCase, assert_clean,
                           new_account, peer)

LAN = '192.168.99.20'
LEAF = 'a' * 64
NEW_LEAF = 'b' * 64
ORIGINS = ('https://example.test', 'https://192.168.99.20:8443', 'http://192.168.99.20', 'https://[fd00::5]',
           'https://nas.lan')
WRITERS = sorted(api.WRITERS | {api.CONTROLLER})


def record(host=LAN, sha256=LEAF, **over):
    return dict({'host': host, 'sha256': sha256, 'error': 'net::ERR_CERT_AUTHORITY_INVALID',
                 'accepted_by': {'principal': 'owner'}, 'accepted_at': pms.iso(NOW)}, **over)


class Ledger(unittest.TestCase):
    """The store's rules for an account's cert_exceptions (contract section 2, R12 c)."""

    def account(self, **over):
        account = new_account(origins=ORIGINS)
        account.update(over)
        return account

    def test_a_valid_record_and_every_host_form(self):
        exceptions = [record(), record(sha256=NEW_LEAF), record(host='fd00::5'), record(host='nas.lan', error=None),
                      record(sha256='c' * 64, accepted_by={'principal': 'controller', 'on_behalf': 'orca_agent',
                                                       'label': 'task: nas'})]
        pms.validate_account(self.account(cert_exceptions=exceptions), 'prod')
        self.assertEqual(pms.MAX_EXCEPTIONS, api.MAX_CERT_EXCEPTIONS, 'the store uses the contract\'s limit')

    def test_invalid_records_are_refused(self):
        bad = {
            'public host': record(host='example.test'),
            'tailnet address': record(host='100.64.0.35'),
            'loopback': record(host='127.0.0.1'),
            'a port': record(host='192.168.99.20:8443'),
            'uppercase': record(host='NAS.lan'),
            'brackets': record(host='[fd00::5]'),
            'uncompressed IPv6': record(host='fd00:0:0:0:0:0:0:5'),
            'zone': record(host='fe80::1%eth0'),
            'not an origin of the account': record(host='192.168.99.21'),
            'short digest': record(sha256='a' * 63),
            'uppercase digest': record(sha256='A' * 64),
            'error text': record(error='a self-signed certificate'),
            'unknown principal word': record(accepted_by={'principal': 'Owner!'}),
            'extra field': dict(record(), port=443),
            'missing field': {k: v for k, v in record().items() if k != 'accepted_at'},
            'bad time': record(accepted_at='today'),
        }
        for name, item in bad.items():
            with self.subTest(name), self.assertRaises(pms.Invalid):
                pms.validate_account(self.account(cert_exceptions=[item]), 'prod')
        with self.assertRaises(pms.Invalid):
            pms.validate_account(self.account(cert_exceptions=[record(), record()]), 'prod')
        with self.assertRaises(pms.Invalid):
            pms.validate_account(self.account(cert_exceptions=[record(sha256='%064x' % i)
                                                               for i in range(api.MAX_CERT_EXCEPTIONS + 1)]), 'prod')

    def test_accept_revoke_and_the_check(self):
        account = self.account()
        by = {'principal': 'hermes', 'label': 'row 7'}
        pms.cert_accept(account, LAN, LEAF, 'net::ERR_CERT_AUTHORITY_INVALID', by=by, now=NOW)
        self.assertEqual(account['revision'], 2)
        with self.assertRaises(s.Coded) as caught:
            pms.cert_accept(account, LAN, LEAF, None, by=by, now=NOW)
        self.assertEqual(caught.exception.code, 'exists')
        pms.cert_accept(account, LAN, NEW_LEAF, None, by=by, now=NOW)
        self.assertEqual([e['sha256'] for e in account['cert_exceptions']], [LEAF, NEW_LEAF], 'the older one is kept')
        for host, code in (('example.test', 'refused'), ('192.168.99.21', 'refused')):
            with self.subTest(host), self.assertRaises(s.Coded) as caught:
                pms.cert_accept(account, host, LEAF, None, by=by, now=NOW)
            self.assertEqual(caught.exception.code, code)
        body = pms.empty_body()
        body['partitions']['dev']['accounts'][account['id']] = account
        self.assertTrue(pms.cert_holds(body, LAN, NEW_LEAF))
        self.assertFalse(pms.cert_holds(body, LAN, 'c' * 64))
        self.assertFalse(pms.cert_holds(body, 'nas.lan', LEAF))
        self.assertEqual(pms.cert_revoke(account, LAN, now=NOW), 2)
        with self.assertRaises(s.Coded) as caught:
            pms.cert_revoke(account, LAN, now=NOW)
        self.assertEqual(caught.exception.code, 'not_found')
        self.assertFalse(pms.cert_holds(body, LAN, LEAF))
        full = self.account(cert_exceptions=[record(sha256='%064x' % i) for i in range(api.MAX_CERT_EXCEPTIONS)])
        with self.assertRaises(s.Coded) as caught:
            pms.cert_accept(full, LAN, LEAF, None, by=by, now=NOW)
        self.assertEqual(caught.exception.code, 'too_large')

    def test_a_full_list_of_the_longest_records_is_valid(self):
        """4.5.1 data review R1: the list's byte budget follows its record bound, so MAX_CERT_EXCEPTIONS records with
        the longest labels and error names are valid, and only the count refuses the next one, as too_large."""
        label = '\U0001F600' * pms.MAX_CLIENT_LABEL
        long = lambda i: record(sha256='%064x' % i, error='net::ERR_' + 'X' * 64,
                                accepted_by={'principal': 'controller', 'on_behalf': 'orca_agent', 'label': label})
        self.assertLessEqual(len(pms.canonical(long(0)).encode('utf-8')), pms.MAX_EXCEPTION_BYTES)
        full = self.account(cert_exceptions=[long(i) for i in range(api.MAX_CERT_EXCEPTIONS)])
        pms.validate_account(full, 'prod')
        with self.assertRaises(s.Coded) as caught:
            pms.cert_accept(full, LAN, LEAF, None, by={'principal': 'owner', 'label': label}, now=NOW)
        self.assertEqual(caught.exception.code, 'too_large')


#: What a private name resolves to in these tests (ce_pm_api.private_resolution asks socket.getaddrinfo).
NAMES = {'nas.lan': ['192.168.99.21'], 'printer.local': ['fd00::30'], 'public.lan': ['203.0.113.9'],
         'mixed.home.arpa': ['192.168.99.22', '203.0.113.10']}


def resolve(host, port, *args, **kwargs):
    if host not in NAMES:
        raise socket.gaierror(-2, 'Name or service not known')
    return [(socket.AF_INET6 if ':' in a else socket.AF_INET, socket.SOCK_STREAM, 6, '', (a, port)) for a in NAMES[host]]


class Operations(Fixtures):
    """pm.cert, pm.cert_check and pm.cert_window through the broker's handle(), for every principal."""

    def test_a_named_host_is_accepted_and_opened_only_when_it_resolves_privately(self):
        """PR B review B5: a .lan, .local or .home.arpa name is a private host only when every address it resolves
        to is private; the broker resolves it itself before it accepts an exception or opens a window."""
        with self.store().writing() as tx:
            tx.partition('prod')['accounts'][self.lan['id']]['origins'] += [
                'https://public.lan', 'https://mixed.home.arpa', 'https://gone.lan']
            tx.commit()
        for host, code in (('public.lan', 'address_public'), ('mixed.home.arpa', 'address_public'),
                           ('gone.lan', 'address_unknown')):
            with self.subTest(host):
                self.refused('owner', {'operation': 'pm.cert', 'alias': PROD, 'account': '/lan/nas/admin/',
                                       'action': 'accept', 'host': host, 'sha256': LEAF}, code)
        self.assertEqual(self.exceptions(), [])
        self.cert('owner', host='nas.lan')
        self.call('controller', {'operation': 'pm.cert_window', 'state': 'reset'})
        permit = self.call('controller', {'operation': 'pm.cert_window', 'state': 'prepare',
                                          'host': 'nas.lan', 'sha256': LEAF})['permit']
        NAMES['nas.lan'] = ['203.0.113.11']            # pointed at a public server since it was accepted
        try:
            self.refused('controller', {'operation': 'pm.cert_window', 'host': 'nas.lan', 'sha256': LEAF,
                                        'state': 'open', 'permit': permit}, 'address_public')
        finally:
            NAMES['nas.lan'] = ['192.168.99.21']

    def setUp(self):
        super().setUp()
        resolver = patch.object(api.socket, 'getaddrinfo', side_effect=resolve)
        resolver.start()
        self.addCleanup(resolver.stop)
        self.lan = new_account('/lan/nas/admin/', label='NAS', origins=ORIGINS, passwords=(PW1,))
        with self.store().writing() as tx:
            tx.partition('prod')['accounts'][self.lan['id']] = self.lan
            tx.commit()

    def cert(self, principal, action='accept', host=LAN, sha256=LEAF, account='/lan/nas/admin/', alias=PROD, **extra):
        request = {'operation': 'pm.cert', 'alias': alias, 'account': account, 'action': action, 'host': host}
        if sha256 is not None:
            request['sha256'] = sha256
        return self.call(principal, dict(request, **extra))

    def exceptions(self, account_id=None, partition='prod'):
        return self.account(account_id or self.lan['id'], partition)['cert_exceptions']

    def check(self, principal, host=LAN, sha256=LEAF):
        return self.call(principal, {'operation': 'pm.cert_check', 'host': host, 'sha256': sha256})['accepted']

    def win(self, principal, state, host=LAN, sha256=LEAF):
        if state == 'open':
            self.call(principal, {'operation': 'pm.cert_window', 'state': 'reset'})
            permit = self.call(principal, {'operation': 'pm.cert_window', 'host': host, 'sha256': sha256,
                                           'state': 'prepare'})['permit']
            self.window_request = {'operation': 'pm.cert_window', 'host': host, 'sha256': sha256, 'permit': permit}
        return self.call(principal, dict(self.window_request, state=state))

    def test_every_writer_and_the_controller_accept_and_revoke_without_asking_anyone(self):
        for principal in WRITERS:
            with self.subTest(principal=principal):
                before = self.account(self.lan['id'])['revision']
                generation = self.generation()
                extra = {'on_behalf': 'orca_agent', 'label': 'task: reach the nas'} if principal == 'controller' else {}
                if principal == 'controller':
                    request = {'operation': 'pm.cert', 'alias': PROD, 'account': '/lan/nas/admin/', 'action': 'accept',
                               'host': LAN, 'sha256': LEAF, 'error': 'net::ERR_CERT_AUTHORITY_INVALID', **extra}
                    out = self.call(principal, request, on_behalf='orca_agent')
                else:
                    out = self.cert(principal, error='net::ERR_CERT_AUTHORITY_INVALID')
                self.assertEqual((out['action'], out['host'], out['sha256'], out['exceptions'], out['changed']),
                                 ('accept', LAN, LEAF, 1, True))
                self.assertEqual(self.account(self.lan['id'])['revision'], before + 1)
                self.assertEqual(self.generation(), generation + 1)
                item = self.exceptions()[0]
                self.assertEqual({k: item[k] for k in ('host', 'sha256', 'error')},
                                 {'host': LAN, 'sha256': LEAF, 'error': 'net::ERR_CERT_AUTHORITY_INVALID'})
                self.assertEqual(item['accepted_by']['principal'], principal)
                if principal == 'controller':
                    self.assertEqual(item['accepted_by'], {'principal': 'controller', 'on_behalf': 'orca_agent',
                                                           'label': 'task: reach the nas'})
                self.assertFalse(self.relay, 'nobody is asked: not a Default change (OD4, OD5)')
                self.assertEqual(self.account(self.lan['id'])['default'], self.lan['default'])
                out = self.cert(principal, 'revoke', sha256=None) if principal != 'controller' else self.call(
                    principal, {'operation': 'pm.cert', 'alias': PROD, 'account': '/lan/nas/admin/', 'action': 'revoke',
                                'host': LAN}, on_behalf='orca_agent')
                self.assertEqual((out['action'], out['removed'], out['exceptions']), ('revoke', 1, 0))

    def test_the_controllers_accept_is_on_the_agents_tier(self):
        """The controller accepts only for an agent's tab, so its accept stops where an agent's writes stop: an agent
        cannot spend the owner's room through the controller (4.5.0 review F11's tiers)."""
        size = (self.base / 'pm' / 'store.json').stat().st_size
        request = {'operation': 'pm.cert', 'alias': PROD, 'account': '/lan/nas/admin/', 'action': 'accept',
                   'host': LAN, 'sha256': LEAF}
        with patch.object(pms, 'MAX_STORE', size + pms.AGENT_RESERVE + 64):
            with self.assertRaises(s.Coded) as caught:
                self.call('controller', request, on_behalf='orca_agent')
            self.assertEqual(caught.exception.code, 'too_large')
            self.assertEqual(self.exceptions(), [])
            self.assertEqual(self.cert('owner')['exceptions'], 1, 'the owner still has room')

    def test_refusals(self):
        self.cert('owner')
        cases = {
            'the same host and leaf again': ({}, 'exists'),
            'a public host': ({'host': 'example.test'}, 'refused'),
            'the tailnet': ({'host': '100.64.0.35'}, 'refused'),
            'a host with a port': ({'host': '192.168.99.20:8443'}, 'refused'),
            'a host not among the origins': ({'host': '192.168.99.21'}, 'refused'),
            'no sha256': ({'sha256': None}, 'refused'),
            'a short sha256': ({'sha256': 'a' * 63}, 'refused'),
            'an error that is no net error': ({'error': 'self-signed'}, 'refused'),
            'an unknown action': ({'action': 'trust'}, 'refused'),
            'revoke with a digest': ({'action': 'revoke'}, 'refused'),
            'revoke of a host without one': ({'action': 'revoke', 'host': 'nas.lan', 'sha256': None}, 'not_found'),
            'an unknown account': ({'account': '/lan/nas/nobody/'}, 'absent'),
            'an unknown field': ({'port': 443}, 'refused'),
        }
        for name, (over, code) in cases.items():
            with self.subTest(name):
                request = {'operation': 'pm.cert', 'alias': PROD, 'account': '/lan/nas/admin/', 'action': 'accept',
                           'host': LAN, 'sha256': LEAF}
                request.update(over)
                request = {k: v for k, v in request.items() if v is not None}
                self.refused('owner', request, code)
        self.assertEqual(len(self.exceptions()), 1)
        with self.store().writing() as tx:
            tx.partition('prod')['accounts'][self.lan['id']]['cert_exceptions'] = [
                record(sha256='%064x' % i) for i in range(api.MAX_CERT_EXCEPTIONS)]
            tx.commit()
        self.refused('hermes', {'operation': 'pm.cert', 'alias': PROD, 'account': '/lan/nas/admin/', 'action': 'accept',
                                'host': LAN, 'sha256': LEAF}, 'too_large')
        for principal in ('relay',):
            with patch.object(s, 'protected_json') as config, self.assertRaises(s.Coded):
                b.handle({'operation': 'pm.cert', 'alias': PROD, 'account': '/lan/nas/admin/', 'action': 'accept',
                          'host': LAN, 'sha256': LEAF}, peer(principal), [])
            config.assert_not_called()

    def test_an_origin_that_goes_takes_its_hosts_exceptions(self):
        self.cert('owner')
        self.cert('owner', host='nas.lan')
        out = self.write('owner', 'meta', account='/lan/nas/admin/',
                         changes={'origins': ['https://example.test', 'https://nas.lan']})
        self.assertEqual(out['revoked_exceptions'], [LAN])
        self.assertEqual([e['host'] for e in self.exceptions()], ['nas.lan'])
        self.assertEqual(self.audit()[-1].get('hosts'), [LAN])

    def test_the_check_spans_both_partitions_and_is_quiet(self):
        dev = new_account('/lan/nas/fixture/', origins=ORIGINS, partition='dev', passwords=())
        with self.store().writing() as tx:
            tx.partition('dev')['accounts'][dev['id']] = dev
            tx.commit()
        self.cert('owner', host='nas.lan', account='/lan/nas/fixture/', alias=DEV)
        audited = len(self.audit())
        for principal in ('controller', 'owner_ui'):
            with self.subTest(principal):
                self.assertIs(self.check(principal, 'nas.lan', LEAF), True)
                self.assertIs(self.check(principal, 'nas.lan', NEW_LEAF), False)
                self.assertIs(self.check(principal, LAN, LEAF), False)
                self.assertIs(self.check(principal, 'example.test', LEAF), False, 'a public host is never accepted')
        self.assertEqual(len(self.audit()), audited, 'a check is recorded only when refused')
        for bad in ({'host': 'NAS.lan', 'sha256': LEAF}, {'host': 'nas.lan', 'sha256': 'x'},
                    {'host': 'nas.lan:443', 'sha256': LEAF}):
            self.refused('owner_ui', dict(bad, operation='pm.cert_check'), 'refused')
        self.assertEqual(self.audit()[-1]['outcome'], 'refused')
        for principal in sorted(set(PRINCIPALS) - {'controller', 'owner_ui'}):
            with self.subTest(principal), patch.object(s, 'protected_json'), self.assertRaises(s.Coded):
                b.handle({'operation': 'pm.cert_check', 'host': LAN, 'sha256': LEAF}, peer(principal), [])

    def test_the_window_opens_only_for_what_the_ledger_holds_and_holds_one_key_for_one_host(self):
        self.refused('owner_ui', {'operation': 'pm.cert_window', 'host': LAN, 'sha256': LEAF, 'state': 'open'}, 'refused')
        self.assertFalse(self.window.exists())
        self.cert('owner')
        self.cert('owner', host='fd00::5')
        out = self.win('controller', 'open')
        self.assertEqual((out['state'], out['host'], out['sha256']), ('open', LAN, LEAF))
        self.assertEqual(self.window.read_bytes(), b'{"SSLErrorOverrideAllowedForOrigins":["192.168.99.20"]}\n')
        self.assertEqual(stat.S_IMODE(os.stat(self.window).st_mode), 0o644, 'Chromium reads it as the owner')
        self.assertEqual(os.stat(self.window).st_uid, os.geteuid())
        # One host at a time: an open for another host replaces it; an IPv6 literal is bracketed.
        self.win('owner_ui', 'open', host='fd00::5')
        self.assertEqual(json.loads(self.window.read_text()), {api.CERT_WINDOW_KEY: ['[fd00::5]']})
        self.refused('owner_ui', {'operation': 'pm.cert_window', 'host': LAN, 'sha256': NEW_LEAF, 'state': 'open'},
                     'refused')
        self.refused('owner_ui', {'operation': 'pm.cert_window', 'host': 'example.test', 'sha256': LEAF,
                                  'state': 'open'}, 'refused')
        self.assertEqual(json.loads(self.window.read_text()), {api.CERT_WINDOW_KEY: ['[fd00::5]']}, 'a refusal changes nothing')
        out = self.win('controller', 'close')
        self.assertEqual(out['state'], 'close')
        self.assertEqual(self.window.read_bytes(), pm.WINDOW_CLOSED)
        self.assertEqual(pm.WINDOW_CLOSED, b'{"SSLErrorOverrideAllowedForOrigins":[]}\n')
        self.assertEqual(sorted(p.name for p in self.window.parent.iterdir()), ['ce-cert-window.json'],
                         'the broker writes no other file there')
        windows = [e for e in self.audit() if e['op'] == 'pm.cert_window' and e['outcome'] == 'ok'
                   and e['action'] in ('open', 'close')]
        self.assertEqual([(e['action'], e['host'], e['sha256']) for e in windows],
                         [('open', LAN, LEAF), ('open', 'fd00::5', LEAF), ('close', 'fd00::5', LEAF)])
        # A window is a use, kept with the reads: navigating to the host again and again never pushes out a change.
        streams = {name: [json.loads(line) for line in (self.base / 'pm' / name).read_text().splitlines()]
                   for name in ('audit.jsonl', 'audit-reads.jsonl')}
        self.assertEqual(len([e for e in streams['audit-reads.jsonl'] if e['op'] == 'pm.cert_window' and e['action'] in ('open', 'close')]), 3)
        self.assertFalse([e for e in streams['audit.jsonl'] if e['op'] == 'pm.cert_window'])
        for principal in sorted(set(PRINCIPALS) - {'controller', 'owner_ui'}):
            with self.subTest(principal), patch.object(s, 'protected_json'), self.assertRaises(s.Coded):
                b.handle({'operation': 'pm.cert_window', 'host': LAN, 'sha256': LEAF, 'state': 'open'}, peer(principal), [])
        self.assertEqual(self.window.read_bytes(), pm.WINDOW_CLOSED)
        assert_clean(self, self.state_files() + self.window.read_bytes(), 'the window and the audit')

    def test_a_machine_without_the_policy_folder_answers_unavailable(self):
        self.cert('owner')
        self.call('controller', {'operation': 'pm.cert_window', 'state': 'reset'})
        permit = self.call('controller', {'operation': 'pm.cert_window', 'state': 'prepare',
                                          'host': LAN, 'sha256': LEAF})['permit']
        with patch.object(pm, 'CERT_WINDOW', self.base / 'no-such-folder' / 'ce-cert-window.json'):
            for state in ('open', 'close'):
                with self.subTest(state):
                    self.refused('controller', {'operation': 'pm.cert_window', 'host': LAN, 'sha256': LEAF,
                                                'permit': permit, 'state': state}, 'unavailable')

    def test_a_revoked_exception_opens_no_window(self):
        self.cert('owner')
        self.cert('owner', 'revoke', sha256=None)
        self.refused('controller', {'operation': 'pm.cert_window', 'host': LAN, 'sha256': LEAF, 'state': 'open'},
                     'refused')
        self.assertFalse(self.window.exists())


class Window(StoreCase):
    """The window file itself: atomic, closed again by the next broker request after CERT_WINDOW_S."""

    def setUp(self):
        super().setUp()
        self.seed()

    def test_a_future_window_timestamp_expires_after_a_clock_step_back(self):
        """Re-check B3, based on probe_b6_b7.py: a future mtime cannot extend a policy window."""
        now = time.time()
        for ahead in (6, 3600):
            with self.subTest(ahead=ahead):
                pm.write_window(['nas.lan'])
                os.utime(self.window, (now + ahead, now + ahead))
                pm.window_guard(self.window, clock=lambda: now, sleep=lambda _: None, rounds=1)
                self.assertEqual(self.window.read_bytes(), pm.WINDOW_CLOSED)
                self.assertEqual(self.audit()[-1]['action'], 'expired')
        # Ordinary timestamp granularity / a small clock correction stays within the documented grace.
        pm.write_window(['nas.lan'])
        os.utime(self.window, (now + 4, now + 4))
        self.assertFalse(pm.expire_window(self.window, now=now))
        self.assertEqual(self.window.read_bytes(), pm.window_text(['nas.lan']))

    def test_the_guard_closes_a_window_at_its_deadline_with_no_broker_request(self):
        """PR B review B6: ce-browser-cert-window.service closes an open window at CERT_WINDOW_S though no broker
        request comes, and never a window opened since: expire_window looks at the file again before it writes."""
        pm.write_window([LAN])
        opened = os.stat(self.window).st_mtime
        sleeps = []
        pm.window_guard(self.window, clock=lambda: opened + api.CERT_WINDOW_S - 1, sleep=sleeps.append, rounds=1)
        self.assertEqual(self.window.read_bytes(), pm.window_text([LAN]), 'not before its deadline')
        self.assertEqual(sleeps, [1], 'a look each second while one is open')
        pm.window_guard(self.window, clock=lambda: opened + api.CERT_WINDOW_S, sleep=sleeps.append, rounds=1)
        self.assertEqual(self.window.read_bytes(), pm.WINDOW_CLOSED)
        self.assertEqual(self.audit()[-1]['action'], 'expired')
        pm.window_guard(self.window, clock=lambda: opened + 999, sleep=sleeps.append, rounds=1)
        self.assertEqual(sleeps[-1], 5, 'each five seconds while none is')
        # A window opened just now: late for the one before it, not for this one, which stays open.
        pm.write_window([LAN])
        late = opened + api.CERT_WINDOW_S + 1
        os.utime(self.window, (late, late))
        pm.window_guard(self.window, clock=lambda: late, sleep=sleeps.append, rounds=1)
        self.assertEqual(self.window.read_bytes(), pm.window_text([LAN]))
        # A close that fails is tried again the next second.
        with patch.object(pm, 'expire_window', side_effect=OSError(16, 'busy')):
            pm.window_guard(self.window, clock=lambda: late + 999, sleep=sleeps.append, rounds=2)
        self.assertEqual(sleeps[-2:], [1, 1])
        pm.window_guard(self.window, clock=lambda: late + api.CERT_WINDOW_S, sleep=sleeps.append, rounds=1)
        self.assertEqual(self.window.read_bytes(), pm.WINDOW_CLOSED)

    def test_an_expiry_never_waits_behind_the_store_lock(self):
        """PR B review B14: a long store write (a sync holds the store's lock while Infisical answers) never delays an
        expiry: the window has a lock of its own, held only around its look and write."""
        pm.write_window([LAN])
        opened = os.stat(self.window).st_mtime
        with self.store().locked():
            started = time.monotonic()
            self.assertTrue(pm.expire_window(self.window, now=opened + api.CERT_WINDOW_S))
            self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(self.window.read_bytes(), pm.WINDOW_CLOSED)
        # While the window's own lock is held (a write in progress), an expiry is busy and the guard tries again.
        pm.write_window([LAN])
        opened = os.stat(self.window).st_mtime
        with pm.window_lock():
            with self.assertRaises(s.Coded) as caught:
                pm.expire_window(self.window, now=opened + api.CERT_WINDOW_S)
        self.assertEqual(caught.exception.code, 'busy')
        self.assertTrue(pm.expire_window(self.window, now=opened + api.CERT_WINDOW_S))

    def test_the_guard_unit_runs_with_the_browser_and_only_writes_the_window(self):
        import ce_browser as B
        import ce_browser_instances as I
        # The template carries instance placeholders; the guard exists only for main (the one certificate window).
        unit = I.render((pathlib.Path(B.TEMPLATES) / 'ce-browser-cert-window.service').read_text(), I.MAIN)
        for line in ('Before=ce-browser.service', 'User=root', 'Restart=always', 'PrivateNetwork=yes',
                     'ExecStart=/usr/bin/python3 -I /usr/local/lib/ce-dev/bin/ce-secrets-broker window-guard',
                     'ReadWritePaths=-/etc/ce-dev/browser-policies', 'StateDirectory=ce-secrets-broker',
                     'CapabilityBoundingSet=', 'NoNewPrivileges=yes', 'ProtectSystem=strict', 'WantedBy=multi-user.target'):
            self.assertIn('\n' + line + '\n', unit)
        self.assertIn('ce-browser-cert-window.service', B.installable(), 'browser setup enables it')

    def test_the_write_is_atomic_in_the_same_folder_and_leaves_no_temporary_file(self):
        steps = []
        real_replace, real_fsync = os.replace, os.fsync

        def replace(src, dst):
            steps.append(('replace', pathlib.Path(src).parent == pathlib.Path(dst).parent,
                          stat.S_IMODE(os.stat(src).st_mode), pathlib.Path(src).read_bytes()))
            return real_replace(src, dst)

        def fsync(fd):
            steps.append(('fsync',))
            return real_fsync(fd)
        (self.window.parent / ('.' + self.window.name + '.0123.tmp')).write_bytes(b'{"left":"behind"}')
        with patch.object(pm.os, 'replace', side_effect=replace), patch.object(pm.os, 'fsync', side_effect=fsync):
            pm.write_window([LAN])
        self.assertEqual(steps[0], ('fsync',), 'the data is synced before the rename')
        self.assertEqual(steps[1], ('replace', True, 0o644, pm.window_text([LAN])))
        self.assertEqual(steps[2], ('fsync',), 'and the folder after it')
        self.assertEqual(sorted(p.name for p in self.window.parent.iterdir()), ['ce-cert-window.json'],
                         'an interrupted write\'s temporary file is removed')
        with patch.object(pm.os, 'write', side_effect=OSError('disk full')), self.assertRaises(OSError):
            pm.write_window([])
        self.assertEqual(self.window.read_bytes(), pm.window_text([LAN]), 'a failed write leaves the previous one')
        self.assertEqual(sorted(p.name for p in self.window.parent.iterdir()), ['ce-cert-window.json'])

    def test_an_old_window_is_closed_by_the_next_broker_request_and_a_closed_one_costs_one_stat(self):
        pm.write_window([LAN])
        opened = os.stat(self.window).st_mtime
        self.assertFalse(pm.expire_window(now=opened + api.CERT_WINDOW_S - 1))
        self.assertEqual(self.window.read_bytes(), pm.window_text([LAN]))
        self.assertTrue(pm.expire_window(now=opened + api.CERT_WINDOW_S))
        self.assertEqual(self.window.read_bytes(), pm.WINDOW_CLOSED)
        last = self.audit()[-1]
        self.assertEqual(last, {'at': last['at'], 'ns': last['ns'], 'principal': None, 'mode': 'expiry',
                                'op': 'pm.cert_window', 'action': 'expired', 'partition': None, 'outcome': 'ok'})
        reads = (self.base / 'pm' / 'audit-reads.jsonl').read_text().splitlines()
        self.assertEqual(json.loads(reads[-1])['action'], 'expired', 'kept with the window it closes')
        calls = []
        real_stat = os.stat
        with patch.object(pm.os, 'stat', side_effect=lambda *a, **k: calls.append(a) or real_stat(*a, **k)), \
                patch.object(pm.os, 'open', side_effect=AssertionError('nothing is opened')), \
                patch.object(pm.pms.Store, 'locked', side_effect=AssertionError('no lock is taken')):
            for _ in range(3):
                self.assertFalse(pm.expire_window(now=opened + 10 * api.CERT_WINDOW_S))
        self.assertEqual(len(calls), 3, 'one stat per request while no window is open')
        self.window.unlink()
        self.assertFalse(pm.expire_window(), 'no window file is a closed window')

    def test_every_request_on_the_broker_socket_asks_first_and_never_fails_for_it(self):
        asked = []
        with patch.object(pm, 'expire_window', side_effect=lambda: asked.append(1)):
            b.close_expired_window()
        self.assertEqual(asked, [1])
        with patch.object(pm, 'expire_window', side_effect=OSError('read-only')):
            b.close_expired_window()          # swallowed: the request goes on
        import inspect
        source = inspect.getsource(b.serve)
        self.assertIn('if kind == BROKER:\n            close_expired_window()', source,
                      'the broker socket closes an old window before any request; the relay socket writes nothing')


class FenceTests(StoreCase):
    """Real broker admission, ledger, filesystem fence and policy writer; synthetic peer facts and private state."""

    def setUp(self):
        super().setUp()
        account = new_account(origins=ORIGINS)
        pms.cert_accept(account, LAN, LEAF, None, by={'principal': 'owner'}, now=NOW)
        self.seed(account)
        self.enterContext(patch.object(s, 'protected_json', return_value=self.catalog))
        self.request('reset')

    def request(self, state, **fields):
        return b.handle(dict(operation='pm.cert_window', state=state, **fields), peer('controller'), [])['result']

    def prepare(self):
        permit = self.request('prepare', host=LAN, sha256=LEAF)['permit']
        return dict(host=LAN, sha256=LEAF, permit=permit)

    def refused(self, state, **fields):
        with self.assertRaises(s.Coded) as caught:
            self.request(state, **fields)
        self.assertEqual(caught.exception.code, 'refused')

    def test_close_before_queued_receive_fences_open_and_replays(self):
        import struct
        import types
        fields = self.prepare()
        # The full open already sits in a real socket's receive queue. No broker instance has started receiving it.
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        right.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
        left.sendall(json.dumps(dict(operation='pm.cert_window', state='open', **fields)).encode())
        left.shutdown(socket.SHUT_WR)
        self.request('close', **fields)
        credentials = (os.getpid(), os.getuid(), os.getgid())
        queued = b.receive(right, types.SimpleNamespace(credentials=credentials, check=lambda: None))
        with self.assertRaises(s.Coded) as caught:
            b.handle(queued, peer('controller'), [])
        self.assertEqual(caught.exception.code, 'refused')
        self.assertEqual(self.window.read_bytes(), pm.WINDOW_CLOSED)
        self.refused('open', **fields)
        self.refused('close', **fields)

    def test_late_open_after_successful_close_and_old_replays_cannot_replace_new_flow(self):
        first = self.prepare()
        self.refused('open', **dict(first, sha256=NEW_LEAF))   # a permit never replaces the accepted-leaf gate
        self.refused('open', **dict(first, host='example.test'))
        self.request('open', **first)
        self.refused('open', **first)             # duplicate cannot renew policy mtime / its expiry
        self.request('close', **first)
        second = self.prepare()
        self.request('open', **second)
        before = self.window.stat().st_mtime_ns
        for state in ('open', 'close'):
            self.refused(state, **first)
        self.assertEqual(self.window.stat().st_mtime_ns, before)
        self.assertEqual(self.window.read_bytes(), pm.window_text([LAN]))
        self.request('close', **second)
        self.refused('open', **second)
        self.assertLess((self.base / pm.WINDOW_FENCE).stat().st_size, 1024)

    def test_consumption_survives_process_death_before_policy_write(self):
        fields = self.prepare()
        class Crash(BaseException):
            pass
        original = pm.write_window
        def crash(hosts, path=None):
            if hosts:
                raise Crash()
            return original(hosts, path)
        with patch.object(pm, 'write_window', side_effect=crash), self.assertRaises(Crash):
            self.request('open', **fields)
        # A fresh Operation/Store reads the consumed durable record, even though no open policy write occurred.
        self.assertEqual(self.window.read_bytes(), pm.WINDOW_CLOSED)
        self.refused('open', **fields)
        self.request('reset')
        self.refused('open', **fields)

    def test_atomic_write_failures_before_and_after_fence_rename_do_not_authorize_reopen(self):
        for after in (False, True):
            with self.subTest(after_rename=after):
                fields = self.prepare()
                self.request('open', **fields)
                real_replace = os.replace
                def replace(src, dst):
                    if pathlib.Path(dst).name == pm.WINDOW_FENCE:
                        if after:
                            real_replace(src, dst)
                        raise OSError('synthetic interrupted fence write')
                    return real_replace(src, dst)
                with patch.object(pm.os, 'replace', side_effect=replace), self.assertRaises(s.Coded) as caught:
                    self.request('close', **fields)
                self.assertEqual(caught.exception.code, 'unavailable')
                self.refused('open', **fields)    # used before the close attempt, never reusable
                self.request('reset')
                self.assertEqual(self.window.read_bytes(), pm.WINDOW_CLOSED)

    def test_missing_or_unsafe_state_never_authorizes_an_open(self):
        fields = self.prepare()
        path = self.base / pm.WINDOW_FENCE
        path.unlink()
        self.refused('open', **fields)
        self.refused('prepare', host=LAN, sha256=LEAF)
        self.request('reset')                    # explicit closed initialization, never inferred by open
        self.refused('open', **fields)
        good = path.read_bytes()
        for raw in (b'{}', b'[]', b'{' + b' ' * 1024, good.replace(b'1', b'true', 1),
                    good.replace(b'"state":', b'"state":"closed","state":')):
            path.write_bytes(raw)
            self.refused('reset')
            self.assertEqual(path.read_bytes(), raw, 'retain corrupt state for diagnosis')
        path.write_bytes(good)
        for mode in (0o644, 0o660):
            path.chmod(mode)
            self.refused('reset')
        path.chmod(0o600)
        link = self.base / 'fence-link'
        os.link(path, link)
        self.refused('reset')
        link.unlink()
        path.unlink()
        path.symlink_to('fence-link')
        with self.assertRaises((s.Coded, OSError)):
            self.request('reset')

    def test_new_controller_reconciles_before_old_queued_open_lands(self):
        import asyncio
        from types import SimpleNamespace
        from ce_browser_ctl import Config, server, certs
        from ce_browser_ctl.broker import Broker
        from test_browser_controller import FakeDesktop
        old = self.prepare()
        tick = [100.0]
        async def scenario():
            config = Config(state=self.base / 'controller', downloads=self.base / 'downloads', home=self.base,
                            cert_window_reader=lambda: certs.read_window(self.window, trusted_uid=os.geteuid()))
            ctl = server.Controller(config, broker=Broker(lambda req: b.handle(req, peer('controller'), [])['result']),
                                    desktop=FakeDesktop(), log_fn=lambda _: None)
            async def engine_call(*args, **kw):
                return {'targets': []}
            ctl.engine = SimpleNamespace(generation=1, call=engine_call)
            ctl.certs.clock = lambda: tick[0]
            self.assertTrue(ctl.certs.blocked())
            await ctl.certs.rescan()
            self.assertTrue(ctl.certs.fence_ready)
            self.assertTrue(ctl.certs.blocked(), 'the real reset close has a reload allowance')
            tick[0] += 80.99
            self.assertTrue(ctl.certs.blocked())
            tick[0] += .02
            self.assertFalse(ctl.certs.blocked())
            # Old open remained queued throughout new controller startup and beyond the former 171 s bound.
            tick[0] += 10000
            self.refused('open', **old)
            self.assertEqual(self.window.read_bytes(), pm.WINDOW_CLOSED)
            self.assertFalse(ctl.certs.blocked())
        asyncio.run(scenario())

    def test_reset_without_catalog_or_store_keeps_principal_and_input_gates(self):
        # This also models a fresh browser install before vault configure/adopt; reset has no data authority.
        fresh = self.base / 'fresh'
        fresh.mkdir(mode=0o700)
        with patch.object(pm, 'STATE', fresh), patch.object(pm, 'store', side_effect=lambda: pms.Store(fresh)), \
                patch.object(s, 'protected_json', side_effect=AssertionError('no catalog')):
            self.assertEqual(self.request('reset'), {'state': 'reset'})
            for principal in sorted(set(PRINCIPALS) - {'controller', 'owner_ui'}):
                with self.subTest(principal), self.assertRaises(s.Coded):
                    b.handle({'operation': 'pm.cert_window', 'state': 'reset'}, peer(principal), [])
            self.refused('reset', host=LAN)
        self.assertEqual(self.window.read_bytes(), pm.WINDOW_CLOSED)
        self.assertFalse((fresh / 'pm' / 'store.json').exists())


if __name__ == '__main__':
    unittest.main()
