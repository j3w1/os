"""ce.report/1 (#62 PoD#18), mocked: one fact model rendered for Telegram and for the terminal.
Telegram's copy is escaped, summary first, within 3,800 UTF-16 units, with no tables and no ANSI;
the terminal's goes through the kit's style; both say what the JSON says."""
from html.parser import HTMLParser
import json
import unittest

import support  # noqa: F401
import ce_report as rp
from ce_dev import style

ESC = '\x1b['
FAKE_TOKEN = 'ghp_' + 'A' * 36


def sample(**over):
    kw = dict(summary='1 problem found, 1 still open.',
              items=[rp.item('forge', 'PASS', 'Healthy'),
                     rp.item('ce-edge', 'WARN', 'nginx <config> & "test" failing'),
                     rp.item('Example service', 'DEFERRED', 'Deferred · not enrolled')],
              doing='Watching; CE checks again in about 10 minutes.',
              action=rp.action('Rotate the bot token: BotFather /revoke, then', 'sudo omctl host hermes telegram apply'),
              refs={'sweep': 'sw-0123abcd', 'incident': 'inc-0123abcd'}, checked_at='2026-10-03T14:00:00+00:00')
    kw.update(over)
    return rp.build('incident', 'OS Network', **kw)


class Tags(HTMLParser):
    """Every tag Telegram would see, and whether they nest and close."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.tags, self.balanced = [], set(), True

    def handle_starttag(self, tag, attrs):
        self.tags.add(tag)
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack.pop() != tag:
            self.balanced = False


def tags_of(text):
    p = Tags()
    p.feed(text)
    p.close()
    return p.tags, p.balanced and not p.stack


class ModelTests(unittest.TestCase):
    def test_a_report_is_json_and_checks_its_own_schema(self):
        r = sample()
        again = json.loads(json.dumps(r))
        self.assertEqual(again, r)
        self.assertEqual(rp.check(again)['schema'], 'ce.report/1')

    def test_unknown_keys_kinds_and_levels_are_refused(self):
        for broken in (dict(sample(), extra=1), dict(sample(), kind='gossip'), dict(sample(), level='GREEN'),
                       dict(sample(), items=[{'name': 'x', 'level': 'OK!', 'text': ''}]),
                       dict(sample(), action={'needed': 'yes', 'text': 'x', 'command': None}),
                       dict(sample(), refs={'Bad Key': 'x'})):
            with self.subTest(broken=set(broken) ^ set(sample())), self.assertRaises(ValueError):
                rp.check(broken)
        with self.assertRaises(ValueError):
            rp.item('x', 'GREEN')

    def test_the_level_is_the_worst_item_and_deliberate_states_never_read_as_failures(self):
        self.assertEqual(sample()['level'], 'WARN')
        calm = rp.build('readiness', 'OS Network', summary='ok', items=[rp.item('a', 'PASS'), rp.item('b', 'DEFERRED'),
                                                                       rp.item('c', 'INFO')])
        self.assertEqual(rp.HEADLINE[calm['level']], 'Healthy')
        self.assertEqual(rp.worst(['PASS', 'UNKNOWN', 'WARN']), 'WARN')
        self.assertEqual(rp.worst(['PASS', 'UNKNOWN']), 'UNKNOWN', 'unknown is never healthy')

    def test_credentials_controls_and_bidi_are_cleaned_when_built(self):
        r = sample(summary='token ' + FAKE_TOKEN + ' \x1b[31mred\x1b[0m ‮evil‬ \x07bell',
                   items=[rp.item('x​name', 'FAIL', 'text ' + FAKE_TOKEN)])
        flat = json.dumps(r, ensure_ascii=False)
        self.assertNotIn(FAKE_TOKEN, flat)
        self.assertIn('[REDACTED TOKEN]', r['summary'])
        for bad in ('\x1b', '‮', '‬', '​', '\x07'):
            self.assertNotIn(bad, flat)

    def test_model_text_is_kept_apart_and_labelled(self):
        r = sample(model={'text': 'Probably the renewal hook. <b>trust me</b>'})
        self.assertEqual(r['model']['label'], rp.MODEL_LABEL)
        self.assertIsNone(sample(model={'text': '   '})['model'], 'an empty answer is no model section')


class ClipTests(unittest.TestCase):
    """PES #103 PoD#5: owner text is cut after a whole word, never inside one (AC19 run 2, Q4322-01, Q4322-03)."""

    def test_a_cut_ends_after_the_last_whole_word_that_fits(self):
        for text, limit, expected in (
                ('Check internationalization support', 20, 'Check…'),
                ('one two three four five six', 19, 'one two three four…'),
                ('Add ac19/RUNNER-2.md stating whether the app runner is online', 30, 'Add ac19/RUNNER-2.md stating…'),
                ('line one\nline two words', 14, 'line one\nline…'),
                ('ends with a comma, then more', 19, 'ends with a comma…'),
                ('short', 5, 'short')):
            with self.subTest(text=text, limit=limit):
                self.assertEqual(rp.clip(text, limit), expected)
                self.assertLessEqual(len(rp.clip(text, limit)), limit)

    def test_unicode_whitespace_ends_a_word_too(self):
        # Q4322-01 (delta): a no-break or em space survives cleaning and must end a word like a space.
        for space in ('\u00a0', '\u2003', '\u2009'):
            with self.subTest(space=repr(space)):
                self.assertEqual(rp.clip('Check' + space + 'internationalization support', 20), 'Check…')
                words = ('Repair', 'the', 'owner', 'launcher', 'with', 'an', 'electroencephalograph', 'support')
                name = rp.item(space.join(words), 'INFO')['name']    # 62 characters into item()'s 60
                self.assertEqual(name, space.join(words[:-1]) + '…', 'every whole word that fits, then …')

    def test_only_a_single_overlong_word_is_cut_inside_itself(self):
        self.assertEqual(rp.clip('x' * 40, 10), 'x' * 9 + '…')
        self.assertEqual(rp.clip('internationalization', 8), 'interna…')

    def test_no_limit_leaves_nothing_and_never_grows_text(self):
        for text, limit in (('abc', 0), ('', -1), ('abc', -5)):
            with self.subTest(text=text, limit=limit):
                self.assertEqual(rp.clip(text, limit), '')
        self.assertEqual(rp.clip('abc', 1), '…')
        self.assertEqual(rp.clip('', 3), '')


class TelegramTests(unittest.TestCase):
    def test_everything_is_escaped(self):
        text = rp.render_html(sample(model={'text': '<script>alert(1)</script> & co'}))
        self.assertIn('nginx &lt;config&gt; &amp; "test" failing', text)
        self.assertIn('&lt;script&gt;', text)
        self.assertNotIn('<script>', text)
        self.assertNotIn('<config>', text)

    def test_only_telegram_tags_and_they_balance(self):
        text = rp.render_html(sample(model={'text': 'x'}, limitations=['the edge half is not read here']))
        tags, balanced = tags_of(text)
        self.assertTrue(balanced, text)
        self.assertLessEqual(tags, {'b', 'i', 'code', 'blockquote'})

    def test_the_summary_comes_first(self):
        lines = rp.render_html(sample()).split('\n')
        self.assertEqual(lines[0], '<b>OS Network · Attention</b>')
        self.assertEqual(lines[1], '1 problem found, 1 still open.')
        text = rp.render_html(sample())
        self.assertLess(text.index('ce-edge'), text.index('Your action'))
        self.assertTrue(text.rstrip().endswith('</i>'), 'the footer closes the message')
        self.assertIn('Incident inc-0123abcd', text)

    def test_no_tables_ansi_or_code_fences(self):
        text = rp.render_html(sample())
        for bad in ('\x1b', '```', '<table', '|---', '| '):
            self.assertNotIn(bad, text)

    def test_states_stay_visibly_distinct_from_success(self):
        items = [rp.item(level.lower(), level, 'x') for level in rp.LEVELS]
        text = rp.render_html(rp.build('readiness', 'OS Network', summary='s', items=items))
        marks = {level: rp.MARKS[level] for level in rp.LEVELS}
        for level in ('DEFERRED', 'PAUSED', 'MAINTENANCE', 'UNKNOWN', 'WARN', 'FAIL', 'INFO'):
            with self.subTest(level):
                self.assertNotEqual(marks[level], marks['PASS'])
                self.assertIn(marks[level] + ' <b>' + level.lower() + '</b>', text)
        self.assertEqual(len(set(marks.values())), len(marks), 'one mark per level')

    def test_no_action_needed_says_so(self):
        text = rp.render_html(sample(action=rp.action('Nothing yet.', needed=False)))
        self.assertIn('<b>Action</b>\nNothing yet.', text)
        self.assertNotIn('Your action', text)
        self.assertIn('<code>sudo omctl host hermes telegram apply</code>', rp.render_html(sample()))

    def test_model_text_is_quoted_under_its_label(self):
        text = rp.render_html(sample(model={'text': 'Likely cause: renewal hook.'}))
        self.assertIn('<i>' + rp.MODEL_LABEL + '</i>\n<blockquote>Likely cause: renewal hook.</blockquote>', text)

    def test_huge_reports_fit_in_utf16_units_and_keep_their_frame(self):
        emoji = '🙂' * 40                     # each is two UTF-16 units
        items = [rp.item('host-' + str(n) + emoji, 'WARN' if n % 3 else 'PASS', emoji * 5) for n in range(300)]
        r = sample(summary=emoji * 20, items=items, model={'text': '🙂 <x> ' * 2000},
                   limitations=['limit ' + emoji] * 10, doing='d' * 400, impact='i' * 400)
        text = rp.render_html(r)
        self.assertLessEqual(rp.utf16_len(text), rp.TELEGRAM_LIMIT)
        self.assertGreater(len(text.encode('utf-16-le')) // 2, len(text) // 2)
        self.assertTrue(text.startswith('<b>OS Network · Attention</b>\n'))
        self.assertIn('Your action', text)
        self.assertIn('Checked ', text)
        self.assertTrue(tags_of(text)[1], 'shortening never cuts through a tag')

    def test_healthy_lines_collapse_before_problems_are_cut(self):
        items = [rp.item('ok-' + str(n) + '-' + 'x' * 40, 'PASS', 'Healthy and fine ' * 3) for n in range(200)]
        items += [rp.item('edge', 'WARN', 'nginx'), rp.item('Example service', 'DEFERRED', 'Deferred')]
        text = rp.render_html(sample(items=items))
        self.assertLessEqual(rp.utf16_len(text), rp.TELEGRAM_LIMIT)
        self.assertIn('<b>edge</b> · nginx', text)
        self.assertIn('<b>Example service</b> · Deferred', text, 'deferred is not folded into healthy')
        self.assertIn('200 more healthy', text)
        self.assertNotIn('ok-0-', text)

    def test_a_long_model_answer_shortens_before_anything_else_goes(self):
        text = rp.render_html(sample(model={'text': 'word ' * 1500}))
        self.assertLessEqual(rp.utf16_len(text), rp.TELEGRAM_LIMIT)
        self.assertIn('<b>ce-edge</b>', text)
        self.assertIn('<blockquote>', text)
        self.assertIn('…</blockquote>', text)


class TerminalTests(unittest.TestCase):
    STYLED = style.Style(color=True, truecolor=True, emoji=True, width=80)

    def test_plain_text_has_no_escapes_and_every_fact(self):
        r = sample(model={'text': 'line one\nline two'}, limitations=['edge half not read'])
        text = rp.render_text(r)
        self.assertNotIn(ESC, text)
        for fact in ('OS Network · Attention', '1 problem found', 'forge', 'ce-edge', 'nginx <config> & "test"',
                     'DEFERRED', 'Your action:', 'sudo omctl host hermes telegram apply', '> line two',
                     'Limits:', 'Incident inc-0123abcd'):
            with self.subTest(fact):
                self.assertIn(fact, text)

    def test_styled_text_uses_the_kit_levels_and_says_the_same_words(self):
        for word in ('DEFERRED', 'PAUSED', 'MAINTENANCE', 'UNKNOWN'):
            self.assertIn(word, style.LEVELS)
        items = [rp.item(level.lower(), level, 'x') for level in rp.LEVELS]
        r = rp.build('readiness', 'OS Network', summary='s', items=items)
        styled = rp.render_text(r, self.STYLED)
        self.assertIn(ESC, styled)
        plain_words = rp.render_text(r).split()
        icons = {e for e, _ in style.ICONS.values()}
        self.assertEqual([w for w in style.strip(styled).split() if w not in icons], plain_words)

    def test_both_renderings_carry_the_same_items(self):
        r = sample()
        text, page = rp.render_text(r), rp.render_html(r)
        for i in r['items']:
            with self.subTest(i['name']):
                self.assertIn(i['name'], text)
                self.assertIn(i['name'], page)
                self.assertIn(i['level'], text)
                self.assertIn(rp.MARKS[i['level']], page)


if __name__ == '__main__':
    unittest.main()
