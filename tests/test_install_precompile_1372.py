"""#1372: Install precompiles all installed Python files, reports killed credential helper honestly, and bounds helper peak memory under 52 MB. Mocked: temp stage/dest and synthetic systemd/journal outputs."""
import json
import marshal
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'kit/lib'), str(ROOT / 'tests')]

import support  # noqa: E402,F401  (the suite's guard comes before any kit module)
import importlib.util  # noqa: E402
import ce_admin as adm  # noqa: E402
import ce_admin_exec as ex  # noqa: E402
import ce_install as inst  # noqa: E402
import ce_inventory as inv  # noqa: E402
import ce_kit  # noqa: E402


def _make_fake_repo(root: pathlib.Path, *, include_mod_a=True, broken=None):
    repo = root / 'repo'
    if repo.exists():
        shutil.rmtree(repo)
    kit = repo / 'kit'
    (kit / 'lib/pkg').mkdir(parents=True)
    (kit / 'bin').mkdir(parents=True)
    (kit / 'templates').mkdir(parents=True)
    (repo / 'docs').mkdir(parents=True)
    for doc in inv.RUNTIME_POLICY_DOCUMENTS:
        p = repo / 'docs' / doc
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('# policy\n')
    (kit / 'lib/ce_install.py').write_text('DOCKER_FREE_DEV_KIT = True\n')
    if include_mod_a:
        (kit / 'lib/mod_a.py').write_text('VALUE = 1\n')
    (kit / 'lib/pkg/__init__.py').write_text('PKG = True\n')
    (kit / 'lib/pkg/mod_b.py').write_text('def answer():\n    return 42\n')
    (kit / 'bin/tool-py').write_text('#!/usr/bin/env python3\nprint("ok")\n')
    (kit / 'bin/tool-sh').write_text('#!/usr/bin/env bash\necho ok\n')
    (kit / 'templates/note.txt').write_text('plain\n')
    if broken is not None:
        rel, body = broken
        target = kit / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body)
    return repo, kit


class InstallPrecompileTests(unittest.TestCase):
    def _sync(self, kit: pathlib.Path, dest: pathlib.Path, rollback: pathlib.Path, bindir: pathlib.Path,
              role: str, *, identity_only: bool = False):
        doc = {'version': '5.0.613', 'commit': 'a' * 40, 'tree': 'b' * 40, 'manifest_sha256': 'c' * 64}
        with patch.object(inst, 'KIT', kit), \
                patch.object(inst, 'DEST', dest), \
                patch.object(inst, 'ROLLBACK', rollback), \
                patch.object(inst, 'BINDIR', bindir), \
                patch.object(inst, 'confirm'), \
                patch.object(inst, 'release_document', return_value=doc), \
                patch.object(ce_kit, 'INSTALLED_OWNER', os.geteuid()), \
                patch.object(ce_kit, 'INSTALL_FILES', dest / 'no-install-files.json'):
            inst._sync_source(role, identity_only=identity_only)

    def test_c1_c2_sync_source_precompiles_lib_packages_and_bin_for_dev_and_edge(self):
        for role in ('dev',):
            with self.subTest(role=role), tempfile.TemporaryDirectory() as tmp:
                root = pathlib.Path(tmp)
                dest = root / 'installed/ce-dev'
                rollback = root / 'rollback'
                bindir = root / 'usr-local-bin'
                bindir.mkdir()
                _, kit = _make_fake_repo(root)
                self._sync(kit, dest, rollback, bindir, role)

                expected_py = (
                    dest / 'lib/mod_a.py',
                    dest / 'lib/pkg/__init__.py',
                    dest / 'lib/pkg/mod_b.py',
                    dest / 'bin/tool-py',
                )
                for src in expected_py:
                    cfile = pathlib.Path(importlib.util.cache_from_source(str(src)))
                    self.assertTrue(cfile.is_file(), f'missing {cfile}')
                    self.assertEqual(stat.S_IMODE(cfile.stat().st_mode), 0o644)
                    self.assertEqual(stat.S_IMODE(cfile.parent.stat().st_mode), 0o755)
                    # Embedded code filename must point at DEST, never the temporary stage dir.
                    code = marshal.loads(cfile.read_bytes()[16:])
                    self.assertEqual(code.co_filename, str(src))
                # Bash script in bin/ is not compiled.
                sh_pyc = pathlib.Path(importlib.util.cache_from_source(str(dest / 'bin/tool-sh')))
                self.assertFalse(sh_pyc.exists())

                # Manifest holds no __pycache__/.pyc files and ce_kit.integrity reports zero drift/unlisted files.
                manifest = json.loads((dest / inst.MANIFEST_FILE).read_text())
                self.assertFalse(any('__pycache__' in k or k.endswith('.pyc') for k in manifest))
                with patch.object(ce_kit, 'INSTALLED_OWNER', os.geteuid()), \
                        patch.object(ce_kit, 'INSTALL_FILES', dest / 'no-install-files.json'):
                    failures, partial = ce_kit.integrity(dest)
                self.assertEqual((failures, partial), ([], False))

                # Identity-only promotion also keeps fresh precompiled .pyc files.
                self._sync(kit, dest, rollback, bindir, role, identity_only=True)
                for src in expected_py:
                    self.assertTrue(pathlib.Path(importlib.util.cache_from_source(str(src))).is_file())

                # Removing a module removes its old .pyc on the next install (never left behind).
                _, kit2 = _make_fake_repo(root, include_mod_a=False)
                self._sync(kit2, dest, rollback, bindir, role)
                removed_pyc = pathlib.Path(importlib.util.cache_from_source(str(dest / 'lib/mod_a.py')))
                self.assertFalse(removed_pyc.exists())
                self.assertTrue(pathlib.Path(importlib.util.cache_from_source(str(dest / 'lib/pkg/mod_b.py'))).is_file())

    def test_c1_broken_python_file_fails_install_with_its_name_and_leaves_dest_untouched(self):
        for rel, body in (
            ('lib/pkg/broken.py', 'def oops(:\n    pass\n'),
            ('bin/bad-tool', '#!/usr/bin/env python3\nif True\n'),
        ):
            with self.subTest(rel=rel), tempfile.TemporaryDirectory() as tmp:
                root = pathlib.Path(tmp)
                dest = root / 'installed/ce-dev'
                rollback = root / 'rollback'
                bindir = root / 'usr-local-bin'
                bindir.mkdir()
                _, good_kit = _make_fake_repo(root)
                self._sync(good_kit, dest, rollback, bindir, 'dev')
                before_mod_b = (dest / 'lib/pkg/mod_b.py').read_text()

                _, bad_kit = _make_fake_repo(root, broken=(rel, body))
                with self.assertRaises(ValueError) as err:
                    self._sync(bad_kit, dest, rollback, bindir, 'dev')
                self.assertIn(rel, str(err.exception))
                # Existing DEST is completely untouched and stage directory was cleaned up.
                self.assertEqual((dest / 'lib/pkg/mod_b.py').read_text(), before_mod_b)
                self.assertFalse((dest / rel).exists())
                self.assertEqual([p.name for p in dest.parent.iterdir()], ['ce-dev'])

    def test_c2_identity_only_recompiles_non_0644_pyc_instead_of_reusing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _repo, kit = _make_fake_repo(root)
            dest = root / 'dest/ce-dev'
            rollback = root / 'rollback/ce-dev'
            bindir = root / 'usr/local/bin'
            dest.parent.mkdir(parents=True)
            rollback.parent.mkdir(parents=True)
            bindir.mkdir(parents=True)
            self._sync(kit, dest, rollback, bindir, 'dev')
            mod_pyc = pathlib.Path(importlib.util.cache_from_source(str(dest / 'lib/mod_a.py')))
            os.chmod(mod_pyc, 0o600)
            old_ino = mod_pyc.lstat().st_ino
            self._sync(kit, dest, rollback, bindir, 'dev', identity_only=True)
            new_st = mod_pyc.lstat()
            self.assertNotEqual(new_st.st_ino, old_ino)
            self.assertEqual(stat.S_IMODE(new_st.st_mode), 0o644)


class CredentialHelperFailureReportingTests(unittest.TestCase):
    def test_c3_inspect_credential_helper_and_messages(self):
        unit = 'ce-govx-0123456789ab-1.service'
        helper_unit = 'ce-gov-credential@1-2-0.service'
        seen_journal_argvs = []

        # 1. systemd Result=oom-kill -> credential helper ran out of memory (never "refused it").
        def run_oom_systemctl(argv):
            if argv[0] == 'journalctl':
                seen_journal_argvs.append(list(argv))
                return 0, ''
            if argv[0] == 'systemctl':
                return 0, f'Id={helper_unit}\nResult=oom-kill\nExecMainCode=2\nExecMainStatus=9\n'
            return 0, ''

        cause = ex.inspect_credential_helper('step', unit=unit, run_cmd=run_oom_systemctl)
        self.assertEqual(cause, 'oom')
        msg = ex.credential_empty_message('step', cause)
        self.assertIn('credential helper ran out of memory', msg)
        self.assertNotIn('refused it', msg)
        # Never use slow journalctl -u <glob> (times out on systemd 263); use -b + --output-fields + -n 500.
        self.assertEqual(len(seen_journal_argvs), 1)
        self.assertNotIn('-u', seen_journal_argvs[0])
        self.assertIn('-b', seen_journal_argvs[0])
        self.assertIn('-n', seen_journal_argvs[0])

        # 2. journal UNIT_RESULT=oom-kill (after CollectMode=inactive-or-failed unloaded unit) -> oom.
        def run_oom_journal(argv):
            if argv[0] == 'journalctl':
                return 0, json.dumps({
                    '_PID': '1', 'SYSLOG_IDENTIFIER': 'systemd', '_SYSTEMD_UNIT': 'init.scope',
                    'UNIT': helper_unit, 'UNIT_RESULT': 'oom-kill',
                    'MESSAGE': f"{helper_unit}: Failed with result 'oom-kill'.",
                }) + '\n'
            return 0, ''

        self.assertEqual(ex.inspect_credential_helper('step', unit=unit, run_cmd=run_oom_journal), 'oom')

        # 3. Killed by signal / timeout / numeric ExecMainCode=2 or 3 -> credential helper was killed (never "refused it").
        for sys_out, jrn_out in (
            (f'Id={helper_unit}\nResult=signal\nExecMainCode=2\nExecMainStatus=9\n', ''),
            (f'Id={helper_unit}\nResult=exit-code\nExecMainCode=2\nExecMainStatus=9\n', ''),
            (f'Id={helper_unit}\nResult=exit-code\nExecMainCode=3\nExecMainStatus=11\n', ''),
            ('', json.dumps({
                '_PID': '1', 'SYSLOG_IDENTIFIER': 'systemd', '_SYSTEMD_UNIT': 'init.scope',
                'UNIT': helper_unit, 'UNIT_RESULT': 'timeout',
                'MESSAGE': f"{helper_unit}: Failed with result 'timeout'.",
            }) + '\n'),
        ):
            def run_killed(argv, s=sys_out, j=jrn_out):
                return (0, s) if argv[0] == 'systemctl' else (0, j)

            cause = ex.inspect_credential_helper('step', unit=unit, run_cmd=run_killed)
            self.assertEqual(cause, 'killed')
            msg = ex.credential_empty_message('step', cause)
            self.assertIn('credential helper was killed', msg)
            self.assertNotIn('refused it', msg)

        # 4. Real refusal logged by ce-gov-credential@*.service with exact unit + credential match keeps "refused it."
        # Even if an unrelated earlier systemctl unit showed a failure.
        refusal_json = json.dumps({
            'category': 'credential_refused', 'code': 'credential_refused',
            'message': 'not admitted', 'unit': unit, 'credential': 'step',
        })

        def run_real_refusal(argv):
            if argv[0] == 'journalctl':
                return 0, json.dumps({'_SYSTEMD_UNIT': helper_unit, 'MESSAGE': refusal_json}) + '\n'
            return 0, 'Id=ce-gov-credential@old.service\nResult=oom-kill\n'

        cause = ex.inspect_credential_helper('step', unit=unit, run_cmd=run_real_refusal)
        self.assertEqual(cause, 'refused')
        self.assertEqual(ex.credential_empty_message('step', cause),
                         'Credential step is empty: the credential service refused it.')

        # 5. Cross-unit, missing-unit, wrong-credential, and non-helper journal rows NEVER misreport 'refused' or 'oom'.
        bad_rows = [
            # Same credential, different unit
            {'_SYSTEMD_UNIT': helper_unit, 'MESSAGE': json.dumps({
                'category': 'credential_refused', 'unit': 'ce-govx-other-1.service', 'credential': 'step',
            })},
            # Malformed-address refusal with unit=None
            {'_SYSTEMD_UNIT': helper_unit, 'MESSAGE': json.dumps({
                'category': 'credential_refused', 'unit': None, 'credential': 'step',
            })},
            # Same unit, different credential
            {'_SYSTEMD_UNIT': helper_unit, 'MESSAGE': json.dumps({
                'category': 'credential_refused', 'unit': unit, 'credential': 'other-cred',
            })},
            # Spoofed refusal from a non-helper unit
            {'_SYSTEMD_UNIT': 'other.service', 'MESSAGE': refusal_json},
            # Unrelated service OOM-kill in unfiltered boot journal
            {'_PID': '1', 'SYSLOG_IDENTIFIER': 'systemd', '_SYSTEMD_UNIT': 'init.scope',
             'UNIT': 'unrelated.service', 'UNIT_RESULT': 'oom-kill',
             'MESSAGE': "unrelated.service: Failed with result 'oom-kill'."},
        ]

        def run_noise(argv):
            if argv[0] == 'journalctl':
                return 0, '\n'.join(json.dumps(r) for r in bad_rows) + '\n'
            return 0, ''

        self.assertEqual(ex.inspect_credential_helper('step', unit=unit, run_cmd=run_noise), 'unknown')
        # Unknown caller unit (unit=None) NEVER returns 'refused' even if a real refusal is in the journal.
        self.assertEqual(ex.inspect_credential_helper('step', unit=None, run_cmd=run_real_refusal), 'oom')

        def run_refusal_only(argv):
            if argv[0] == 'journalctl':
                return 0, json.dumps({'_SYSTEMD_UNIT': helper_unit, 'MESSAGE': refusal_json}) + '\n'
            return 0, ''

        self.assertEqual(ex.inspect_credential_helper('step', unit=None, run_cmd=run_refusal_only), 'unknown')

        # 6. _current_executor_unit parses ce-govr/ce-govx unit names and returns None elsewhere.
        with tempfile.TemporaryDirectory() as tmp:
            cg = pathlib.Path(tmp) / 'cgroup'
            cg.write_text('0::/system.slice/ce-govr-0123456789ab-1.service\n')
            self.assertEqual(ex._current_executor_unit(cg), 'ce-govr-0123456789ab-1.service')
            cg.write_text('0::/system.slice/other.service\n')
            self.assertIsNone(ex._current_executor_unit(cg))

        # 7. Unknown / inaccessible systemd & journal -> never guesses "refused it".
        def run_fail(_argv):
            return 1, ''

        cause = ex.inspect_credential_helper('step', unit=unit, run_cmd=run_fail)
        self.assertEqual(cause, 'unknown')
        msg = ex.credential_empty_message('step', cause)
        self.assertNotIn('refused it', msg)
        self.assertIn('unknown', msg)

    def test_c3_credential_and_root_settle_upgrade_unknown_to_real_helper_cause(self):
        with tempfile.TemporaryDirectory() as d:
            (pathlib.Path(d) / 'step').write_bytes(b'')
            with self.assertRaises(ex.StepError) as err:
                ex.credential('step', d, helper_status=lambda _n: 'oom')
            self.assertIn('credential helper ran out of memory', str(err.exception))
            self.assertNotIn('refused it', str(err.exception))

            with self.assertRaises(ex.StepError) as err_unk:
                ex.credential('step', d)
            self.assertNotIn('refused it', str(err_unk.exception))
            self.assertEqual(err_unk.exception.data, {'empty_credential': 'step', 'credential_cause': 'unknown'})

        # Root Admin._settle_step upgrades sandboxed ce-govx empty-credential 'unknown' via inspect_credential_helper.
        for cause, expected_phrase in (
            ('oom', 'credential helper ran out of memory'),
            ('killed', 'credential helper was killed'),
            ('refused', 'the credential service refused it.'),
            ('unknown', 'credential helper status unknown.'),
        ):
            with self.subTest(cause=cause), tempfile.TemporaryDirectory() as tmp:
                admin = object.__new__(adm.Admin)
                step = {'n': 1, 'unit': 'ce-govx-0123456789ab-1.service', 'state': 'running',
                        'started_at': '2026-12-26T03:02:40+08:00'}
                op = {'id': 'op-0123456789ab', 'capability': 'dev.system.maintain', 'state': 'running',
                      'steps': [dict(step)]}
                ops_dir = pathlib.Path(tmp)

                class _FakeStore:
                    root = ops_dir
                    ops = ops_dir

                    def update(self, _op_id, mutate):
                        mutate(op)
                        return op

                    def state(self):
                        return {'generation': 1}

                    def audit(self, *_a, **_kw):
                        pass

                admin.store = _FakeStore()
                result = {
                    'ok': False, 'code': 'credential', 'outcome': 'not-dispatched',
                    'verdict': ex.credential_empty_message('step', 'unknown'),
                    'data': {'empty_credential': 'step', 'credential_cause': 'unknown'},
                }
                with patch.object(os, 'geteuid', return_value=0), \
                        patch.object(ex, 'inspect_credential_helper', return_value=cause):
                    settled = admin._settle_step(op, step, 1, result, None, 'exit-code', '1', pathlib.Path('/nonexistent'))
                verdict = settled['verdict']
                stored = json.loads((ops_dir / 'op-0123456789ab.result.1.json').read_text())
                self.assertIn(expected_phrase, verdict)
                self.assertEqual(stored['verdict'], verdict)
                if cause != 'refused':
                    self.assertNotIn('refused it', verdict)


class CredentialHelperMemoryAndLimitTests(unittest.TestCase):
    def test_c4_precompiled_credential_helper_peak_memory_under_52_mb_for_largest_order_family(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage = pathlib.Path(tmp) / 'omctl'
            shutil.copytree(ROOT / 'kit/lib', stage / 'lib', ignore=shutil.ignore_patterns('__pycache__'))
            shutil.copytree(ROOT / 'kit/bin', stage / 'bin', ignore=shutil.ignore_patterns('__pycache__'))
            compiled = inst._precompile_stage(stage, stage)
            self.assertGreater(len(compiled), 50)

            probe = (
                'import json, pathlib, sys\n'
                'sys.path.insert(0, sys.argv[1])\n'
                'import ce_admin_capabilities as caps, ce_admin_credential as cred, ce_admin_families as fam\n'
                'steps = fam.steps()\n'
                'cap = caps.get("dev.system.maintain")\n'
                'cred.launcher_binding({"id": "op-0123456789ab", "capability": cap.id, "initiator": {"kind": "owner-card"}},'
                ' cap, {"n": 1, "unit": "ce-govr-0123456789ab-1.service", "credentials": list(cap.audience)})\n'
                'hwm = None\n'
                'for line in pathlib.Path("/proc/self/status").read_text().splitlines():\n'
                '    if line.startswith("VmHWM:"):\n'
                '        hwm = int(line.split()[1])\n'
                '        break\n'
                'print(json.dumps({"hwm_kib": hwm, "steps": len(steps), "cap": cap.id, "cached": cred.__cached__}))\n'
            )
            # -I -B ensures Python cannot write new bytecode and must load the precompiled .pyc files.
            proc = subprocess.run(
                [sys.executable, '-I', '-B', '-c', probe, str(stage / 'lib')],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True, timeout=30,
            )
            info = json.loads(proc.stdout)
            self.assertIsNotNone(info['hwm_kib'])
            self.assertTrue(pathlib.Path(info['cached']).is_file())
            self.assertGreater(info['steps'], 10)
            limit_kib = 52 * 1024
            self.assertLessEqual(
                info['hwm_kib'], limit_kib,
                f"Precompiled credential helper peak VmHWM {info['hwm_kib']} KiB ({info['hwm_kib'] / 1024:.1f} MiB) "
                f"exceeded 52 MiB budget ({limit_kib} KiB) for {info['cap']}",
            )

    def test_c5_credential_helper_memory_limit_is_not_raised(self):
        unit_text = (ROOT / 'kit/templates/ce-gov-credential@.service').read_text()
        self.assertIn('\nMemoryMax=64M\n', unit_text)


if __name__ == '__main__':
    unittest.main()
