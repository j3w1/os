"""Coordinator admission and owner.file.send.

The file-send tests cover which files CE reads (ce_delivery) and how the root step hands one to
the relay (ce_admin_fam_owner.send_file). Mocked: the relay and the owner's confinement are stand-ins;
the relay's own checks are in test_telegram_relay.DocumentTests."""
import fcntl
import hashlib
import json
import os
import pathlib
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

import support  # noqa: F401

import ce_admin_exec
import ce_admin_fam_owner as fam
import ce_delivery as d
import ce_delivery_admission as admission
from ce_delivery_policy import LIMITS, read_policy


class ReadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = pathlib.Path(self.tmp.name).resolve() / 'home'
        (self.home / 'archive/pod').mkdir(parents=True)
        (self.home / 'evidence').mkdir()
        self.file = self.home / 'archive/pod/transcript.md'
        self.file.write_text('# transcript\n')

    def refused(self, text, words):
        with self.assertRaises(d.Refused) as e:
            d.read(text, self.home)
        self.assertIn(words, str(e.exception))

    def test_a_file_under_a_shared_folder_is_read_whole_with_its_identity(self):
        for text in ('~/archive/pod/transcript.md', str(self.file)):
            data, info = d.read(text, self.home)
            self.assertEqual(data, b'# transcript\n')
            self.assertEqual(info, {'name': 'transcript.md', 'root': 'archive', 'size': 13,
                                    'sha256': hashlib.sha256(data).hexdigest()})

    def test_only_the_shared_folders_and_plain_paths(self):
        (self.home / '.config').mkdir()
        (self.home / '.config/x.txt').write_text('x')
        self.refused('~/.config/x.txt', 'OS sends files from')
        self.refused('/etc/hostname', 'OS sends files from')
        self.refused('~/archive/../.config/x.txt', 'without . or ..')
        self.refused('archive/pod/transcript.md', 'absolute path')
        self.refused('~/archive', 'folder')
        self.refused('', 'Name the file')

    def test_links_second_names_and_special_files_are_refused(self):
        os.symlink(self.file, self.home / 'archive/link.md')
        self.refused('~/archive/link.md', 'symbolic link')
        os.symlink(self.home / 'archive/pod', self.home / 'evidence/pod')
        self.refused('~/evidence/pod/transcript.md', 'symbolic link')
        os.link(self.file, self.home / 'evidence/second.md')
        self.refused('~/archive/pod/transcript.md', 'hard link')
        os.mkfifo(self.home / 'archive/pipe')
        self.refused('~/archive/pipe', 'not a regular file')       # and it never waits for a writer
        self.refused('~/archive/missing.md', 'no such file')

    def test_names_of_keys_and_environment_files_are_refused_whatever_they_hold(self):
        for name in ('.env', 'prod.env', '.env.local', 'deploy.pem', 'id_ed25519', 'auth.json', 'gcp-credentials.json'):
            (self.home / 'archive' / name).write_text('x')
            with self.subTest(name):
                self.refused('~/archive/' + name, 'named like a key')
        (self.home / 'dev/x/.git').mkdir(parents=True)
        (self.home / 'dev/x/.git/config').write_text('x')
        self.refused('~/dev/x/.git/config', 'named like a key')

    def test_empty_oversized_and_changing_files_are_refused(self):
        (self.home / 'archive/empty').write_text('')
        self.refused('~/archive/empty', 'empty')
        with self.assertRaises(d.Refused) as e:
            d.read('~/archive/pod/transcript.md', self.home, limit=5)
        self.assertIn('at most 5', str(e.exception))
        real = os.fstat
        calls = []

        def growing(fd):
            calls.append(fd)
            st = real(fd)
            if len(calls) == 2:          # the second look, after reading: the file was rewritten meanwhile
                return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid,
                                       st.st_size + 1, st.st_atime, st.st_mtime, st.st_ctime))
            return st
        with patch.object(d.os, 'fstat', side_effect=growing):
            self.refused('~/archive/pod/transcript.md', 'changed while it was read')

    def test_the_owner_side_command_prints_the_file_or_one_refusal_line(self):
        env = dict(os.environ, HOME=str(self.home))
        script = str(pathlib.Path(d.__file__))
        ok = subprocess.run(['python3', '-I', script, 'read', '~/archive/pod/transcript.md'], env=env,
                            capture_output=True)
        self.assertEqual((ok.returncode, ok.stdout), (0, b'# transcript\n'))
        no = subprocess.run(['python3', '-I', script, 'read', '~/.ssh/id_ed25519'], env=env, capture_output=True)
        self.assertEqual((no.returncode, no.stdout), (3, b''))
        self.assertIn('OS sends files from', json.loads(no.stderr)['refused'])

    def test_the_name_telegram_shows_and_the_sealed_copy(self):
        self.assertEqual(d.filename('transcript.md'), 'transcript.md')
        self.assertEqual(d.filename('naïve résumé.pdf'), 'na_ve_r_sum_.pdf')
        self.assertEqual(d.filename('.hidden'), 'hidden')
        fd = d.sealed(b'abc')
        try:
            seals = fcntl.fcntl(fd, fcntl.F_GET_SEALS)
            self.assertEqual(seals & fcntl.F_SEAL_WRITE, fcntl.F_SEAL_WRITE)
            with self.assertRaises(OSError):
                os.write(fd, b'x')
            self.assertEqual(os.pread(fd, 10, 0), b'abc')
        finally:
            os.close(fd)


class SendStepTests(unittest.TestCase):
    STEP = {'op': 'op-0123456789ab', 'n': 1, 'args': {'path': '~/archive/pod/transcript.md'}, 'reply_to': 41}

    def run_step(self, data=b'# transcript\n', reply=None, error=None, step=None):
        seen, events = {}, []

        def control(request, timeout, fds):
            events.append('relay')
            seen.update(request=request, bytes=os.pread(fds[0], 1 << 20, 0),
                        seals=fcntl.fcntl(fds[0], fcntl.F_GET_SEALS))
            if error:
                raise error
            return reply
        with patch.object(ce_admin_exec, 'dispatch', side_effect=lambda what: events.append(what)):
            try:
                return fam.send_file(step or self.STEP, read=lambda path: data, control=control), seen, events
            except ce_admin_exec.StepError as e:
                return e, seen, events

    def test_the_file_goes_to_the_relay_sealed_answering_the_owners_message(self):
        ok = {'ok': True, 'sent': True, 'message_id': 77, 'file_unique_id': 'u1', 'file_size': 13}
        result, seen, events = self.run_step(reply=ok)
        self.assertEqual(result['verdict'], 'Attached: transcript.md')
        self.assertEqual(result['native']['message_id'], 77)
        self.assertEqual(events, ['relay:document.send', 'relay'], 'dispatch is recorded before the relay has it')
        self.assertEqual(seen['bytes'], b'# transcript\n')
        self.assertEqual(seen['request'], {'v': 1, 'op': 'document.send', 'sha256': hashlib.sha256(seen['bytes']).hexdigest(),
                                           'size': 13, 'filename': 'transcript.md', 'dedupe_key': 'file:op-0123456789ab',
                                           'reply_to': 41})
        self.assertTrue(seen['seals'] & fcntl.F_SEAL_WRITE)

    def test_real_executor_dispatch_reaches_the_protected_file_reader_and_relay(self):
        step = dict(self.STEP, capability='owner.file.send')
        with patch.object(fam, 'read_as_owner', return_value=b'completed cleanup\n') as read, \
                patch('ce_telegram_relay.control', return_value={'ok': True, 'message_id': 77}), \
                patch.object(ce_admin_exec, 'dispatch'):
            result = ce_admin_exec.run_step(step)
        read.assert_called_once_with(self.STEP['args']['path'])
        self.assertEqual(result['native']['message_id'], 77)

    def test_a_credential_inside_is_refused_before_anything_is_sent(self):
        result, seen, events = self.run_step(data=b'notes\nGH_TOKEN=ghp_' + b'a' * 36 + b'\n')
        self.assertIsInstance(result, ce_admin_exec.StepError)
        self.assertTrue(result.definite)
        self.assertIn('an API token', str(result))
        self.assertIn('first at line 2', str(result))
        # Review (delta N16): a file that is not UTF-8 is scanned too.
        for data in (b'caf\xe9\nexport GITHUB_TOKEN=ghp_' + b'b' * 36 + b'\n',
                     ('export GITHUB_TOKEN=ghp_' + 'c' * 36).encode('utf-16')):
            with self.subTest(data[:8]):
                self.assertIsInstance(self.run_step(data=data)[0], ce_admin_exec.StepError)
        self.assertNotIn('ghp_', str(result))
        self.assertEqual(events, [])

    def test_a_refused_upload_failed_and_a_lost_answer_is_unknown(self):
        refused, _, _ = self.run_step(reply={'ok': False, 'sent': False, 'error': 'file too big'})
        self.assertTrue(refused.definite)
        lost, _, events = self.run_step(error=OSError('gone'))
        self.assertFalse(lost.definite, 'the file may have arrived: never resent blindly')
        self.assertIn('may have arrived', str(lost))
        self.assertEqual(events, ['relay:document.send', 'relay'])

    def test_the_owner_side_read_reports_its_refusal_plainly(self):
        argv = []

        def run(cmd, **kw):
            argv.extend(cmd)
            return subprocess.CompletedProcess(cmd, 3, b'', b'{"refused": "That file has another hard link."}\n')
        with self.assertRaises(ce_admin_exec.StepError) as e:
            fam.read_as_owner('~/archive/x', run=run)
        self.assertTrue(e.exception.definite)
        self.assertIn('another hard link', str(e.exception))
        self.assertIn('-I', argv)
        self.assertTrue(argv[-3].endswith('lib/ce_delivery.py') and argv[-2:] == ['read', '~/archive/x'])
        good = fam.read_as_owner('~/archive/x', run=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, b'abc', b''))
        self.assertEqual(good, b'abc')



class LaunchTests(unittest.TestCase):
    def test_an_ordinary_file_answers_with_its_receipt_in_the_same_reply(self):
        class Admin:
            def __init__(self):
                self.reads = 0

            def launch_step(self, op, cap):
                return {'op': {'id': op['id']}, 'run': 'detached', 'unit': 'ce-govr-0123456789ab-1'}

            def view(self, op):
                return op

            def result(self, op_id, n):
                return {'ok': True, 'verdict': 'Attached: transcript.md'}

        class Store:
            def __init__(self):
                self.states = ['running', 'succeeded']

            def read(self, op_id):
                return {'id': op_id, 'state': self.states.pop(0) if len(self.states) > 1 else self.states[0]}
        admin = Admin()
        admin.store = Store()
        with patch('time.sleep'):
            reply = fam.launch_file(admin, {'id': 'op-0123456789ab'}, None)
        self.assertEqual((reply['run'], reply['result']['verdict']), ('settled', 'Attached: transcript.md'))


class PressureCalibrationTests(unittest.TestCase):
    def setUp(self):
        self.policy = read_policy()
        sample = {
            scope: {resource: {'some': 0.0, 'full': 0.0} for resource in ('memory', 'io')}
            for scope in ('host', 'workload')
        }
        self.receipt = {
            'schema': 'ce-train-timing/v1', 'mode': 'gate', 'live': False,
            'pressure': {'start': sample, 'finish': sample},
            'test_report': {'execution_window': {'boot_id': 'same-boot', 'started_ns': 500, 'finished_ns': 510}},
            'gate': {
                'host': 'dev', 'policy_version': self.policy['policy_version'],
                'jobs': self.policy['train_gate_jobs'], 'chromium_jobs': self.policy['train_chromium_jobs'],
                'test_mix': 'a' * 64, 'runner_seconds': 100, 'outcome': 'passed',
            },
        }

    def observation(self):
        return admission.calibration_observation(self.receipt, self.policy, 'dev')

    def test_counts_a_complete_gate_and_only_counts_proved_overlap(self):
        self.assertIs(self.observation(), False)
        self.receipt['gate'].update(outcome='failed', concurrent_work={
            'source': 'confirmed_coordinator_turn', 'observed_ns': 501,
        })
        self.assertIs(self.observation(), True)
        self.receipt['gate']['concurrent_work']['observed_ns'] = True
        self.assertIs(self.observation(), False)
        self.receipt['gate']['concurrent_work']['observed_ns'] = 511
        self.assertIs(self.observation(), False)

    def test_excludes_incomplete_reports_and_other_gate_contexts(self):
        for key, value in (
            ('host', 'other'), ('policy_version', -1), ('jobs', 4), ('chromium_jobs', 1), ('chromium_jobs', 4),
            ('test_mix', None), ('runner_seconds', float('nan')), ('outcome', 'interrupted'),
        ):
            with self.subTest(key=key), patch.dict(self.receipt['gate'], {key: value}):
                self.assertIsNone(self.observation())
        for key, value in (('mode', 'focus-wide'), ('live', True)):
            with self.subTest(key=key), patch.dict(self.receipt, {key: value}):
                self.assertIsNone(self.observation())
        self.receipt['pressure']['finish']['workload']['io']['full'] = None
        self.assertIsNone(self.observation())

    def test_counts_distinct_gates_across_readback_and_waits_for_overlap(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / admission.CALIBRATION

            def read():
                return admission.read_calibration(path, owner_uid=os.getuid(), host='dev', policy=self.policy)

            row = read()
            minimum = self.policy['pressure_calibration_gates']
            for number in range(1, minimum + 1):
                self.receipt['started_at_ns'] = number
                self.receipt['attempt'] = f'{number:032x}'
                row = admission.record_calibration(row, self.receipt, self.policy, 'dev')
                self.assertIs(admission.record_calibration(row, self.receipt, self.policy, 'dev'), row)
            self.assertEqual(row['complete_gates'], minimum)
            self.assertFalse(admission.calibrated(row, self.policy))
            path.write_text(json.dumps(row))
            path.chmod(0o600)
            row = read()
            self.receipt['gate']['concurrent_work'] = {'source': 'confirmed_coordinator_turn', 'observed_ns': 505}
            self.receipt['attempt'] = f'{1:032x}'
            self.assertIs(admission.record_calibration(row, self.receipt, self.policy, 'dev'), row)
            for number in range(minimum + 1, minimum + self.policy['pressure_concurrent_gates'] + 1):
                self.receipt['started_at_ns'] = number - minimum
                self.receipt['attempt'] = f'{number:032x}'
                row = admission.record_calibration(row, self.receipt, self.policy, 'dev')
                self.assertIs(admission.record_calibration(row, self.receipt, self.policy, 'dev'), row)
            self.assertTrue(admission.calibrated(row, self.policy))
            path.chmod(0o644)
            with self.assertRaisesRegex(ValueError, 'Unsafe pressure calibration record'):
                read()

    def test_calibration_record_reads_back_at_both_policy_maxima(self):
        counts = {key: LIMITS[key][1] for key in ('pressure_calibration_gates', 'pressure_concurrent_gates')}
        policy = {**self.policy, **counts}
        minimum = counts['pressure_calibration_gates']
        overlap = counts['pressure_concurrent_gates']
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / admission.CALIBRATION
            row = admission.read_calibration(path, owner_uid=os.getuid(), host='dev', policy=policy)
            for number in range(minimum + overlap):
                if number == minimum:
                    self.receipt['gate']['concurrent_work'] = {
                        'source': 'confirmed_coordinator_turn', 'observed_ns': 505,
                    }
                self.receipt['attempt'] = f'{number:032x}'
                row = admission.record_calibration(row, self.receipt, policy, 'dev')
            path.write_text(json.dumps(row) + '\n')
            path.chmod(0o600)
            self.assertEqual(admission.read_calibration(path, owner_uid=os.getuid(), host='dev', policy=policy), row)
            self.assertTrue(admission.calibrated(row, policy))
            self.assertEqual(len(row['counted_attempts']), minimum + overlap)


class BrakedSliceTests(unittest.TestCase):
    """Dec 24: the browser at its own 6 GiB limit made the host read 24%, and no coordinator could start."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.proc = self.root / 'pressure'
        self.cgroups = self.root / 'cgroup'
        self.ce = self.cgroups / 'ce.slice'
        self.workload = self.ce / 'ce-workloads.slice'
        for name, value in (('CGROUPS', self.cgroups), ('WORKLOAD_SLICE', self.workload), ('HOST_PRESSURE', self.proc)):
            patcher = patch.object(admission, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.proc.mkdir()
        self.psi(self.proc / 'memory', 24.0, 12.0)
        self.psi(self.proc / 'io', 0.5, 0.1)
        self.group(self.ce, some=19.0, full=10.0)
        self.group(self.cgroups / 'system.slice')
        self.group(self.cgroups / 'init.scope')
        self.group(self.workload, high=1000, current=800)
        self.psi(self.workload / 'io.pressure', 0.0, 0.0)
        self.browser = self.ce / 'ce-browser.slice'
        self.group(self.browser, high=1000, current=990, some=33.0, full=33.0)

    @staticmethod
    def psi(path, some, full):
        path.write_text(''.join(f'{kind} avg10={value:.2f} avg60=0.00 avg300=0.00 total=0\n'
                                for kind, value in (('some', some), ('full', full))))

    def group(self, path, *, high='max', current=10, some=0.0, full=0.0):
        path.mkdir(parents=True, exist_ok=True)
        (path / 'memory.high').write_text(f'{high}\n')
        (path / 'memory.current').write_text(f'{current}\n')
        self.psi(path / 'memory.pressure', some, full)

    def assertPlain(self):
        sample = admission.read_pressure()
        self.assertEqual(sample['host']['memory'], {'some': 24.0, 'full': 12.0})
        self.assertNotIn('braked', sample)

    def test_a_browser_braked_by_its_own_limit_does_not_hold_a_start(self):
        sample = admission.read_pressure()
        self.assertEqual(sample['host'], {'memory': {'some': 0.0, 'full': 0.0}, 'io': {'some': 0.5, 'full': 0.1}})
        self.assertEqual(sample['braked'], {'slices': ['ce-browser.slice'], 'host_memory': {'some': 24.0, 'full': 12.0}})
        self.assertTrue(admission.complete_pressure(sample))

    def test_a_stall_in_any_other_group_still_counts(self):
        for name in ('ce.slice/ce-hermes.slice', 'ce.slice/ce-workloads.slice', 'system.slice', 'init.scope'):
            with self.subTest(name=name):
                self.group(self.cgroups / name, some=7.0, full=3.0)
                self.assertEqual(admission.read_pressure()['host']['memory'], {'some': 7.0, 'full': 3.0})
                self.group(self.cgroups / name)

    def test_the_workloads_at_their_own_limit_are_never_excused(self):
        self.group(self.browser, high=1000, current=100)
        self.group(self.workload, high=1000, current=1000, some=24.0, full=12.0)
        self.assertPlain()

    def test_an_unreadable_group_keeps_the_plain_figure(self):
        for name, content in (('memory.pressure', 'garbage'), ('memory.high', 'x'), ('memory.current', ''), ('memory.high', None)):
            with self.subTest(name=name, content=content):
                target = self.cgroups / 'system.slice' / name
                before = target.read_text()
                target.unlink() if content is None else target.write_text(content)
                self.assertPlain()
                target.write_text(before)

    def test_a_braked_slice_that_ends_or_falls_below_its_limit_counts_plainly_again(self):
        self.assertIn('braked', admission.read_pressure())
        self.group(self.browser, high=1000, current=949, some=33.0, full=33.0)
        self.assertPlain()
        self.group(self.browser, high=1000, current=950, some=33.0, full=33.0)
        self.assertIn('braked', admission.read_pressure())
        for item in self.browser.iterdir():
            item.unlink()
        self.assertPlain()                    # it disappears while it is being read
        self.browser.rmdir()
        self.assertPlain()


class PressureDecisionTests(unittest.TestCase):
    def setUp(self):
        self.policy = read_policy()
        self.calibration = {'complete_gates': self.policy['pressure_calibration_gates'],
                            'concurrent_gates': self.policy['pressure_concurrent_gates']}
        self.memory = (16 * admission.GIB, 10 * admission.GIB)
        self.sample = {
            scope: {resource: {'some': 0.0, 'full': 0.0} for resource in ('memory', 'io')}
            for scope in ('host', 'workload')
        }
        self.state = {}

    def observe(self, now, *, boot='boot-a', max_gap=330):
        self.state, result = admission.pressure_decision(
            self.state, self.calibration, self.sample, self.memory, self.policy,
            boot_id=boot, now=now, max_gap=max_gap,
        )
        return result

    def test_calibration_is_advisory_and_sustained_pressure_refuses(self):
        self.sample['host']['memory']['some'] = 1.0
        self.calibration['complete_gates'] -= 1
        self.assertEqual(self.observe(0), {'phase': 'calibrating', 'available': True, 'refusal': None})
        self.calibration['complete_gates'] += 1
        self.assertIsNone(self.observe(20)['refusal'])
        self.assertFalse(self.observe(19)['available'])
        self.assertFalse(self.observe(20)['available'])
        self.assertIsNone(self.observe(29)['refusal'])
        self.assertEqual(self.observe(30)['refusal'], {
            'code': 'pressure_host_memory_some', 'observed': 1.0, 'limit': 1, 'unit': 'percent',
        })

    def test_different_stale_and_missing_samples_do_not_confirm_a_hold(self):
        self.sample['host']['memory']['full'] = 0.1
        self.observe(0)
        self.sample['host']['memory']['full'] = 0
        self.sample['workload']['io']['full'] = 2
        self.assertIsNone(self.observe(10)['refusal'])
        self.assertIsNone(self.observe(400)['refusal'])
        self.sample['workload']['io']['some'] = None
        self.assertFalse(self.observe(411)['available'])
        self.sample['workload']['io']['some'] = 0
        self.assertIsNone(self.observe(422)['refusal'])
        self.assertEqual(self.observe(432)['refusal']['code'], 'pressure_workload_io_full')

    def test_active_hold_survives_reboot_and_requires_healthy_memory_for_recovery(self):
        self.sample['workload']['memory']['full'] = 0.1
        self.observe(0)
        self.assertIsNotNone(self.observe(10)['refusal'])
        self.sample['workload']['memory']['full'] = 0
        self.memory = (15 * admission.GIB, 10 * admission.GIB)
        self.assertIsNotNone(self.observe(100)['refusal'])
        self.memory = (16 * admission.GIB, 10 * admission.GIB)
        self.assertIsNotNone(self.observe(110)['refusal'])
        self.assertIsNotNone(self.observe(5, boot='boot-b')['refusal'])
        self.assertIsNotNone(self.observe(64, boot='boot-b')['refusal'])
        self.assertIsNone(self.observe(65, boot='boot-b')['refusal'])

    def test_missing_calibration_does_not_clear_a_hold_or_waive_recovery(self):
        self.sample['host']['memory']['some'] = 1
        self.observe(0)
        self.assertIsNotNone(self.observe(10)['refusal'])
        with tempfile.TemporaryDirectory() as tmp:
            self.calibration = admission.read_calibration(
                pathlib.Path(tmp) / admission.CALIBRATION, owner_uid=os.getuid(), host='dev', policy=self.policy,
            )
        result = self.observe(20)
        self.assertEqual(result['phase'], 'calibrating')
        self.assertEqual(result['refusal']['code'], 'pressure_host_memory_some')
        self.sample['host']['memory']['some'] = 0
        self.assertIsNotNone(self.observe(30)['refusal'])
        self.memory = None
        self.assertIsNotNone(self.observe(100)['refusal'])
        self.memory = (16 * admission.GIB, 10 * admission.GIB)
        self.assertIsNotNone(self.observe(101)['refusal'])
        self.assertIsNone(self.observe(161)['refusal'])

    def test_idle_sampling_persists_pressure_and_read_only_sampling_does_not(self):
        from ce_start_ready import _write_state_json

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            calibration_path = root / admission.CALIBRATION
            row = admission.read_calibration(calibration_path, owner_uid=os.getuid(), host='dev', policy=self.policy)
            row.update(self.calibration, counted_attempts=[f'{n:032x}' for n in range(self.calibration['complete_gates'])])
            calibration_path.write_text(json.dumps(row))
            calibration_path.chmod(0o600)
            fd = os.open(root, os.O_DIRECTORY)
            self.addCleanup(os.close, fd)
            self.sample['host']['memory']['some'] = 1
            with (patch.object(admission, 'read_memory', return_value=self.memory),
                  patch.object(admission, 'read_pressure', return_value=self.sample),
                  patch.object(admission.time, 'monotonic', side_effect=[1, 11, 12])):
                args = {'calibration_path': calibration_path, 'host': 'dev', 'boot_id': 'boot-a', 'policy': self.policy}
                self.assertIsNone(admission.observe_pressure(fd, os.getuid(), **args, write=_write_state_json)['refusal'])
                first = admission.read_pressure_state(fd, os.getuid())
                projected = admission.observe_pressure(fd, os.getuid(), **args)
                self.assertEqual(projected['refusal']['code'], 'pressure_host_memory_some')
                self.assertEqual(admission.read_pressure_state(fd, os.getuid()), first)
                admitted = admission.observe_pressure(fd, os.getuid(), **args, write=_write_state_json)
                self.assertEqual(admission.read_pressure_state(fd, os.getuid())['blocked'], admitted['refusal'])

    def test_watch_pressure_commit_revalidates_locks_identity_and_prior_state(self):
        import ce_admin_store as store
        import ce_core as core
        from ce_peer import Refusal
        from ce_start_ready import StartReadyEnv, StartReadyRefused, _start_ready_lock, _write_state_json

        for scenario in ('stopped', 'busy', 'prior', 'symlink', 'replaced', 'deadline', 'stop_at_rename',
                         'before_dispatch', 'future', 'same_observation'):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as tmp:
                root = pathlib.Path(tmp)
                control = store.Store(root / 'admin', root / 'anchor')
                control.init()
                control.update_state(lambda state: state.update(setup={'release': '5.0.433'}))
                epoch = control.state()['epoch']
                directory = root / 'reservation'
                env = StartReadyEnv(state_dir=directory)
                field = directory / admission.PRESSURE_STATE
                deadline = 108_000_000_000
                stamp = admission.pressure_witness_stamp
                witness = admission.watch_pressure_witness(control, epoch)
                self.assertEqual(witness, stamp(control.witness_path, owner_uid=control.owner))
                atomic = store.write_atomic
                self.sample['host']['memory']['some'] = 1

                def publish_failure(path, data, *args, **kwargs):
                    if path == control.pub / 'status.json':
                        raise OSError('public status publication failed')
                    return atomic(path, data, *args, **kwargs)

                with (patch('ce_start_ready.StartReadyEnv', return_value=env), patch.object(core, 'VAR', root),
                      patch.object(core, 'boot_id', return_value='boot-a'),
                      patch.object(admission, 'read_calibration', return_value=self.calibration),
                      patch.object(admission, 'read_memory', return_value=self.memory),
                      patch.object(admission, 'read_pressure', return_value=self.sample),
                      patch.object(admission, 'pressure_witness_stamp',
                                   side_effect=lambda path, owner_uid=control.owner: stamp(path, owner_uid=owner_uid)),
                      patch.object(admission.time, 'monotonic', return_value=100),
                      patch.object(admission.time, 'monotonic_ns', return_value=100_000_000_000)):
                    observation = admission.observe_watch_pressure(epoch, deadline, witness)
                    self.assertFalse(field.exists())
                    proposal = observation['proposal']

                    def commit():
                        admission.commit_watch_pressure(
                            control, directory, proposal, epoch=epoch, started_ns=100_000_000_000,
                            deadline_ns=deadline, witness=witness,
                            owner=os.getuid(), group=os.getgid(), policy=self.policy, boot='boot-a',
                        )

                    if scenario == 'stopped':
                        with patch.object(store, 'write_atomic', side_effect=publish_failure):
                            control.set_mode('stopped', by='test')
                        self.assertEqual(store.read_json(control.pub / 'status.json')['mode'], 'normal')
                        with self.assertRaises(Refusal) as error:
                            commit()
                        self.assertEqual(error.exception.code, 'watch_inactive')
                    elif scenario == 'busy':
                        with _start_ready_lock(env), self.assertRaises(Refusal) as error:
                            commit()
                        self.assertEqual(error.exception.code, 'pressure_commit_deferred')
                        self.assertFalse(field.exists())
                        commit()
                        self.assertTrue(field.is_file())
                        continue
                    elif scenario == 'prior':
                        with _start_ready_lock(env) as fd:
                            _write_state_json(fd, admission.PRESSURE_STATE, dict(proposal['state'], pending={}))
                        previous = field.read_bytes()
                        with self.assertRaises(Refusal) as error:
                            commit()
                        self.assertEqual(error.exception.code, 'pressure_state_changed')
                        self.assertEqual(field.read_bytes(), previous)
                        continue
                    elif scenario in ('symlink', 'replaced'):
                        displaced = directory.with_name('displaced')
                        directory.rename(displaced)
                        if scenario == 'symlink':
                            directory.symlink_to(displaced)
                            with self.assertRaises(StartReadyRefused):
                                commit()
                        else:
                            with _start_ready_lock(env):
                                pass
                            with self.assertRaises(Refusal) as error:
                                commit()
                            self.assertEqual(error.exception.code, 'pressure_state_changed')
                        self.assertFalse((displaced / admission.PRESSURE_STATE).exists())
                    elif scenario == 'deadline':
                        with (patch.object(admission.time, 'monotonic_ns', return_value=deadline),
                              self.assertRaises(Refusal) as error):
                            commit()
                        self.assertEqual(error.exception.code, 'admission_deadline')
                        self.assertEqual(list(root.glob('.ce-delivery-pressure-*')), [])
                    elif scenario in ('before_dispatch', 'future'):
                        proposal['state'].update(observed_at=99 if scenario == 'before_dispatch' else 101, pending={})
                        with self.assertRaisesRegex(ValueError, 'Invalid Watch pressure proposal observation'):
                            commit()
                    elif scenario == 'same_observation':
                        previous_state = dict(proposal['state'], pending={})
                        with _start_ready_lock(env) as fd:
                            _write_state_json(fd, admission.PRESSURE_STATE, previous_state)
                        proposal['prior'] = admission._pressure_digest(previous_state)
                        with self.assertRaises(Refusal) as error:
                            commit()
                        self.assertEqual(error.exception.code, 'pressure_state_changed')
                        self.assertEqual(json.loads(field.read_text()), previous_state)
                        continue
                    else:
                        replace = os.replace
                        replacements = []
                        attempting_stop = threading.Event()
                        stopped = threading.Event()

                        def stop():
                            attempting_stop.set()
                            control.set_mode('stopped', by='test')
                            stopped.set()

                        stopper = threading.Thread(target=stop)

                        def attempt_stop(src, dst, *args, **kwargs):
                            if dst == admission.PRESSURE_STATE:
                                stage_fd, dest_fd = kwargs['src_dir_fd'], kwargs['dst_dir_fd']
                                self.assertNotEqual(os.fstat(stage_fd).st_ino, os.fstat(dest_fd).st_ino)
                                self.assertEqual(os.fstat(stage_fd).st_mode & 0o777, 0o700)
                                original = os.stat(src, dir_fd=stage_fd, follow_symlinks=False)
                                os.symlink('untrusted', src, dir_fd=dest_fd)
                                stopper.start()
                                self.assertTrue(attempting_stop.wait(2))
                                self.assertFalse(stopped.is_set())
                                with self.assertRaises(store.LockBusy), control.lock(_blocking=False):
                                    self.fail('Stop acquired the protected lock before the pressure replacement')
                                self.assertEqual(os.stat(src, dir_fd=stage_fd, follow_symlinks=False).st_ino, original.st_ino)
                                replacements.append(dst)
                            return replace(src, dst, *args, **kwargs)

                        with patch.object(os, 'replace', side_effect=attempt_stop):
                            commit()
                        self.assertEqual(replacements, [admission.PRESSURE_STATE])
                        self.assertEqual(json.loads(field.read_text()), proposal['state'])
                        self.assertEqual((field.stat().st_uid, field.stat().st_mode & 0o777), (os.getuid(), 0o600))
                        stopper.join(2)
                        self.assertTrue(stopped.is_set())
                        self.assertEqual(control.state()['mode'], 'stopped')
                        continue
                    self.assertFalse(field.exists())


class BatchA5DeliveryAdmissionRegressionTests(unittest.TestCase):
    """Red-before-fix regression tests for review finding a5.7."""

    def setUp(self):
        self.policy = read_policy()

    @staticmethod
    def _psi(*, host_mem_some=0.0, host_mem_full=0.0, host_io_full=0.0,
             wk_mem_some=0.0, wk_mem_full=0.0, wk_io_full=0.0):
        return {
            'host': {
                'memory': {'some': host_mem_some, 'full': host_mem_full},
                'io': {'some': 0.0, 'full': host_io_full},
            },
            'workload': {
                'memory': {'some': wk_mem_some, 'full': wk_mem_full},
                'io': {'some': 0.0, 'full': wk_io_full},
            },
        }

    def test_a5_14_weekly_coverage_preserves_missing_metrics_and_detects_early_cessation_and_missing_source(self):
        # Prior week: 2026-W50. Evaluate on Monday 2026-W51 09:00 CST.
        w_prev = '2026-W50'
        start_prev, end_prev = admission.china_week_bounds(w_prev)
        eval_now = end_prev + 9 * 3600

        # 1. Single Watch pass just after Monday midnight with NO start-ready store -> NEVER complete, never_started=None!
        watch_once = admission.record_weekly_pass(None, now=start_prev + 300)
        view_once = admission.build_weekly_view(
            watch_counters=watch_once, start_ready_counters=None, now=eval_now, num_weeks=2,
        )
        prev_row = {r['week']: r for r in view_once['weeks']}[w_prev]
        self.assertNotEqual(prev_row['coverage'], 'complete')
        self.assertIsNone(prev_row['never_started'])
        self.assertIn('not measured', prev_row['summary'])

        # 2. Only start-ready store present (Watch missing) -> Watch metrics stay None (unknown), NOT 0!
        sr_only = admission.record_weekly_pass(None, now=start_prev + 300, never_started_reason='host_memory_low')
        view_sr = admission.build_weekly_view(
            watch_counters=None, start_ready_counters=sr_only, now=eval_now, num_weeks=2,
        )
        prev_sr = {r['week']: r for r in view_sr['weeks']}[w_prev]
        self.assertNotEqual(prev_sr['coverage'], 'complete')
        self.assertEqual(prev_sr['never_started'], 1)
        self.assertIsNone(prev_sr['empty_episodes'])
        self.assertIsNone(prev_sr['empty_seconds'])
        self.assertIsNone(prev_sr['idle_episodes'])
        self.assertIsNone(prev_sr['unready_episodes'])

        # 3. Both sources start on Monday, but Watch ceases on Wednesday (before week end) -> NOT complete!
        def make_full_doc(first_at, last_at, *, gaps=0):
            return {
                'schema': admission.WEEKLY_SCHEMA,
                'measured_since': first_at,
                'weeks': {
                    w_prev: {
                        'first_at': first_at, 'last_at': last_at,
                        'first_pass_at': first_at, 'last_pass_at': last_at,
                        'passes': 2000, 'gaps': gaps,
                        'never_started': {'total': 0, 'by_reason': {}},
                        'empty_episodes': {'count': 0, 'seconds': 0.0, 'by_reason': {}},
                        'idle_episodes': 0, 'unready_episodes': 0,
                    },
                },
            }

        view_ceased = admission.build_weekly_view(
            watch_counters=make_full_doc(start_prev + 60, start_prev + 2 * 86400),
            start_ready_counters=make_full_doc(start_prev + 60, end_prev - 60),
            now=eval_now, num_weeks=2,
        )
        self.assertNotEqual({r['week']: r for r in view_ceased['weeks']}[w_prev]['coverage'], 'complete')

        # 4. Mid-week outage (>1h gap) between consecutive passes records a gap in record_weekly_pass.
        watch_gapped = admission.record_weekly_pass(None, now=start_prev + 60)
        watch_gapped = admission.record_weekly_pass(watch_gapped, now=end_prev - 60)
        self.assertGreaterEqual(watch_gapped['weeks'][w_prev]['gaps'], 1)

        # 5. Both sources covering start..end with 0 gaps -> complete!
        view_complete = admission.build_weekly_view(
            watch_counters=make_full_doc(start_prev + 60, end_prev - 60),
            start_ready_counters=make_full_doc(start_prev + 60, end_prev - 60),
            now=eval_now, num_weeks=2,
        )
        comp_row = {r['week']: r for r in view_complete['weeks']}[w_prev]
        self.assertEqual(comp_row['coverage'], 'complete')
        self.assertEqual((comp_row['never_started'], comp_row['empty_episodes'], comp_row['idle_episodes'], comp_row['unready_episodes']),
                         (0, 0, 0, 0))

    def test_adv_2_record_weekly_pass_reserves_other_bucket_within_validator_cap(self):
        now = 1_796_788_800.0
        doc = None
        for idx in range(admission.WEEKLY_REASON_LIMIT + 8):
            doc = admission.record_weekly_pass(
                doc,
                now=now + idx * 10,
                never_started_reason=f'reason_{idx}',
                empty_episode_seconds=10.0,
                empty_reason=f'empty_reason_{idx}',
            )
        wk = admission.china_iso_week(now)
        ns_reasons = doc['weeks'][wk]['never_started']['by_reason']
        ee_reasons = doc['weeks'][wk]['empty_episodes']['by_reason']
        self.assertLessEqual(len(ns_reasons), admission.WEEKLY_REASON_LIMIT)
        self.assertLessEqual(len(ee_reasons), admission.WEEKLY_REASON_LIMIT)
        self.assertIn('other', ns_reasons)
        self.assertIn('other', ee_reasons)
        self.assertEqual(sum(ns_reasons.values()), admission.WEEKLY_REASON_LIMIT + 8)
        self.assertIsNotNone(admission.validate_weekly_counters(doc))

    def test_a7_10_weekly_coverage_separates_pass_timestamps_from_non_pass_event_updates(self):
        w_prev = '2026-W50'
        start_prev, end_prev = admission.china_week_bounds(w_prev)
        eval_now = end_prev + 9 * 3600

        # Hourly start-ready passes covering the entire week cleanly.
        sr_doc = None
        t = start_prev + 60
        while t <= end_prev - 60:
            sr_doc = admission.record_weekly_pass(sr_doc, now=t)
            t += 1800

        # Watch passes ONLY at week start and week end, with an idle episode update (count_pass=False)
        # just before the final pass -> MUST detect the multi-day outage, NEVER report complete!
        w_doc = admission.record_weekly_pass(None, now=start_prev + 60, count_pass=True)
        w_doc = admission.record_weekly_pass(w_doc, now=end_prev - 120, idle_new=1, count_pass=False)
        w_doc = admission.record_weekly_pass(w_doc, now=end_prev - 60, count_pass=True)
        self.assertGreaterEqual(w_doc['weeks'][w_prev]['gaps'], 1)
        view = admission.build_weekly_view(
            start_ready_counters=sr_doc, watch_counters=w_doc, now=eval_now, num_weeks=2,
        )
        row = {r['week']: r for r in view['weeks']}[w_prev]
        self.assertEqual(row['coverage'], 'gap')
        self.assertNotEqual(row['coverage'], 'complete')
        self.assertIn('not measured', row['summary'])

        # A count_pass=False event at week start must NOT hide missing passes until mid-week.
        w_late = admission.record_weekly_pass(None, now=start_prev + 60, idle_new=1, count_pass=False)
        t = start_prev + 3 * 86400
        while t <= end_prev - 60:
            w_late = admission.record_weekly_pass(w_late, now=t, count_pass=True)
            t += 1800
        view_late = admission.build_weekly_view(
            start_ready_counters=sr_doc, watch_counters=w_late, now=eval_now, num_weeks=2,
        )
        self.assertNotEqual({r['week']: r for r in view_late['weeks']}[w_prev]['coverage'], 'complete')

        # A count_pass=False event at week end must NOT hide early cessation of Watch passes.
        w_early = None
        t = start_prev + 60
        while t <= start_prev + 3 * 86400:
            w_early = admission.record_weekly_pass(w_early, now=t, count_pass=True)
            t += 1800
        w_early = admission.record_weekly_pass(w_early, now=end_prev - 60, unready_new=1, count_pass=False)
        view_early = admission.build_weekly_view(
            start_ready_counters=sr_doc, watch_counters=w_early, now=eval_now, num_weeks=2,
        )
        self.assertNotEqual({r['week']: r for r in view_early['weeks']}[w_prev]['coverage'], 'complete')

    def test_a7_11_full_legacy_reason_bucket_upgrades_by_folding_into_other_preserving_sums(self):
        now = 1_796_788_800.0
        wk = admission.china_iso_week(now)
        legacy_ns = {f'reason_{i:02d}': i + 1 for i in range(admission.WEEKLY_REASON_LIMIT)}
        legacy_ee = {f'empty_{i:02d}': float(i + 1) * 10.0 for i in range(admission.WEEKLY_REASON_LIMIT)}
        orig_ns_sum = sum(legacy_ns.values())
        orig_ee_sum = sum(legacy_ee.values())
        legacy_doc = {
            'schema': admission.WEEKLY_SCHEMA,
            'measured_since': now - 3600,
            'weeks': {
                wk: {
                    'first_at': now - 3600,
                    'last_at': now - 60,
                    'passes': 50,
                    'gaps': 0,
                    'never_started': {'total': orig_ns_sum, 'by_reason': legacy_ns},
                    'empty_episodes': {'count': admission.WEEKLY_REASON_LIMIT, 'seconds': orig_ee_sum,
                                       'by_reason': legacy_ee},
                    'idle_episodes': 2,
                    'unready_episodes': 3,
                },
            },
        }
        self.assertIsNotNone(admission.validate_weekly_counters(legacy_doc))

        # Adding a 33rd distinct reason MUST fold an existing key into 'other', pass validation, and preserve sums!
        upgraded = admission.record_weekly_pass(
            legacy_doc, now=now, never_started_reason='reason_32',
            empty_episode_seconds=15.5, empty_reason='empty_32',
        )
        self.assertIsNotNone(admission.validate_weekly_counters(upgraded))
        b1 = upgraded['weeks'][wk]
        self.assertLessEqual(len(b1['never_started']['by_reason']), admission.WEEKLY_REASON_LIMIT)
        self.assertIn('other', b1['never_started']['by_reason'])
        self.assertEqual(b1['never_started']['total'], orig_ns_sum + 1)
        self.assertEqual(sum(b1['never_started']['by_reason'].values()), orig_ns_sum + 1)
        self.assertLessEqual(len(b1['empty_episodes']['by_reason']), admission.WEEKLY_REASON_LIMIT)
        self.assertIn('other', b1['empty_episodes']['by_reason'])
        self.assertEqual(round(sum(b1['empty_episodes']['by_reason'].values()), 3), round(orig_ee_sum + 15.5, 3))
        self.assertEqual(b1['passes'], 51)

        # Next pass MUST survive validation without resetting totals!
        next_doc = admission.record_weekly_pass(
            upgraded, now=now + 60, never_started_reason='reason_33',
            empty_episode_seconds=4.5, empty_reason='empty_33',
        )
        self.assertIsNotNone(admission.validate_weekly_counters(next_doc))
        b2 = next_doc['weeks'][wk]
        self.assertEqual(b2['passes'], 52)
        self.assertEqual(b2['never_started']['total'], orig_ns_sum + 2)
        self.assertEqual(sum(b2['never_started']['by_reason'].values()), orig_ns_sum + 2)
        self.assertEqual(round(sum(b2['empty_episodes']['by_reason'].values()), 3), round(orig_ee_sum + 20.0, 3))
        self.assertEqual(b2['idle_episodes'], 2)
        self.assertEqual(b2['unready_episodes'], 3)

    def test_a9_8_legacy_weekly_bucket_migration_retains_totals_and_never_reports_complete(self):
        import copy

        w_prev = '2026-W50'
        start_prev, end_prev = admission.china_week_bounds(w_prev)
        eval_now = end_prev + 9 * 3600

        # Complete v1 start-ready doc covering the full week with explicit pass timestamps.
        sr_doc = None
        t = start_prev + 60
        while t <= end_prev - 60:
            sr_doc = admission.record_weekly_pass(sr_doc, now=t)
            t += 1800

        # Legacy Watch bucket lacking first_pass_at/last_pass_at whose last_at came from a non-pass update!
        legacy_watch = {
            'schema': admission.WEEKLY_SCHEMA,
            'measured_since': start_prev + 60,
            'weeks': {
                w_prev: {
                    'first_at': start_prev + 60,
                    'last_at': end_prev - 60,
                    'passes': 1,
                    'gaps': 0,
                    'never_started': {'total': 2, 'by_reason': {'host_memory_low': 2}},
                    'empty_episodes': {'count': 1, 'seconds': 600.0, 'by_reason': {'proved_empty': 600.0}},
                    'idle_episodes': 3,
                    'unready_episodes': 4,
                },
            },
        }
        migrated = admission.validate_weekly_counters(legacy_watch)
        self.assertIsNotNone(migrated)
        mb = migrated['weeks'][w_prev]
        self.assertTrue(mb.get('legacy_unverified'))
        self.assertIsNone(mb['first_pass_at'])
        self.assertIsNone(mb['last_pass_at'])
        self.assertEqual((mb['passes'], mb['idle_episodes'], mb['unready_episodes']), (1, 3, 4))

        # View MUST retain all totals while refusing 'complete' coverage!
        view1 = admission.build_weekly_view(
            start_ready_counters=sr_doc, watch_counters=legacy_watch, now=eval_now, num_weeks=2,
        )
        row1 = {r['week']: r for r in view1['weeks']}[w_prev]
        self.assertEqual(row1['coverage'], 'partial')
        self.assertNotEqual(row1['coverage'], 'complete')
        self.assertIn('not measured', row1['summary'])
        self.assertEqual(row1['never_started'], 2)
        self.assertEqual(row1['empty_episodes'], 1)
        self.assertEqual(row1['empty_seconds'], 600.0)
        self.assertEqual(row1['idle_episodes'], 3)
        self.assertEqual(row1['unready_episodes'], 4)

        # Persisting a subsequent non-pass or pass update into the migrated legacy bucket MUST stay unverified!
        updated = admission.record_weekly_pass(legacy_watch, now=end_prev - 30, idle_new=1, count_pass=False)
        updated = admission.record_weekly_pass(updated, now=end_prev - 10, count_pass=True)
        self.assertIsNotNone(admission.validate_weekly_counters(updated))
        self.assertTrue(updated['weeks'][w_prev].get('legacy_unverified'))
        view2 = admission.build_weekly_view(
            start_ready_counters=sr_doc, watch_counters=updated, now=eval_now, num_weeks=2,
        )
        row2 = {r['week']: r for r in view2['weeks']}[w_prev]
        self.assertNotEqual(row2['coverage'], 'complete')
        self.assertIn('not measured', row2['summary'])
        self.assertEqual(row2['idle_episodes'], 4)
        self.assertEqual(row2['unready_episodes'], 4)

        # Legacy bucket with recorded gaps stays 'gap' and retains totals.
        legacy_gap = copy.deepcopy(legacy_watch)
        legacy_gap['weeks'][w_prev]['gaps'] = 2
        view_gap = admission.build_weekly_view(
            start_ready_counters=sr_doc, watch_counters=legacy_gap, now=eval_now, num_weeks=2,
        )
        row_gap = {r['week']: r for r in view_gap['weeks']}[w_prev]
        self.assertEqual(row_gap['coverage'], 'gap')
        self.assertEqual(row_gap['idle_episodes'], 3)


if __name__ == '__main__':
    unittest.main()
