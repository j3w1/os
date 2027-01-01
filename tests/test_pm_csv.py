"""The Password Manager's CSV import engine (om_pm_csv): RFC 4180 parsing of Edge and Chrome exports, row and
whole-file refusals, grouping into accounts, existing accounts, limits, counts and re-import.

Pure functions, so nothing is mocked but the store: a plan is applied to a plain dict the way the store applies it
(creates added, entries appended, notes through om_pm_csv.appended). Every value is synthetic.
"""
import support  # noqa: F401  (first: guards pwd and the network)
import copy
import csv
import io
import itertools
import json
import unittest
from unittest.mock import patch

import om_pm_api as api
import om_pm_csv as c

NOW = '2026-10-16T05:00:00Z'
#: A value no output but the plan's own entries and notes may hold.
SENTINEL = 'P@ss-1-sentinel-Zq7'
#: R3's special-character passwords, synthetic.
SPECIAL = ['"P@ss-1 #+>"":)"', 'P@ss-1 #+>":)', 'hash#plus+gt>', 'quote"inside', 'colon:paren)', 'comma,inside',
           'back\\slash', ' leading space', 'trailing space ', '  both  ', '${HOME}', 'ce-enc:b64:QQ==',
           'Ünïcödé façade', '😀 emoji 🎉', 'שלום עולם', 'مرحبا', 'line\nbreak', 'crlf\r\ninside', 'tab\tinside']
EDGE = ('name,url,username,password,note\r\n'
        'example.test,https://example.test/login,user1,"P@ss-1 #+>"":)",\r\n'
        'Example Two,https://example.test/signin,user2,P@ss-2,"one, two\r\nthree ""quoted"""\r\n'
        'Camera,http://camera.lan/,admin,P@ss-3,\r\n')
CHROME = ('name,url,username,password\n'
          'example.test,https://example.test/,user1,P@ss-4\n'
          'Router,http://192.168.99.1/,admin,P@ss-5\n')


def build(rows, header=True, note=True, newline='\r\n', bom=False, quoting=csv.QUOTE_MINIMAL) -> bytes:
    """A CSV the way Python's own writer makes it: an independent encoder for round trips."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator=newline, quoting=quoting)
    if header:
        writer.writerow(list(c.COLUMNS if note else c.COLUMNS[:4]))
    for row in rows:
        writer.writerow(row)
    return (b'\xef\xbb\xbf' if bom else b'') + out.getvalue().encode('utf-8')


def row(password='P@ss-1', url='https://example.test/', username='user1', name='Example', note=''):
    return [name, url, username, password, note]


def ids(prefix):
    counter = itertools.count(1)
    if prefix == 'account':
        return lambda: '00000000-0000-4000-8000-%012d' % next(counter)
    return lambda: 'e%016x' % next(counter)


def plan(parsed, accounts=None, partition='prod', **limits):
    return c.plan(parsed, accounts or {}, partition=partition, now=NOW, principal='owner',
                  new_id=ids('account'), new_entry_id=ids('entry'))


def existing(path='/personal/example/main/', origins=('https://example.test',), username='user1', site='',
             values=('P@ss-1',), note='', label='Mine', account_id='aaaaaaaa-0000-4000-8000-000000000001'):
    history = [{'id': 'e%016x' % (1000 + i), 'value': v, 'added_at': NOW,
                'added_by': {'source': 'owner', 'principal': 'owner'}, 'last_login': None}
               for i, v in enumerate(values)]
    return {'id': account_id, 'path': path, 'label': label, 'service': 'example', 'username': username,
            'site': site, 'origins': list(origins), 'login_url': None, 'auth': 'password', 'idp_account': None,
            'totp': {'seed': None, 'auto': False}, 'note': note, 'history': history,
            'default': history[0]['id'] if history else None, 'default_confirmed': True,
            'sync': {'marked': True, 'state': 'synced', 'last': None, 'remote': None}, 'cert_exceptions': [],
            'created_at': NOW, 'updated_at': NOW, 'revision': 7, 'last_use': None}


def apply(result, accounts):
    """What the store does with a plan: creates added, entries appended, the note appended, a first Default set."""
    accounts = copy.deepcopy(accounts)
    for account in result['creates']:
        accounts[account['id']] = copy.deepcopy(account)
    for update in result['updates']:
        account = accounts[update['account']]
        account['history'] += copy.deepcopy(update['add_entries'])
        if update['append_note'] is not None:
            account['note'] = c.appended(account['note'], update['append_note'])
        if update['default'] is not None:
            account['default'], account['default_confirmed'] = update['default'], update['default_confirmed']
    return accounts


def values(account):
    return [entry['value'] for entry in account['history']]


class Parsing(unittest.TestCase):
    def test_edge_export_with_header_crlf_quotes_and_a_multiline_note(self):
        parsed = c.parse(EDGE.encode('utf-8'))
        self.assertEqual(parsed['reading'], 'header')
        self.assertEqual((parsed['records'], parsed['refused']), (3, []))
        first, second, third = parsed['rows']
        self.assertEqual(first, {'row': 2, 'name': 'example.test', 'url': 'https://example.test/login',
                                 'username': 'user1', 'password': 'P@ss-1 #+>":)', 'note': ''})
        self.assertEqual(second['note'], 'one, two\r\nthree "quoted"')
        self.assertEqual(second['row'], 3)
        self.assertEqual(third['row'], 4)                     # the multi-line record is one row

    def test_chrome_export_with_lf_and_without_a_note_column(self):
        parsed = c.parse(CHROME.encode('utf-8'))
        self.assertEqual(parsed['reading'], 'header')
        self.assertEqual([r['password'] for r in parsed['rows']], ['P@ss-4', 'P@ss-5'])
        self.assertEqual([r['note'] for r in parsed['rows']], ['', ''])

    def test_a_byte_order_mark_is_skipped_and_never_part_of_a_value(self):
        parsed = c.parse(b'\xef\xbb\xbf' + EDGE.encode('utf-8'))
        self.assertEqual(parsed['reading'], 'header')
        self.assertEqual(parsed['rows'][0]['name'], 'example.test')
        parsed = c.parse(build([row()], header=False, bom=True))
        self.assertEqual(parsed['rows'][0]['name'], 'Example')

    def test_without_a_header_every_record_has_four_or_five_fields(self):
        data = b'Example,https://example.test/,user1,P@ss-1\r\nOther,https://other.test/,user1,P@ss-2,a note\r\n'
        parsed = c.parse(data)
        self.assertEqual(parsed['reading'], 'no_header')
        self.assertEqual([(r['row'], r['note']) for r in parsed['rows']], [(1, ''), (2, 'a note')])

    def test_the_header_is_matched_exactly_but_ascii_case_insensitively(self):
        self.assertEqual(c.parse(b'NAME,Url,UserName,PASSWORD,Note\nA,https://a.test/,u,p,\n')['reading'], 'header')
        self.assertEqual(c.parse(b'Name,URL,Username,Password\nA,https://a.test/,u,p\n')['reading'], 'header')
        for header in (b'name ,url,username,password,note', b'name,url,user,password,note',
                       b'url,name,username,password,note', 'ɴame,url,username,password,note'.encode(),
                       'name,url,username,paſsword,note'.encode()):           # casefold would match it
            with self.subTest(header=header):
                parsed = c.parse(header + b'\nA,https://a.test/,u,p,\n')
                self.assertEqual(parsed['reading'], 'no_header')
                self.assertEqual(parsed['records'], 2)

    def test_a_header_fixes_the_field_count(self):
        parsed = c.parse(b'name,url,username,password\nA,https://a.test/,u,p\nB,https://b.test/,u,p,note\n')
        self.assertEqual(parsed['refused'], [{'row': 3, 'reason': 'field_count'}])

    def test_rfc_4180_fields_are_read_exactly(self):
        cases = [
            (b'"a,b",https://a.test/,"u""1",p', ('a,b', 'u"1', 'p', '')),
            (b'n,https://a.test/,,"",', ('n', '', '', '')),
            (b'n,https://a.test/,u,"multi\nline\r\npass","n1\n\nn2"', ('n', 'u', 'multi\nline\r\npass', 'n1\n\nn2')),
            (b'n,https://a.test/, u , p ,  ', ('n', ' u ', ' p ', '  ')),
            (b'n,https://a.test/,u,p,""""', ('n', 'u', 'p', '"')),
        ]
        for data, (name, username, password, note) in cases:
            with self.subTest(data=data):
                got = c.parse(data)['rows'][0]
                self.assertEqual((got['name'], got['username'], got['password'], got['note']),
                                 (name, username, password, note))

    def test_every_special_character_password_round_trips(self):
        for quoting in (csv.QUOTE_MINIMAL, csv.QUOTE_ALL):
            for newline in ('\r\n', '\n'):
                data = build([row(p, username='user%d' % i) for i, p in enumerate(SPECIAL)], newline=newline,
                             quoting=quoting)
                parsed = c.parse(data)
                with self.subTest(quoting=quoting, newline=newline):
                    self.assertEqual([r['password'] for r in parsed['rows']], SPECIAL)
                    result = plan(parsed)
                    self.assertEqual([values(a) for a in result['creates']], [[p] for p in SPECIAL])

    def test_the_r3_example_is_kept_byte_for_byte(self):
        """R3's `"P@ss-1 #+>"":)"` read both ways: as the CSV field (the password P@ss-1 #+>":) quoted) and as the
        literal password, quotes included, which the export writes with every quote doubled."""
        for field, password in ((b'"P@ss-1 #+>"":)"', b'P@ss-1 #+>":)'),
                                (b'"""P@ss-1 #+>"""":)"""', b'"P@ss-1 #+>"":)"')):
            data = b'name,url,username,password,note\r\nExample,https://example.test,user1,' + field + b',\r\n'
            account = plan(c.parse(data))['creates'][0]
            self.assertEqual((account['username'], account['origins']), ('user1', ['https://example.test']))
            self.assertEqual(account['history'][0]['value'].encode('utf-8'), password)

    def test_values_are_never_trimmed_normalized_or_case_folded(self):
        decomposed = 'Café'                             # not NFC: kept as it is
        parsed = c.parse(build([row(decomposed, username='USER1 '), row('ǅ ', username='user1')]))
        self.assertEqual([(r['username'], r['password']) for r in parsed['rows']],
                         [('USER1 ', decomposed), ('user1', 'ǅ ')])
        result = plan(parsed)
        self.assertEqual(len(result['creates']), 2)          # usernames are exact

    def test_an_empty_last_line_or_none_at_all(self):
        for data in (b'n,https://a.test/,u,p\r\n', b'n,https://a.test/,u,p', b'n,https://a.test/,u,p\n\n',
                     b'n,https://a.test/,u,p\r\n\r\n'):
            with self.subTest(data=data):
                parsed = c.parse(data)
                self.assertEqual((parsed['records'], len(parsed['rows']), parsed['refused']), (1, 1, []))

    def test_row_numbers_count_records_with_the_header_as_a_spreadsheet_shows_them(self):
        data = (b'name,url,username,password,note\r\n'      # 1
                b'a,https://a.test/,u,p,"x\r\ny"\r\n'      # 2 (two lines, one record)
                b'\r\n'                                    # 3 (blank)
                b'b,https://b.test/,u,p\r\n'               # 4 (wrong field count)
                b'c,https://c.test/,u,p,\r\n')             # 5
        parsed = c.parse(data)
        self.assertEqual([r['row'] for r in parsed['rows']], [2, 5])
        self.assertEqual(parsed['refused'], [{'row': 4, 'reason': 'field_count'}])
        self.assertEqual(parsed['records'], 3)


class RowRefusals(unittest.TestCase):
    def check(self, bad, reason):
        data = (b'name,url,username,password,note\n'
                b'ok1,https://a.test/,u,' + SENTINEL.encode() + b',\n' + bad + b'\nok2,https://b.test/,u,p,\n')
        parsed = c.parse(data)
        self.assertEqual(parsed['refused'], [{'row': 3, 'reason': reason}])
        self.assertEqual([r['row'] for r in parsed['rows']], [2, 4])
        self.assertEqual(parsed['records'], 3)
        return parsed

    def test_bad_quoting(self):
        for bad in (b'n,https://a.test/,u,"unterminated,',       # an unterminated quote ends at its line
                    b'n,https://a.test/,u,"closed"junk,',          # text after a closing quote
                    b'n,https://a.test/,u,quote"inside,',          # a quote inside an unquoted field
                    b'n,https://a.test/,u,lone\rcr,',              # a CR without its LF
                    b' "n",https://a.test/,u,p,'):                 # a quote after a leading space
            with self.subTest(bad=bad):
                self.check(bad, 'bad_quoting')

    def test_wrong_field_count(self):
        for bad in (b'n,https://a.test/,u', b'n,https://a.test/,u,p,note,extra', b'single'):
            with self.subTest(bad=bad):
                self.check(bad, 'field_count')

    def test_invalid_utf8_and_nul(self):
        for bad, reason in ((b'n,https://a.test/,u,\xff\xfe,', 'invalid_utf8'),
                            (b'n,https://a.test/,u,\xc0\xaf,', 'invalid_utf8'),      # overlong
                            (b'n,https://a.test/,u,\xed\xa0\x80,', 'invalid_utf8'),  # a surrogate
                            (b'n,https://a.test/,u,caf\xe9,', 'invalid_utf8'),       # Latin-1
                            (b'n,https://a.test/,u,p\x00,', 'nul'),
                            (b'n,https://a.test/,"u\x00",p,', 'nul')):
            with self.subTest(bad=bad):
                self.check(bad, reason)

    def test_an_unterminated_quote_does_not_swallow_the_rest_of_the_file(self):
        data = b'n,https://a.test/,u,"open\nb,https://b.test/,u,p\nc,https://c.test/,u,p\n'
        parsed = c.parse(data)
        self.assertEqual(parsed['refused'], [{'row': 1, 'reason': 'bad_quoting'}])
        self.assertEqual([r['name'] for r in parsed['rows']], ['b', 'c'])

    def test_refusals_carry_a_number_and_a_word_only(self):
        parsed = c.parse(b'name,url,username,password,note\nn,https://a.test/,u,"' + SENTINEL.encode() + b'\n'
                         b'n,https://a.test/,u,' + SENTINEL.encode() + b'\x00,\nok,https://a.test/,u,p,\n')
        self.assertEqual({tuple(sorted(r)) for r in parsed['refused']}, {('reason', 'row')})
        self.assertTrue({r['reason'] for r in parsed['refused']} <= set(c.ROW_REASONS))
        self.assertNotIn(SENTINEL, json.dumps(parsed['refused']))


class FileRefusals(unittest.TestCase):
    def refused(self, data, code):
        with self.assertRaises(c.ImportRefused) as caught:
            c.parse(data)
        self.assertEqual(caught.exception.code, code)
        self.assertNotIn(SENTINEL, str(caught.exception) + repr(caught.exception))
        self.assertIsNone(caught.exception.__context__)
        return caught.exception

    def test_too_large(self):
        head = b'n,https://a.test/,u,' + SENTINEL.encode() + b',"'
        exact = head + b'x' * (api.MAX_CSV - len(head) - 1) + b'"'
        self.assertEqual(len(exact), api.MAX_CSV)
        self.assertEqual(len(c.parse(exact)['rows']), 1)                     # at the limit: read
        self.refused(exact + b'\n', 'too_large')

    def test_too_many_records_is_too_large_whatever_the_size(self):
        """4.5.0 review F6: a file of tiny records takes far more memory per byte than ordinary rows, so the record
        count is bounded too, the header included; the parser stops at the first record over the bound."""
        self.assertLessEqual(api.MAX_CSV_RECORDS * 4, api.MAX_CSV * 4)
        with patch.object(api, 'MAX_CSV_RECORDS', 10):
            at = b'name,url,username,password\n' + b',https://a.test/,u,p\n' * 9
            self.assertEqual(c.parse(at)['records'], 9)                     # 10 records with the header: read
            self.refused(at + b',https://a.test/,u,p\n', 'too_large')
            self.refused(b',,,\n' * 11, 'too_large')

    def test_utf16_and_utf32_are_not_utf8(self):
        text = EDGE.replace('P@ss-2', SENTINEL)
        for data in (text.encode('utf-16'), text.encode('utf-16-be'), text.encode('utf-16-le'),
                     b'\xfe\xff' + text.encode('utf-16-be'), text.encode('utf-32'), text.encode('utf-32-le')):
            with self.subTest(data=data[:4]):
                self.refused(data, 'not_utf8')

    def test_another_encoding_without_one_utf8_record_is_not_utf8(self):
        latin1 = ('Café,https://a.test/,ü,é' + SENTINEL + '\nNoël,https://b.test/,u,p\n').encode('latin-1')
        self.refused(latin1, 'not_utf8')
        self.refused(b'name,url,username,password\n' + latin1, 'not_utf8')      # the header does not count
        mixed = c.parse(latin1 + b'ok,https://c.test/,u,p\n')                     # one UTF-8 record: rows refused alone
        self.assertEqual(mixed['refused'], [{'row': 1, 'reason': 'invalid_utf8'}, {'row': 2, 'reason': 'invalid_utf8'}])

    def test_no_valid_row(self):
        for data in (b'', b'\r\n\r\n', b'name,url,username,password,note\r\n', b'a,b\nc,d\n',
                     b'\xef\xbb\xbf', b'n,https://a.test/,u,"' + SENTINEL.encode()):
            with self.subTest(data=data):
                self.refused(data, 'no_valid_row')

    def test_refusals_are_value_errors_with_fixed_codes(self):
        self.assertTrue(issubclass(c.ImportRefused, ValueError))
        self.assertEqual(c.FILE_REASONS, ('too_large', 'not_utf8', 'no_valid_row'))
        with self.assertRaises(ValueError):
            c.ImportRefused('anything else')
        with self.assertRaises(TypeError):
            c.parse(EDGE)


class Grouping(unittest.TestCase):
    def test_rows_group_by_origin_and_exact_username(self):
        data = build([row('P@ss-1', url='https://example.test/login'),
                      row('P@ss-2', url='HTTPS://Example.TEST:443/other?x=1'),
                      row('P@ss-3', username='User1'),
                      row('P@ss-4', username='user1 '),
                      row('P@ss-5', url='https://example.test:8443/')])
        result = plan(c.parse(data))
        self.assertEqual([(a['origins'], a['username'], values(a)) for a in result['creates']], [
            (['https://example.test'], 'user1', ['P@ss-1', 'P@ss-2']),
            (['https://example.test'], 'User1', ['P@ss-3']),
            (['https://example.test'], 'user1 ', ['P@ss-4']),
            (['https://example.test:8443'], 'user1', ['P@ss-5'])])

    def test_distinct_passwords_are_history_in_file_order_and_identical_rows_collapse(self):
        data = build([row('P@ss-2'), row('P@ss-1'), row('P@ss-2'), row('P@ss-3'), row('P@ss-1'), row('P@ss-2')])
        result = plan(c.parse(data))
        (account,) = result['creates']
        self.assertEqual(values(account), ['P@ss-2', 'P@ss-1', 'P@ss-3'])
        self.assertEqual(account['default'], account['history'][0]['id'])
        self.assertIs(account['default_confirmed'], False)                        # OD8: provisional
        counts = result['counts']
        self.assertEqual((counts['entries_new'], counts['duplicates_skipped'], counts['provisional_defaults']),
                         (3, 3, 1))

    def test_one_distinct_password_is_a_confirmed_default(self):
        (account,) = plan(c.parse(build([row('P@ss-1'), row('P@ss-1')])))['creates']
        self.assertEqual((values(account), account['default_confirmed']), (['P@ss-1'], True))
        self.assertEqual(account['default'], account['history'][0]['id'])

    def test_an_empty_password_creates_or_updates_only_the_record(self):
        result = plan(c.parse(build([row(''), row('', note='kept note')])))
        (account,) = result['creates']
        self.assertEqual((account['history'], account['default'], account['default_confirmed']), ([], None, True))
        self.assertEqual(account['note'], 'kept note')
        self.assertEqual(result['counts']['entries_new'], 0)

    def test_new_accounts_have_the_contract_shape(self):
        data = build([row('P@ss-1', name='Example', note='n1'), row('P@ss-2', note='n2')])
        (account,) = plan(c.parse(data))['creates']
        self.assertEqual(set(account), {
            'id', 'path', 'label', 'service', 'username', 'site', 'origins', 'login_url', 'auth', 'idp_account',
            'totp', 'note', 'history', 'default', 'default_confirmed', 'sync', 'cert_exceptions', 'created_at',
            'updated_at', 'revision', 'last_use'})
        self.assertEqual(account['id'], '00000000-0000-4000-8000-000000000001')
        self.assertEqual((account['path'], account['label'], account['service'], account['site']),
                         ('/web/example-test/user1/', 'Example', 'example.test', 'https://example.test/'))
        self.assertEqual((account['auth'], account['login_url'], account['idp_account']), ('password', None, None))
        self.assertEqual(account['totp'], {'seed': None, 'auto': False})
        self.assertEqual(account['sync'], {'marked': False, 'state': 'unmarked', 'last': None, 'remote': None})
        self.assertEqual((account['cert_exceptions'], account['last_use'], account['revision']), ([], None, 1))
        self.assertEqual((account['created_at'], account['updated_at']), (NOW, NOW))
        self.assertEqual(account['note'], 'n1\n\nn2')
        for i, entry in enumerate(account['history']):
            self.assertEqual(entry, {'id': 'e%016x' % (i + 1), 'value': 'P@ss-%d' % (i + 1), 'added_at': NOW,
                                     'added_by': {'source': 'import', 'principal': 'owner'}, 'last_login': None})
            self.assertIn(entry['added_by']['source'], api.SOURCES)

    def test_paths_come_from_the_slug_rule_and_never_reuse_a_taken_path(self):
        taken = existing(path='/web/example-test/user-1/', origins=('https://other.test',), username='other')
        data = build([row('P@ss-1', username='user.1'), row('P@ss-2', username='user-1'),
                      row('P@ss-3', url='https://www.example.test/', username=''),
                      row('P@ss-4', url='http://192.168.99.20:8080/', username='admin@example.test')])
        result = plan(c.parse(data), {taken['id']: taken})
        self.assertEqual([a['path'] for a in result['creates']], [
            '/web/example-test/user-1-2/', '/web/example-test/user-1-3/', '/web/example-test/default/',
            '/web/192-168-99-20-8080/admin-example-test/'])
        expected = []
        paths = {taken['path']}
        for site, username, name in (('https://example.test', 'user.1', 'Example'),
                                     ('https://example.test', 'user-1', 'Example'),
                                     ('https://www.example.test', '', 'Example'),
                                     ('http://192.168.99.20:8080', 'admin@example.test', 'Example')):
            expected.append(api.suggested_path(api.site_of(site), username, paths, name=name))
            paths.add(expected[-1])
        self.assertEqual([a['path'] for a in result['creates']], expected)

    def test_labels_and_services_fall_back_deterministically(self):
        long_name = 'n' * (c.MAX_LABEL + 1)
        data = build([row(name='Tab\there', url='https://a.example.test/'),
                      row(name=long_name, url='https://b.example.test/'),
                      row(name='', url='https://c.example.test/'),
                      row(name='', url='android://AbCd@com.example.app/'),
                      row(name='', url='example-no-scheme'),
                      row(name='Kept ✓', url='https://d.example.test/')])
        result = plan(c.parse(data))
        self.assertEqual([(a['label'], a['service']) for a in result['creates']], [
            ('a.example.test', 'a.example.test'), ('b.example.test', 'b.example.test'),
            ('c.example.test', 'c.example.test'), ('com.example.app', 'com.example.app'),
            ('example-no-scheme', 'example-no-scheme'), ('Kept ✓', 'd.example.test')])


class Sites(unittest.TestCase):
    def test_site_kinds_give_fill_origins_only_for_https_and_private_http(self):
        urls = {
            'https://example.test/login': ('https', ['https://example.test']),
            'http://192.168.99.1/': ('private_http', ['http://192.168.99.1']),
            'http://camera.lan/': ('private_http', ['http://camera.lan']),
            'http://nas.home.arpa:5000/': ('private_http', ['http://nas.home.arpa:5000']),
            'http://[fd00::1]/': ('private_http', ['http://[fd00::1]']),
            'http://10.0.0.2/': ('private_http', ['http://10.0.0.2']),
            'http://example.org/': ('public_http', []),
            'http://100.64.0.10/': ('public_http', []),                  # the tailnet is public (R12)
            'http://localhost:3000/': ('public_http', []),              # localhost only in dev
            'android://AbCd@com.example.app/': ('non_web', []),
            'ftp://files.example.test/': ('non_web', []),
            'example.test/no-scheme': ('invalid', []),
        }
        data = build([row(url=url, username='u%d' % i) for i, url in enumerate(urls)])
        result = plan(c.parse(data))
        for account, (url, (kind, origins)) in zip(result['creates'], urls.items()):
            with self.subTest(url=url):
                self.assertEqual((account['site'], account['origins']), (url, origins))
                self.assertEqual(api.site_of(url)['kind'], kind)
        self.assertEqual(result['counts']['sites'], {'https': 1, 'private_http': 5, 'public_http': 3, 'non_web': 2,
                                                     'invalid': 1})

    def test_localhost_is_a_fill_origin_in_the_dev_partition_only(self):
        parsed = c.parse(build([row(url='http://localhost:3000/')]))
        self.assertEqual(plan(parsed, partition='dev')['creates'][0]['origins'], ['http://localhost:3000'])
        self.assertEqual(plan(parsed, partition='prod')['creates'][0]['origins'], [])
        with self.assertRaises(ValueError):
            plan(parsed, partition='staging')

    def test_sites_count_distinct_sites(self):
        data = build([row(url='https://example.test/a'), row(url='https://example.test/b', username='user2'),
                      row(url='android://AbCd@com.example.app/'), row(url='android://AbCd@com.example.app/', password='x')])
        self.assertEqual(plan(c.parse(data))['counts']['sites'],
                         {'https': 1, 'private_http': 0, 'public_http': 0, 'non_web': 1, 'invalid': 0})

    def test_a_non_web_site_groups_by_its_exact_text(self):
        data = build([row('P@ss-1', url='android://AbCd@com.example.app/'),
                      row('P@ss-2', url='android://AbCd@com.example.app/'),
                      row('P@ss-3', url='android://abcd@com.example.app/')])
        result = plan(c.parse(data))
        self.assertEqual([values(a) for a in result['creates']], [['P@ss-1', 'P@ss-2'], ['P@ss-3']])


class Existing(unittest.TestCase):
    def test_an_existing_account_gains_only_the_passwords_and_note_text_it_lacks(self):
        mine = existing(values=('P@ss-1', 'P@ss-0'), note='old note\nsecond line')
        data = build([row('P@ss-1', note='old note'), row('P@ss-2', note='new note'), row('P@ss-0'),
                      row('P@ss-3', note='second line'), row('P@ss-2', note='new note')])
        before = copy.deepcopy(mine)
        result = plan(c.parse(data), {mine['id']: mine})
        self.assertEqual(mine, before)                                       # the input is never changed
        self.assertEqual(result['creates'], [])
        (update,) = result['updates']
        self.assertEqual(set(update), {'account', 'add_entries', 'append_note', 'default', 'default_confirmed'})
        self.assertEqual(update['account'], mine['id'])
        self.assertEqual([e['value'] for e in update['add_entries']], ['P@ss-2', 'P@ss-3'])
        self.assertEqual(update['append_note'], 'new note')
        self.assertEqual((update['default'], update['default_confirmed']), (None, None))
        counts = result['counts']
        self.assertEqual((counts['accounts_new'], counts['accounts_updated'], counts['entries_new'],
                          counts['notes_added'], counts['duplicates_skipped'], counts['provisional_defaults']),
                         (0, 1, 2, 1, 3, 0))
        after = apply(result, {mine['id']: mine})[mine['id']]
        for field in ('default', 'default_confirmed', 'label', 'path', 'sync', 'origins', 'username', 'site'):
            self.assertEqual(after[field], mine[field], field)
        self.assertEqual(values(after), ['P@ss-1', 'P@ss-0', 'P@ss-2', 'P@ss-3'])
        self.assertEqual(after['note'], 'old note\nsecond line\n\nnew note')

    def test_an_existing_account_is_found_by_origin_or_by_site_text(self):
        by_origin = existing(origins=('https://example.test', 'https://login.example.test'))
        by_text = existing(path='/apps/example/app/', origins=(), site='android://AbCd@com.example.app/',
                           account_id='aaaaaaaa-0000-4000-8000-000000000002')
        accounts = {a['id']: a for a in (by_origin, by_text)}
        data = build([row('P@ss-7', url='https://login.example.test/x'),
                      row('P@ss-8', url='android://AbCd@com.example.app/')])
        result = plan(c.parse(data), accounts)
        self.assertEqual(result['creates'], [])
        self.assertEqual({u['account']: [e['value'] for e in u['add_entries']] for u in result['updates']},
                         {by_origin['id']: ['P@ss-7'], by_text['id']: ['P@ss-8']})

    def test_two_groups_on_one_existing_account_make_one_update(self):
        mine = existing(origins=('https://example.test', 'https://login.example.test'))
        data = build([row('P@ss-7', url='https://login.example.test/'), row('P@ss-8', url='https://example.test/'),
                      row('P@ss-7', url='https://example.test/')])
        (update,) = plan(c.parse(data), {mine['id']: mine})['updates']
        self.assertEqual([e['value'] for e in update['add_entries']], ['P@ss-7', 'P@ss-8'])

    def test_an_existing_account_without_a_default_gets_one_like_a_new_account(self):
        for passwords, confirmed in ((['P@ss-1'], True), (['P@ss-1', 'P@ss-2'], False)):
            with self.subTest(passwords=passwords):
                bare = existing(values=())
                result = plan(c.parse(build([row(p) for p in passwords])), {bare['id']: bare})
                (update,) = result['updates']
                self.assertEqual(update['default'], update['add_entries'][0]['id'])
                self.assertIs(update['default_confirmed'], confirmed)
                self.assertEqual(result['counts']['provisional_defaults'], 0 if confirmed else 1)
                after = apply(result, {bare['id']: bare})[bare['id']]
                self.assertEqual((after['default'], after['default_confirmed']),
                                 (after['history'][0]['id'], confirmed))

    def test_matching_is_by_exact_username_in_the_same_partition(self):
        mine = existing(username='User1')
        result = plan(c.parse(build([row('P@ss-1')])), {mine['id']: mine})
        self.assertEqual((len(result['creates']), result['updates']), (1, []))

    def test_an_ambiguous_existing_match_is_refused_never_guessed(self):
        one = existing()
        two = existing(path='/personal/example/second/', account_id='aaaaaaaa-0000-4000-8000-000000000003')
        data = build([row(SENTINEL), row('P@ss-9', username='user2')])
        result = plan(c.parse(data), {one['id']: one, two['id']: two})
        self.assertEqual(result['refused'], [{'row': 2, 'reason': 'ambiguous_account'}])
        self.assertEqual([a['username'] for a in result['creates']], ['user2'])
        self.assertEqual(result['updates'], [])


class Limits(unittest.TestCase):
    def refused(self, rows, accounts=None):
        return plan(c.parse(build(rows)), accounts)['refused']

    def test_row_limits(self):
        cases = [
            (row('p' * (api.MAX_PASSWORD + 1)), 'password_too_long'),
            (row('😀' * (api.MAX_PASSWORD // 4 + 1)), 'password_too_long'),
            (row(username='u' * (c.MAX_USERNAME + 1)), 'username_too_long'),
            (row(url='https://example.test/' + 'x' * c.MAX_SITE), 'site_too_long'),
            (row(note='n' * (api.MAX_NOTE + 1)), 'note_too_long'),
            (row(url=''), 'no_site'),
            (row(url='https://user1:' + SENTINEL + '@example.test/'), 'url_credentials'),
            (row(url='ftp://user1:secret@files.example.test/'), 'url_credentials'),
        ]
        for bad, reason in cases:
            with self.subTest(reason=reason):
                result = plan(c.parse(build([bad, row('P@ss-ok', username='ok')])))
                self.assertEqual(result['refused'], [{'row': 2, 'reason': reason}])
                self.assertEqual(result['counts']['rows_refused'], 1)
                self.assertNotIn(SENTINEL, json.dumps(result['creates']))
        at_limit = plan(c.parse(build([row('p' * api.MAX_PASSWORD, username='u' * c.MAX_USERNAME,
                                           note='n' * api.MAX_NOTE)])))
        self.assertEqual(at_limit['refused'], [])
        self.assertEqual(plan(c.parse(build([row(url='https://user1@example.test/')])))['refused'], [])

    def test_a_note_that_would_overflow_refuses_the_whole_row(self):
        half = 'n' * (api.MAX_NOTE // 2)
        result = plan(c.parse(build([row('P@ss-1', note=half), row('P@ss-2', note='m' * (api.MAX_NOTE // 2))])))
        self.assertEqual(result['refused'], [{'row': 3, 'reason': 'note_too_long'}])
        self.assertEqual(values(result['creates'][0]), ['P@ss-1'])               # nor its password
        mine = existing(note='x' * (api.MAX_NOTE - 2))
        result = plan(c.parse(build([row('P@ss-2', note='abc'), row('P@ss-3', username='other')])),
                      {mine['id']: mine})
        self.assertEqual((result['refused'], result['updates']), ([{'row': 2, 'reason': 'note_too_long'}], []))

    def test_history_and_account_limits(self):
        with patch.object(api, 'MAX_HISTORY', 2):
            result = plan(c.parse(build([row('P@ss-1'), row('P@ss-2'), row('P@ss-3'), row('P@ss-1')])))
            self.assertEqual(result['refused'], [{'row': 4, 'reason': 'history_full'}])
            mine = existing(values=('P@ss-1', 'P@ss-2'))
            result = plan(c.parse(build([row('P@ss-3', note='still refused'), row('P@ss-2', note='noted')])),
                          {mine['id']: mine})
            self.assertEqual(result['refused'], [{'row': 2, 'reason': 'history_full'}])
            self.assertEqual(result['updates'][0]['append_note'], 'noted')
        with patch.object(api, 'MAX_ACCOUNTS', 2):
            mine = existing()
            data = build([row('P@ss-1', username='a'), row('P@ss-2', username='b'), row('P@ss-3')])
            result = plan(c.parse(data), {mine['id']: mine})
            self.assertEqual(result['refused'], [{'row': 3, 'reason': 'too_many_accounts'}])
            self.assertEqual([a['username'] for a in result['creates']], ['a'])
            self.assertEqual(len(result['updates']), 1)

    def test_a_file_left_without_a_valid_row_is_refused_whole(self):
        with self.assertRaises(c.ImportRefused) as caught:
            plan(c.parse(build([row(url=''), row('p' * (api.MAX_PASSWORD + 1))])))
        self.assertEqual(caught.exception.code, 'no_valid_row')


class Counts(unittest.TestCase):
    def test_counts_have_exactly_the_contract_keys(self):
        result = plan(c.parse(EDGE.encode()))
        self.assertEqual(set(result), {'counts', 'refused', 'creates', 'updates'})
        self.assertEqual(tuple(result['counts']), c.COUNT_KEYS)
        self.assertEqual(set(result['counts']), {
            'records', 'rows_valid', 'rows_refused', 'accounts_new', 'accounts_updated', 'entries_new',
            'duplicates_skipped', 'notes_added', 'provisional_defaults', 'sites'})
        self.assertEqual(set(result['counts']['sites']), {'https', 'private_http', 'public_http', 'non_web',
                                                          'invalid'})

    def test_the_preview_counts_each_kind(self):
        mine = existing(values=('P@ss-1',))
        data = (b'name,url,username,password,note\r\n'
                b'Example,https://example.test/,user1,P@ss-1,\r\n'              # duplicate of an existing value
                b'Example,https://example.test/,user1,P@ss-2,new note\r\n'      # entry and note on the existing one
                b'Two,https://two.example.test/,user1,P@ss-3,\r\n'              # a new account
                b'Two,https://two.example.test/,user1,P@ss-4,\r\n'              # its second: provisional Default
                b'Two,https://two.example.test/,user1,P@ss-3,\r\n'              # a duplicate row
                b'Cam,http://camera.lan/,admin,P@ss-5,\r\n'
                b'Pub,http://example.org/,user1,P@ss-6,\r\n'
                b'App,android://AbCd@com.example.app/,user1,P@ss-7,\r\n'
                b'Bad,https://bad.example.test/,user1,"open\r\n'                 # bad quoting
                b'Short,https://short.example.test/,user1\r\n'                  # wrong field count
                b'Empty,,user1,P@ss-8,\r\n')                                   # no site
        result = plan(c.parse(data), {mine['id']: mine})
        self.assertEqual(result['counts'], {
            'records': 11, 'rows_valid': 8, 'rows_refused': 3, 'accounts_new': 4, 'accounts_updated': 1,
            'entries_new': 6, 'duplicates_skipped': 2, 'notes_added': 1, 'provisional_defaults': 1,
            'sites': {'https': 2, 'private_http': 1, 'public_http': 1, 'non_web': 1, 'invalid': 0}})
        self.assertEqual(result['refused'], [{'row': 10, 'reason': 'bad_quoting'},
                                             {'row': 11, 'reason': 'field_count'},
                                             {'row': 12, 'reason': 'no_site'}])

    def test_no_value_in_counts_refusals_or_exceptions(self):
        data = build([row(SENTINEL, note=SENTINEL), row(SENTINEL, url=''), row(SENTINEL, username='u' * 2000)])
        result = plan(c.parse(data))
        self.assertNotIn(SENTINEL, json.dumps([result['counts'], result['refused']]))
        try:
            plan(c.parse(build([row(SENTINEL, url='')])))
        except c.ImportRefused as e:
            self.assertNotIn(SENTINEL, str(e) + repr(e) + repr(e.args))
        else:
            self.fail('expected a refusal')


class Reimport(unittest.TestCase):
    ROWS = [row('P@ss-1', note='n1'), row('P@ss-2', note='n2'), row('P@ss-1', note='n1'),
            row('P@ss-3', url='http://camera.lan/', username='admin'), row('', url='https://sso.example.test/'),
            row(SPECIAL[0], url='android://AbCd@com.example.app/', username=''),
            row('P@ss-4', url='http://example.org/', note='public'),
            row('P@ss-5', username='existing-user', note='added'),
            row('P@ss-6', username='bare'), row('P@ss-7', username='bare')]

    def accounts(self):
        mine = existing(username='existing-user', values=('P@ss-0',), note='kept')
        bare = existing(path='/personal/example/bare/', username='bare', values=(),
                        account_id='aaaaaaaa-0000-4000-8000-000000000004')
        return {mine['id']: mine, bare['id']: bare}

    def test_a_second_plan_of_the_same_file_plans_zero_changes(self):
        for data in (build(self.ROWS), build(self.ROWS, header=False, newline='\n', bom=True),
                     build(self.ROWS, quoting=csv.QUOTE_ALL)):
            parsed = c.parse(data)
            first = plan(parsed, self.accounts())
            self.assertEqual((first['counts']['accounts_new'], first['counts']['accounts_updated']), (5, 2))
            after = apply(first, self.accounts())
            second = plan(parsed, after)
            self.assertEqual((second['creates'], second['updates'], second['refused']), ([], [], []))
            counts = second['counts']
            self.assertEqual((counts['accounts_new'], counts['accounts_updated'], counts['entries_new'],
                              counts['notes_added'], counts['provisional_defaults']), (0, 0, 0, 0, 0))
            self.assertEqual(counts['duplicates_skipped'], counts['rows_valid'])
            self.assertEqual(apply(second, after), after)

    def test_a_plan_is_deterministic(self):
        parsed = c.parse(build(self.ROWS))
        self.assertEqual(plan(parsed, self.accounts()), plan(parsed, self.accounts()))


if __name__ == '__main__':
    unittest.main()
