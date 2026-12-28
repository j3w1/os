"""The one look: when omctl output is styled, and that plain output stays plain.

Mocked streams and environments only. The rule under test is the one agents and
scripts depend on: a pipe, NO_COLOR or TERM=dumb gets exactly the words, and
`--json` never carries a style at all.
"""
import io
import json
import os
import pathlib
import subprocess
import sys
import unittest
from unittest.mock import patch

import support
from support import ROOT
import om_core as c
from omctl import cli, live, registry, style
from omctl.model import Usage

DEV = registry.DEV
ESC = '\x1b['
UTF8 = {'LANG': 'en_US.UTF-8', 'TERM': 'xterm-256color'}


class Tty(io.StringIO):
    def isatty(self):
        return True


class ColourPolicyTests(unittest.TestCase):
    def decide(self, env, tty=True):
        return style.detect(Tty() if tty else io.StringIO(), env)

    def test_a_terminal_is_styled_and_a_pipe_is_plain(self):
        self.assertTrue(self.decide(UTF8).color)
        self.assertIs(self.decide(UTF8, tty=False), style.PLAIN)

    def test_no_color_wins_over_everything(self):
        for extra in ({}, {'FORCE_COLOR': '1'}, {'CLICOLOR_FORCE': '1'}, {'COLORTERM': 'truecolor'}):
            with self.subTest(extra):
                self.assertIs(self.decide(dict(UTF8, NO_COLOR='1', **extra)), style.PLAIN)

    def test_force_color_and_clicolor_force_style_a_pipe(self):
        for key in ('FORCE_COLOR', 'CLICOLOR_FORCE'):
            with self.subTest(key):
                self.assertTrue(self.decide(dict(UTF8, **{key: '1'}), tty=False).color)
                self.assertFalse(self.decide(dict(UTF8, **{key: '0'}), tty=False).color,
                                 key + '=0 forces nothing')

    def test_term_dumb_is_plain_even_on_a_terminal(self):
        self.assertIs(self.decide(dict(UTF8, TERM='dumb')), style.PLAIN)

    def test_truecolor_only_when_the_terminal_says_so(self):
        self.assertTrue(self.decide(dict(UTF8, COLORTERM='truecolor')).truecolor)
        self.assertTrue(self.decide(dict(UTF8, COLORTERM='24bit')).truecolor)
        fallback = self.decide(UTF8)
        self.assertFalse(fallback.truecolor)
        painted = fallback.paint('x', 'ok')
        self.assertIn(ESC + '32m', painted, 'the 16-colour fallback')
        self.assertNotIn('38;2;', painted)

    def test_the_palette_is_the_pinned_theme(self):
        from omctl.theme import ROLES
        painted = style.Style(color=True, truecolor=True).paint('x', 'ok')
        r, g, b = (int(ROLES['status-success-text'][i:i + 2], 16) for i in (1, 3, 5))
        self.assertIn('38;2;%d;%d;%d' % (r, g, b), painted)
        for role, (theme_role, _, _) in style.PALETTE.items():
            self.assertIn(theme_role, ROLES, role + ' names a role the theme does not have')
            self.assertTrue(theme_role.startswith(('status-', 'text-')), 'semantic roles only')

    def test_emoji_need_a_utf8_locale_and_a_capable_terminal(self):
        self.assertTrue(self.decide(UTF8).emoji)
        for env in ({'LANG': 'C', 'TERM': 'xterm'}, {'TERM': 'xterm'},
                    {'LANG': 'en_US.UTF-8', 'TERM': 'linux'}):
            with self.subTest(env):
                s = self.decide(env)
                self.assertTrue(s.color); self.assertFalse(s.emoji)
                self.assertEqual(s.icon('ok'), '+ ', 'the ASCII stand-in')
        self.assertTrue(self.decide({'LC_ALL': 'C.UTF-8', 'TERM': 'xterm'}).emoji)
        self.assertFalse(self.decide({'LC_ALL': 'C', 'LANG': 'en_US.UTF-8', 'TERM': 'xterm'}).emoji,
                         'LC_ALL overrides LANG')

    def test_plain_output_has_no_escape_codes_and_no_icons(self):
        p = style.PLAIN
        self.assertEqual(p.paint('word', 'error'), 'word')
        self.assertEqual(p.icon('ok'), '')
        self.assertEqual(p.level('PASS', 'checked'), 'PASS checked')
        self.assertEqual(p.heading('Options'), 'Options:')
        self.assertEqual(style.guidance('Run:\n  omctl help', p), 'Run:\n  omctl help')

    def test_the_theme_lock_records_the_cli_and_its_deviations(self):
        lock = json.loads((ROOT / 'theme.lock.json').read_text())
        self.assertTrue(any(d['component'] == 'cli' for d in lock['deviations']))
        deviations = json.dumps(lock['deviations'])
        self.assertIn('emoji', deviations, 'the emoji deviation is recorded')
        self.assertIn('16-colour', deviations)

    def test_every_status_keeps_its_word(self):
        s = style.Style(color=True, emoji=True)
        for word in style.LEVELS:
            with self.subTest(word):
                self.assertIn(word, style.strip(s.level(word)), 'colour never carries meaning alone')

    def test_width_follows_the_terminal_within_bounds(self):
        for columns, expected in ((200, style.MAX_WIDTH), (30, style.MIN_WIDTH), (90, 90)):
            with self.subTest(columns), \
                 patch.object(style.shutil, 'get_terminal_size', return_value=os.terminal_size((columns, 24))):
                self.assertEqual(self.decide(UTF8).width, expected)


class LayoutTests(unittest.TestCase):
    def test_columns_align_and_wrap_under_their_column(self):
        s = style.Style(width=60)
        rows = s.columns([('--a', 'short'), ('--longer-flag', 'word ' * 20)])
        self.assertEqual(rows[0].index('short'), rows[1].index('word'))
        self.assertTrue(all(len(r) <= 60 for r in rows))
        self.assertEqual(rows[2].index('word'), rows[1].index('word'), 'continuations hang at the column')

    def test_a_very_long_name_gets_its_own_line(self):
        rows = style.Style(width=60).columns([('x' * 40, 'text'), ('--b', 'other')], cap=20)
        self.assertEqual(rows[0].strip(), 'x' * 40)
        self.assertEqual(rows[1].strip(), 'text')

    def test_wrapping_never_breaks_a_command_or_flag(self):
        text = 'run sudo omctl host orca restart apply when convenient ' * 3
        for line in style.Style(width=40).wrap(text):
            self.assertFalse(line.rstrip().endswith('-'), line)


class HelpStyleTests(unittest.TestCase):
    STYLED = style.Style(color=True, truecolor=True, emoji=True, width=80)

    def setUp(self):
        # Help shows live suggestions read once per process: fake them all, so no page reads this machine.
        self.enterContext(patch.object(live, 'values', side_effect=support.fake_live))

    def test_every_help_page_is_plain_by_default_and_ends_with_the_json_pointer(self):
        pages = [([], cli.render_help([], DEV))] + \
                [([g], cli.render_help([g], DEV)) for g in registry.groups(DEV) if not registry.by_path((g,))] + \
                [(list(s.path), cli.render_help(list(s.path), DEV)) for s in registry.REGISTRY]
        for path, page in pages:
            with self.subTest(' '.join(path)):
                self.assertNotIn(ESC, page)
                pointer = 'omctl help' + (' ' + ' '.join(path) if path else '') + ' --json'
                last = [l for l in page.rstrip().split('\n') if l.strip()][-1]
                self.assertIn(pointer, last, 'off-role pages too: where to run it comes before')

    def test_short_help_also_points_agents_at_json(self):
        for path in ([], ['host', 'update'], ['host', 'update', 'apply']):
            with self.subTest(path):
                self.assertIn('--json', cli.render_help(path, DEV, short=True).rstrip().split('\n')[-1])

    def test_styled_help_says_the_same_words(self):
        for path in ([], ['host', 'update'], ['host', 'update', 'apply'], ['host', 'orca'], ['auth', 'login']):
            with self.subTest(path):
                plain = cli.render_help(path, DEV)
                styled = cli.render_help(path, DEV, style=self.STYLED)
                self.assertIn(ESC, styled)
                words = lambda t: ' '.join(w for w in style.strip(t).split() if w not in
                                           {e for e, _ in style.ICONS.values()})
                self.assertEqual(words(styled), words(plain))

    def test_full_catalog_renders_across_roles_widths_and_modes(self):
        paths = [()] + [(g,) for g in cli._all_children(()) if not registry.by_path((g,))]
        paths += [spec.path for spec in registry.REGISTRY]
        for role in registry.ROLES:
            for path in paths:
                for width in (60, 80, 120):
                    for short in (False, True):
                        with self.subTest(role=role, path=path, width=width, short=short):
                            plain = cli.render_help(list(path), role, short=short, style=style.Style(width=width))
                            styled = cli.render_help(list(path), role, short=short,
                                                      style=style.Style(width=width, color=True, emoji=True))
                            self.assertTrue(plain.strip())
                            self.assertNotIn(ESC, plain)
                            self.assertIn('For agents:', plain)
                            self.assertIn('For agents:', style.strip(styled))
                data = json.loads(cli.render_help(list(path), role, as_json=True))
                self.assertEqual(data['host_role'], role)

    def test_options_are_aligned(self):
        page = cli.render_help(['host', 'update', 'apply'], DEV)
        block = page.split('Options:\n', 1)[1].split('\n\n', 1)[0].split('\n')
        starts = {line.index(registry.option_description(('host', 'update', 'apply'), line.split()[0]).split()[0])
                  for line in block if line.startswith('  --')}
        self.assertEqual(len(starts), 1, 'every description starts in one column')

    def test_behavior_is_said_once(self):
        page = cli.render_help(['tasks', 'add'], DEV)
        self.assertEqual(page.count('only the word apply changes state'), 1)
        self.assertNotIn('This command:', page); self.assertNotIn('Behavior:\n', page)

    def test_no_blank_line_after_a_heading(self):
        for spec in registry.REGISTRY:
            page = cli.render_help(list(spec.path), DEV)
            with self.subTest(spec.name):
                self.assertNotRegex(page, r'\n[A-Z][^\n]*:\n\n')

    def test_help_json_is_unchanged_by_any_style(self):
        for path in ([], ['host', 'update'], ['host', 'update', 'apply']):
            with self.subTest(path):
                self.assertEqual(cli.render_help(path, DEV, as_json=True, style=self.STYLED),
                                 cli.render_help(path, DEV, as_json=True))
                self.assertNotIn(ESC, cli.render_help(path, DEV, as_json=True, style=self.STYLED))

    def test_help_json_stays_plain_even_when_colour_is_forced(self):
        with patch.dict(os.environ, {'FORCE_COLOR': '1', 'NO_COLOR': '', 'LANG': 'en_US.UTF-8'}), \
             patch.object(cli, 'detect_role', return_value=DEV), \
             patch('sys.stdout', new_callable=Tty) as out:
            self.assertEqual(cli.run(['help', 'host', 'update', 'apply', '--json']), 0)
        json.loads(out.getvalue())
        self.assertNotIn(ESC, out.getvalue())

    def test_the_command_reference_carries_no_escape_codes(self):
        text = (ROOT / 'docs/reference/COMMANDS.md').read_text()
        self.assertNotIn('\x1b', text)
        for e, _ in style.ICONS.values():
            self.assertNotIn(e, support.tool('render-command-reference').render())


class ErrorStyleTests(unittest.TestCase):
    def run_cli(self, argv, env):
        with patch.dict(os.environ, env, clear=False), \
             patch.object(cli, 'detect_role', return_value=DEV), \
             patch('sys.stderr', new_callable=Tty) as err, patch('sys.stdout', new_callable=Tty):
            code = cli.run(argv)
        return code, err.getvalue()

    def test_errors_share_one_prefix_and_are_styled_on_a_terminal(self):
        env = {'FORCE_COLOR': '', 'NO_COLOR': '', 'TERM': 'xterm', 'LANG': 'en_US.UTF-8', 'LC_ALL': ''}
        code, err = self.run_cli(['jobs'], env)
        self.assertEqual(code, 2)
        self.assertIn(ESC, err)
        self.assertRegex(style.strip(err), r'^(?:❌|x) error: Unknown command: jobs')

    def test_no_color_errors_are_plain(self):
        code, err = self.run_cli(['jobs'], {'NO_COLOR': '1'})
        self.assertEqual(code, 2)
        self.assertNotIn(ESC, err)
        self.assertTrue(err.startswith('error: Unknown command: jobs'), err)
        self.assertNotIn('ERROR:', err); self.assertNotIn('REFUSED:', err)

    def test_a_refusal_says_refused(self):
        from omctl import model
        with patch.object(cli, 'public_dispatch', side_effect=model.Refused('not here')):
            code, err = self.run_cli(['net', 'status'], {'NO_COLOR': '1'})
        self.assertEqual((code, err.strip()), (3, 'refused: not here'))

    def test_guidance_styling_changes_no_word(self):
        try:
            cli.resolve(['worktees'], DEV)
        except Usage as e:
            text = e.guidance
        styled = style.guidance(text, style.Style(color=True, emoji=False))
        self.assertIn(ESC, styled)
        self.assertEqual(style.strip(styled).replace('> ', ''), text.replace('> ', ''))


class ReportStyleTests(unittest.TestCase):
    """Kit modules build plain reports; styling may add colour and glyphs, never words."""
    STYLED = style.Style(color=True, truecolor=False, emoji=True)
    ASCII = style.Style(color=True, truecolor=False, emoji=False)

    SAMPLE = '\n'.join([
        'OS RELEASE PLAN', '', 'Checkout', '  installed:  2.18.0', '',
        'PASS installed source and managed configuration checked.',
        'NOT_TESTED: rerun with sudo to inspect root-only generated-file metadata.',
        '  Layout              PASS', '✓ Checkout            2.19.0', '⚠ ORCA ACTIVATION PENDING',
        'When ready:', '  sudo omctl host orca activate apply',
        'Run sudo omctl host orca restart apply when convenient.'])

    @staticmethod
    def words(text):
        icons = {e for e, _ in style.ICONS.values()} | {a for _, a in style.ICONS.values()}
        return [w for w in style.strip(text).split() if w not in icons | set('✓⚠—✗✕·')]

    def test_plain_in_plain_out(self):
        self.assertEqual(style.decorate(self.SAMPLE, style.PLAIN), self.SAMPLE)

    def test_styling_changes_no_word(self):
        for st in (self.STYLED, self.ASCII):
            with self.subTest(emoji=st.emoji):
                styled = style.decorate(self.SAMPLE, st)
                self.assertIn(ESC, styled)
                self.assertEqual(self.words(styled), self.words(self.SAMPLE))

    def test_commands_are_painted_up_to_the_prose(self):
        line = style.decorate('Run sudo omctl host orca restart apply when convenient.', self.STYLED)
        self.assertIn(self.STYLED.command('sudo omctl host orca restart apply') + ' when convenient.', line)

    def test_status_words_carry_their_glyph(self):
        self.assertTrue(style.decorate('FAIL x', self.STYLED).startswith('❌ '))
        self.assertTrue(style.decorate('FAIL x', self.ASCII).startswith('x '))
        self.assertTrue(style.decorate('PASS x', self.STYLED).startswith('✅ '))

    def test_the_fleet_report_is_redacted_before_it_is_coloured(self):
        from omctl import net_machines as machines, net_probes as probes, net_report as report
        fleet = machines.fleet()
        token = 'ghp_' + 'A' * 36
        fleet[c.DEV_HOST].probes['x'] = probes.Probe('x', probes.FAIL, 'leaked ' + token)
        ctx = probes.Probe('context', probes.INFO, 'owner shell')
        plain = report.render(fleet, ctx, [], True)
        styled = report.render(fleet, ctx, [], True, self.STYLED)
        for text in (plain, styled):
            self.assertNotIn(token, style.strip(text))
        self.assertIn(ESC, styled)
        self.assertIn('❌', styled, 'the FAIL row carries its glyph')
        self.assertEqual(report.render(fleet, ctx, [], True, style.PLAIN), plain)

    def test_the_workspace_doctor_is_plain_unless_styled(self):
        import om_project_contract as contract
        findings = [contract.finding('mutable-workspace-parent', contract.FAIL, 'a forbidden ~/repos exists')]
        plain = contract.render(findings)
        self.assertNotIn(ESC, plain)
        styled = contract.render(findings, self.STYLED)
        self.assertIn(ESC, styled)
        self.assertIn('mutable-workspace-parent: a forbidden ~/repos exists', style.strip(styled))

    def test_the_toolchain_table_keeps_its_alignment_when_coloured(self):
        import om_toolchain
        rows = [{'tool': 'kit', 'installed': '2.19.0', 'reviewed': '2.19.0', 'verdict': 'current'},
                {'tool': 'neonctl', 'installed': '5.0.1', 'reviewed': '6.0.0', 'verdict': 'drifted'}]
        self.assertEqual(style.strip(om_toolchain.render(rows, self.STYLED)), om_toolchain.render(rows))

    def test_the_replace_diff_is_verbatim_when_plain_and_coloured_on_a_terminal(self):
        import difflib
        import om_manage
        expected = ''.join(difflib.unified_diff(['a\n'], ['b\n'], fromfile='/etc/x', tofile='proposed'))
        with patch('sys.stderr', new_callable=io.StringIO):
            self.assertEqual(om_manage.diff_text('a\n', 'b\n', '/etc/x'), expected)
        with patch('sys.stderr', new_callable=Tty), patch.dict(os.environ, {'FORCE_COLOR': '', 'NO_COLOR': '', 'TERM': 'xterm'}):
            coloured = om_manage.diff_text('a\n', 'b\n', '/etc/x')
        self.assertIn(ESC, coloured)
        self.assertEqual(style.strip(coloured), expected)

    def test_a_confirmation_compares_the_bare_word_whatever_the_look(self):
        import om_manage
        with patch('sys.stdout', new_callable=Tty), patch('sys.stdin', new_callable=Tty), \
             patch.dict(os.environ, {'FORCE_COLOR': '1', 'NO_COLOR': ''}), \
             patch('builtins.input', return_value='DRAINED') as asked:
            om_manage.confirm('This ends Orca sessions.', 'DRAINED')
        self.assertIn(ESC, asked.call_args.args[0])
        self.assertIn('DRAINED', style.strip(asked.call_args.args[0]))
        with patch('sys.stdout', new_callable=io.StringIO), patch('sys.stdin', new_callable=Tty), \
             patch('builtins.input', return_value='DRAINED') as asked:
            om_manage.confirm('This ends Orca sessions.', 'DRAINED')
        self.assertEqual(asked.call_args.args[0], 'Type DRAINED to continue: ')

    def test_json_outputs_stay_plain_when_colour_is_forced(self):
        import om_kit, om_release
        with patch.dict(os.environ, {'FORCE_COLOR': '1', 'NO_COLOR': ''}), \
             patch.object(om_release, 'plan') as planned, patch('sys.stdout', new_callable=Tty) as out:
            planned.return_value.as_dict.return_value = {'schema': 1, 'mode': 'maintenance',
                                                         'maintenance': {'scope': 'system'}}
            om_kit.update_main(['plan', '--system', '--json'], here=ROOT / 'kit')
        self.assertNotIn(ESC, out.getvalue())
        self.assertEqual(json.loads(out.getvalue())['data']['maintenance']['scope'], 'system')

    def test_what_other_programs_parse_never_imports_the_style(self):
        """deploy list/local, auth status and completion are read by the console,
        units and shells; they print exactly what they always printed."""
        for rel in ('om_preview.py', 'om_auth.py', 'omctl/completion.py'):
            with self.subTest(rel):
                self.assertNotIn('style', (ROOT / 'kit/lib' / rel).read_text())

    def test_the_domain_parsers_name_the_real_command(self):
        import om_network, om_access, om_orca, om_database, om_projects, om_doctor, \
            om_preflight, om_auth
        cases = {om_network: 'omctl link dns', om_access: 'omctl link access',
                 om_orca: 'omctl host orca',
                 om_database: 'omctl host db', om_projects: 'omctl projects',
                 om_doctor: 'omctl host check',
                 om_preflight: 'omctl link preflight', om_auth: 'omctl auth'}
        for module, prog in cases.items():
            with self.subTest(module.__name__), patch('sys.stdout', new_callable=io.StringIO) as out, \
                    patch('sys.stderr', new_callable=io.StringIO):
                with self.assertRaises(SystemExit):
                    module.main(['--help'])
            self.assertTrue(out.getvalue().startswith('usage: ' + prog), out.getvalue()[:80])


class EndToEndTests(unittest.TestCase):
    """The real entry point in a subprocess: a pipe is not a terminal."""

    def run_entry(self, *argv, env=None):
        full = dict(os.environ, **(env or {}))
        full.pop('FORCE_COLOR', None); full.pop('CLICOLOR_FORCE', None)
        full.update(env or {})
        return subprocess.run([sys.executable, str(ROOT / 'kit/bin/omctl'), *argv],
                              capture_output=True, text=True, timeout=60, env=full)

    def test_piped_help_is_plain_and_forced_help_is_styled(self):
        piped = self.run_entry('help', 'host', 'update', 'apply', env={'NO_COLOR': ''})
        self.assertEqual(piped.returncode, 0, piped.stderr)
        self.assertNotIn(ESC, piped.stdout)
        forced = self.run_entry('help', 'host', 'update', 'apply', env={'FORCE_COLOR': '1', 'NO_COLOR': ''})
        self.assertIn(ESC, forced.stdout)
        plain = self.run_entry('help', 'host', 'update', 'apply', env={'FORCE_COLOR': '1', 'NO_COLOR': '1'})
        self.assertNotIn(ESC, plain.stdout)


class ReadableLayoutTests(unittest.TestCase):
    """2.19.1: red is for what went wrong, glyphs have one width, long lines fold."""

    STYLED = style.Style(color=True, truecolor=True, emoji=True, width=60)

    def test_structure_is_never_painted_in_the_danger_or_accent_red(self):
        for role in ('title', 'heading', 'command', 'flag', 'label'):
            theme_role, fallback, _ = style.PALETTE[role]
            with self.subTest(role):
                self.assertNotIn(theme_role, ('text-accent', 'text-accent-strong', 'status-danger-text'))
                self.assertNotIn(fallback, ('31', '91'), 'a heading must not read as an error')
        self.assertEqual(style.PALETTE['error'][0], 'status-danger-text')

    def test_a_role_without_a_16_colour_fallback_is_bold_or_plain(self):
        s = style.Style(color=True, truecolor=False)
        self.assertEqual(s.paint('Options', 'heading'), ESC + '1mOptions' + ESC + '0m')
        self.assertEqual(s.paint('x', 'label'), 'x', 'no colour and no weight: nothing to emit')

    def test_every_emoji_is_one_wide_code_point(self):
        """A variation-selector sequence (U+26A0 U+FE0F) is drawn one cell wide by many
        terminals, and the next word overlapped it in the owner's update screen."""
        import unicodedata
        for name, (emoji, _) in style.ICONS.items():
            with self.subTest(name):
                self.assertEqual(len(emoji), 1, 'no variation selector or joiner sequences')
                self.assertEqual(unicodedata.east_asian_width(emoji), 'W')

    def test_a_long_line_folds_under_its_value_column_and_keeps_every_word(self):
        line = '    not_tested  /etc/sudoers.d/10-om-editor  (not inspectable from this context; plan in an owner shell)'
        folded = style.fold(line, 60)
        self.assertGreater(len(folded), 1)
        self.assertTrue(all(len(piece) <= 60 for piece in folded))
        self.assertEqual(' '.join(' '.join(folded).split()), ' '.join(line.split()))
        self.assertEqual(folded[1].index(folded[1].strip()), line.index('/etc'), 'hangs under the value')

    def test_folding_never_splits_a_command(self):
        line = 'Choose one of the parts, then run sudo omctl host update apply --system --yes when convenient.'
        folded = style.fold(line, 48)
        self.assertTrue(any('sudo omctl host update apply --system --yes' in piece for piece in folded), folded)

    def test_plain_output_is_never_folded(self):
        line = 'x ' * 80
        self.assertEqual(style.decorate(line, style.PLAIN), line)

    def test_a_wrapped_error_hangs_under_its_message(self):
        text = style.strip(style.problem('error', 'word ' * 30 + 'then run omctl preview list in an owner shell.',
                                         style=self.STYLED))
        first, *rest = text.split('\n')
        self.assertTrue(rest)
        at = len(rest[0]) - len(rest[0].lstrip())
        self.assertEqual(at, 3 + len('error: '), 'under the first word, past a two-cell emoji')
        self.assertIn('omctl preview list', text.replace('\n' + ' ' * at, ' '))
        self.assertFalse(any(l.rstrip().endswith('omctl') for l in text.split('\n')))

    def test_a_path_that_contains_the_command_name_is_not_a_command(self):
        painted = style.decorate('    rewrite     bin/omctl  /etc/om/AGENTS.md', self.STYLED)
        self.assertNotIn(self.STYLED.command('omctl'), painted)
        self.assertIn(self.STYLED.command('omctl help'), style.decorate('Run omctl help now.', self.STYLED))

    def test_only_the_first_capital_line_is_the_title(self):
        styled = style.decorate('CE DEV WORKSPACE DOCTOR\n\nAUTHORITY\n  ✓ no findings', self.STYLED)
        title, _, heading, _ = styled.split('\n')
        self.assertIn(self.STYLED.paint('CE DEV WORKSPACE DOCTOR', 'title'), title)
        self.assertEqual(heading, self.STYLED.paint('AUTHORITY', 'heading'))

    def test_flags_in_help_prose_are_painted_as_flags(self):
        line = self.STYLED.wrap('With --orca or --all, pre-answer DRAINED.')[0]
        self.assertIn(self.STYLED.flag('--orca'), line)
        self.assertEqual(style.strip(line).strip(), 'With --orca or --all, pre-answer DRAINED.')


class ThemeTests(unittest.TestCase):
    def test_generator_zero_drift(self):
        r = subprocess.run([sys.executable, str(ROOT / 'tools/gen-theme.py'), '--check'],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_semantic_roles_only_and_identity_values(self):
        from omctl.theme import ROLES
        self.assertNotIn('primitive', ' '.join(ROLES))
        self.assertEqual(ROLES['surface-canvas'], '#000000')          # True Black
        self.assertEqual(ROLES['interaction-selection-bg'], '#531310')  # selection is a fill (v1.2.0, D-027)
        self.assertEqual(ROLES['interaction-focus-ring'], '#e53935')    # focus is a ring
        for k in ('status-success-text', 'status-warning-text', 'status-danger-text', 'status-info-text'):
            self.assertIn(k, ROLES)

    def test_glyph_channel_exists(self):
        from omctl.theme import GLYPHS
        for k in ('ok', 'fail', 'warn', 'info', 'neutral', 'busy'):
            self.assertTrue(GLYPHS[k])

    def test_lock_pin_matches(self):
        from omctl.theme import PIN
        lock = json.loads((ROOT / 'theme.lock.json').read_text())
        self.assertEqual(lock['ref'], PIN)
        self.assertRegex(lock['revision'], r'^[0-9a-f]{40}$')
        self.assertTrue(lock['deviations'])


class ThemePinTests(unittest.TestCase):
    def setUp(self):
        self.lock = json.loads((ROOT / 'theme.lock.json').read_text())
        self.gen = support.tool('gen-theme')

    def test_the_lock_pins_the_approved_release_by_commit(self):
        from omctl.theme import PIN, REVISION
        revision = 'cd721dafa43f6de05abd8b81803216022eb70bea'
        self.assertEqual(self.lock['version'], '4.0.0')
        self.assertEqual((self.lock['ref'], self.lock['revision']), (revision, revision))
        self.assertEqual(self.lock['profile'], 'default')
        self.assertEqual((PIN, REVISION), (self.lock['ref'], self.lock['revision']))

    def test_the_lock_is_valid_against_the_schema_of_its_own_revision(self):
        schema = json.loads(self.gen.LOCK_SCHEMA.read_text())
        self.assertEqual(self.gen.validate(self.lock, schema), [])
        self.assertTrue(self.gen.validate(dict(self.lock, pin='v2.0.0'), schema), 'extra keys are rejected')
        self.assertTrue(self.gen.validate(dict(self.lock, deviations=['a string']), schema))
        for d in self.lock['deviations']:
            self.assertIn(d['kind'], ('unsupported', 'substituted', 'omitted', 'host-rule'))

    def test_every_vendored_file_matches_the_digests_of_its_revision(self):
        self.assertEqual(self.gen.verify_vendored(self.lock), [])
        for path in self.gen.DIGESTED + (self.gen.DIGEST_LIST,):
            self.assertTrue(self.lock['exports'][path].startswith('sha256-'), path)
        self.assertEqual(sorted(self.lock['components']), sorted(self.gen.COMPONENTS))

    def test_a_changed_vendored_byte_is_caught(self):
        # Changes a private copy of the vendored tree: other test processes read the real files at the same time.
        import shutil, tempfile
        with tempfile.TemporaryDirectory() as scratch:
            copy = pathlib.Path(scratch) / 'j3w1-theme'
            shutil.copytree(ROOT / 'vendor/j3w1-theme', copy)
            with patch.object(self.gen, 'VENDOR', copy):
                self.assertEqual(self.gen.verify_vendored(self.lock), [], 'the copy starts identical to the vendored tree')
                tokens = copy / 'exports/tokens.css'
                original = tokens.read_bytes()
                changed = original.replace(b'#531310', b'#531311', 1)
                self.assertNotEqual(changed, original, 'the vendored tokens hold the value the test changes')
                tokens.write_bytes(changed)
                self.assertIn('exports/tokens.css digest mismatch', self.gen.verify_vendored(self.lock))

    def test_the_digest_is_the_theme_algorithm(self):
        # sha256 over LF bytes, base64: CRLF input digests the same as LF input.
        self.assertEqual(self.gen.digest(b'a\r\nb\n'), self.gen.digest(b'a\nb\n'))

    def test_identity_values(self):
        from omctl.theme import ROLES
        # 4.0.0 recesses the raised surface; the canvas, selection, primary action and focus ring keep their values.
        self.assertEqual(ROLES['surface-canvas'], '#000000')
        self.assertEqual(ROLES['surface-raised'], '#140b0b')
        self.assertEqual(ROLES['interaction-selection-bg'], '#531310')  # D-027 recessed
        self.assertEqual(ROLES['action-primary-bg'], '#7d1310')         # D-026
        self.assertEqual(ROLES['interaction-focus-ring'], '#e53935')


class HermesSkinTests(unittest.TestCase):
    """2.25.0: OM Hermes gets the j3w1 look, generated from the same pinned roles as the CLI."""

    # The colour keys the pinned Hermes skin engine reads (hermes_cli/skin_engine.py, default skin).
    CLASSIC = ('banner_border', 'banner_title', 'banner_accent', 'banner_dim', 'banner_text', 'ui_accent',
               'ui_label', 'ui_ok', 'ui_error', 'ui_warn', 'prompt', 'input_rule', 'response_border',
               'status_bar_bg', 'status_bar_text', 'status_bar_strong', 'status_bar_dim', 'status_bar_good',
               'status_bar_warn', 'status_bar_bad', 'status_bar_critical', 'session_label', 'session_border',
               'completion_menu_bg', 'completion_menu_current_bg', 'selection_bg', 'shell_dollar', 'voice_status_bg')

    def test_every_classic_key_comes_from_a_semantic_role(self):
        g = support.tool('gen-theme')
        for key in self.CLASSIC:
            self.assertIn(key, g.HERMES_SKIN)
        roles = g.roles()
        for key, role in g.HERMES_SKIN.items():
            self.assertIn(role, roles, key)
            self.assertFalse(role.startswith('primitive-'))

    def test_the_skin_is_dark_in_both_overlays_and_names_itself(self):
        import yaml
        doc = yaml.safe_load((ROOT / 'kit/templates/hermes-seed/skins/j3w1.yaml').read_text())
        self.assertEqual(doc['name'], 'j3w1')
        self.assertEqual(doc['colors'], doc['light_colors'], 'no goldenrod on a light terminal')
        self.assertEqual(doc['colors']['banner_title'], '#ffa2a7')
        self.assertEqual(doc['colors']['background'], '#000000')


if __name__ == '__main__':
    unittest.main()
