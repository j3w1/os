"""Generated-file writes, drift and the confirmation words."""
import contextlib
import io
import json
import pathlib
import tempfile
import unittest
from unittest.mock import patch

import support
from support import ROOT
import ce_manage
import ce_release as rel


class ManagedOwnerWriteTests(unittest.TestCase):
    """Mocked. A generated file in ~ must belong to j3w1, and a hand edit must never be
    replaced by an unattended run that has nobody to show the diff to."""

    def test_refuses_drift_without_a_terminal(self):
        import ce_manage
        with tempfile.TemporaryDirectory() as d:
            f=pathlib.Path(d)/'zshrc';f.write_text('hand edited\n')
            state=pathlib.Path(d)/'state.json';state.write_text('{}')
            with patch.object(ce_manage,'STATE',state),patch.object(ce_manage.sys.stdin,'isatty',return_value=False), \
                 patch.object(ce_manage.os,'chown'),contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(ValueError) as e:
                    ce_manage.managed_owner_write(f,'generated\n')
            self.assertIn('non-interactively',str(e.exception))
            self.assertEqual(f.read_text(),'hand edited\n','the owner file must be untouched')

    def test_writes_and_chowns_a_new_file(self):
        """uidgid() must be patched, not just os.chown: it is evaluated to build chown's
        arguments, so a real getpwnam('j3w1') would run and fail anywhere the owner
        account does not exist, such as a CI runner."""
        import ce_manage
        with tempfile.TemporaryDirectory() as d:
            f=pathlib.Path(d)/'zshrc';state=pathlib.Path(d)/'state.json'
            with patch.object(ce_manage,'STATE',state),patch.object(ce_manage,'uidgid',return_value=(1000,1000)), \
                 patch.object(ce_manage.os,'chown') as ch:
                ce_manage.managed_owner_write(f,'generated\n')
            self.assertEqual(f.read_text(),'generated\n')
            ch.assert_called_once_with(f,1000,1000)

    def test_exact_stock_adoption_records_provenance_for_the_next_template(self):
        import hashlib
        with tempfile.TemporaryDirectory() as d:
            root=pathlib.Path(d);f=root/'service';f.write_text('reviewed stock\n')
            state=root/'state.json'
            with patch.object(ce_manage,'STATE',state),patch.object(ce_manage,'ROLLBACK',root/'rollback'), \
                 patch.object(ce_manage,'confirm',side_effect=AssertionError('stock bytes asked for REPLACE')):
                self.assertFalse(ce_manage.managed_write(f,'reviewed stock\n'))
                self.assertEqual(json.loads(state.read_text())[str(f)],hashlib.sha256(f.read_bytes()).hexdigest())
                self.assertTrue(ce_manage.managed_write(f,'next stock\n'))
            self.assertEqual(f.read_text(),'next stock\n')

    def test_managed_backups_distinguish_paths_with_the_same_basename(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            rollback = root / 'rollback'
            paths = [root / name / 'shared.conf' for name in ('first', 'second')]
            for index, path in enumerate(paths):
                path.parent.mkdir()
                path.write_text(str(index))
            with patch.object(ce_manage, 'STATE', root / 'state.json'), \
                 patch.object(ce_manage, 'ROLLBACK', rollback), \
                 patch.object(ce_manage.time, 'time_ns', return_value=1_800_000_000_000_000_000):
                for path in paths:
                    self.assertTrue(ce_manage.managed_write(path, 'new content', force=True))
            backups = list(rollback.glob('managed-*-shared.conf'))
            self.assertEqual({path.read_text() for path in backups}, {'0', '1'})


class PreAuthorizedConfirmTests(unittest.TestCase):
    """Mocked. --yes exists so an owner shell can run unattended, not so a flag can
    answer a question the caller did not know it was answering."""

    def setUp(self):
        import ce_manage;self.m=ce_manage;self.m.AUTO.clear()

    def tearDown(self):self.m.AUTO.clear()

    def notty(self):return patch.object(self.m.sys.stdin,'isatty',return_value=False)

    def test_without_the_flag_a_pipe_still_refuses(self):
        with self.notty(),contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(ValueError):self.m.confirm('msg','INSTALL')

    def test_yes_answers_only_the_phrases_it_names(self):
        self.m.authorize('INSTALL','INSTALL-PACKAGES')
        with self.notty(),contextlib.redirect_stdout(io.StringIO()):
            self.m.confirm('msg','INSTALL')            # must not raise
            self.m.confirm('msg','INSTALL-PACKAGES')
            with self.assertRaises(ValueError):self.m.confirm('msg','DRAINED')

    def test_drained_is_not_covered_by_yes(self):
        """--yes must never end live terminals and agents as a side effect."""
        self.m.authorize('INSTALL','INSTALL-PACKAGES')
        with self.notty(),contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(self.m.offer('restart?','DRAINED'))

    def test_activate_opts_into_draining_explicitly(self):
        self.m.authorize('DRAINED')
        with self.notty(),contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(self.m.offer('restart?','DRAINED'))

    def test_replace_can_never_be_pre_authorized(self):
        with self.assertRaises(ValueError) as e:self.m.authorize('REPLACE')
        self.assertIn('nobody has reviewed',str(e.exception))
        self.assertNotIn('REPLACE',self.m.AUTO)

    def test_replace_still_refuses_even_if_the_set_is_forced(self):
        """Defence in depth: the guard is on the use, not only on the setter."""
        self.m.AUTO.add('REPLACE')
        with self.notty(),contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(ValueError):self.m.confirm('msg','REPLACE')

    def test_both_entry_points_expose_yes_and_only_update_exposes_activate(self):
        """install.sh drives ce_install.main directly, so --yes on only one of them
        would leave the documented command failing on whichever path was used.
        Foundation never starts Orca, so it has nothing for --activate to answer."""
        for rel in ('kit/lib/ce_kit.py','kit/lib/ce_install.py'):
            src=(ROOT/rel).read_text().replace(' ','')
            self.assertIn("'--yes'",src,rel)
            self.assertIn("authorize('INSTALL','INSTALL-PACKAGES','PACKAGES')",src,rel)
        kit=(ROOT/'kit/lib/ce_kit.py').read_text().replace(' ','')
        self.assertIn("'--activate'",kit);self.assertIn("authorize('DRAINED')",kit)
        install=(ROOT/'kit/lib/ce_install.py').read_text().replace(' ','')
        self.assertNotIn("'--activate'",install);self.assertNotIn("authorize('DRAINED')",install)


class OptionalConfirmTests(unittest.TestCase):
    """Mocked. offer() is the only prompt whose 'no' is a normal outcome; it must never
    reach the disruptive branch by accident."""

    def run_offer(self, answer, tty=True):
        import ce_manage
        with patch.object(ce_manage.sys.stdin,'isatty',return_value=tty), \
             patch('builtins.input',return_value=answer), \
             contextlib.redirect_stdout(io.StringIO()):
            return ce_manage.offer('msg','DRAINED')

    def test_exact_phrase_accepts(self):self.assertTrue(self.run_offer('DRAINED'))
    def test_empty_defers(self):self.assertFalse(self.run_offer(''))
    def test_wrong_case_defers_instead_of_raising(self):self.assertFalse(self.run_offer('drained'))
    def test_near_miss_defers(self):self.assertFalse(self.run_offer('DRAIN'))
    def test_non_tty_never_escalates(self):self.assertFalse(self.run_offer('DRAINED',tty=False))
    def test_eof_defers(self):
        import ce_manage
        with patch.object(ce_manage.sys.stdin,'isatty',return_value=True), \
             patch('builtins.input',side_effect=EOFError),contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(ce_manage.offer('msg','DRAINED'))


class ManagedDiffTests(unittest.TestCase):
    def test_verdicts(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d); state = base / 'install-files.json'
            f = base / 'f'; f.write_text('old')
            import hashlib
            with patch.object(ce_manage, 'STATE', state):
                self.assertEqual(ce_manage.managed_diff(base / 'missing', 'x'), 'new')
                self.assertEqual(ce_manage.managed_diff(f, 'old'), 'unchanged')
                self.assertEqual(ce_manage.managed_diff(f, 'new'), 'conflict', 'never generated by the kit')
                state.write_text(json.dumps({str(f): hashlib.sha256(b'old').hexdigest()}))
                self.assertEqual(ce_manage.managed_diff(f, 'new'), 'changed')
                self.assertFalse((base / 'rollback').exists()); self.assertEqual(f.read_text(), 'old', 'read-only')

    def test_an_unreadable_file_or_ledger_is_not_tested_not_a_conflict(self):
        """Most generated files are root-only. An unprivileged plan that called them
        hand-edited would announce a conflict for a file that is perfectly current."""
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d); f = base / 'f'; f.write_text('old')
            with patch.object(ce_manage, 'STATE', base / 'state.json'):
                with patch.object(ce_manage.os, 'lstat', side_effect=PermissionError):
                    self.assertEqual(ce_manage.managed_diff(f, 'x'), 'not_tested')
                with patch.object(ce_manage.pathlib.Path, 'read_text', side_effect=PermissionError):
                    self.assertEqual(ce_manage.managed_diff(f, 'x'), 'not_tested')
                # Present but inside a directory this context cannot traverse.
                with patch.object(ce_manage.os, 'lstat', side_effect=FileNotFoundError), \
                     patch.object(ce_manage.os, 'stat', side_effect=PermissionError):
                    self.assertEqual(ce_manage.managed_diff(base / 'sub' / 'x', 'x'), 'not_tested')
                # Genuinely absent, in a directory that can be read.
                self.assertEqual(ce_manage.managed_diff(base / 'absent', 'x'), 'new')
            # The ledger itself is root-only in production.
            unreadable = base / 'unreadable.json'; unreadable.write_text('{}'); unreadable.chmod(0o000)
            with patch.object(ce_manage, 'STATE', unreadable), \
                 patch.object(ce_manage.pathlib.Path, 'read_text', side_effect=[f.read_text(), PermissionError]):
                self.assertEqual(ce_manage.managed_diff(f, 'different'), 'not_tested')

    def test_an_uninspectable_generated_file_is_reported_as_such_in_the_plan(self):
        with patch.object(rel, 'generated_documents', return_value={'/etc/x': 'text'}), \
             patch.object(rel, 'managed_diff', return_value='not_tested'):
            changes = rel.config_changes('edge')
        self.assertEqual(changes[0].action, 'not_tested')
        self.assertIn('owner shell', changes[0].detail)

    def test_generated_documents_cover_the_managed_set_without_writing(self):
        with patch('pathlib.Path.read_text', return_value='MemTotal:       65536000 kB\n') if False else contextlib.nullcontext():
            docs = rel.generated_documents('dev')
        for path in ('/etc/ce-dev/environment', '/etc/profile.d/ce-dev.sh', '/etc/ce-dev/AGENTS.md',
                     '/etc/sudoers.d/20-ce-owner', '/etc/bash_completion.d/ce-dev'):
            self.assertIn(path, docs)
        self.assertIn('omctl', docs['/etc/bash_completion.d/ce-dev'])
        self.assertIn('/etc/profile.d/ce-theme.sh', docs, 'the j3w1 palette is part of the managed set')


class ConfirmationLayoutTests(unittest.TestCase):
    """The INSTALL question was one long warning-coloured line glued to the plan."""

    MESSAGE = ('Replace installed kit SOURCE with this reviewed release? Previous source is retained; '
               '/etc configuration, credentials and /var/lib runtime data are not deleted.')

    def test_plain_is_the_message_verbatim(self):
        from ce_dev import style
        with patch('ce_dev.style.detect', return_value=style.PLAIN):
            _, shown = ce_manage._ask(self.MESSAGE, 'INSTALL')
        self.assertEqual(shown, self.MESSAGE)

    def test_styled_is_a_blank_line_the_question_and_the_detail_under_it(self):
        from ce_dev import style
        st = style.Style(color=True, truecolor=True, emoji=True, width=80)
        with patch('ce_dev.style.detect', return_value=st):
            _, shown = ce_manage._ask(self.MESSAGE, 'INSTALL')
        lines = style.strip(shown).split('\n')
        self.assertEqual(lines[0], '')
        self.assertTrue(lines[1].endswith('Replace installed kit SOURCE with this reviewed release?'))
        self.assertTrue(all(l.startswith('   ') for l in lines[2:]))
        self.assertEqual(' '.join(' '.join(lines).split()).split('release? ')[1], self.MESSAGE.split('release? ')[1])


class UnattendedPacmanTests(unittest.TestCase):
    """--yes answers PACKAGES; pacman's own prompt must then not wait for a terminal that is not there."""

    def setUp(self):
        saved = set(ce_manage.AUTO)
        self.addCleanup(lambda: (ce_manage.AUTO.clear(), ce_manage.AUTO.update(saved)))
        ce_manage.AUTO.clear()

    def test_pacman_keeps_its_prompts_unless_packages_was_pre_authorized(self):
        import ce_machine_update as mu
        resolved = {'packages': ['base', 'git']}
        with patch.dict('os.environ', {}, clear=False):
            import os
            os.environ.pop('CE_ADMIN_MAINTENANCE_INPUT', None)
            self.assertEqual(ce_manage.pacman_answers(), [])
            self.assertNotIn('--noconfirm', mu.approved_pacman(ROOT / 'kit', resolved))
            ce_manage.authorize('PACKAGES')
            self.assertEqual(mu.approved_pacman(ROOT / 'kit', resolved),
                             ['pacman', '-Syu', '--needed', '--noconfirm', 'base', 'git'])

    def test_every_owner_pacman_transaction_uses_the_same_rule(self):
        for rel in ('kit/lib/ce_machine_update.py', 'kit/lib/ce_install.py'):
            text = (ROOT / rel).read_text()
            for call in ("['pacman','-Syu','--needed']+pacman_answers()", "['pacman', '-Syu', '--needed', *pacman_answers()",
                         "['pacman', '-S', '--needed', *pacman_answers()"):
                if call.replace(' ', '') in text.replace(' ', ''):
                    break
            else:
                self.fail(rel + ' runs pacman without pacman_answers()')


class ManagedRetireTests(unittest.TestCase):
    """Mocked. Retired managed-file reconciliation: unedited/missing without prompt,
    hand-edited under owner-terminal REPLACE, symlinks/races refused."""

    @staticmethod
    def _sha(raw: bytes) -> str:
        import hashlib
        return hashlib.sha256(raw).hexdigest()

    def test_retire_diff_verdicts(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            unedited = base / 'unedited.conf'
            unedited.write_text('kit output\n')
            edited = base / 'edited.conf'
            edited.write_text('owner edit\n')
            link = base / 'link.conf'
            link.symlink_to(unedited)
            sub_target = base / 'realdir'
            sub_target.mkdir()
            (sub_target / 'child.conf').write_text('kit output\n')
            link_dir = base / 'linkdir'
            link_dir.symlink_to(sub_target)
            folder = base / 'adir'
            folder.mkdir()
            sha = self._sha(b'kit output\n')
            self.assertEqual(ce_manage.managed_retire_diff(unedited, sha), 'remove')
            self.assertEqual(ce_manage.managed_retire_diff(base / 'missing.conf', sha), 'forget')
            self.assertEqual(ce_manage.managed_retire_diff(base / 'no-dir' / 'missing.conf', sha), 'forget')
            self.assertEqual(ce_manage.managed_retire_diff(edited, sha), 'conflict')
            self.assertEqual(ce_manage.managed_retire_diff(link, sha), 'conflict')
            self.assertEqual(ce_manage.managed_retire_diff(link_dir / 'child.conf', sha), 'conflict')
            self.assertEqual(ce_manage.managed_retire_diff(folder, sha), 'conflict')
            self.assertEqual(ce_manage.managed_retire_diff('relative/path', sha), 'conflict')

    def test_retired_unedited_and_missing_are_cleaned_without_prompt_preserving_ledger(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            state = base / 'install-files.json'
            unedited = base / 'ce-devbox.sh'
            unedited.write_text('old generated\n')
            missing = base / 'ce-loading.service'
            other = base / 'active.conf'
            other.write_text('still active\n')
            state.write_text(json.dumps({
                str(unedited): self._sha(b'old generated\n'),
                str(missing): self._sha(b'old unit\n'),
                str(other): self._sha(b'still active\n'),
            }, indent=2) + '\n')
            with patch.object(ce_manage, 'STATE', state), \
                 patch.object(ce_manage, 'ROLLBACK', base / 'rollback'), \
                 patch.object(ce_manage, 'offer', side_effect=AssertionError('must not prompt')):
                self.assertEqual(ce_manage.managed_retire(unedited), 'removed')
                self.assertEqual(ce_manage.managed_retire(missing), 'forgotten')
            self.assertFalse(unedited.exists())
            self.assertEqual(json.loads(state.read_text()), {str(other): self._sha(b'still active\n')})
            self.assertTrue(other.exists())

    def test_retired_hand_edited_replace_decline_and_accept(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            state = base / 'install-files.json'
            rollback = base / 'rollback'
            edited = base / '60-ce-devbox.ini'
            edited.write_text('; owner custom edit\n')
            other = base / 'keep.conf'
            state.write_text(json.dumps({
                str(edited): self._sha(b'; original kit\n'),
                str(other): self._sha(b'keep\n'),
            }, indent=2) + '\n')
            # Declining (or non-TTY) keeps both file and ledger entry.
            out, err = io.StringIO(), io.StringIO()
            with patch.object(ce_manage, 'STATE', state), patch.object(ce_manage, 'ROLLBACK', rollback), \
                 patch.object(ce_manage.sys.stdin, 'isatty', return_value=True), \
                 patch('builtins.input', return_value=''), \
                 contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(ce_manage.managed_retire(edited), 'retained')
            self.assertIn(str(edited), out.getvalue())
            self.assertIn(str(edited), err.getvalue())
            self.assertTrue(edited.exists())
            self.assertIn(str(edited), json.loads(state.read_text()))
            # Non-TTY cannot accept even if REPLACE is forced into AUTO.
            ce_manage.AUTO.add('REPLACE')
            try:
                with patch.object(ce_manage, 'STATE', state), patch.object(ce_manage, 'ROLLBACK', rollback), \
                     patch.object(ce_manage.sys.stdin, 'isatty', return_value=False), \
                     contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(ce_manage.managed_retire(edited), 'retained')
            finally:
                ce_manage.AUTO.discard('REPLACE')
            self.assertTrue(edited.exists())
            self.assertIn(str(edited), json.loads(state.read_text()))
            # Exact REPLACE at a terminal saves a rollback copy, removes the file, and drops only its entry.
            out, err = io.StringIO(), io.StringIO()
            with patch.object(ce_manage, 'STATE', state), patch.object(ce_manage, 'ROLLBACK', rollback), \
                 patch.object(ce_manage.sys.stdin, 'isatty', return_value=True), \
                 patch('builtins.input', return_value='REPLACE'), \
                 contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(ce_manage.managed_retire(edited), 'removed')
            self.assertIn(str(edited), out.getvalue())
            self.assertFalse(edited.exists())
            self.assertEqual(json.loads(state.read_text()), {str(other): self._sha(b'keep\n')})
            backups = list(rollback.glob('*-60-ce-devbox.ini'))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_text(), '; owner custom edit\n')

    def test_retired_refuses_symlinks_symlink_parents_and_mid_confirm_edits(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            state = base / 'install-files.json'
            rollback = base / 'rollback'
            victim = base / 'victim.conf'
            victim.write_text('original\n')
            link = base / 'symlink.conf'
            link.symlink_to(victim)
            real_dir = base / 'real'
            real_dir.mkdir()
            (real_dir / 'inside.conf').write_text('original\n')
            link_dir = base / 'symdir'
            link_dir.symlink_to(real_dir)
            raced = base / 'raced.conf'
            raced.write_text('first edit\n')
            sha = self._sha(b'original\n')
            state.write_text(json.dumps({
                str(link): sha,
                str(link_dir / 'inside.conf'): sha,
                str(raced): sha,
            }, indent=2) + '\n')
            with patch.object(ce_manage, 'STATE', state), patch.object(ce_manage, 'ROLLBACK', rollback):
                with self.assertRaisesRegex(ValueError, 'symlink'):
                    ce_manage.managed_retire(link)
                self.assertTrue(link.is_symlink()); self.assertTrue(victim.exists())
                with self.assertRaisesRegex(ValueError, 'symlink'):
                    ce_manage.managed_retire(link_dir / 'inside.conf')
                self.assertTrue((real_dir / 'inside.conf').exists())
                def edit_during_prompt(_prompt=''):
                    raced.write_text('newer concurrent edit\n')
                    return 'REPLACE'
                with patch.object(ce_manage.sys.stdin, 'isatty', return_value=True), \
                     patch('builtins.input', side_effect=edit_during_prompt), \
                     contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaisesRegex(ValueError, 'changed during REPLACE'):
                        ce_manage.managed_retire(raced)
                self.assertEqual(raced.read_text(), 'newer concurrent edit\n')
                self.assertIn(str(raced), json.loads(state.read_text()))

    def test_retired_before_unlink_hook_runs_only_right_before_confirmed_unlink(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            state = base / 'install-files.json'
            rollback = base / 'rollback'
            unedited = base / 'ce-stock.service'
            edited = base / 'ce-edited.service'
            with patch.object(ce_manage, 'STATE', state), patch.object(ce_manage, 'ROLLBACK', rollback):
                ce_manage.managed_write(unedited, '[Unit]\nDescription=stock\n')
                ce_manage.managed_write(edited, '[Unit]\nDescription=stock\n')
                edited.write_text('[Unit]\nDescription=owner-edited\n')
                with self.assertRaisesRegex(ValueError, 'Invalid before_unlink'):
                    ce_manage.managed_retire(unedited, before_unlink='not-callable')
                seen = []
                self.assertEqual(
                    ce_manage.managed_retire(unedited, before_unlink=lambda: seen.append(('unedited', unedited.exists()))),
                    'removed',
                )
                self.assertEqual(seen, [('unedited', True)])
                self.assertFalse(unedited.exists())
                # Declined REPLACE must never invoke before_unlink.
                with patch.object(ce_manage.sys.stdin, 'isatty', return_value=True), \
                     patch('builtins.input', return_value=''), \
                     contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(
                        ce_manage.managed_retire(edited, before_unlink=lambda: seen.append(('declined', True))),
                        'retained',
                    )
                self.assertEqual(seen, [('unedited', True)])
                self.assertTrue(edited.exists())
                # Accepted REPLACE invokes before_unlink after rollback is written and while file still exists.
                with patch.object(ce_manage.sys.stdin, 'isatty', return_value=True), \
                     patch('builtins.input', return_value='REPLACE'), \
                     contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(
                        ce_manage.managed_retire(
                            edited,
                            before_unlink=lambda: seen.append(('accepted', edited.exists(), len(list(rollback.glob('*-ce-edited.service'))))),
                        ),
                        'removed',
                    )
                self.assertEqual(seen, [('unedited', True), ('accepted', True, 1)])
                self.assertFalse(edited.exists())
                self.assertEqual(json.loads(state.read_text()), {})

    def test_retired_before_unlink_edit_preserves_changed_file_and_ledger(self):
        with tempfile.TemporaryDirectory() as d:
            base = pathlib.Path(d)
            state = base / 'install-files.json'
            rollback = base / 'rollback'
            unedited_inplace = base / 'ce-stock-inplace.service'
            unedited_swap = base / 'ce-stock-swap.service'
            unedited_sym = base / 'ce-stock-sym.service'
            victim = base / 'victim.service'
            victim.write_text('[Unit]\nDescription=victim\n')
            edited_hook = base / 'ce-edited-hook.service'
            edited_swap = base / 'ce-edited-swap.service'

            with patch.object(ce_manage, 'STATE', state), patch.object(ce_manage, 'ROLLBACK', rollback):
                for p in (unedited_inplace, unedited_swap, unedited_sym, edited_hook, edited_swap):
                    ce_manage.managed_write(p, '[Unit]\nDescription=stock\n')
                edited_hook.write_text('[Unit]\nDescription=first-owner-edit\n')
                edited_swap.write_text('[Unit]\nDescription=owner-swap\n')

                # Prior unedited: in-place edit during before_unlink is preserved without prompting.
                with patch.object(ce_manage, 'offer', side_effect=AssertionError('must not prompt')):
                    with self.assertRaisesRegex(ValueError, 'changed before unlink'):
                        ce_manage.managed_retire(
                            unedited_inplace,
                            before_unlink=lambda: unedited_inplace.write_text('[Unit]\nDescription=hook-edit\n'),
                        )
                self.assertEqual(unedited_inplace.read_text(), '[Unit]\nDescription=hook-edit\n')
                self.assertIn(str(unedited_inplace), json.loads(state.read_text()))

                # Prior unedited: atomic replacement (new inode, same bytes) during before_unlink is refused.
                def swap_same_bytes(target, text):
                    tmp = base / (target.name + '.tmp')
                    tmp.write_text(text)
                    tmp.replace(target)
                with patch.object(ce_manage, 'offer', side_effect=AssertionError('must not prompt')):
                    with self.assertRaisesRegex(ValueError, 'changed before unlink'):
                        ce_manage.managed_retire(
                            unedited_swap,
                            before_unlink=lambda: swap_same_bytes(unedited_swap, '[Unit]\nDescription=stock\n'),
                        )
                self.assertTrue(unedited_swap.exists())
                self.assertIn(str(unedited_swap), json.loads(state.read_text()))

                # Prior unedited: symlink swap during before_unlink is refused, preserving symlink, target and ledger.
                def swap_to_symlink():
                    unedited_sym.unlink()
                    unedited_sym.symlink_to(victim)
                with patch.object(ce_manage, 'offer', side_effect=AssertionError('must not prompt')):
                    with self.assertRaisesRegex(ValueError, 'symlink'):
                        ce_manage.managed_retire(unedited_sym, before_unlink=swap_to_symlink)
                self.assertTrue(unedited_sym.is_symlink())
                self.assertTrue(victim.exists())
                self.assertIn(str(unedited_sym), json.loads(state.read_text()))

                # Accepted REPLACE: edit during before_unlink (after reviewed rollback) preserves new file and ledger.
                hook_saw_rollback = []
                def edit_after_rollback():
                    hook_saw_rollback.append(len(list(rollback.glob('*-ce-edited-hook.service'))))
                    edited_hook.write_text('[Unit]\nDescription=second-owner-edit\n')
                with patch.object(ce_manage.sys.stdin, 'isatty', return_value=True), \
                     patch('builtins.input', return_value='REPLACE'), \
                     contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaisesRegex(ValueError, 'changed before unlink'):
                        ce_manage.managed_retire(edited_hook, before_unlink=edit_after_rollback)
                self.assertEqual(hook_saw_rollback, [1], 'reviewed rollback must be written before before_unlink')
                self.assertEqual(edited_hook.read_text(), '[Unit]\nDescription=second-owner-edit\n')
                self.assertIn(str(edited_hook), json.loads(state.read_text()))
                backups = list(rollback.glob('*-ce-edited-hook.service'))
                self.assertEqual(len(backups), 1)
                self.assertEqual(backups[0].read_text(), '[Unit]\nDescription=first-owner-edit\n')

                # Accepted REPLACE: atomic replacement (new inode, same bytes) during before_unlink is refused.
                with patch.object(ce_manage.sys.stdin, 'isatty', return_value=True), \
                     patch('builtins.input', return_value='REPLACE'), \
                     contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaisesRegex(ValueError, 'changed before unlink'):
                        ce_manage.managed_retire(
                            edited_swap,
                            before_unlink=lambda: swap_same_bytes(edited_swap, '[Unit]\nDescription=owner-swap\n'),
                        )
                self.assertEqual(edited_swap.read_text(), '[Unit]\nDescription=owner-swap\n')
                self.assertIn(str(edited_swap), json.loads(state.read_text()))


if __name__ == '__main__':
    unittest.main()
