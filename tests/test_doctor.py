"""The machine doctor and what a refused probe means."""
import contextlib
import io
import json
import pathlib
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import support
from support import ROOT, BUS_REFUSAL, SUDO_NNP
import om_core as c
import om_preflight as pre


class InspectionTests(unittest.TestCase):
    def test_refused_probes_are_not_answers(self):
        for out in (BUS_REFUSAL,SUDO_NNP,'sudo: a password is required'):
            with self.subTest(out=out):self.assertFalse(c.inspectable(1,out))
    def test_real_answers_still_grade(self):
        self.assertTrue(c.inspectable(0,'active'));self.assertTrue(c.inspectable(3,'inactive'));self.assertTrue(c.inspectable(1,'invalid option'))
    def test_doctor_has_no_synthetic_violations(self):
        text=(ROOT/'kit/lib/om_doctor.py').read_text()
        self.assertNotIn('Effective SSH inspection failed',text);self.assertNotIn('CE table unavailable',text)
    def test_preflight_refusal_not_a_pass(self):
        # A bus refusal must never satisfy "service is not running" style checks.
        buf=io.StringIO()
        with patch.object(pre,'capture',return_value=(1,BUS_REFUSAL)),patch.object(pre,'query',return_value={'healthy':True}), \
             patch('om_context.inspect',return_value={'mode':'CE CODING SANDBOX','local_privilege_note':'NNP set'}), \
             contextlib.redirect_stdout(buf):
            rc=pre.main(['dev','--json'])
        rows={x['check']:x['status'] for x in json.loads(buf.getvalue())['checks']}
        self.assertEqual(rows['no-running-orca'],'NOT_TESTED');self.assertEqual(rows['time'],'NOT_TESTED');self.assertNotEqual(rc,0)


class OwnerProbeTests(unittest.TestCase):
    """Phase 8 (2.23.0): sudo omctl host check reported pnpm, claude, codex, junie,
    vercel and neon as missing, the logins as unverified and the edge as unavailable, because
    it probed them with root's PATH, home and SSH identity."""

    def test_owner_tools_logins_and_the_edge_are_probed_as_the_owner(self):
        import re
        import om_doctor as d
        self.assertIn('agy', d.TOOLS)
        self.assertEqual(d.OWNER_TOOLS['agy'], 'agy')
        text = (ROOT / 'kit/lib/om_doctor.py').read_text()
        self.assertIn("rc,o=capture(owner([exe,'version' if cmd=='doctl' else '--version']),timeout=15)", text)
        self.assertIn('for row in auth_rows(): add(*row)', text)
        self.assertIn('edge_summary(lambda op, params: edge_call(op, params, argv=owner(EDGE_SSH)))', text)
        self.assertFalse(re.search(r'capture\((?:\[cmd|cmd,|EDGE_SSH)', text), 'a bare owner probe is back')

    def test_auth_rows_use_every_registry_row_and_normalized_states(self):
        import om_auth_registry as auth
        import om_doctor as d
        states = (auth.AUTHENTICATED, auth.NOT_TESTED, auth.NA, auth.UNREACHABLE, auth.TOKEN_INVALID,
                  auth.MISSING, auth.BLOCKED, auth.POLICY_DENIED, auth.WRONG_IDENTITY, auth.REAUTH_REQUIRED)
        rows = [auth.row(p, auth.Status(p.id, state)) for p, state in zip(auth.PROVIDERS, states)]
        with patch.object(auth, 'check', return_value={'providers': rows}) as check:
            result = d.auth_rows()
        check.assert_called_once_with()
        self.assertEqual([r[1] for r in result], ['auth:' + p.id for p in auth.PROVIDERS])
        self.assertEqual([r[0] for r in result], ['PASS', 'NOT_TESTED', 'NOT_TESTED'] + ['WARN'] * (len(rows) - 3))

    def test_main_auth_json_includes_registry_rows(self):
        import om_auth_registry as auth
        rc, report = self.host_report()
        rows = [r for r in report['checks'] if r['check'].startswith('auth:')]
        self.assertEqual([r['check'] for r in rows], ['auth:' + p.id for p in auth.PROVIDERS])
        self.assertIn(rc, (0, 1, 2))  # unrelated machine checks are mocked, not acceptance evidence
        checks = {r['check'] for r in report['checks']}
        self.assertIn('browser-profile', checks)  # host check carries the OM Browser rows
        import om_doctor as d
        with patch.dict(c._DEPLOY['gateway'], enabled=True), \
                patch.object(c, 'EDGE_HOST', c.EDGE_HOST or 'gateway-fixture'), \
                patch.object(d, 'edge_call', side_effect=ValueError('Gateway outcome unknown.')):
            _, edge_report = self.host_report(extra_args=['--edge'])
        edge_row = {r['check']: r for r in edge_report['checks']}['edge:reachable']
        self.assertEqual((edge_row['level'], edge_row['detail']), ('WARN', 'the gateway did not answer'))

    def test_tailscale_payloads_with_a_version_warning(self):
        version = 'Warning: client version "1.106.4" != tailscaled server version "1.104.7"'
        ip_warning = 'Warning: an unrelated address diagnostic'
        status_warning = 'Warning: an unrelated status diagnostic'
        prefs_warning = '# Warning: an unrelated preferences diagnostic'
        out = {
            ('tailscale', 'ip', '-4'): (0, '\n'.join((version, ip_warning, '100.64.0.10'))),
            ('tailscale', 'status', '--json'): (0, '\n'.join((version, status_warning, '{"BackendState":"Running"}'))),
            ('tailscale', 'debug', 'prefs'): (0, '\n'.join(('# ' + version, prefs_warning, '{"RunSSH":false}'))),
        }
        _, report = self.host_report(out)
        rows = report['checks']
        checks = {row['check']: row for row in rows}
        self.assertEqual((checks['tailscale-ip']['level'], checks['tailscale-ip']['detail']), ('PASS', '100.64.0.10'))
        self.assertEqual(checks['tailscale-state']['level'], 'PASS')
        self.assertEqual(checks['tailscale-role']['level'], 'PASS')
        mismatch, = [row for row in rows if row['check'] == 'tailscale-version']
        self.assertEqual((mismatch['level'], mismatch['detail']), ('WARN', version))
        self.assertEqual(mismatch['remedy'], 'restart tailscaled after a Tailscale package update')
        self.assertCountEqual(
            [row['detail'] for row in rows if row['check'] == 'tailscale-diagnostic' and row['level'] == 'WARN'],
            [ip_warning, status_warning, prefs_warning],
        )

        out[('tailscale', 'ip', '-4')] = (1, version + '\nno current Tailscale IPs')
        out[('tailscale', 'debug', 'prefs')] = (0, version + '\n{"RunSSH":true}')
        _, report = self.host_report(out)
        checks = {row['check']: row for row in report['checks']}
        self.assertEqual(checks['tailscale-ip']['level'], 'FAIL')
        self.assertEqual(checks['tailscale-role']['level'], 'FAIL')

    def host_report(self, out=None, extra_args=()):
        import om_auth_registry as auth
        import om_doctor as d
        fixture = json.loads((ROOT / 'tests/fixtures/auth_check.json').read_text())['data']
        common = dict(capture=lambda argv, **kwargs: (out or {}).get(tuple(argv), (1, '')),
                      privileged=list, deferred_rows=lambda: [],
                      standalone_acceptance=lambda: ('INFO', 'mocked'),
                      tool_rows=lambda *a: [], install_row=lambda *a: ('INFO', 'install', 'mocked'),
                      records=lambda *a: [])
        with patch.multiple(d, **common), patch.object(auth, 'check', return_value=fixture), \
             patch.object(c, 'INSTALLED', ROOT / 'kit'), \
             patch('om_toolchain.observe', return_value={'state': 'unknown', 'reason': 'mocked'}), \
             patch('om_tailnet.firewall', return_value={'status': 'NOT_TESTED', 'detail': 'mocked'}), \
             patch('om_tailnet.listener', return_value={'status': 'NOT_TESTED', 'detail': 'mocked'}), \
             patch('om_orca.status', return_value={'service': {}, 'errors': [], 'context': None, 'inspected': False,
                                                    'pending_activation': None, 'detail': 'mocked', 'scope': 'mocked'}), \
             patch('om_projects.audit', return_value=[]), patch('om_hermes.doctor_rows', return_value=[]), \
             patch('om_browser.doctor_rows', return_value=[{'level': 'INFO', 'check': 'browser-profile', 'detail': 'mocked'}]), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            rc = d.main(['--json', '--auth', *extra_args])
        return rc, json.loads(output.getvalue())

    def test_under_sudo_that_means_the_owner_account_path_home_and_directory(self):
        import om_doctor as d
        with patch('os.geteuid', return_value=0):
            argv = d.owner(['pnpm', '--version'])
        i = argv.index('/usr/bin/setpriv')
        self.assertEqual(argv[i:i + 4], ['/usr/bin/setpriv', '--no-new-privs', '--reuid=' + c.OWNER, '--regid=' + c.OWNER])
        self.assertEqual(argv[0], '/usr/bin/unshare')
        env = dict(a.split('=', 1) for a in argv if '=' in a and not a.startswith('-'))
        self.assertEqual(env['HOME'], str(c.HOME))
        # An unreadable caller directory (sudo -i from /root) made pnpm fail: probe from home. The
        # probe's PATH is root-owned: the owner's begins with directories workers can write.
        self.assertEqual(argv[-6:], ['/usr/bin/env', '-C', str(c.HOME), 'PATH=/usr/local/bin:/usr/bin', 'pnpm', '--version'])
        with patch('os.geteuid', return_value=1000):
            self.assertEqual(d.owner(['/usr/bin/gh', 'auth', 'status']),
                             ['/usr/bin/env', '-C', str(c.HOME), 'PATH=/usr/local/bin:/usr/bin', '/usr/bin/gh', 'auth', 'status'])


class ObservationToolTests(unittest.TestCase):
    """2.23.2: a Hermes observation unit sees the system bus, and pnpm, claude and others live in
    directories sandboxed workers can write; host check does not run them there."""

    def test_a_restricted_context_reads_owner_tools_and_runs_only_root_owned_ones(self):
        import om_doctor as d
        import om_toolchain as tc
        ran = []
        found = {'claude': tc.seen('2.1.283', 'metadata'), 'codex': tc.missing('absent'),
                 'pnpm': tc.unknown('not inspectable here: PermissionError')}
        with patch.object(d, 'capture', side_effect=lambda argv, **kw: ran.append(argv[-2]) or (0, 'v1')), \
             patch.object(tc, 'observe', side_effect=lambda name, execute=False: found.get(name, tc.seen('1', 'metadata'))):
            rows = {r[1]: r for r in d.tool_rows(True)}
        self.assertFalse([exe for exe in ran if not exe.startswith('/usr/bin/')], 'no owner-installed tool ran')
        self.assertEqual(len(ran), len(d.TOOLS) - len(d.OWNER_TOOLS))
        self.assertEqual(rows['tool:claude'][0], 'INFO')
        self.assertIn('files show 2.1.283', rows['tool:claude'][2])
        self.assertEqual((rows['tool:codex'][0], rows['tool:pnpm'][0]), ('FAIL', 'NOT_TESTED'))

    def test_an_owner_context_runs_each_tool_by_its_own_path(self):
        import om_doctor as d
        import om_toolchain as tc
        ran = []
        with patch.object(d, 'capture', side_effect=lambda argv, **kw: ran.append(argv) or ((0, 'v1') if 'pnpm' in argv[-2] else (127, ''))):
            rows = dict((r[1], r[0]) for r in d.tool_rows(False))
        self.assertEqual((rows['tool:pnpm'], rows['tool:codex']), ('PASS', 'FAIL'))
        exes = [argv[-2] for argv in ran]
        self.assertIn(str(tc.LAUNCHERS['claude']), exes)
        self.assertIn('/usr/bin/git', exes)
        self.assertFalse([e for e in exes if '/' not in e], 'nothing is found through PATH')

    def test_the_observation_is_recognised_by_its_own_cgroup(self):
        import om_doctor as d
        with tempfile.TemporaryDirectory() as t:
            cg = pathlib.Path(t) / 'cgroup'
            cg.write_text('0::/om.slice/om-workloads.slice/om-hermes-observe-0123456789ab.service\n')
            self.assertTrue(d.hermes_observation(cg))
            cg.write_text('0::/user.slice/user-1000.slice/session-4.scope\n')
            self.assertFalse(d.hermes_observation(cg))
            self.assertFalse(d.hermes_observation(pathlib.Path(t) / 'missing'))


class OrcaReleaseAgreementTests(unittest.TestCase):
    """Mocked. A marker file is not evidence about the executable that actually runs."""

    def test_pin_is_normalised_and_readable(self):
        import om_doctor as d
        self.assertTrue(str(d.orca_pin()).startswith('v'))

    def test_pin_matches_the_shipped_toolchain(self):
        import om_doctor as d
        pin=json.loads((ROOT/'kit/templates/toolchain.json').read_text())['orca']
        self.assertEqual(d.orca_pin(),pin)


class NodeReleaseAgreementTests(unittest.TestCase):
    def test_host_report_compares_system_node_with_the_installed_pin(self):
        for reviewed, running, level in ((26, '26.13.1', 'PASS'), (26, '24.22.3', 'FAIL'),
                                          (24, '24.22.3', 'PASS')):
            with self.subTest(reviewed=reviewed, running=running):
                row, node = self.report(json.dumps({'node_major': reviewed}), running)
                self.assertEqual(row['level'], level)
                self.assertIn('/usr/bin/node', row['detail'])
                self.assertIn('reviewed major ' + str(reviewed), row['detail'])
                node.assert_called_once_with(['/usr/bin/node', '--version'], timeout=20)

    def test_host_report_flags_a_missing_or_broken_node_pin(self):
        for pin in (None, '{}', '{"node_major": true}', '{"node_major": "26"}', '[]', '{'):
            with self.subTest(pin=pin):
                row, node = self.report(pin, '26.13.1')
                self.assertEqual(row['level'], 'FAIL')
                self.assertIn('toolchain.json', row['detail'])
                self.assertIn('node_major', row['detail'])
                node.assert_not_called()

    def test_tmp_reports_space_and_file_slots_in_the_owner_report_and_the_monitor(self):
        # #1281: /tmp (a tmpfs) ran out of file slots while it still had space.
        import om_doctor as d
        usage = lambda used: SimpleNamespace(used=used, total=100, free=100 - used)
        slots = lambda used: SimpleNamespace(f_files=1000, f_ffree=1000 - used)
        for monitor in (False, True):
            for space, files, expected in ((10, 100, ('PASS', 'PASS')), (10, 900, ('PASS', 'WARN')),
                                           (90, 100, ('WARN', 'PASS')), (96, 100, ('FAIL', 'PASS'))):
                with self.subTest(monitor=monitor, space=space, files=files), \
                        self.mocked_host() as (capture, _), \
                        patch('shutil.disk_usage', side_effect=lambda p: usage(space if p == '/tmp' else 1)), \
                        patch('os.statvfs', side_effect=lambda p: slots(files if p == '/tmp' else 1)):
                    rows = {row['check']: row['level'] for row in d.check_rows(monitor=monitor)}
                    self.assertEqual((rows['space:/tmp'], rows['inodes:/tmp']), expected)
                    self.assertEqual((rows['space:/'], rows['inodes:/home']), ('PASS', 'PASS'))
                    mounts = [call.args[0][-1] for call in capture.call_args_list if call.args[0][:1] == ['findmnt']]
                    self.assertEqual('/tmp' in mounts, not monitor)

    def test_an_out_of_memory_kill_in_any_slice_is_reported(self):
        # Dec 24: the kernel killed a browser page; only the workload slice was counted, and that said 0.
        import om_doctor as d
        for kills, level in ((0, 'PASS'), (1, 'WARN')):
            for monitor in (False, True):
                with self.subTest(kills=kills, monitor=monitor), self.mocked_host() as _, \
                        patch.object(d, 'BASELINE', pathlib.Path('/nonexistent/baseline.json')):
                    d.pathlib.Path('/proc/vmstat').write_text(f'pgfault 12\noom_kill {kills}\n')
                    rows = {row['check']: row['level'] for row in d.check_rows(monitor=monitor)}
                    self.assertEqual(rows['workload-oom-events'], level)

    def test_a_browser_warns_before_its_memory_is_full(self):
        # Dec 24: at 6 GiB the kernel braked the whole slice, no agent could connect to close a tab, and nothing had warned.
        import om_doctor as d
        gib = 2**30
        for current, cache, high, level in ((4.5, 0, 6, 'WARN'), (4.4, 0, 6, 'PASS'), (6.4, 0.2, 6, 'WARN'),
                                            (5.9, 2, 6, 'PASS'), (6.4, 0, None, 'PASS'), (6.4, None, 6, 'NOT_TESTED')):
            for monitor in (False, True):
                with self.subTest(current=current, cache=cache, high=high, monitor=monitor), self.mocked_host() as _:
                    group = d.pathlib.Path('/sys/fs/cgroup/om.slice/om-browser.slice')
                    group.mkdir(parents=True)
                    (group / 'memory.current').write_text(f'{int(current * gib)}\n')
                    (group / 'memory.high').write_text('max\n' if high is None else f'{high * gib}\n')
                    (group / 'memory.stat').write_text('anon 1\n' if cache is None else (
                        f'anon 1\nactive_file 0\ninactive_file {int(cache * gib)}\nslab_reclaimable 0\n'))
                    rows = {row['check']: row for row in d.check_rows(monitor=monitor)}
                    row = rows['browser-memory:browser']
                    self.assertEqual(row['level'], level)
                    self.assertEqual('stalls' in row['detail'], level == 'WARN')

    def test_claude_scratch_on_disk_warns_above_its_size(self):
        import om_doctor as d
        limit = d.CLAUDE_SCRATCH_WARN_GIB * 2**30
        for size, level in ((0, 'PASS'), (limit, 'PASS'), (limit + 2**30, 'WARN')):
            with self.subTest(size=size), self.mocked_host(), patch.object(d, 'claude_scratch_bytes', return_value=size):
                rows = {row['check']: row['level'] for row in d.check_rows()}
                self.assertEqual(rows['claude-scratch'], level)
        with tempfile.TemporaryDirectory() as tmp:
            (pathlib.Path(tmp) / 'blob').write_bytes(b'x' * 8192)
            self.assertGreaterEqual(d.claude_scratch_bytes(tmp), 8192)
            self.assertEqual(d.claude_scratch_bytes(tmp + '/missing'), 0)

    def test_source_inventory_names_the_arch_package(self):
        inventory = (ROOT / 'docs/reference/SOURCES.md').read_text()
        line = next(line for line in inventory.splitlines() if line.startswith('| Node.js major |'))
        self.assertIn('| pacman | Arch extra/nodejs |', line)

    @contextlib.contextmanager
    def mocked_host(self, pin=None, node_version='26.13.1'):
        """Every probe of the host check answered by a fixture; yields the two mocked `capture` calls."""
        import om_doctor as d
        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
            kit = pathlib.Path(directory)
            (kit / 'templates').mkdir()
            if pin is not None:
                (kit / 'templates/toolchain.json').write_text(pin)
            (kit / 'proc').mkdir()
            (kit / 'proc/meminfo').write_text('MemAvailable: 8388608 kB\nMemTotal: 67108864 kB\n')

            def fixture_path(path):
                if path.startswith(('/proc/', '/sys/')):
                    return kit / path.lstrip('/')
                return pathlib.Path(path)

            enter = stack.enter_context
            enter(patch.object(c, 'INSTALLED', kit))
            enter(patch.object(d, '__file__', str(kit / 'lib/om_doctor.py')))
            enter(patch.object(d, 'pathlib', SimpleNamespace(Path=fixture_path)))
            enter(patch.object(d, 'ORCA_ROOT', kit / 'orca'))
            for name, value in {
                'standalone_acceptance': ('INFO', 'mocked'), 'tool_rows': [], 'claude_scratch_bytes': 0,
                'install_row': ('INFO', 'install', 'mocked'), 'deferred_rows': [], 'records': [],
                'orca_workspace_roots': None, 'privileged': [], 'hermes_observation': False,
            }.items():
                enter(patch.object(d, name, return_value=value))
            for name, value in {
                'om_toolchain._restricted': False, 'om_network.query': {'healthy': True},
                'om_tailnet.firewall': {'status': 'NOT_TESTED', 'detail': 'mocked'},
                'om_tailnet.listener': {'status': 'NOT_TESTED', 'detail': 'mocked'},
                'om_orca.status': {'inspected': False, 'detail': 'mocked', 'scope': 'mocked'},
                'om_projects.audit': [], 'om_hermes.doctor_rows': [],
                'om_browser.doctor_rows': [],
                'shutil.disk_usage': SimpleNamespace(used=1, total=2, free=1),
                'os.statvfs': SimpleNamespace(f_files=2, f_ffree=1),
            }.items():
                enter(patch(name, return_value=value))
            capture = enter(patch.object(d, 'capture', return_value=(1, '')))
            node = enter(patch('om_toolchain.capture', return_value=(0, 'v' + node_version)))
            yield capture, node

    def report(self, pin, node_version):
        import om_doctor as d
        with self.mocked_host(pin, node_version) as (capture, node), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            d.main(['--json'])
        self.assertFalse(any(call.args[0][:1] == ['node'] for call in capture.call_args_list))
        row = next(row for row in json.loads(output.getvalue())['checks'] if row['id'] == 'node-major')
        return row, node


class ReadingTests(unittest.TestCase):
    """4.1.0: every row says what it is (a fault, missing coverage, the owner's decision) and, when there is
    one, its next step; `passed` and the exit code keep their meaning."""

    def rows(self, *levels_checks):
        return [{'level': level, 'check': check, 'detail': 'd'} for level, check in levels_checks]

    def test_categories_and_remedies_follow_the_row_and_the_caller(self):
        import om_doctor as d
        rows = self.rows(('FAIL', 'install'), ('NOT_TESTED', 'standalone-agent-boundary'), ('INFO', 'reboot-pending'),
                         ('INFO', 'tool-pins'), ('NOT_TESTED', 'sshd-policy'), ('NOT_TESTED', 'tool:codex'),
                         ('PASS', 'identity'), ('WARN', 'pressure:cpu'))
        for r in rows:
            r['category'] = d.category(r)
        self.assertEqual([r['category'] for r in rows],
                         ['fault', 'coverage', 'deferred', 'deferred', 'coverage', 'coverage', 'ok', 'fault'])
        self.assertEqual(d.remedy(rows[0], False), 'sudo omctl host update apply --missing')
        self.assertEqual(d.remedy(rows[0], True), 'omctl host update apply --missing', 'root is never told sudo')
        self.assertEqual(d.remedy(rows[1], True), 'omctl agents test os apply')
        self.assertEqual(d.remedy(rows[4], False), 'sudo omctl host check')
        self.assertIsNone(d.remedy(rows[4], True), 'never "sudo" to someone who is root already')
        self.assertIn('your own shell', d.remedy(rows[5], True))
        self.assertIsNone(d.remedy(rows[7], False), 'no generic advice')
        # Review (UX m9): a row that could not be read is coverage, never "your decision".
        unknown = {'level': 'NOT_TESTED', 'check': 'reboot-pending', 'detail': 'd'}
        self.assertEqual(d.category(unknown), 'coverage')
        self.assertNotIn('reboot when convenient', str(d.remedy(unknown, True)))
        self.assertEqual(d.remedy({'level': 'WARN', 'check': 'auth:gh', 'detail': 'd'}, False), 'omctl auth heal apply')
        self.assertEqual(d.summary(rows), {'health': 'faults', 'coverage': 'partial',
                                           'items': {'fault': 2, 'coverage': 3, 'deferred': 2, 'ok': 1}})

    def test_an_old_oom_kill_stops_warning_once_a_baseline_is_a_day_old(self):
        import om_doctor as d
        with tempfile.TemporaryDirectory() as t:
            base = pathlib.Path(t) / 'baseline.json'
            level, _, text = d.oom_row({'oom_kill': '2'}, 1000.0, 'boot-1', False, base)
            self.assertEqual(level, 'WARN')
            self.assertIn('no baseline yet', text)
            self.assertFalse(base.exists(), 'only a root run writes the baseline')
            d.oom_row({'oom_kill': '2'}, 1000.0, 'boot-1', True, base)
            self.assertEqual(oct(base.stat().st_mode & 0o777), '0o644', 'every context reads it')
            level, _, text = d.oom_row({'oom_kill': '2'}, 2000.0, 'boot-1', False, base)
            self.assertEqual(level, 'PASS')
            self.assertIn('0 OOM kills since', text)
            level, _, text = d.oom_row({'oom_kill': '3'}, 3000.0, 'boot-1', False, base)
            self.assertEqual(level, 'WARN')
            self.assertIn('1 OOM kills since', text)
            level, _, _ = d.oom_row({'oom_kill': '0'}, 3000.0, 'boot-2', False, base)
            self.assertEqual(level, 'PASS', 'a baseline from another boot is not used')

    def test_root_runs_root_only_probes_directly_because_sudo_refuses_under_no_new_privileges(self):
        # dev.host.check runs the host check as root in a NoNewPrivileges unit, where sudo -n always refuses.
        import om_doctor as d
        with patch('os.geteuid', return_value=0):
            self.assertEqual(d.privileged(['sshd', '-T']), ['sshd', '-T'])
        with patch('os.geteuid', return_value=1000):
            self.assertEqual(d.privileged(['sshd', '-T']), ['sudo', '-n', 'sshd', '-T'])
        source = (ROOT / 'kit/lib/om_doctor.py').read_text()
        self.assertNotIn("capture(['sudo','-n'", source)

    def test_pending_decisions_are_information(self):
        import om_doctor as d
        import om_machine_update as mu
        state = {'pending': True, 'pins': []}
        with patch('om_core.reboot_pending', return_value=True), patch.object(mu, 'candidate_state', return_value=state), \
                patch.object(mu, 'describe_candidate', return_value='pod 0.6.6 -> 0.7.1'):
            rows = d.deferred_rows()
        self.assertEqual([(r[0], r[1]) for r in rows], [('INFO', 'reboot-pending'), ('INFO', 'tool-pins')])
        self.assertIn('pod 0.6.6 -> 0.7.1', rows[1][2])

    def test_the_owner_view_shows_what_needs_attention_with_its_next_step(self):
        import om_doctor as d
        rows = self.rows(('PASS', 'identity'), ('FAIL', 'install'), ('INFO', 'reboot-pending'), ('NOT_TESTED', 'sshd-policy'))
        for r in rows:
            r['category'] = d.category(r)
            hint = d.remedy(r, False)
            if hint:
                r['remedy'] = hint
        result = {'checks': rows, 'summary': d.summary(rows), 'not_tested': 1, 'scope': 'PARTIAL: x'}
        text = d.render(result)
        self.assertTrue(text.startswith('Host check: faults · 1 passed · coverage partial'))
        self.assertIn('FAIL install: d → sudo omctl host update apply --missing', text)
        self.assertIn('Your decisions (not faults):', text)
        self.assertNotIn('identity', text)
        self.assertIn('PASS identity: d', d.render(result, details=True))

    def test_memcg_oom_kills_name_service_and_close_after_quiet_period_while_host_oom_stays_strict(self):
        import om_doctor as d
        # Real kernel oom-kill lines from Sat Dec 26 04:34 China time (Dec 25 14:02 & 14:05 EST).
        journal_lines = '\n'.join([
            f'1798225360.075926 {c.DEV_HOST} kernel: oom-kill:constraint=CONSTRAINT_MEMCG,nodemask=(null),'
            r'cpuset=system-om\x2dgov\x2dcredential.slice,mems_allowed=0,'
            r'oom_memcg=/system.slice/system-om\x2dgov\x2dcredential.slice/'
            r'om-gov-credential@166-89715-641808_13219333-0.service,'
            r'task_memcg=/system.slice/system-om\x2dgov\x2dcredential.slice/'
            r'om-gov-credential@166-89715-641808_13219333-0.service,task=python3,pid=641810,uid=0',
            f'1798225514.442709 {c.DEV_HOST} kernel: oom-kill:constraint=CONSTRAINT_MEMCG,nodemask=(null),'
            r'cpuset=om-credmem-cold1.service,mems_allowed=0,'
            r'oom_memcg=/system.slice/om-credmem-cold1.service,'
            r'task_memcg=/system.slice/om-credmem-cold1.service,task=python3,pid=697505,uid=0',
        ])
        parsed = d.parse_kernel_oom_kills(journal_lines)
        self.assertEqual(len(parsed), 2)
        with tempfile.TemporaryDirectory() as t:
            base = pathlib.Path(t) / 'baseline.json'
            # Baseline from earlier the same morning (09:11:14 EST) with 0 OOM kills.
            d.oom_row({'oom_kill': '0'}, 1798207874.0, 'boot-1', True, base)

            # 5 minutes after the last service-limit kill: WARN and name both services.
            level, check, text = d.oom_row({'oom_kill': '2'}, 1798225514.0 + 300, 'boot-1', False, base,
                                           kernel_kills=parsed)
            self.assertEqual((level, check), ('WARN', 'workload-oom-events'))
            self.assertIn('om-credmem-cold1.service', text)
            self.assertIn('om-gov-credential@.service', text)

            # At 04:34 China time (~89 minutes after the last service-limit kill, past quiet period): PASS.
            level, _, text = d.oom_row({'oom_kill': '2'}, 1798230840.0, 'boot-1', False, base,
                                       kernel_kills=parsed)
            self.assertEqual(level, 'PASS')

            # Even without a baseline yet, service-limit kills past the quiet period close themselves.
            missing_base = pathlib.Path(t) / 'missing-baseline.json'
            level, _, _ = d.oom_row({'oom_kill': '2'}, 1798230840.0, 'boot-1', False, missing_base,
                                    kernel_kills=parsed)
            self.assertEqual(level, 'PASS')

            # A host-wide OOM kill (CONSTRAINT_NONE) stays strict (WARN) even after the quiet period.
            host_line = (
                f'1798225600.000000 {c.DEV_HOST} kernel: oom-kill:constraint=CONSTRAINT_NONE,nodemask=(null),'
                'cpuset=/,mems_allowed=0,oom_memcg=/,task_memcg=/user.slice,task=node,pid=700001,uid=1000'
            )
            host_parsed = d.parse_kernel_oom_kills(journal_lines + '\n' + host_line)
            level, _, _ = d.oom_row({'oom_kill': '3'}, 1798230840.0, 'boot-1', False, base,
                                    kernel_kills=host_parsed)
            self.assertEqual(level, 'WARN')

            # Unaccounted vmstat kills (more kills than journal entries) fail closed as WARN.
            level, _, _ = d.oom_row({'oom_kill': '3'}, 1798230840.0, 'boot-1', False, base,
                                    kernel_kills=parsed)
            self.assertEqual(level, 'WARN')

            # Unreadable kernel journal (None) fails closed as WARN.
            level, _, _ = d.oom_row({'oom_kill': '2'}, 1798230840.0, 'boot-1', False, base,
                                    kernel_kills=None)
            self.assertEqual(level, 'WARN')


if __name__ == '__main__':
    unittest.main()
