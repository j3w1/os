"""Pod 0.22's list read (`pod status --all --json`) and route read (`pod config --json`): the strict shared
parsers and the list lookup.

The JSON fixtures use invented identifiers and paths with the observed Pod row shapes.
Mocked: no Pod, Orca or host read.
"""
import copy
import dataclasses
import json
import pathlib
import unittest
from unittest import mock

import support  # noqa: F401
import ce_pod_reads as r

FIXTURES = pathlib.Path(__file__).resolve().parent / 'fixtures/pod-022'


def capture(name):
    return (FIXTURES / name).read_bytes()


def listing(name='status-all.json'):
    return json.loads(capture(name))


def encoded(value):
    return json.dumps(value, indent=2).encode()


class ObjectiveDecisionStatusTests(unittest.TestCase):
    # The JSON rows match Pod 0.23.66's _decision_status projection.
    window = {'id': 'night-1', 'started_at': '2026-12-14T20:00:00+08:00',
              'start_words': 'Away until morning.'}
    delegated = {'by': 'delegated', 'kind': 'one-more-round', 'window': window, 'superseded': True}
    person = {'by': 'person', 'text': 'Continue', 'words': 'One more round.'}

    def setUp(self):
        self.row = r.Row(objective='issue-42', repository='owner--repo', branch='orca/issue-42', run='run_test')
        self.detail = {'objective': self.row.objective, 'branch': self.row.branch, 'run': self.row.run,
                       'state': 'open', 'assignment_records': []}

    def test_existing_assignment_reader_ignores_valid_optional_decisions(self):
        expected = r.assignment_roles_result(self.row, self.detail)
        self.assertTrue(expected.ok)
        for fields in ({}, {'pending_decisions': [], 'decisions': []},
                       {'pending_decisions': [{'kind': 'review_cap'}]},
                       {'pending_decisions': [{'kind': 'review_cap', 'recommendation': 'Split\nthe work.'}],
                        'decisions': [self.delegated, self.person]},
                       {'decisions': [dict(self.delegated, kind='split', superseded=False),
                                      dict(self.delegated, kind='park', superseded=False)]}):
            with self.subTest(fields=fields):
                self.assertEqual(r.assignment_roles_result(self.row, dict(self.detail, **fields)), expected)

    def test_status_accepts_scope_and_historical_park_in_one_window(self):
        # Pod 0.23.70 projects several cards per window and keeps historical park rows.
        fields = {'decisions': [
            dict(self.delegated, kind='park'),
            dict(self.delegated, kind='scope', superseded=False),
            dict(self.delegated, kind='split', superseded=False),
        ]}
        result = r.assignment_roles_result(self.row, dict(self.detail, **fields))
        self.assertTrue(result.ok)

    def test_existing_assignment_reader_rejects_malformed_decisions(self):
        malformed = (
            {'pending_decisions': None},
            {'pending_decisions': ['review_cap']},
            {'pending_decisions': [{'kind': 'other'}]},
            {'pending_decisions': [{'kind': 'review_cap', 'recommendation': None}]},
            {'pending_decisions': [{'kind': 'review_cap', 'recommendation': '   '}]},
            {'pending_decisions': [{'kind': 'review_cap', 'recommendation': 'x' * 601}]},
            {'pending_decisions': [{'kind': 'review_cap'}, {'kind': 'review_cap'}]},
            {'pending_decisions': [{'kind': 'review_cap', 'extra': True}]},
            {'decisions': {}},
            {'decisions': [None]},
            {'decisions': [{'by': 'agent', 'text': 'Park', 'words': 'Park.'}]},
            {'decisions': [dict(self.person, words=False)]},
            {'decisions': [dict(self.person, words='   ')]},
            {'decisions': [dict(self.person, text='测' * 601)]},
            {'decisions': [dict(self.person, words='测' * 1001)]},
            {'decisions': [{'by': 'person', 'text': 'Park'}]},
            {'decisions': [dict(self.delegated, kind=[])]},
            {'decisions': [dict(self.delegated, superseded=1)]},
            {'decisions': [dict(self.delegated, window=dict(self.window, extra='value'))]},
            {'decisions': [dict(self.delegated, window={'id': 'night-1'})]},
            {'decisions': [dict(self.delegated, window=dict(self.window, started_at=42))]},
            {'decisions': [dict(self.delegated, window=dict(self.window, started_at='2026-12-14T20:00:00'))]},
            {'decisions': [dict(self.delegated, window=dict(self.window, id='n' * 201))]},
            {'decisions': [dict(self.delegated, window=dict(
                self.window, started_at='2026-12-14T20:00:00.' + '1' * 40 + '+08:00'))]},
            {'decisions': [dict(self.delegated, window=dict(self.window, start_words='测' * 1001))]},
        )
        for fields in malformed:
            with self.subTest(fields=fields):
                self.assertFalse(r.assignment_roles_result(self.row, dict(self.detail, **fields)).ok)

    def test_status_accepts_maximum_length_projected_decision_fields(self):
        # After verification Pod may truncate a window's nonblank words to a whitespace-only prefix.
        window = dict(self.window, id='n' * 200, start_words=' ' * 1000,
                      started_at='2026-12-14T20:00:00.' + '1' * 38 + '+08:00')
        detail = dict(self.detail, decisions=[
            dict(self.delegated, window=window),
            dict(self.person, text='测' * 600, words='测' * 1000),
        ])
        self.assertTrue(r.assignment_roles_result(self.row, detail).ok)

    def test_status_accepts_window_prefixes_truncated_from_legacy_records(self):
        window = dict(self.window, id='n' * 199 + ' ', started_at='2026-12-14T20:00:00.' + '0' * 44)
        detail = dict(self.detail, decisions=[dict(self.delegated, window=window)])
        self.assertTrue(r.assignment_roles_result(self.row, detail).ok)


def label(route):
    return route['agent'] + '/' + route['model'] + '/' + route['effort']


def pod_config(*routes, preferred=None, pinned=None):
    """`pod config --json` as Pod 0.22.0 printed it live (config.json), enabling exactly these routes
    ({'agent', 'model', 'effort'} each) with this Preferred route and Pin. Other test modules use it as their fixture."""
    return dict(json.loads(capture('config.json')), enabled=[label(route) for route in routes],
                preferred=preferred, pinned=pinned)


def enabling(value, *routes):
    """The same route read with these routes enabled as well (Pod lists each enabled route once)."""
    enabled = list(value['enabled'])
    enabled += [name for name in dict.fromkeys(label(route) for route in routes) if name not in enabled]
    return dict(value, enabled=enabled)


class ListReadTests(unittest.TestCase):
    def code(self, rc, out):
        with self.assertRaises(r.Problem) as caught:
            r.objectives(rc, out)
        self.assertIn(caught.exception.code, str(caught.exception))
        return caught.exception.code

    def test_live_capture_parses_every_open_objective_with_its_typed_fields(self):
        rows = r.objectives(0, capture('status-all.json'))
        self.assertEqual(len(rows), 8)
        pr157 = next(row for row in rows if row.objective == 'issue-154')
        self.assertEqual((pr157.repository, pr157.pr, pr157.target, pr157.run, pr157.branch, pr157.problem),
                         ('j3w1/demo.example.com', 157, 'main', 'run_834cc3a9dd55', 'orca/example-154', None))
        unbound = next(row for row in rows if row.objective == 'issue-396')
        self.assertEqual((unbound.run, unbound.pr, unbound.target), (None, None, 'integration'))
        waiting = next(row for row in rows if row.objective == 'issue-260')
        self.assertEqual(waiting.unaccepted, (('a1', 'task_e7f66a473f0e', 'ctx_8c89f02d7aaf'),))

    def test_pod_02327_inventory_accepts_only_the_named_additive_fields(self):
        value = listing()
        expected = r.objectives(0, encoded(value))
        row = value['objectives'][0]
        row.update(assignment_records=[{'assignment': 'a1', 'events': []}], events=[])
        self.assertEqual(r.objectives(0, encoded(value)), expected)

        row['unknown'] = True
        self.assertEqual(self.code(0, encoded(value)), 'pod_row_malformed')
        del row['unknown']
        del row['events']
        self.assertEqual(self.code(0, encoded(value)), 'pod_row_malformed')

    def test_pod_emitted_problem_row_is_kept_with_its_log_directory_key(self):
        rows = r.objectives(0, capture('status-all-problem.json'))
        broken = [row for row in rows if row.problem]
        self.assertEqual(broken, [r.Row(objective='broken-log', repository='j3w1--demo.example.com', problem='log_damaged')])
        self.assertEqual(r.key('j3w1/demo.example.com'), 'j3w1--demo.example.com')
        self.assertEqual(r.key('j3w1/Os'), 'j3w1--os')

    def test_exit_codes_and_envelopes_map_to_named_codes(self):
        self.assertEqual(self.code(None, b''), 'pod_unavailable')
        self.assertEqual(self.code(2, capture('status-refused.json')), 'pod_refused:objective_unknown')
        self.assertEqual(self.code(127, b'{"status":"unavailable","blocker":"pod_executable_missing"}\n'),
                         'pod_executable_missing')
        self.assertEqual(self.code(126, b''), 'pod_launcher_blocked')
        self.assertEqual(self.code(1, capture('status-all.json')), 'pod_unavailable')
        self.assertEqual(self.code(2, b'not json'), 'pod_unavailable')
        self.assertEqual(self.code(0, b'not json'), 'pod_report_unreadable')
        self.assertEqual(self.code(0, b'[]'), 'pod_report_unreadable')
        self.assertEqual(self.code(0, b' ' * (r.LIMIT + 1)), 'pod_report_unreadable')
        self.assertEqual(self.code(0, capture('status-refused.json')), 'pod_schema_mismatch')

    def test_schema_must_be_exact(self):
        for change in ({'schema': 'pod-objectives/v2'}, {'schema': None}, {'extra': True}):
            value = dict(listing(), **change)
            with self.subTest(change=change):
                self.assertEqual(self.code(0, encoded(value)), 'pod_schema_mismatch')
        value = listing()
        value['objectives'] = {'issue-154': value['objectives'][-1]}
        self.assertEqual(self.code(0, encoded(value)), 'pod_report_unreadable')

    def test_coordinator_refusals_from_pod_0_23_39_are_accepted(self):
        value = dict(listing(), coordinator_refusals=[])
        self.assertEqual(len(r.objectives(0, encoded(value))), len(listing()['objectives']))
        refusal = {'objective': 'issue-154', 'run': 'run_de9006a35bd0', 'terminal': 'term_x', 'fact': 3,
                   'why': 'refused', 'at': 1764900000}
        value = dict(listing(), coordinator_refusals=[refusal])
        self.assertEqual(len(r.objectives(0, encoded(value))), len(listing()['objectives']))
        for bad in ({}, 'none', [1], [None]):
            with self.subTest(bad=bad):
                self.assertEqual(self.code(0, encoded(dict(listing(), coordinator_refusals=bad))), 'pod_report_unreadable')

    def test_waits_from_pod_0_23_45_are_accepted_independently_of_coordinator_refusals(self):
        base = listing()
        expected = r.objectives(0, encoded(base))
        refusal = {'objective': 'issue-154', 'run': 'run_de9006a35bd0', 'terminal': 'term_x', 'fact': 3,
                   'why': 'refused', 'at': 1764900000}
        valid_waits = [
            {'objective': 'issue-154', 'type': 'release', 'value': '5.0.232', 'at': 1764900000},
            {'objective': 'issue-154', 'type': 'owner', 'value': 'card-42', 'at': 1764900001.5},
            {'objective': 'issue-260', 'type': 'designer', 'value': 'x', 'at': 1},
            {'objective': 'issue-396', 'type': 'issue', 'value': 'j3w1/pod#419', 'at': 10**11 - 1},
            {'objective': 'issue-183', 'type': 'parked', 'value': 'v' * 120, 'at': 1764900005},
        ]
        # Absent waits (old payloads, with and without coordinator_refusals) and present waits
        # (empty or populated, with and without coordinator_refusals) all keep the exact Row list.
        for extras in (
            {},
            {'coordinator_refusals': []},
            {'coordinator_refusals': [refusal]},
            {'waits': []},
            {'waits': valid_waits},
            {'coordinator_refusals': [], 'waits': []},
            {'coordinator_refusals': [refusal], 'waits': valid_waits},
        ):
            with self.subTest(extras=sorted(extras)):
                self.assertEqual(r.objectives(0, encoded(dict(base, **extras))), expected)

        for wait_type in ('release', 'owner', 'designer', 'issue', 'parked'):
            with self.subTest(wait_type=wait_type):
                doc = dict(base, waits=[{'objective': 'issue-154', 'type': wait_type, 'value': 'ref-1', 'at': 1764900000}])
                self.assertEqual(r.objectives(0, encoded(doc)), expected)

        self.assertEqual(r.objectives(0, encoded({'schema': r.SCHEMA, 'objectives': [], 'waits': []})), [])
        problem_doc = listing('status-all-problem.json')
        problem_expected = r.objectives(0, encoded(problem_doc))
        problem_with_wait = dict(problem_doc, waits=[{'objective': 'issue-154', 'type': 'release', 'value': '5.0.232', 'at': 1764900000}])
        self.assertEqual(r.objectives(0, encoded(problem_with_wait)), problem_expected)

    def test_malformed_waits_fail_closed_without_echoing_contents(self):
        base = listing()
        sentinel = 'WAIT_SECRET_SENTINEL_876'
        valid = {'objective': 'issue-154', 'type': 'owner', 'value': sentinel, 'at': 1764900000}

        def assert_problem(raw, expected_code, *, forbidden=(sentinel,)):
            with self.assertRaises(r.Problem) as caught:
                r.objectives(0, raw)
            self.assertEqual(caught.exception.code, expected_code)
            text = str(caught.exception)
            self.assertIn(expected_code, text)
            for token in forbidden:
                self.assertNotIn(token, text)

        for bad_list in (None, {}, sentinel, 1, True, [valid] * (r.ROWS + 1)):
            with self.subTest(bad_list=type(bad_list).__name__):
                assert_problem(encoded(dict(base, waits=bad_list)), 'pod_report_unreadable')

        assert_problem(encoded(dict(base, waits=[valid], extra=sentinel)), 'pod_schema_mismatch')

        raw_with_wait = encoded(dict(base, waits=[valid]))
        assert_problem(raw_with_wait.replace(b'"waits": [', b'"waits": [], "waits": [', 1), 'pod_report_unreadable')
        assert_problem(
            raw_with_wait.replace(b'"type": "owner"', b'"type": "release", "type": "owner"', 1),
            'pod_report_unreadable',
        )

        bad_entries = [
            ('non_object_none', None),
            ('non_object_str', sentinel),
            ('non_object_int', 1),
            ('non_object_list', [sentinel]),
            ('missing_objective', {k: v for k, v in valid.items() if k != 'objective'}),
            ('missing_type', {k: v for k, v in valid.items() if k != 'type'}),
            ('missing_value', {k: v for k, v in valid.items() if k != 'value'}),
            ('missing_at', {k: v for k, v in valid.items() if k != 'at'}),
            ('unlisted_objective', dict(valid, objective='issue-999')),
            ('invalid_objective_case', dict(valid, objective='Issue-154')),
            ('invalid_objective_empty', dict(valid, objective='')),
            ('invalid_objective_sentinel', dict(valid, objective=sentinel)),
            ('objective_none', dict(valid, objective=None)),
            ('objective_int', dict(valid, objective=154)),
            ('objective_list', dict(valid, objective=['issue-154'])),
            ('objective_dict', dict(valid, objective={'id': 'issue-154'})),
            ('unknown_type', dict(valid, type='unknown')),
            ('type_sentinel', dict(valid, type=sentinel)),
            ('type_case', dict(valid, type='Release')),
            ('type_upper', dict(valid, type='OWNER')),
            ('type_empty', dict(valid, type='')),
            ('type_trailing_space', dict(valid, type='owner ')),
            ('type_none', dict(valid, type=None)),
            ('type_int', dict(valid, type=1)),
            ('type_bool', dict(valid, type=True)),
            ('type_list', dict(valid, type=['owner'])),
            ('type_dict', dict(valid, type={})),
            ('value_empty', dict(valid, value='')),
            ('value_overlong', dict(valid, value=sentinel + 'x' * (121 - len(sentinel)))),
            ('value_space', dict(valid, value=sentinel + ' more')),
            ('value_leading_space', dict(valid, value=' ' + sentinel)),
            ('value_trailing_space', dict(valid, value=sentinel + ' ')),
            ('value_only_space', dict(valid, value=' ')),
            ('value_tab', dict(valid, value=sentinel + '\tx')),
            ('value_newline', dict(valid, value=sentinel + '\nx')),
            ('value_cr', dict(valid, value=sentinel + '\rx')),
            ('value_nbsp', dict(valid, value=sentinel + '\u00a0x')),
            ('value_line_sep', dict(valid, value=sentinel + '\u2028x')),
            ('value_ideographic_space', dict(valid, value=sentinel + '\u3000x')),
            ('value_nul', dict(valid, value=sentinel + '\x00x')),
            ('value_c0_control', dict(valid, value=sentinel + '\x1fx')),
            ('value_del', dict(valid, value=sentinel + '\x7fx')),
            ('value_c1_nel', dict(valid, value=sentinel + '\x85x')),
            ('value_c1_control', dict(valid, value=sentinel + '\x9fx')),
            ('value_zwsp', dict(valid, value=sentinel + '\u200bx')),
            ('value_bom', dict(valid, value=sentinel + '\ufeffx')),
            ('value_none', dict(valid, value=None)),
            ('value_int', dict(valid, value=123)),
            ('value_bool', dict(valid, value=True)),
            ('value_list', dict(valid, value=[sentinel])),
            ('at_bool_true', dict(valid, at=True)),
            ('at_bool_false', dict(valid, at=False)),
            ('at_zero', dict(valid, at=0)),
            ('at_zero_float', dict(valid, at=0.0)),
            ('at_negative', dict(valid, at=-1)),
            ('at_upper_bound', dict(valid, at=10**11)),
            ('at_above_bound', dict(valid, at=10**11 + 1)),
            ('at_inf', dict(valid, at=float('inf'))),
            ('at_neg_inf', dict(valid, at=float('-inf'))),
            ('at_nan', dict(valid, at=float('nan'))),
            ('at_none', dict(valid, at=None)),
            ('at_str', dict(valid, at='1764900000')),
            ('at_list', dict(valid, at=[1764900000])),
            ('at_dict', dict(valid, at={})),
        ]
        for label_name, entry in bad_entries:
            with self.subTest(case=label_name):
                assert_problem(encoded(dict(base, waits=[entry])), 'pod_wait_malformed')

        problem_doc = listing('status-all-problem.json')
        problem_wait = {'objective': 'broken-log', 'type': 'owner', 'value': sentinel, 'at': 1764900000}
        assert_problem(
            encoded(dict(problem_doc, waits=[problem_wait])),
            'pod_wait_malformed',
            forbidden=(sentinel, 'broken-log'),
        )

        # Lone UTF-16 surrogate (Unicode category Cs) must fail closed.
        surrogate_raw = encoded(dict(base, waits=[valid])).replace(
            sentinel.encode(), b'a\\ud800b', 1,
        )
        assert_problem(surrogate_raw, 'pod_wait_malformed')

    def test_an_unknown_extra_field_on_a_wait_is_ignored_and_the_wait_still_counts(self):
        base, extra = listing(), 'EXTRA_SENTINEL_1304'
        valid = {'objective': 'issue-154', 'type': 'owner', 'value': 'oq-1', 'at': 1764900000}
        shape = lambda rows: [(row, row.waits) for row in rows]
        plain = r.objectives(0, encoded(dict(base, waits=[valid])))
        self.assertEqual([row.objective for row in plain if row.waits], ['issue-154'])
        for entry in (dict(valid, extra=extra), {**valid, extra: 'x'}):
            rows = r.objectives(0, encoded(dict(base, waits=[entry])))
            self.assertEqual(shape(rows), shape(plain))
            self.assertNotIn(extra, repr(shape(rows)))

    @staticmethod
    def shared_name_listing(*broken):
        """The shape of `pod status --all --json` on Dec 24, 07:16: two repositories have one name open, and a wait names
        its objective only. That one wait had held 33 of 38 coordinators as `unknown_waits`."""
        def row(name, repository, number):
            return dict(objective=name, repository=repository, worktree='/w/' + repository.partition('/')[2] + '/' + name,
                        branch=None, run=f'run_{number:012d}', pr=None, target='main', opened='2026-12-20T00:00:00Z',
                        unaccepted=[], assignment_records=[], events=[])

        wait = lambda name, kind, value: dict(objective=name, type=kind, value=value, at=1764900000)
        return dict(schema=r.SCHEMA, coordinator_refusals=[], objectives=[
            row('issue-6', 'j3w1/os', 6), row('issue-7', 'j3w1/pod', 7), row('issue-7', 'j3w1/theme', 8),
            row('issue-8', 'j3w1/os', 9), *broken],
            waits=[wait('issue-7', 'parked', 'later'), wait('issue-8', 'issue', '#9')])

    @staticmethod
    def waits_of(value):
        return [None if row.waits is None else [(wait.type, wait.value) for wait in row.waits]
                for row in r.objectives(0, encoded(value))]

    def test_a_wait_in_doubt_leaves_every_other_objective_its_own_waits(self):
        expected = [[], None, None, [('issue', '#9')]]
        self.assertEqual(self.waits_of(self.shared_name_listing()), expected)
        unreadable = {'objective': 'issue-5', 'repository': 'j3w1--theme', 'problem': 'log_unreadable'}
        self.assertEqual(self.waits_of(self.shared_name_listing(unreadable)), [*expected, None])

    def test_a_wait_that_names_its_repository_belongs_to_that_objective_alone(self):
        """pod#499, Pod 0.23.86, which names it on coordinator refusals as well."""
        whole = self.shared_name_listing()
        whole['coordinator_refusals'] = [dict(objective='issue-7', repository='j3w1/pod', run=None, at=1764900000)]
        for wait, repository in zip(whole['waits'], ('j3w1/theme', 'j3w1/os')):
            wait['repository'] = repository
        parked, issue = [('parked', 'later')], [('issue', '#9')]
        self.assertEqual(self.waits_of(whole), [[], [], parked, issue])
        whole['waits'].append(dict(whole['waits'][0], repository='j3w1/pod'))
        self.assertEqual(self.waits_of(whole), [[], parked, parked, issue])
        for repository in ('j3w1/os', 'j3w1/unlisted', 'theme', '', None, 7):
            with self.subTest(repository=repository), self.assertRaises(r.Problem) as caught:
                self.waits_of(dict(whole, waits=[dict(whole['waits'][0], repository=repository)]))
            self.assertEqual(caught.exception.code, 'pod_wait_malformed')

    def test_a_wait_of_a_folder_job_belongs_to_that_job(self):
        """Dec 24, 09:27: Pod 0.23.87 named a folder job's wait by its folder key, and the whole list was unreadable."""
        folder = 'folder-0a1b2c3d-0a1b-4c2d-8e3f-0a1b2c3d4e5f'
        whole = self.shared_name_listing()
        whole['waits'] = [dict(whole['waits'][0], repository='j3w1/theme'),
                          dict(whole['waits'][1], objective='issue-7', repository=folder)]
        whole['objectives'][1]['repository'] = folder           # the same name in a folder job and in a repository
        self.assertEqual(self.waits_of(whole), [[], [('issue', '#9')], [('parked', 'later')], []])
        for repository in ('folder-9' + folder[8:], folder + '/x/y', folder.upper(), ' ' + folder, 'folder ' + folder):
            with self.subTest(repository=repository), self.assertRaises(r.Problem) as caught:
                self.waits_of(dict(whole, waits=[dict(whole['waits'][1], repository=repository)]))
            self.assertEqual(caught.exception.code, 'pod_wait_malformed')

    def test_waits_attach_exact_values_and_fail_closed_on_partial_or_duplicate_ids(self):
        base = listing()
        # Valid omitted and valid empty waits attach empty tuples on every readable row.
        for doc in (base, dict(base, waits=[])):
            rows = r.objectives(0, encoded(doc))
            self.assertTrue(rows)
            self.assertTrue(all(row.waits == () for row in rows))

        # Exact five wait types + private-use U+E000 + literal HTML text attach verbatim to owning Row.
        raw_waits = [
            {'objective': 'issue-154', 'type': 'release', 'value': '5.0.234', 'at': 1764900000},
            {'objective': 'issue-154', 'type': 'owner', 'value': '<b>oq-1</b>', 'at': 1764900010},
            {'objective': 'issue-260', 'type': 'designer', 'value': 'v\ue000r1', 'at': 1764900020},
            {'objective': 'issue-396', 'type': 'issue', 'value': 'j3w1/pod#419', 'at': 1764900030},
            {'objective': 'issue-183', 'type': 'parked', 'value': 'card-99', 'at': 1764900040},
        ]
        rows = r.objectives(0, encoded(dict(base, waits=raw_waits)))
        self.assertEqual(rows, r.objectives(0, encoded(base)))
        by_obj = {row.objective: row for row in rows}
        self.assertEqual(by_obj['issue-154'].waits, (
            r.Wait('issue-154', 'release', '5.0.234', 1764900000),
            r.Wait('issue-154', 'owner', '<b>oq-1</b>', 1764900010),
        ))
        self.assertEqual(by_obj['issue-260'].waits, (r.Wait('issue-260', 'designer', 'v\ue000r1', 1764900020),))
        self.assertEqual(by_obj['issue-396'].waits, (r.Wait('issue-396', 'issue', 'j3w1/pod#419', 1764900030),))
        self.assertEqual(by_obj['issue-183'].waits, (r.Wait('issue-183', 'parked', 'card-99', 1764900040),))
        other_obj = next(obj for obj in by_obj if obj not in {'issue-154', 'issue-260', 'issue-396', 'issue-183'})
        self.assertEqual(by_obj[other_obj].waits, ())

        # Partial snapshot (problem row present): inventory stays readable, waits fail closed (None).
        problem_doc = listing('status-all-problem.json')
        problem_rows = r.objectives(0, encoded(dict(
            problem_doc,
            waits=[{'objective': 'issue-154', 'type': 'release', 'value': '5.0.234', 'at': 1764900000}],
        )))
        self.assertEqual(problem_rows, r.objectives(0, encoded(problem_doc)))
        self.assertEqual({row.objective: row.waits is None for row in problem_rows},
                         {row.objective: row.problem is not None for row in problem_rows})

        # Duplicate objective ID across two repos: ambiguous wait fails waits closed while keeping inventory readable.
        dup_doc = copy.deepcopy(base)
        first = copy.deepcopy(dup_doc['objectives'][0])
        second = dict(first, repository='j3w1/other-repo', worktree='/home/j3w1/worktrees/other-repo/dup', run=None)
        dup_doc['objectives'].append(second)
        ambiguous_rows = r.objectives(0, encoded(dict(
            dup_doc,
            waits=[{'objective': first['objective'], 'type': 'release', 'value': '5.0.234', 'at': 1764900000}],
        )))
        self.assertEqual(len(ambiguous_rows), len(dup_doc['objectives']))
        self.assertEqual([row.waits is None for row in ambiguous_rows],
                         [row.objective == first['objective'] for row in ambiguous_rows])

        # Duplicate objective IDs elsewhere do not invalidate an unambiguous wait on a distinct objective.
        unambiguous_obj = next(row['objective'] for row in dup_doc['objectives'] if row['objective'] != first['objective'])
        unambiguous_rows = r.objectives(0, encoded(dict(
            dup_doc,
            waits=[{'objective': unambiguous_obj, 'type': 'issue', 'value': 'j3w1/pod#419', 'at': 1764900000}],
        )))
        matched = [row for row in unambiguous_rows if row.objective == unambiguous_obj]
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0].waits, (r.Wait(unambiguous_obj, 'issue', 'j3w1/pod#419', 1764900000),))

        # Duplicate (type, value) on a single objective fails waits closed while keeping inventory readable.
        dup_wait = {'objective': 'issue-154', 'type': 'owner', 'value': 'oq-1', 'at': 1764900000}
        dup_wait_rows = r.objectives(0, encoded(dict(base, waits=[dup_wait, dict(dup_wait, at=1764900005)])))
        self.assertEqual(dup_wait_rows, r.objectives(0, encoded(base)))
        self.assertEqual([row.waits is None for row in dup_wait_rows], [row.objective == 'issue-154' for row in dup_wait_rows])

    def test_a_row_must_be_complete_and_typed_or_exactly_a_problem_row(self):
        base = listing()
        full = base['objectives'][-1]
        broken = listing('status-all-problem.json')['objectives'][1]
        changes = [dict(full, pr='157'), dict(full, pr=0), dict(full, pr=True), dict(full, run='ctx_1'),
                   dict(full, worktree='relative/path'), dict(full, worktree=None), dict(full, target=None),
                   dict(full, objective='Issue-154'), dict(full, repository='j3w1/the selfish'),
                   dict(full, branch=''), dict(full, unaccepted=None), dict(full, unaccepted=[{'assignment': 'a1'}]),
                   dict(full, extra=1), {k: v for k, v in full.items() if k != 'opened'},
                   dict(broken, worktree='/x'), dict(broken, problem='Not A Code'), dict(broken, repository='j3w1/x'),
                   'issue-154']
        for row in changes:
            value = copy.deepcopy(base)
            value['objectives'][-1] = row
            with self.subTest(row=row):
                self.assertEqual(self.code(0, encoded(value)), 'pod_row_malformed')

    def test_duplicate_keys_at_any_depth_never_become_one_reading(self):
        # A1 review a2.2: JSON's last key would win silently; a conflicting schema or binding is unreadable instead.
        raw = capture('status-all.json')
        self.assertEqual(self.code(0, raw.replace(b'"schema": "pod-objectives/v1"',
                                                  b'"schema": "wrong", "schema": "pod-objectives/v1"', 1)),
                         'pod_report_unreadable')
        self.assertEqual(self.code(0, raw.replace(b'"objectives": [', b'"objectives": [], "objectives": [', 1)),
                         'pod_report_unreadable')
        self.assertIn(b'"pr": 157', raw)
        self.assertEqual(self.code(0, raw.replace(b'"pr": 157', b'"pr": 158, "pr": 157', 1)), 'pod_report_unreadable')
        self.assertEqual(self.code(0, raw.replace(b'"unaccepted": [\n        {', b'"unaccepted": [\n        {"task": null, ', 1)),
                         'pod_report_unreadable')
        with self.assertRaises(ValueError):
            r.loads(b'{"a": {"b": 1, "b": 2}}')
        self.assertEqual(r.loads(b'{"a": {"b": 1}}'), {'a': {'b': 1}})

    def test_a_duplicated_objective_in_one_repository_refuses_the_whole_list(self):
        value = listing()
        value['objectives'].append(copy.deepcopy(value['objectives'][-1]))
        self.assertEqual(self.code(0, encoded(value)), 'pod_row_malformed')
        keyed = listing()
        keyed['objectives'].append(dict(keyed['objectives'][-1], repository='j3w1--demo.example.com'))
        self.assertEqual(self.code(0, encoded(keyed)), 'pod_row_malformed')
        other = listing()
        other['objectives'].append(dict(other['objectives'][-1], repository='j3w1/another'))
        self.assertEqual(len(r.objectives(0, encoded(other))), 9)

    def test_live_scoped_shape_preserves_existing_assignment_tuples(self):
        scoped = r.objectives(0, capture('status-all-browser-scope.json'))
        self.assertEqual(scoped[0].unaccepted, (
            ('a1', 'task_fixture', 'ctx_fixture'),
            ('a2', None, None),
        ))

    def test_batch_assignment_records_bind_to_the_exact_inventory_row(self):
        route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high', 'fallback_tag': None}
        title = 'Review the change ' * 6
        active = {'assignment': 'a1', 'role': 'review', 'profile': 'review-deep', 'title': title,
                  'void': False, 'requested_route': route, 'effective_route': route,
                  'events': [{'kind': 'dispatched', 'at': 1795784556, 'detail': title[:80]}]}
        waiting = dict(active, assignment='a2', follows='a1', effective_route=None, events=[])
        accepted = dict(active, assignment='a3', events=[
            *active['events'], {'kind': 'accepted', 'at': 1795784656, 'detail': 'read, succeeded'},
        ])
        void = dict(waiting, assignment='a4', void=True)
        doc = listing('status-all-browser-scope.json')
        base, = doc['objectives']

        def read_row(**changes):
            rows = r.objectives(0, encoded(dict(doc, objectives=[dict(base, **changes)])))
            return r.match(rows, repository=base['repository'], objective=base['objective'])

        merged = [{'kind': 'merged', 'at': 1795784666, 'detail': 'fixture merge'}]
        row = read_row(assignment_records=[active, waiting, accepted, void], events=merged)
        result = r.batch_assignment_roles_result(row, row.repository)
        self.assertTrue(result.ok)
        self.assertEqual(set(result.roles), {'a1'})
        self.assertEqual(result.roles['a1']['title'], title[:80])
        self.assertEqual(result.roles['a1']['role'], 'reviewer')
        self.assertEqual(result.roles['a1']['dispatched_at'], 1795784556)
        self.assertEqual((result.roles['a1']['task'], result.roles['a1']['dispatch']), row.unaccepted[0][1:])
        self.assertEqual({aid: ev.reason for aid, ev in result.evidence.items()},
                         {'a1': 'ok', 'a2': 'start_unknown', 'a3': 'accepted', 'a4': 'void'})
        self.assertEqual(row, read_row(), 'Inventory identity and non-Workboard lookups use the base fields')
        self.assertFalse(r.batch_assignment_roles_result(read_row(), row.repository).ok)
        self.assertFalse(r.batch_assignment_roles_result(row, 'j3w1/other').ok)
        for changes in ({'run': None}, {'branch': None}):
            self.assertFalse(r.batch_assignment_roles_result(dataclasses.replace(row, **changes), row.repository).ok)

        for records in ([], [active, active], [None, active], [dict(active, void=True)],
                        [dict(accepted, assignment='a1')], [dict(active, task='task_else')],
                        [dict(active, dispatch=None)], [dict(active, events=[])],
                        [dict(active, role=['review'])], [dict(active, title='Review\nBuild')]):
            with self.subTest(records=records):
                bad = read_row(assignment_records=records, events=[])
                result = r.batch_assignment_roles_result(bad, row.repository)
                self.assertFalse(result.ok)
                self.assertFalse(result.roles)
        second = dict(base['unaccepted'][1], task='task_second', dispatch='ctx_second')
        partial = read_row(unaccepted=[base['unaccepted'][0], second], assignment_records=[active], events=[])
        result = r.batch_assignment_roles_result(partial, row.repository)
        self.assertTrue(result.ok)
        self.assertEqual(set(result.roles), {'a1'})
        self.assertEqual(r.unavailable_assignments_from_reason(result.reason), {'a2'})
        self.assertEqual(result.evidence['a2'].state, 'unavailable')

        for at in (True, 0, 10**11, float('inf')):
            with self.subTest(at=at):
                invalid_time = dict(active, events=[dict(active['events'][0], at=at)])
                result = r.batch_assignment_roles_result(
                    read_row(assignment_records=[invalid_time, waiting], events=[]), row.repository,
                )
                self.assertTrue(result.roles['a1']['assignment_record_invalid'])
                self.assertNotIn('dispatched_at', result.roles['a1'])
                self.assertNotIn('effective_route', result.roles['a1'])

        empty = read_row(unaccepted=[], assignment_records=[accepted, void], events=[])
        result = r.batch_assignment_roles_result(empty, row.repository)
        self.assertTrue(result.ok)
        self.assertFalse(result.roles)

        for changes in ({'assignment_records': None, 'events': []},
                        {'assignment_records': [active], 'events': {}},
                        {'assignment_records': [active], 'events': [{'kind': 'dispatched'}]}):
            with self.subTest(changes=changes):
                bad = read_row(**changes)
                self.assertEqual(bad, row)
                self.assertFalse(r.batch_assignment_roles_result(bad, row.repository).ok)
        for changes in ({'assignment_records': []}, {'events': []},
                        {'assignment_records': [], 'events': [], 'assignments': []}):
            with self.subTest(changes=changes):
                malformed = dict(doc, objectives=[dict(base, **changes)])
                self.assertEqual(self.code(0, encoded(malformed)), 'pod_row_malformed')

    def test_legacy_and_scoped_assignments_can_share_a_listing(self):
        old_listing = listing()
        old_row = next(row for row in old_listing['objectives'] if row['objective'] == 'issue-260')
        old_pending = next(row for row in r.objectives(0, encoded(old_listing))
                           if row.objective == 'issue-260').unaccepted
        for scope in ('none', 'readonly', 'full'):
            with self.subTest(scope=scope):
                doc = listing('status-all-browser-scope.json')
                doc['objectives'][0]['unaccepted'][0]['browser_scope'] = scope
                doc['objectives'].append(old_row)
                rows = r.objectives(0, encoded(doc))
                self.assertEqual(rows[0].unaccepted[0], ('a1', 'task_fixture', 'ctx_fixture'))
                self.assertEqual(rows[1].unaccepted, old_pending)

    def test_unknown_scope_and_extra_assignment_fields_are_refused(self):
        for scope in (None, '', 'FULL', 'admin', True, []):
            with self.subTest(scope=scope):
                doc = listing('status-all-browser-scope.json')
                doc['objectives'][0]['unaccepted'][0]['browser_scope'] = scope
                self.assertEqual(self.code(0, encoded(doc)), 'pod_row_malformed')
        doc = listing('status-all-browser-scope.json')
        doc['objectives'][0]['unaccepted'][0]['extra'] = 'none'
        self.assertEqual(self.code(0, encoded(doc)), 'pod_row_malformed')

    def test_batch_objective_chronology_reads_verified_pod_edges_and_fails_closed(self):
        route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high', 'fallback_tag': None}
        active = {'assignment': 'a1', 'role': 'implement', 'profile': 'build-deep', 'title': 'RAW-TITLE-PRIVATE',
                  'void': False, 'requested_route': route, 'effective_route': route,
                  'events': [{'kind': 'dispatched', 'at': 1795784556, 'detail': 'RAW-DETAIL-PRIVATE'}]}
        waiting = {'assignment': 'a2', 'role': 'investigate', 'profile': 'scout', 'title': 'Not started',
                   'void': False, 'requested_route': route, 'effective_route': None, 'events': []}
        settled = {'assignment': 'a3', 'role': 'review', 'profile': 'review-deep', 'title': 'Review',
                   'void': False, 'requested_route': route, 'effective_route': route,
                   'events': [{'kind': 'dispatched', 'at': 1795784100, 'detail': 'Review'},
                              {'kind': 'accepted', 'at': 1795784400, 'detail': 'read, succeeded'},
                              {'kind': 'review_verdict', 'at': 1795784400, 'detail': 'pass'}]}
        settled_no_dispatch = {'assignment': 'a4', 'role': 'implement', 'profile': 'build-fast', 'title': 'Legacy',
                               'void': False, 'requested_route': route, 'effective_route': None,
                               'events': [{'kind': 'accepted', 'at': 1795784500, 'detail': 'integrated, succeeded'}]}
        void_after_dispatch = {'assignment': 'a5', 'role': 'investigate', 'profile': 'scout', 'title': 'Voided',
                               'void': True, 'requested_route': route, 'effective_route': None,
                               'events': [{'kind': 'dispatched', 'at': 1795784200, 'detail': 'Voided'}]}
        doc = listing('status-all-browser-scope.json')
        base, = doc['objectives']

        def read_row(**changes):
            rows = r.objectives(0, encoded(dict(doc, objectives=[dict(base, **changes)])))
            return r.match(rows, repository=base['repository'], objective=base['objective'])

        merged = [{'kind': 'merged', 'at': 1795784666, 'detail': 'RAW-MERGE-DETAIL'}]
        row = read_row(
            assignment_records=[active, waiting, settled, settled_no_dispatch, void_after_dispatch],
            events=merged,
        )
        self.assertEqual(row.events, tuple(merged))
        self.assertEqual(row, read_row(), 'events preserves Row equality with legacy inventory rows')
        self.assertIsNone(read_row().events)

        chron = r.batch_objective_chronology(row, row.repository)
        self.assertTrue(chron.ok)
        self.assertEqual(chron.merged_at, (1795784666,))
        self.assertEqual(chron.assignments, (
            r.AssignmentChronology(assignment='a1', role='implement', dispatched_at=1795784556, active=True),
            r.AssignmentChronology(assignment='a3', role='review', dispatched_at=1795784100, accepted_at=1795784400,
                                   decision='read', outcome='succeeded', active=False),
            r.AssignmentChronology(assignment='a4', role='implement', dispatched_at=None, accepted_at=1795784500,
                                   decision='integrated', outcome='succeeded', active=False),
        ))
        self.assertNotIn('RAW-TITLE-PRIVATE', repr(chron))
        self.assertNotIn('RAW-DETAIL-PRIVATE', repr(chron))
        self.assertNotIn('RAW-MERGE-DETAIL', repr(chron))

        # Legacy Pod 0.22 row without assignment_records/events -> unavailable
        legacy = r.batch_objective_chronology(read_row(), row.repository)
        self.assertFalse(legacy.ok)
        self.assertEqual(legacy.reason, 'pod_detail_unavailable')
        self.assertEqual((legacy.assignments, legacy.merged_at), ((), ()))

        # Scope / binding mismatches -> mismatch
        self.assertEqual(r.batch_objective_chronology(row, 'j3w1/other').reason, 'pod_detail_mismatch')
        for changes in ({'run': None}, {'branch': None}, {'problem': 'log_damaged'}):
            res = r.batch_objective_chronology(dataclasses.replace(row, **changes), row.repository)
            self.assertFalse(res.ok)
            self.assertEqual(res.reason, 'pod_detail_mismatch')

        # Malformed, duplicate, out-of-order, or contradictory records -> fail closed
        bad_cases = [
            ('duplicate_id', [active, active, waiting]),
            ('missing_unaccepted_record', [active]),
            ('void_in_unaccepted', [dict(active, void=True), waiting]),
            ('void_with_effective_route', [active, waiting, dict(void_after_dispatch, effective_route=route)]),
            ('void_with_accepted', [active, waiting, dict(void_after_dispatch, events=[
                {'kind': 'accepted', 'at': 1795784300, 'detail': 'discarded, failed'}])]),
            ('active_missing_dispatch', [dict(active, events=[]), waiting]),
            ('active_with_accepted', [dict(active, events=[
                *active['events'], {'kind': 'accepted', 'at': 1795784600, 'detail': 'read, succeeded'}]), waiting]),
            ('start_unknown_with_dispatch', [active, dict(waiting, events=[
                {'kind': 'dispatched', 'at': 1795784560, 'detail': 'contradiction'}])]),
            ('unsettled_missing_from_unaccepted', [active, waiting, dict(settled, events=[settled['events'][0]])]),
            ('dispatched_after_accepted', [active, waiting, dict(settled, events=[
                {'kind': 'dispatched', 'at': 1795784500, 'detail': 'late'},
                {'kind': 'accepted', 'at': 1795784400, 'detail': 'read, succeeded'}])]),
            ('duplicate_dispatched', [active, waiting, dict(settled, events=[
                {'kind': 'dispatched', 'at': 1795784100, 'detail': 'one'},
                {'kind': 'dispatched', 'at': 1795784150, 'detail': 'two'},
                {'kind': 'accepted', 'at': 1795784400, 'detail': 'read, succeeded'}])]),
            ('bad_accepted_detail', [active, waiting, dict(settled, events=[
                {'kind': 'accepted', 'at': 1795784400, 'detail': 'bogus'}])]),
            ('bad_event_kind', [active, waiting, dict(settled, events=[
                {'kind': 'started', 'at': 1795784100, 'detail': 'nonnative'},
                {'kind': 'accepted', 'at': 1795784400, 'detail': 'read, succeeded'}])]),
            ('bad_event_time', [dict(active, events=[{'kind': 'dispatched', 'at': True, 'detail': 'bool'}]), waiting]),
            ('task_mismatch', [dict(active, task='task_other'), waiting]),
            ('dispatch_mismatch', [dict(active, dispatch='ctx_other'), waiting]),
            ('bad_role', [dict(active, role='coordinator'), waiting]),
            ('bad_void_type', [dict(active, void='false'), waiting]),
            ('contradictory_accepted_flag', [active, waiting, dict(settled, accepted=False)]),
            ('bad_route', [dict(active, effective_route={'agent': 'codex'}), waiting]),
        ]
        for label_name, records in bad_cases:
            with self.subTest(case=label_name):
                bad = read_row(assignment_records=records, events=[])
                res = r.batch_objective_chronology(bad, row.repository)
                self.assertFalse(res.ok)
                self.assertEqual((res.assignments, res.merged_at), ((), ()))


    def test_batch_publishes_recorded_review_verdict_and_effective_route(self):
        base, = listing('status-all-browser-scope.json')['objectives']
        route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high',
                 'fallback_reason': 'Recorded fallback'}
        started, accepted = 1795784100, 1795784400
        events = [{'kind': 'dispatched', 'at': started, 'detail': 'Review'},
                  {'kind': 'accepted', 'at': accepted, 'detail': 'read, succeeded'}]
        record = {'assignment': 'a1', 'role': 'review', 'void': False,
                  'effective_route': route, 'requested_route': None, 'events': events}
        row = r._row(dict(base, unaccepted=[], assignment_records=[record], events=[]))
        done = r.batch_objective_chronology(row, row.repository)
        self.assertEqual(done.reviews['a1'], {'route': route})
        verdict = {'kind': 'review_verdict', 'at': accepted + 1, 'detail': 'fail'}
        done = r.batch_objective_chronology(
            dataclasses.replace(row, assignment_records=(dict(record, events=[*events, verdict]),)), row.repository)
        self.assertEqual(done.reviews['a1'], {'route': route, 'verdict': 'fail', 'verdict_at': accepted + 1})
        contradictory = dict(record, events=[*events, verdict, dict(verdict, detail='pass')])
        done = r.batch_objective_chronology(
            dataclasses.replace(row, assignment_records=(contradictory,)), row.repository)
        self.assertNotIn('verdict', done.reviews['a1'])

    def test_batch_accepts_native_review_fallback_reasons_longer_than_display_budget(self):
        base, = listing('status-all-browser-scope.json')['objectives']
        reason = 'Fallback after considering available review routes. ' * 5
        route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high', 'fallback_reason': reason}
        record = {'assignment': 'a1', 'role': 'review', 'void': False, 'effective_route': route,
                  'requested_route': route, 'events': [
                      {'kind': 'dispatched', 'at': 1795784100, 'detail': 'Review'},
                      {'kind': 'accepted', 'at': 1795784400, 'detail': 'read, succeeded'},
                      {'kind': 'review_verdict', 'at': 1795784400, 'detail': 'fail'},
                  ]}
        row = r._row(dict(base, unaccepted=[], assignment_records=[record], events=[]))
        result = r.batch_objective_chronology(row, row.repository)
        self.assertTrue(result.ok)
        self.assertEqual(result.reviews['a1']['route']['fallback_reason'], reason)


class MatchTests(unittest.TestCase):
    def setUp(self):
        self.rows = r.objectives(0, capture('status-all.json'))

    def test_objective_worktree_and_run_lookups_in_one_repository(self):
        row = r.match(self.rows, repository='j3w1/demo.example.com', objective='issue-154')
        self.assertEqual(row.pr, 157)
        self.assertIs(r.match(self.rows, repository='j3w1/os', worktree=row.worktree, objective='x'), None)
        self.assertEqual(r.match(self.rows, repository='j3w1/os', run='run_e6d55da6a6d3').objective, 'issue-217')
        self.assertIs(r.match(self.rows, repository='j3w1/os', objective='issue-154'), None)
        self.assertIs(r.match(self.rows, repository='j3w1/demo.example.com', objective='issue-999'), None)

    def test_a_problem_row_in_the_repository_holds_every_lookup_there_only(self):
        rows = r.objectives(0, capture('status-all-problem.json'))
        for objective in ('issue-154', 'broken-log', 'issue-999'):
            with self.subTest(objective=objective), self.assertRaises(r.Problem) as caught:
                r.match(rows, repository='j3w1/demo.example.com', objective=objective)
            self.assertEqual(caught.exception.code, 'pod_log_unreadable')
        self.assertEqual(r.match(rows, repository='j3w1/os', objective='issue-396').target, 'integration')

    def test_every_open_objective_of_one_repository_is_listed_and_a_problem_row_is_never_absence(self):
        rows = r.objectives(0, capture('status-all.json'))
        self.assertEqual([row.objective for row in r.listed(rows, 'j3w1/demo.example.com')], ['issue-154'])
        self.assertEqual(len(r.listed(rows, 'j3w1/os')), 7)
        self.assertEqual(r.listed(rows, 'j3w1/pod'), [], 'Pod lists open objectives only: none is open there')
        damaged = r.objectives(0, capture('status-all-problem.json'))
        self.assertEqual([row.objective for row in r.listed(damaged, 'j3w1/os')], ['issue-396'])
        with self.assertRaises(r.Problem) as caught:
            r.listed(damaged, 'j3w1/demo.example.com')
        self.assertEqual(caught.exception.code, 'pod_log_unreadable')
        for name in (None, '', 'demo.example.com', 'j3w1/a/b'):
            with self.subTest(name=name), self.assertRaises(r.Problem) as caught:
                r.listed(rows, name)
            self.assertEqual(caught.exception.code, 'pod_repository_mismatch')

    def test_run_or_worktree_listed_elsewhere_or_twice_never_reads_as_absent(self):
        worktree = '/home/j3w1/worktrees/demo.example.com/site-refresh-154'
        for given in ({'run': 'run_834cc3a9dd55'}, {'worktree': worktree}):
            with self.subTest(given=given), self.assertRaises(r.Problem) as caught:
                r.match(self.rows, repository='j3w1/os', **given)
            self.assertEqual(caught.exception.code, 'pod_repository_mismatch')
        value = listing()
        value['objectives'].append(dict(value['objectives'][-1], objective='issue-155'))
        rows = r.objectives(0, encoded(value))
        for given, code in (({'run': 'run_834cc3a9dd55'}, 'pod_run_ambiguous'),
                            ({'worktree': worktree}, 'pod_worktree_ambiguous')):
            with self.subTest(given=given), self.assertRaises(r.Problem) as caught:
                r.match(rows, repository='j3w1/demo.example.com', **given)
            self.assertEqual(caught.exception.code, code)
        with self.assertRaises(r.Problem) as caught:
            r.match(self.rows, repository='demo.example.com', objective='issue-154')
        self.assertEqual(caught.exception.code, 'pod_repository_mismatch')


class NativeListReadTests(unittest.TestCase):
    def test_native_runs_the_list_read_as_j3w1_in_the_bounded_confined_observer(self):
        import ce_admin_fam_pod as pod
        import ce_hermes_broker as hb
        seen = []

        def run(argv, props, env, **kwargs):
            seen.append((argv, props, kwargs))
            return answer
        answer = (0, capture('status-all-problem.json'), b'')
        native = pod.Native('fixture', run=run)
        rows = native.pod_objectives(timeout=12)
        self.assertEqual([row.objective for row in rows], ['issue-396', 'broken-log', 'issue-154'])
        argv, props, kwargs = seen[0]
        self.assertEqual(argv, hb.pod_command('status', '--all', '--json'))
        self.assertEqual(argv[-4:], [str(hb.HOME / '.local/bin/pod'), 'status', '--all', '--json'])
        self.assertEqual(props, hb.observe_props())
        self.assertEqual((kwargs['kind'], kwargs['timeout'], kwargs['bounded_read'], kwargs['cwd']),
                         ('observe', 12, True, str(hb.HOME / 'dev/fixture')))
        for answer, code in (((127, b'{"status":"unavailable","blocker":"pod_executable_missing"}\n', b''),
                              'pod_executable_missing'),
                             ((2, capture('status-refused.json'), b''), 'pod_refused:objective_unknown')):
            with self.subTest(code=code), self.assertRaises(r.Problem) as caught:
                native.pod_objectives()
            self.assertEqual(caught.exception.code, code)
        def lost(*_args, **_kwargs):
            raise TimeoutError('synthetic')
        with self.assertRaises(r.Problem) as caught:
            pod.Native('fixture', run=lost).pod_objectives()
        self.assertEqual(caught.exception.code, 'pod_unavailable')


class RouteReadTests(unittest.TestCase):
    """`pod config --json`: config.json is the live read-only answer; config-absent.json and config-invalid.json are
    the installed Pod 0.22.0's own answers over a scratch XDG_CONFIG_HOME (no file, and a Preferred route that is not
    enabled). Pod exits 0 for all three, so only the shape decides."""

    def test_live_capture_reads_the_enabled_routes_and_shows_preferred_and_pin(self):
        routes = r.routes(json.loads(capture('config.json')))
        self.assertEqual(len(routes.enabled), 15)
        self.assertEqual((routes.preferred, routes.pinned), (None, None))
        self.assertTrue(routes.has('claude', 'claude-opus-5-5', 'xhigh'))
        self.assertTrue(routes.has('codex', 'gpt-6.1-sol', 'xhigh'))
        for missing in (('claude', 'claude-sonnet-5-5', 'max'), ('claude', 'claude-opus-5-5', 'ultra'),
                        ('codex', 'claude-opus-5-5', 'xhigh'), ('claude', 'claude-opus-5-5', None), (None, None, None)):
            self.assertFalse(routes.has(*missing), missing)
        rows = routes.rows()
        self.assertEqual(len(rows), 15)
        self.assertEqual(rows[0], {'agent': 'claude', 'model': 'claude-haiku-5-5', 'effort': 'low'})
        self.assertEqual([label(row) for row in rows], sorted(routes.enabled))
        pinned = r.routes(pod_config(*rows[:2], preferred=label(rows[1]), pinned=label(rows[0])))
        self.assertEqual((pinned.preferred, pinned.pinned), (label(rows[1]), label(rows[0])))

    def test_an_absent_or_invalid_preference_file_is_no_route_read_although_pod_exits_0(self):
        for name in ('config-absent.json', 'config-invalid.json'):
            value = listing(name)
            self.assertNotEqual(value['status'], 'ok')
            self.assertIsNone(r.routes(value), name)
            self.assertIsNone(r.routes(dict(value, enabled=listing('config.json')['enabled'])), name)

    def test_every_malformed_read_is_none_and_nothing_is_substituted(self):
        live = listing('config.json')
        first = live['enabled'][0]
        cases = {'not an object': [live['enabled']], 'no status': {k: v for k, v in live.items() if k != 'status'},
                 'unknown status': dict(live, status='valid'),
                 'enabled not a list': dict(live, enabled=first), 'enabled an object': dict(live, enabled={first: 1}),
                 'enabled holds a non-string': dict(live, enabled=[first, None]),
                 'two-part label': dict(live, enabled=[first, 'codex/gpt-6.1-sol']),
                 'four-part label': dict(live, enabled=[first + '/extra']),
                 'upper-case agent': dict(live, enabled=['Claude/claude-opus-5-5/xhigh']),
                 'spaces': dict(live, enabled=['claude/claude opus/xhigh']),
                 'overlong model': dict(live, enabled=['codex/' + 'm' * 121 + '/high']),
                 'duplicate label': dict(live, enabled=[first, first]),
                 'over the bound': dict(live, enabled=['codex/m%d/high' % n for n in range(r.ROUTES + 1)]),
                 'preferred not enabled': dict(live, preferred='claude/claude-sonnet-5-5/max'),
                 'pinned not enabled': dict(live, pinned='claude/claude-sonnet-5-5/max'),
                 'preferred not a string': dict(live, preferred=[first]),
                 'no preferred field': {k: v for k, v in live.items() if k != 'preferred'},
                 'no pinned field': {k: v for k, v in live.items() if k != 'pinned'}}
        for case, value in cases.items():
            with self.subTest(case):
                self.assertIsNone(r.routes(value))
        self.assertIsNotNone(r.routes(dict(live, enabled=['codex/m%d/high' % n for n in range(r.ROUTES)])))
        self.assertEqual(r.routes(dict(live, enabled=[])).rows(), [])


class NativeRouteReadTests(unittest.TestCase):
    def test_native_reads_pod_config_json_as_j3w1_in_the_confined_observer_and_never_edits(self):
        import ce_admin_fam_pod as pod
        import ce_hermes_broker as hb
        seen = []

        def run(argv, props, env, **kwargs):
            seen.append((argv, props, kwargs))
            return answer
        answer = (0, capture('config.json'), b'')
        native = pod.Native('fixture', run=run)
        self.assertEqual(native.eligible_routes(), listing('config.json'))
        argv, props, kwargs = seen[0]
        self.assertEqual(argv, hb.pod_command('config', '--json'))
        self.assertEqual(argv[-3:], [str(hb.HOME / '.local/bin/pod'), 'config', '--json'])
        self.assertNotIn('edit', argv)
        self.assertEqual(props, hb.observe_props())
        self.assertEqual((kwargs['kind'], kwargs['timeout'], kwargs['cwd']), ('observe', 30, str(hb.HOME / 'dev/fixture')))
        for answer in ((0, capture('config-absent.json'), b''), (0, capture('config-invalid.json'), b'')):
            with self.subTest(status=json.loads(answer[1])['status']):
                value = native.eligible_routes()
                self.assertEqual(value, json.loads(answer[1]))      # the object as Pod printed it ...
                self.assertIsNone(r.routes(value))                   # ... which is no route read
        # A duplicated key is an unreadable answer (ce_pod_reads.loads), never last-key-wins: status "invalid" then
        # "ok", or two Preferred routes, are no route read at all.
        live = capture('config.json').decode()
        twice = (live.replace('"status": "ok",', '"status": "invalid",\n  "status": "ok",', 1),
                 live.replace('"preferred": null,', '"preferred": "claude/claude-opus-5-5/xhigh",\n  "preferred": null,', 1))
        for raw in twice:
            self.assertNotEqual(raw, live)
            self.assertIsNotNone(r.routes(json.loads(raw)), 'plain JSON would read it, last key winning')
        for answer in ((2, capture('config.json'), b''), (0, b'not json', b''), (0, b'[]', b''), (0, b'', b''),
                       *((0, raw.encode(), b'') for raw in twice),
                       (127, b'{"status":"unavailable","blocker":"pod_executable_missing"}\n', b'')):
            with self.subTest(answer=answer[:2]):
                self.assertIsNone(native.eligible_routes())

        def lost(*_args, **_kwargs):
            raise TimeoutError('synthetic')
        self.assertIsNone(pod.Native('fixture', run=lost).eligible_routes())


class ObjectiveDeliveryAndUnacceptedTests(unittest.TestCase):
    def test_read_objective_delivery_proof_verifies_pod_jsonl_and_refuses_delivery_or_symlink(self):
        import os
        import tempfile

        wt = '/home/j3w1/worktrees/demo/topic-a'
        with tempfile.TemporaryDirectory() as tmp:
            state_home = pathlib.Path(tmp) / 'pod-state'
            obj_dir = state_home / 'objectives' / 'j3w1--demo'
            obj_dir.mkdir(parents=True)
            log_file = obj_dir / 'analyst-topic-a-0123456789.jsonl'

            # 1. Valid Pod 0.23.5/0.23.6 no-delivery objective JSONL.
            entry0 = {
                'n': 0, 'at': '2026-11-27T10:00:00Z', 'kind': 'objective',
                'id': 'analyst-topic-a-0123456789', 'repository': 'j3w1/demo',
                'worktree': wt, 'run': 'run_own1', 'delivery': 'none', 'target': 'main',
            }
            entry1 = {'n': 1, 'at': '2026-11-27T10:00:00Z', 'kind': 'criterion', 'id': 'c1', 'text': 'Analyst', 'state': 'open'}
            log_file.write_text(json.dumps(entry0) + '\n' + json.dumps(entry1) + '\n', encoding='utf-8')
            proof = r.read_objective_delivery_proof(
                'j3w1/demo', 'analyst-topic-a-0123456789',
                expected_worktree=wt, expected_run='run_own1', state_home=state_home,
            )
            self.assertEqual(proof['delivery'], 'none')
            self.assertEqual(proof['schema'], r.OBJECTIVE_LOG_SCHEMA)

            # 2. Delivery objective (omitted delivery field) MUST fail closed (replay cannot fake no-delivery).
            del_entry = {k: v for k, v in entry0.items() if k != 'delivery'}
            log_file.write_text(json.dumps(del_entry) + '\n', encoding='utf-8')
            with self.assertRaises(r.Problem) as err_del:
                r.read_objective_delivery_proof(
                    'j3w1/demo', 'analyst-topic-a-0123456789',
                    expected_worktree=wt, expected_run='run_own1', state_home=state_home,
                )
            self.assertEqual(err_del.exception.code, 'pod_delivery_not_none')

            # 3. Dropped, mismatched run/worktree, duplicate key, or symlinked log MUST fail closed.
            log_file.write_text(
                json.dumps(entry0) + '\n' + json.dumps({'n': 1, 'at': '2026-11-27T10:01:00Z', 'kind': 'objective', 'dropped': True}) + '\n',
                encoding='utf-8',
            )
            with self.assertRaises(r.Problem) as err_drop:
                r.read_objective_delivery_proof(
                    'j3w1/demo', 'analyst-topic-a-0123456789',
                    expected_worktree=wt, expected_run='run_own1', state_home=state_home,
                )
            self.assertEqual(err_drop.exception.code, 'pod_objective_dropped')

            log_file.write_text(json.dumps(entry0) + '\n', encoding='utf-8')
            with self.assertRaises(r.Problem) as err_run:
                r.read_objective_delivery_proof(
                    'j3w1/demo', 'analyst-topic-a-0123456789',
                    expected_worktree=wt, expected_run='run_other', state_home=state_home,
                )
            self.assertEqual(err_run.exception.code, 'pod_binding_mismatch')

            outside = pathlib.Path(tmp) / 'outside.jsonl'
            outside.write_text(json.dumps(entry0) + '\n', encoding='utf-8')
            log_file.unlink()
            log_file.symlink_to(outside)
            with self.assertRaises(r.Problem) as err_sym:
                r.read_objective_delivery_proof(
                    'j3w1/demo', 'analyst-topic-a-0123456789',
                    expected_worktree=wt, expected_run='run_own1', state_home=state_home,
                )
            self.assertEqual(err_sym.exception.code, 'pod_log_unreadable')

            # 4. Relative POD_STATE_HOME fails closed.
            with self.assertRaises(r.Problem) as err_env:
                r.pod_objectives_home(env={'POD_STATE_HOME': 'relative/path'})
            self.assertEqual(err_env.exception.code, 'pod_state_home_invalid')
            self.assertEqual(
                r.pod_objectives_home(env={'POD_STATE_HOME': str(state_home)}),
                state_home / 'objectives',
            )

    def test_unaccepted_assignments_joins_status_all_and_assignment_records_and_fails_closed(self):
        row = r.Row(
            objective='analyst-topic-a-1234567890', repository='j3w1/demo',
            worktree='/home/j3w1/worktrees/demo/topic-a', branch='b', run='run_a1',
            pr=None, target='main', opened='2026-11-27T10:00:00Z',
            unaccepted=(('a2', 'task_2', 'ctx_2'), ('a3', None, None)),
        )
        detail = {
            'objective': row.objective, 'state': 'open', 'run': 'run_a1',
            'assignment_records': [
                {'assignment': 'a1', 'role': 'implement', 'profile': 'ui-design', 'title': 'Done',
                 'void': False, 'events': [{'kind': 'dispatched', 'at': 1}, {'kind': 'accepted', 'at': 2}]},
                {'assignment': 'a2', 'role': 'implement', 'profile': 'ui-design', 'title': 'Active UI',
                 'void': False, 'events': [{'kind': 'dispatched', 'at': 3}]},
                {'assignment': 'a3', 'role': 'implement', 'profile': 'ui-design', 'title': 'Pending UI',
                 'void': False, 'events': []},
                {'assignment': 'a4', 'role': 'implement', 'profile': 'ui-design', 'title': 'Voided',
                 'void': True, 'events': []},
            ],
        }
        joined = r.unaccepted_assignments(row, detail)
        self.assertEqual([(item['assignment'], item['task'], item['dispatch']) for item in joined],
                         [('a2', 'task_2', 'ctx_2'), ('a3', None, None)])

        # Missing assignment_records MUST fail closed (never empty list).
        with self.assertRaises(r.Problem) as err_miss:
            r.unaccepted_assignments(row, {'objective': row.objective, 'state': 'open', 'run': 'run_a1'})
        self.assertEqual(err_miss.exception.code, 'pod_assignment_records_missing')

        # Unsettled record absent from status --all unaccepted fails closed.
        row_empty = r.Row(
            objective=row.objective, repository=row.repository, worktree=row.worktree, branch='b',
            run='run_a1', pr=None, target='main', opened='2026-11-27T10:00:00Z', unaccepted=(),
        )
        with self.assertRaises(r.Problem) as err_inc:
            r.unaccepted_assignments(row_empty, detail)
        self.assertEqual(err_inc.exception.code, 'pod_assignment_state_inconsistent')

        # assignment_effective_route validates typed effective_route.
        ok, eff = r.assignment_effective_route({
            'assignment_records': [{
                'assignment': 'a3', 'void': False,
                'effective_route': {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium', 'fallback_tag': None},
            }],
        }, 'a3')
        self.assertTrue(ok)
        self.assertEqual(eff, {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'medium'})

    def test_assignment_roles_rejects_reused_dispatch_or_task_unbounded_assignments_and_accepted_void_contradictions(self):
        route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'}
        # 1. Reused dispatch with DIFFERENT task in pod.unaccepted rejects BOTH assignments
        reused_dispatch = r.Row(
            objective='issue-590', repository='j3w1/os',
            worktree='/home/j3w1/worktrees/os/wt', branch='orca/wt', run='run_dup',
            pr=None, target='integration', opened='2026-11-27T10:00:00Z',
            unaccepted=(('a1', 'task_1', 'ctx_shared'), ('a2', 'task_2', 'ctx_shared')),
        )
        detail_dup = {
            'state': 'open', 'objective': 'issue-590', 'run': 'run_dup', 'branch': 'orca/wt',
            'assignments': ['a1 implement running: First', 'a2 review running: Second'],
            'assignment_records': [
                {'assignment': 'a1', 'role': 'implement', 'void': False,
                 'requested_route': route, 'effective_route': route, 'events': [{'kind': 'dispatched', 'at': 100}]},
                {'assignment': 'a2', 'role': 'review', 'void': False,
                 'requested_route': route, 'effective_route': route, 'events': [{'kind': 'dispatched', 'at': 101}]},
            ],
        }
        self.assertEqual(r.assignment_roles(reused_dispatch, detail_dup), {})
        with self.assertRaises(r.Problem) as err_dup_d:
            r.unaccepted_assignments(reused_dispatch, detail_dup)
        self.assertEqual(err_dup_d.exception.code, 'pod_assignment_state_inconsistent')

        # 2. Reused task with different dispatch also rejects BOTH
        reused_task = r.Row(
            objective='issue-590', repository='j3w1/os',
            worktree='/home/j3w1/worktrees/os/wt', branch='orca/wt', run='run_dup',
            pr=None, target='integration', opened='2026-11-27T10:00:00Z',
            unaccepted=(('a1', 'task_shared', 'ctx_1'), ('a2', 'task_shared', 'ctx_2')),
        )
        self.assertEqual(r.assignment_roles(reused_task, detail_dup), {})
        with self.assertRaises(r.Problem) as err_dup_t:
            r.unaccepted_assignments(reused_task, detail_dup)
        self.assertEqual(err_dup_t.exception.code, 'pod_assignment_state_inconsistent')

        # 3. Typed Pod accepted / voided contradictions drop the assignment in assignment_roles
        single = r.Row(
            objective='issue-590', repository='j3w1/os',
            worktree='/home/j3w1/worktrees/os/wt', branch='orca/wt', run='run_ok',
            pr=None, target='integration', opened='2026-11-27T10:00:00Z',
            unaccepted=(('a1', 'task_1', 'ctx_1'),),
        )
        base_rec = {'assignment': 'a1', 'role': 'implement', 'void': False,
                    'requested_route': route, 'effective_route': route,
                    'events': [{'kind': 'dispatched', 'at': 100}]}
        for label, bad_rec in (
            ('accepted_event', dict(base_rec, events=[{'kind': 'dispatched', 'at': 100}, {'kind': 'accepted', 'at': 110}])),
            ('voided_event', dict(base_rec, events=[{'kind': 'dispatched', 'at': 100}, {'kind': 'voided', 'at': 110}])),
            ('accepted_true', dict(base_rec, accepted=True)),
            ('accepted_nonbool', dict(base_rec, accepted='yes')),
            ('void_true', dict(base_rec, void=True)),
        ):
            with self.subTest(contradiction=label):
                det = {'state': 'open', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt',
                       'assignments': ['a1 implement running: First'], 'assignment_records': [bad_rec]}
                self.assertEqual(r.assignment_roles(single, det), {})
                with self.assertRaises(r.Problem):
                    r.unaccepted_assignments(single, det)

        # 4. Unbounded detail['assignments'] (> ROWS) fails closed
        over_det = {'state': 'open', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt',
                    'assignments': [f'a{i} implement running: x' for i in range(1, r.ROWS + 2)],
                    'assignment_records': [base_rec]}
        self.assertEqual(r.assignment_roles(single, over_det), {})

        # 5. Typed assignment_roles_result distinguishes successful negative outcomes from read/mismatch failures
        for label, det in (
            ('sole_accepted_pre_typed', {'state': 'open', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt',
                                         'assignments': ['a1 implement accepted (read, succeeded): Done']}),
            ('sole_void_pre_typed', {'state': 'open', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt',
                                     'assignments': ['a1 implement void: Dropped']}),
            ('sole_missing', {'state': 'open', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt',
                              'assignments': [], 'assignment_records': []}),
            ('sole_accepted_record', {'state': 'open', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt',
                                      'assignments': ['a1 implement accepted (read, succeeded): First'],
                                      'assignment_records': [dict(base_rec, events=[
                                          {'kind': 'dispatched', 'at': 100},
                                          {'kind': 'accepted', 'at': 110, 'detail': 'read, succeeded'},
                                      ])]}),
            ('sole_closed_objective', {'state': 'closed', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt'}),
            ('sole_dropped_objective', {'state': 'dropped', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt'}),
        ):
            with self.subTest(negative_outcome=label):
                res = r.assignment_roles_result(single, det)
                self.assertIsInstance(res, r.AssignmentRead)
                self.assertTrue(res.ok)
                self.assertEqual(res.roles, {})

        for label, bad_det in (
            ('none', None),
            ('empty', {}),
            ('wrong_run', {'state': 'open', 'objective': 'issue-590', 'run': 'run_other', 'branch': 'orca/wt',
                           'assignments': []}),
            ('wrong_branch', {'state': 'open', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/other',
                              'assignments': []}),
            ('bad_state', {'state': 'weird', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt',
                           'assignments': []}),
            ('bad_assignments_type', {'state': 'open', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt',
                                      'assignments': 'nope'}),
            ('oversize_assignments', over_det),
        ):
            with self.subTest(read_failure=label):
                res = r.assignment_roles_result(single, bad_det)
                self.assertIsInstance(res, r.AssignmentRead)
                self.assertFalse(res.ok)
                self.assertEqual(res.roles, {})

    def test_follow_up_and_idle_worker_lines_are_read(self):
        """Pod writes both forms in the assignment list (#1311)."""
        row = r.Row(objective='issue-1311', repository='j3w1/os', branch='orca/issue-1311',
                    run='run_de9006a35bd0', worktree='/w',
                    unaccepted=(('a2', 'task_2', 'ctx_2'), ('a3', 'task_3', 'ctx_3')))
        detail = {'state': 'open', 'objective': row.objective, 'run': row.run, 'branch': row.branch}
        first = 'a1 investigate accepted (read, succeeded): Look'
        idle = 'idle, no report (next: pod accept a3 --refused|--discarded)'

        def read(*lines):
            return r.assignment_roles_result(row, dict(detail, assignments=[first, *lines]))

        result = read('a2 investigate (follows a1) running: next', f'a3 review {idle}: Check: all')
        self.assertTrue(result.ok, result.reason)
        self.assertEqual({key: (value['role'], value['title']) for key, value in result.roles.items()},
                         {'a2': ('scout', 'next'), 'a3': ('reviewer', 'Check: all')})
        both = read('a2 investigate (follows a1) not read: next', f'a3 investigate (follows a2) {idle}: t')
        self.assertEqual(set(both.roles), {'a2', 'a3'}, both.reason)
        for bad in ('a3 investigate (follows a0) running: t', 'a3 investigate (follows) running: t',
                    'a3 investigate (follows a1)  running: t', 'a3 investigate running (follows a1): t',
                    'a3 review idle: t', 'a3 review idle, no report: t',
                    'a3 review idle, no report (next: pod accept a2 --refused|--discarded): t',
                    'a3 review (next: pod accept a3 --refused|--discarded) running: t'):
            with self.subTest(bad):
                refused = read('a2 investigate running: next', bad)
                self.assertEqual((refused.ok, refused.reason), (False, 'pod_assignments_malformed'))

    def test_a9_3_assignment_roles_result_requires_structurally_trustworthy_detail_for_negative(self):
        route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'}
        single = r.Row(
            objective='issue-590', repository='j3w1/os',
            worktree='/home/j3w1/worktrees/os/wt', branch='orca/wt', run='run_ok',
            pr=None, target='integration', opened='2026-11-27T10:00:00Z',
            unaccepted=(('a1', 'task_1', 'ctx_1'),),
        )
        base_rec = {'assignment': 'a1', 'role': 'implement', 'void': False,
                    'requested_route': route, 'effective_route': route,
                    'events': [{'kind': 'dispatched', 'at': 100}]}

        # Untrustworthy detail shapes MUST return ok=False (unavailable), never silent negative ok=True
        for label, bad_det in (
            ('assignments_none_entry', {
                'state': 'open', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt',
                'assignments': [None], 'assignment_records': [],
            }),
            ('assignments_unparseable_line', {
                'state': 'open', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt',
                'assignments': ['corrupt assignment summary'], 'assignment_records': [],
            }),
            ('duplicate_conflicting_a1_roles', {
                'state': 'open', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt',
                'assignments': ['a1 implement running: First', 'a1 review running: Second'],
                'assignment_records': [base_rec],
            }),
            ('duplicate_conflicting_a1_states', {
                'state': 'open', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt',
                'assignments': ['a1 implement running: First', 'a1 implement accepted (read, succeeded): Done'],
                'assignment_records': [],
            }),
            ('malformed_assignment_records_with_empty_assignments', {
                'state': 'open', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt',
                'assignments': [], 'assignment_records': [None],
            }),
            ('nonbool_accepted_record', {
                'state': 'open', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt',
                'assignments': ['a1 implement running: First'],
                'assignment_records': [dict(base_rec, accepted='yes')],
            }),
            ('role_contradiction_record', {
                'state': 'open', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt',
                'assignments': ['a1 implement running: First'],
                'assignment_records': [dict(base_rec, role='review')],
            }),
        ):
            with self.subTest(untrustworthy=label):
                res = r.assignment_roles_result(single, bad_det)
                self.assertIsInstance(res, r.AssignmentRead)
                self.assertFalse(res.ok)
                self.assertEqual(res.roles, {})

        # Valid empty, pre-Typed accepted/void, Typed accepted, and closed/dropped remain successful-negative (ok=True, roles={})
        for label, valid_neg in (
            ('valid_empty', {
                'state': 'open', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt',
                'assignments': [], 'assignment_records': [],
            }),
            ('valid_accepted_pre_typed', {
                'state': 'open', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt',
                'assignments': ['a1 implement accepted (read, succeeded): Done'],
            }),
            ('valid_void_pre_typed', {
                'state': 'open', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt',
                'assignments': ['a1 implement void: Dropped'],
            }),
            ('valid_accepted_record', {
                'state': 'open', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt',
                'assignments': ['a1 implement accepted (read, succeeded): Done'],
                'assignment_records': [dict(base_rec, events=[
                    {'kind': 'dispatched', 'at': 100},
                    {'kind': 'accepted', 'at': 110, 'detail': 'read, succeeded'},
                ])],
            }),
            ('valid_closed', {
                'state': 'closed', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt',
            }),
        ):
            with self.subTest(valid_negative=label):
                res = r.assignment_roles_result(single, valid_neg)
                self.assertIsInstance(res, r.AssignmentRead)
                self.assertTrue(res.ok)
                self.assertEqual(res.roles, {})

    def test_a11_1_strict_pod0237_detail_rejects_unknown_status_malformed_flags_and_mixed_or_sole_contradictions(self):
        route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high'}
        single = r.Row(
            objective='issue-590', repository='j3w1/os',
            worktree='/home/j3w1/worktrees/os/wt', branch='orca/wt', run='run_ok',
            pr=None, target='integration', opened='2026-11-27T10:00:00Z',
            unaccepted=(('a1', 'task_1', 'ctx_1'),),
        )
        pair = r.Row(
            objective='issue-590', repository='j3w1/os',
            worktree='/home/j3w1/worktrees/os/wt', branch='orca/wt', run='run_ok',
            pr=None, target='integration', opened='2026-11-27T10:00:00Z',
            unaccepted=(('a1', 'task_1', 'ctx_1'), ('a2', 'task_2', 'ctx_2')),
        )
        rec_a1 = {'assignment': 'a1', 'role': 'implement', 'profile': 'build-deep', 'title': 'First',
                  'void': False, 'requested_route': route, 'effective_route': route,
                  'events': [{'kind': 'dispatched', 'at': 100, 'detail': 'First'}]}
        rec_a2 = {'assignment': 'a2', 'role': 'review', 'profile': 'review-deep', 'title': 'Second',
                  'void': False, 'requested_route': route, 'effective_route': route,
                  'events': [{'kind': 'dispatched', 'at': 105, 'detail': 'Second'}]}
        base = {'state': 'open', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt'}

        # 1. Unknown status lines fail proof for both sole and mixed valid+invalid siblings
        for bad_line in (
            'a1 implement unknown_status: First',
            'a1 implement pending: First',
            'a1 implement accepted: First',
            'a1 implement accepted (bogus, succeeded): First',
            'a1 implement accepted (read, bogus): First',
        ):
            with self.subTest(sole_unknown_status=bad_line):
                res = r.assignment_roles_result(single, dict(base, assignments=[bad_line], assignment_records=[]))
                self.assertFalse(res.ok)
                self.assertEqual(res.roles, {})
            mixed_line = bad_line.replace('a1 implement', 'a2 review', 1)
            with self.subTest(mixed_unknown_status=mixed_line):
                res = r.assignment_roles_result(pair, dict(
                    base, assignments=['a1 implement running: First', mixed_line],
                    assignment_records=[rec_a1, rec_a2],
                ))
                self.assertFalse(res.ok)
                self.assertEqual(res.roles, {})

        # 2. Malformed flags and role/task/dispatch contradictions fail proof even with a valid sibling or accepted/void flag
        contradiction_variants = (
            ('void_nonbool_str', dict(rec_a2, void='false')),
            ('void_nonbool_int', dict(rec_a2, void=1)),
            ('void_none', dict(rec_a2, void=None)),
            ('accepted_nonbool_str', dict(rec_a2, accepted='yes')),
            ('accepted_nonbool_int', dict(rec_a2, accepted=1)),
            ('role_mismatch_active', dict(rec_a2, role='implement')),
            ('role_mismatch_with_accepted_true', dict(rec_a2, role='implement', accepted=True)),
            ('role_mismatch_with_void_true', dict(rec_a2, role='implement', void=True)),
            ('role_mismatch_with_accepted_event', dict(rec_a2, role='implement',
                                                       events=[{'kind': 'dispatched', 'at': 105}, {'kind': 'accepted', 'at': 110}])),
            ('task_mismatch_active', dict(rec_a2, task='task_other')),
            ('task_mismatch_with_accepted_true', dict(rec_a2, task='task_other', accepted=True)),
            ('task_empty', dict(rec_a2, task='')),
            ('dispatch_mismatch_active', dict(rec_a2, dispatch='ctx_other')),
            ('dispatch_mismatch_with_void_true', dict(rec_a2, dispatch='ctx_other', void=True)),
            ('dispatch_mismatch_with_accepted_event', dict(rec_a2, dispatch='ctx_other',
                                                           events=[{'kind': 'dispatched', 'at': 105}, {'kind': 'accepted', 'at': 110}])),
            ('both_void_and_accepted', dict(rec_a2, void=True, accepted=True)),
        )
        for label, bad_a2 in contradiction_variants:
            with self.subTest(mixed_contradiction=label):
                res = r.assignment_roles_result(pair, dict(
                    base,
                    assignments=['a1 implement running: First', 'a2 review running: Second'],
                    assignment_records=[rec_a1, bad_a2],
                ))
                self.assertTrue(res.ok)
                self.assertEqual(set(res.roles), {'a1'})
                self.assertEqual(res.evidence['a1'], r.AssignmentEvidence('positive', 'ok'))
                self.assertEqual(res.evidence['a2'].state, 'unavailable', f'valid sibling a1 must not mask {label}')
                self.assertEqual(r.unavailable_assignments_from_reason(res.reason), frozenset({'a2'}))
            sole_bad = dict(bad_a2, assignment='a1')
            if bad_a2.get('role') == 'review':
                sole_bad['role'] = 'implement'
            elif bad_a2.get('role') == 'implement':
                sole_bad['role'] = 'review'
            with self.subTest(sole_contradiction=label):
                res = r.assignment_roles_result(single, dict(
                    base,
                    assignments=['a1 implement running: First'],
                    assignment_records=[sole_bad],
                ))
                self.assertFalse(res.ok, f'sole contradiction {label} must fail proof')
                self.assertEqual(res.roles, {})
                self.assertEqual(res.evidence['a1'].state, 'unavailable')

        # 3. Text-vs-typed contradictions isolate affected a2 as unavailable; malformed envelope fails globally
        for label, det in (
            ('text_accepted_record_active', dict(
                base,
                assignments=['a1 implement running: First', 'a2 review accepted (read, succeeded): Done'],
                assignment_records=[rec_a1, rec_a2],
            )),
            ('text_void_record_not_void', dict(
                base,
                assignments=['a1 implement running: First', 'a2 review void: Dropped'],
                assignment_records=[rec_a1, rec_a2],
            )),
            ('record_present_for_omitted_text', dict(
                base,
                assignments=['a1 implement running: First'],
                assignment_records=[rec_a1, rec_a2],
            )),
        ):
            with self.subTest(cross_contradiction=label):
                res = r.assignment_roles_result(pair, det)
                self.assertTrue(res.ok)
                self.assertEqual(set(res.roles), {'a1'})
                self.assertEqual(res.evidence['a1'], r.AssignmentEvidence('positive', 'ok'))
                self.assertEqual(res.evidence['a2'].state, 'unavailable')
                self.assertEqual(r.unavailable_assignments_from_reason(res.reason), frozenset({'a2'}))

        malformed_env = r.assignment_roles_result(pair, dict(
            base,
            assignments=['a1 implement running: First'],
            assignment_records=[rec_a1, None],
        ))
        self.assertFalse(malformed_env.ok)
        self.assertEqual(malformed_env.roles, {})

        dup_a1_missing_a2 = r.assignment_roles_result(pair, dict(
            base,
            assignments=['a1 implement running: First'],
            assignment_records=[rec_a1, rec_a1],
        ))
        self.assertTrue(dup_a1_missing_a2.ok)
        self.assertEqual(set(dup_a1_missing_a2.roles), {'a1'})
        self.assertTrue(dup_a1_missing_a2.roles['a1']['assignment_record_invalid'])
        self.assertEqual(dup_a1_missing_a2.evidence['a1'], r.AssignmentEvidence('positive', 'assignment_record_duplicate'))
        self.assertEqual(dup_a1_missing_a2.evidence['a2'], r.AssignmentEvidence('missing', 'assignment_missing'))

        # 4. Genuine successful negatives (including mixed active + accepted/void) stay ok=True
        for label, det, expected_keys in (
            ('mixed_active_and_pod0237_accepted', dict(
                base,
                assignments=['a1 implement running: First', 'a2 review accepted (read, succeeded): Done'],
                assignment_records=[rec_a1, dict(rec_a2, events=[
                    {'kind': 'dispatched', 'at': 105, 'detail': 'Second'},
                    {'kind': 'accepted', 'at': 110, 'detail': 'read, succeeded'},
                ])],
            ), {'a1'}),
            ('mixed_active_and_pod0237_void', dict(
                base,
                assignments=['a1 implement running: First', 'a2 review void: Dropped'],
                assignment_records=[rec_a1, dict(rec_a2, void=True, effective_route=None, events=[])],
            ), {'a1'}),
            ('sole_integrated_succeeded', dict(
                base,
                assignments=['a1 implement accepted (integrated, succeeded): Merged'],
                assignment_records=[dict(rec_a1, events=[
                    {'kind': 'dispatched', 'at': 100, 'detail': 'First'},
                    {'kind': 'accepted', 'at': 120, 'detail': 'integrated, succeeded'},
                ])],
            ), set()),
            ('sole_discarded_unknown', dict(
                base,
                assignments=['a1 implement accepted (discarded, unknown): Discarded'],
                assignment_records=[dict(rec_a1, events=[
                    {'kind': 'dispatched', 'at': 100, 'detail': 'First'},
                    {'kind': 'accepted', 'at': 125, 'detail': 'discarded, unknown'},
                ])],
            ), set()),
            ('sole_start_unknown', dict(
                base,
                assignments=['a1 implement start unknown: Pending start'],
                assignment_records=[dict(rec_a1, void=False, effective_route=None, events=[])],
            ), set()),
        ):
            with self.subTest(genuine_negative=label):
                target_row = pair if expected_keys else single
                res = r.assignment_roles_result(target_row, det)
                self.assertTrue(res.ok, f'genuine case {label} must remain ok=True')
                self.assertEqual(set(res.roles), expected_keys)

    def test_a11_2_installed_pod0237_open_empty_objective_omits_assignments_with_empty_records(self):
        single = r.Row(
            objective='issue-590', repository='j3w1/os',
            worktree='/home/j3w1/worktrees/os/wt', branch='orca/wt', run='run_ok',
            pr=None, target='integration', opened='2026-11-27T10:00:00Z',
            unaccepted=(('a1', 'task_1', 'ctx_1'),),
        )
        # Exact installed Pod 0.23.7 `status(..., remote=False, typed=True)` output for an open objective
        # with zero assignments (`commands.py:view` omits `assignments` when rows is empty, while `status`
        # always attaches `assignment_records: []` and `events: []`).
        installed_empty = {
            'objective': 'issue-590',
            'state': 'open',
            'source': 'j3w1/os#590 Viewport time',
            'target': 'integration',
            'branch': 'orca/wt',
            'run': 'run_ok',
            'pr': None,
            'criteria': ['c1 open: Keep strict Pod detail schema'],
            'candidate': '88fd761c12e3 tree 0123456789ab',
            'gate': 'needs review',
            'assignment_records': [],
            'events': [],
        }
        res = r.assignment_roles_result(single, installed_empty)
        self.assertTrue(res.ok)
        self.assertEqual(res.roles, {})

        # Omitted `assignments` with non-empty/missing/malformed `assignment_records` or explicit `assignments: None`
        # MUST fail closed (`ok=False`).
        rec_a1 = {'assignment': 'a1', 'role': 'implement', 'profile': 'build-deep', 'title': 'First',
                  'void': False, 'requested_route': None, 'effective_route': None, 'events': []}
        for label, bad in (
            ('omitted_both', {k: v for k, v in installed_empty.items() if k != 'assignment_records'}),
            ('omitted_assignments_with_records', dict(installed_empty, assignment_records=[rec_a1])),
            ('omitted_assignments_with_malformed_record', dict(installed_empty, assignment_records=[None])),
            ('omitted_assignments_with_null_records', dict(installed_empty, assignment_records=None)),
            ('omitted_assignments_with_dict_records', dict(installed_empty, assignment_records={})),
            ('explicit_null_assignments_with_empty_records', dict(installed_empty, assignments=None)),
            ('explicit_dict_assignments_with_empty_records', dict(installed_empty, assignments={})),
        ):
            with self.subTest(invalid_omitted=label):
                bad_res = r.assignment_roles_result(single, bad)
                self.assertFalse(bad_res.ok)
                self.assertEqual(bad_res.roles, {})

    def test_a13_1_same_fold_bidirectional_validation_and_consistent_settlement_supersedes_stale_list(self):
        route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high', 'fallback_tag': None}
        single = r.Row(
            objective='issue-590', repository='j3w1/os',
            worktree='/home/j3w1/worktrees/os/wt', branch='orca/wt', run='run_ok',
            pr=None, target='integration', opened='2026-11-27T10:00:00Z',
            unaccepted=(('a1', 'task_1', 'ctx_1'),),
        )
        pair = r.Row(
            objective='issue-590', repository='j3w1/os',
            worktree='/home/j3w1/worktrees/os/wt', branch='orca/wt', run='run_ok',
            pr=None, target='integration', opened='2026-11-27T10:00:00Z',
            unaccepted=(('a1', 'task_1', 'ctx_1'), ('a2', 'task_2', 'ctx_2')),
        )
        base = {
            'objective': 'issue-590', 'state': 'open', 'source': 'j3w1/os#590 Viewport time',
            'target': 'integration', 'branch': 'orca/wt', 'run': 'run_ok', 'pr': None,
            'criteria': ['c1 open: Check same-fold consistency'],
            'candidate': '47e1043044c6 tree 0123456789ab', 'gate': 'needs review', 'events': [],
        }
        rec_a1_active = {
            'assignment': 'a1', 'role': 'implement', 'profile': 'build-deep', 'title': 'First',
            'void': False, 'requested_route': route, 'effective_route': route,
            'events': [{'kind': 'dispatched', 'at': 1795784556, 'detail': 'First'}],
        }
        rec_a2_base = {
            'assignment': 'a2', 'role': 'review', 'profile': 'review-deep', 'title': 'Second',
            'void': False, 'requested_route': route, 'effective_route': route,
            'events': [{'kind': 'dispatched', 'at': 1795784600, 'detail': 'Second'}],
        }

        # 1. Bidirectional same-fold contradictions MUST be unavailable for the affected assignment (never cleared)
        contradictions = (
            ('accepted_event_vs_not_read_summary', 'a2 review not read: Second', dict(
                rec_a2_base, events=[
                    {'kind': 'dispatched', 'at': 1795784600, 'detail': 'Second'},
                    {'kind': 'accepted', 'at': 1795784650, 'detail': 'read, succeeded'},
                ])),
            ('accepted_true_vs_not_read_summary', 'a2 review not read: Second', dict(rec_a2_base, accepted=True)),
            ('void_true_vs_not_read_summary', 'a2 review not read: Second', dict(
                rec_a2_base, void=True, effective_route=None, events=[])),
            ('accepted_succeeded_vs_failed_outcome', 'a2 review accepted (read, succeeded): Second', dict(
                rec_a2_base, events=[
                    {'kind': 'dispatched', 'at': 1795784600, 'detail': 'Second'},
                    {'kind': 'accepted', 'at': 1795784650, 'detail': 'read, failed'},
                ])),
            ('accepted_integrated_vs_discarded_decision', 'a2 review accepted (read, succeeded): Second', dict(
                rec_a2_base, events=[
                    {'kind': 'dispatched', 'at': 1795784600, 'detail': 'Second'},
                    {'kind': 'accepted', 'at': 1795784650, 'detail': 'discarded, succeeded'},
                ])),
            ('accepted_event_missing_detail', 'a2 review accepted (read, succeeded): Second', dict(
                rec_a2_base, events=[
                    {'kind': 'dispatched', 'at': 1795784600, 'detail': 'Second'},
                    {'kind': 'accepted', 'at': 1795784650},
                ])),
            ('start_unknown_vs_dispatched_event', 'a2 review start unknown: Second', dict(
                rec_a2_base, effective_route=None, events=[
                    {'kind': 'dispatched', 'at': 1795784600, 'detail': 'Second'},
                ])),
            ('start_unknown_vs_effective_route', 'a2 review start unknown: Second', dict(
                rec_a2_base, events=[])),
            ('void_summary_vs_nonnull_effective_route', 'a2 review void: Second', dict(
                rec_a2_base, void=True, events=[])),
        )
        for label, line_a2, bad_a2 in contradictions:
            with self.subTest(pair_contradiction=label):
                det = dict(base, assignments=['a1 implement not read: First', line_a2],
                           assignment_records=[rec_a1_active, bad_a2])
                res = r.assignment_roles_result(pair, det)
                self.assertTrue(res.ok)
                self.assertEqual(set(res.roles), {'a1'})
                self.assertEqual(res.evidence['a1'], r.AssignmentEvidence('positive', 'ok'))
                self.assertEqual(res.evidence['a2'].state, 'unavailable')
                self.assertEqual(r.unavailable_assignments_from_reason(res.reason), frozenset({'a2'}))
            sole_line = line_a2.replace('a2 review', 'a1 implement', 1)
            sole_rec = dict(bad_a2, assignment='a1', role='implement')
            with self.subTest(sole_contradiction=label):
                res = r.assignment_roles_result(single, dict(base, assignments=[sole_line],
                                                             assignment_records=[sole_rec]))
                self.assertFalse(res.ok)
                self.assertEqual(res.roles, {})
                self.assertEqual(res.evidence['a1'].state, 'unavailable')

        # 2. Internally consistent native Pod 0.23.7 accepted/void/start-unknown supersede stale pod.unaccepted
        for label, line_a1, rec_a1, expected_reason in (
            ('fresh_accepted_read_succeeded', 'a1 implement accepted (integrated, succeeded): First', dict(
                rec_a1_active, events=[
                    {'kind': 'dispatched', 'at': 1795784556, 'detail': 'First'},
                    {'kind': 'accepted', 'at': 1795784700, 'detail': 'integrated, succeeded'},
                ]), 'accepted'),
            ('fresh_accepted_discarded_failed', 'a1 implement accepted (discarded, failed): First', dict(
                rec_a1_active, events=[
                    {'kind': 'dispatched', 'at': 1795784556, 'detail': 'First'},
                    {'kind': 'accepted', 'at': 1795784700, 'detail': 'discarded, failed'},
                ]), 'accepted'),
            ('fresh_void_start_failed', 'a1 implement void: First', dict(
                rec_a1_active, void=True, effective_route=None, events=[]), 'void'),
            ('fresh_void_with_dispatched_event', 'a1 implement void: First', dict(
                rec_a1_active, void=True, effective_route=None,
                events=[{'kind': 'dispatched', 'at': 1795784556, 'detail': 'First'}]), 'void'),
            ('fresh_start_unknown_no_dispatch', 'a1 implement start unknown: First', dict(
                rec_a1_active, void=False, effective_route=None, events=[]), 'start_unknown'),
        ):
            with self.subTest(fresh_negative=label):
                res = r.assignment_roles_result(single, dict(base, assignments=[line_a1], assignment_records=[rec_a1]))
                self.assertTrue(res.ok)
                self.assertEqual(res.roles, {})
                self.assertEqual(res.reason, 'ok')
                self.assertEqual(res.evidence['a1'], r.AssignmentEvidence('absent', expected_reason))

    def test_a13_2_json_array_or_object_role_never_throws_typeerror_including_settled_sibling(self):
        route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high', 'fallback_tag': None}
        single = r.Row(
            objective='issue-590', repository='j3w1/os',
            worktree='/home/j3w1/worktrees/os/wt', branch='orca/wt', run='run_ok',
            pr=None, target='integration', opened='2026-11-27T10:00:00Z',
            unaccepted=(('a1', 'task_1', 'ctx_1'),),
        )
        pair = r.Row(
            objective='issue-590', repository='j3w1/os',
            worktree='/home/j3w1/worktrees/os/wt', branch='orca/wt', run='run_ok',
            pr=None, target='integration', opened='2026-11-27T10:00:00Z',
            unaccepted=(('a1', 'task_1', 'ctx_1'), ('a2', 'task_2', 'ctx_2')),
        )
        base = {'state': 'open', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt'}
        rec_a1 = {'assignment': 'a1', 'role': 'implement', 'void': False, 'requested_route': route,
                  'effective_route': route, 'events': [{'kind': 'dispatched', 'at': 100}]}
        rec_a2_settled = {'assignment': 'a2', 'role': 'review', 'void': False, 'requested_route': route,
                          'effective_route': route, 'events': [
                              {'kind': 'dispatched', 'at': 105},
                              {'kind': 'accepted', 'at': 115, 'detail': 'read, succeeded'},
                          ]}

        for bad_role in (['implement'], {'role': 'implement'}, ['review'], {'name': 'review'}):
            with self.subTest(sole_active_bad_role=bad_role):
                res = r.assignment_roles_result(single, dict(
                    base, assignments=['a1 implement not read: First'],
                    assignment_records=[dict(rec_a1, role=bad_role)],
                ))
                self.assertFalse(res.ok)
                self.assertEqual(res.roles, {})
                self.assertEqual(res.evidence['a1'], r.AssignmentEvidence('unavailable', 'record_role_invalid'))

            with self.subTest(settled_sibling_unaccepted_bad_role=bad_role):
                res = r.assignment_roles_result(pair, dict(
                    base,
                    assignments=['a1 implement not read: First', 'a2 review accepted (read, succeeded): Second'],
                    assignment_records=[rec_a1, dict(rec_a2_settled, role=bad_role)],
                ))
                self.assertTrue(res.ok)
                self.assertEqual(set(res.roles), {'a1'})
                self.assertEqual(res.evidence['a1'], r.AssignmentEvidence('positive', 'ok'))
                self.assertEqual(res.evidence['a2'], r.AssignmentEvidence('unavailable', 'record_role_invalid'))
                self.assertEqual(r.unavailable_assignments_from_reason(res.reason), frozenset({'a2'}))

            with self.subTest(settled_sibling_not_in_unaccepted_bad_role=bad_role):
                res = r.assignment_roles_result(single, dict(
                    base,
                    assignments=['a1 implement not read: First', 'a2 review accepted (read, succeeded): Second'],
                    assignment_records=[rec_a1, dict(rec_a2_settled, role=bad_role)],
                ))
                self.assertTrue(res.ok)
                self.assertEqual(set(res.roles), {'a1'})
                self.assertEqual(res.evidence['a1'], r.AssignmentEvidence('positive', 'ok'))
                self.assertEqual(res.evidence['a2'], r.AssignmentEvidence('unavailable', 'record_role_invalid'))

    def test_a13_3_per_assignment_evidence_keeps_a1_attribution_with_unavailable_route_and_a2_proved_negative(self):
        route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high', 'fallback_tag': None}
        pair = r.Row(
            objective='issue-590', repository='j3w1/os',
            worktree='/home/j3w1/worktrees/os/wt', branch='orca/wt', run='run_ok',
            pr=None, target='integration', opened='2026-11-27T10:00:00Z',
            unaccepted=(('a1', 'task_1', 'ctx_1'), ('a2', 'task_2', 'ctx_2')),
        )
        triple = dataclasses.replace(pair, unaccepted=(
            ('a1', 'task_1', 'ctx_1'), ('a2', 'task_2', 'ctx_2'), ('a3', 'task_3', 'ctx_3'),
        ))
        base = {'state': 'open', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt'}
        rec_a1 = {'assignment': 'a1', 'role': 'implement', 'void': False, 'requested_route': route,
                  'effective_route': route, 'events': [{'kind': 'dispatched', 'at': 100}]}
        rec_a2_acc = {'assignment': 'a2', 'role': 'review', 'void': False, 'requested_route': route,
                      'effective_route': route, 'events': [
                          {'kind': 'dispatched', 'at': 105},
                          {'kind': 'accepted', 'at': 115, 'detail': 'read, succeeded'},
                      ]}
        rec_a2_void = {'assignment': 'a2', 'role': 'review', 'void': True, 'requested_route': route,
                       'effective_route': None, 'events': []}

        a1_invalid_variants = (
            ('duplicate_a1', [rec_a1, rec_a1], 'assignment_record_duplicate'),
            ('malformed_route_a1', [dict(rec_a1, effective_route={'agent': 'codex'})], 'assignment_record_invalid'),
            ('dup_dispatched_a1', [dict(rec_a1, events=[
                {'kind': 'dispatched', 'at': 100}, {'kind': 'dispatched', 'at': 101},
            ])], 'assignment_record_invalid'),
            ('missing_record_a1', [], 'assignment_record_missing'),
        )
        for a1_label, a1_recs, expected_a1_reason in a1_invalid_variants:
            for a2_label, line_a2, rec_a2, expected_a2_reason in (
                ('settled_accepted', 'a2 review accepted (read, succeeded): Second', rec_a2_acc, 'accepted'),
                ('settled_void', 'a2 review void: Second', rec_a2_void, 'void'),
            ):
                with self.subTest(a1=a1_label, a2=a2_label):
                    res = r.assignment_roles_result(pair, dict(
                        base,
                        assignments=['a1 implement not read: First', line_a2],
                        assignment_records=[*a1_recs, rec_a2],
                    ))
                    self.assertTrue(res.ok)
                    self.assertEqual(res.reason, 'ok')
                    self.assertEqual(set(res.roles), {'a1'})
                    self.assertEqual((res.roles['a1']['role'], res.roles['a1']['title'],
                                      res.roles['a1']['task'], res.roles['a1']['dispatch']),
                                     ('implementer', 'First', 'task_1', 'ctx_1'))
                    self.assertTrue(res.roles['a1']['assignment_record_invalid'])
                    self.assertNotIn('effective_route', res.roles['a1'])
                    self.assertEqual(res.evidence['a1'], r.AssignmentEvidence('positive', expected_a1_reason))
                    self.assertEqual(res.evidence['a2'], r.AssignmentEvidence('absent', expected_a2_reason))

        # Distinct typing of positive, absent, and missing in one read
        res_triple = r.assignment_roles_result(triple, dict(
            base,
            assignments=['a1 implement not read: First', 'a2 review accepted (read, succeeded): Second'],
            assignment_records=[rec_a1, rec_a1, rec_a2_acc],
        ))
        self.assertTrue(res_triple.ok)
        self.assertEqual(res_triple.evidence['a1'], r.AssignmentEvidence('positive', 'assignment_record_duplicate'))
        self.assertEqual(res_triple.evidence['a2'], r.AssignmentEvidence('absent', 'accepted'))
        self.assertEqual(res_triple.evidence['a3'], r.AssignmentEvidence('missing', 'assignment_missing'))

        # Genuine malformed envelope remains globally unavailable
        for label, bad_env in (
            ('non_list_records_with_settled_a2', dict(
                base, assignments=['a1 implement not read: First', 'a2 review accepted (read, succeeded): Second'],
                assignment_records='not-a-list',
            )),
            ('none_entry_in_records_with_settled_a2', dict(
                base, assignments=['a1 implement not read: First', 'a2 review accepted (read, succeeded): Second'],
                assignment_records=[rec_a1, None, rec_a2_acc],
            )),
            ('bad_assignment_id_in_records_with_settled_a2', dict(
                base, assignments=['a1 implement not read: First', 'a2 review accepted (read, succeeded): Second'],
                assignment_records=[rec_a1, {'assignment': 'bogus'}, rec_a2_acc],
            )),
        ):
            with self.subTest(malformed_envelope=label):
                res = r.assignment_roles_result(pair, bad_env)
                self.assertFalse(res.ok)
                self.assertEqual(res.roles, {})

    def test_a15_1_pod0237_same_fold_typed_contract_in_memory_formatter_and_pre_typed_distinction(self):
        import importlib.util
        import sys

        def format_pod0237(entries):
            bundle = pathlib.Path.home() / '.agents/skills/pod'
            if not (bundle / '__init__.py').is_file():
                return None
            if 'pod' not in sys.modules:
                spec = importlib.util.spec_from_file_location(
                    'pod', bundle / '__init__.py', submodule_search_locations=[str(bundle)],
                )
                mod = importlib.util.module_from_spec(spec)
                sys.modules['pod'] = mod
                spec.loader.exec_module(mod)
            from pod import commands as pod_commands, gitio as pod_gitio, state as pod_state
            folded = pod_state.fold(entries)
            root = pathlib.Path('/nonexistent')
            with (
                mock.patch.object(pod_gitio, 'commit', return_value='a' * 40),
                mock.patch.object(pod_commands.log, 'every', return_value=()),
                mock.patch.object(pod_commands.routefile, 'load', return_value=pod_commands.routefile.Preferences(root)),
            ):
                out = pod_commands.view(root, folded, target=root / f'{folded.id}.jsonl', remote=False, gate=False)
            out['assignment_records'], out['events'] = pod_commands._assignment_records(folded)
            return out

        pair = r.Row(
            objective='issue-590', repository='j3w1/os',
            worktree='/home/j3w1/worktrees/os/wt', branch='orca/wt', run='run_ok',
            pr=None, target='integration', opened='2026-11-27T10:00:00Z',
            unaccepted=(('a1', 'task_1', 'ctx_1'), ('a2', 'task_2', 'ctx_2')),
        )
        single = dataclasses.replace(pair, unaccepted=(('a1', 'task_1', 'ctx_1'),))
        obj_entry = {
            'n': 0, 'at': '2026-11-27T10:00:00Z', 'kind': 'objective', 'id': 'issue-590',
            'repository': 'j3w1/os', 'worktree': '/home/j3w1/worktrees/os/wt',
            'branch': 'orca/wt', 'run': 'run_ok', 'target': 'integration',
            'source': {'kind': 'issue', 'repository': 'j3w1/os', 'number': 590, 'title': 'Viewport time'},
        }
        a1_entry = {
            'n': 1, 'at': '2026-11-27T10:01:00Z', 'kind': 'assignment', 'id': 'a1',
            'role': 'implement', 'profile': 'build-deep', 'title': 'First',
            'task': 'task_1', 'dispatch': 'ctx_1',
            'route': 'codex/gpt-6.2-sol/high', 'effective': 'codex/gpt-6.2-sol/high',
        }
        a2_entry = {
            'n': 2, 'at': '2026-11-27T10:02:00Z', 'kind': 'assignment', 'id': 'a2',
            'role': 'review', 'profile': 'review-deep', 'title': 'Second',
            'task': 'task_2', 'dispatch': 'ctx_2',
            'route': 'codex/gpt-6.2-sol/high', 'effective': 'codex/gpt-6.2-sol/high',
        }
        a2_accept_entry = {
            'n': 3, 'at': '2026-11-27T10:03:00Z', 'kind': 'fact', 'fact': 'result',
            'assignment': 'a2', 'role': 'review', 'decision': 'read', 'outcome': 'succeeded',
        }
        a2_void_entry = {
            'n': 3, 'at': '2026-11-27T10:03:00Z', 'kind': 'assignment', 'id': 'a2', 'void': True,
        }
        route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high', 'fallback_tag': None}

        # Real in-memory Pod 0.23.7 formatted envelopes (or exact captured equivalents if Pod bundle absent)
        live_and_accepted = format_pod0237([obj_entry, a1_entry, a2_entry, a2_accept_entry]) or {
            'objective': 'issue-590', 'state': 'open', 'target': 'integration', 'branch': 'orca/wt', 'run': 'run_ok', 'pr': None,
            'assignments': ['a1 implement not read: First', 'a2 review accepted (read, succeeded): Second'],
            'assignment_records': [
                {'assignment': 'a1', 'role': 'implement', 'profile': 'build-deep', 'title': 'First', 'void': False,
                 'requested_route': route, 'effective_route': route,
                 'events': [{'kind': 'dispatched', 'at': 1795773660, 'detail': 'First'}]},
                {'assignment': 'a2', 'role': 'review', 'profile': 'review-deep', 'title': 'Second', 'void': False,
                 'requested_route': route, 'effective_route': route,
                 'events': [{'kind': 'dispatched', 'at': 1795773720, 'detail': 'Second'},
                            {'kind': 'accepted', 'at': 1795773780, 'detail': 'read, succeeded'}]},
            ],
            'events': [],
        }
        live_and_void = format_pod0237([obj_entry, a1_entry, a2_entry, a2_void_entry]) or {
            'objective': 'issue-590', 'state': 'open', 'target': 'integration', 'branch': 'orca/wt', 'run': 'run_ok', 'pr': None,
            'assignments': ['a1 implement not read: First', 'a2 review void: Second'],
            'assignment_records': [
                {'assignment': 'a1', 'role': 'implement', 'profile': 'build-deep', 'title': 'First', 'void': False,
                 'requested_route': route, 'effective_route': route,
                 'events': [{'kind': 'dispatched', 'at': 1795773660, 'detail': 'First'}]},
                {'assignment': 'a2', 'role': 'review', 'profile': 'review-deep', 'title': 'Second', 'void': True,
                 'requested_route': route, 'effective_route': None,
                 'events': [{'kind': 'dispatched', 'at': 1795773720, 'detail': 'Second'}]},
            ],
            'events': [],
        }
        empty_open = format_pod0237([obj_entry]) or {
            'objective': 'issue-590', 'state': 'open', 'target': 'integration', 'branch': 'orca/wt', 'run': 'run_ok', 'pr': None,
            'assignment_records': [], 'events': [],
        }

        # 1. True Pod 0.23.7 active+accepted, active+void, and empty open envelopes pass cleanly
        res_acc = r.assignment_roles_result(pair, live_and_accepted)
        self.assertTrue(res_acc.ok)
        self.assertEqual(res_acc.reason, 'ok')
        self.assertEqual(set(res_acc.roles), {'a1'})
        self.assertEqual(res_acc.evidence['a1'], r.AssignmentEvidence('positive', 'ok'))
        self.assertEqual(res_acc.evidence['a2'], r.AssignmentEvidence('absent', 'accepted'))

        res_void = r.assignment_roles_result(pair, live_and_void)
        self.assertTrue(res_void.ok)
        self.assertEqual(set(res_void.roles), {'a1'})
        self.assertEqual(res_void.evidence['a1'], r.AssignmentEvidence('positive', 'ok'))
        self.assertEqual(res_void.evidence['a2'], r.AssignmentEvidence('absent', 'void'))

        res_empty = r.assignment_roles_result(single, empty_open)
        self.assertTrue(res_empty.ok)
        self.assertEqual(res_empty.roles, {})
        self.assertEqual(res_empty.evidence['a1'], r.AssignmentEvidence('missing', 'assignment_missing'))

        # 2. Active dispatched/not-read row MUST have actual dispatched event even if effective_route exists
        no_dispatch_pair = copy.deepcopy(live_and_accepted)
        no_dispatch_pair['assignment_records'][0]['events'] = []
        res_no_disp_pair = r.assignment_roles_result(pair, no_dispatch_pair)
        self.assertTrue(res_no_disp_pair.ok)
        self.assertEqual(res_no_disp_pair.roles, {})
        self.assertEqual(res_no_disp_pair.evidence['a1'], r.AssignmentEvidence('unavailable', 'record_dispatched_missing'))
        self.assertEqual(res_no_disp_pair.evidence['a2'], r.AssignmentEvidence('absent', 'accepted'))
        self.assertEqual(r.unavailable_assignments_from_reason(res_no_disp_pair.reason), frozenset({'a1'}))

        no_dispatch_sole = copy.deepcopy(live_and_accepted)
        no_dispatch_sole['assignments'] = [no_dispatch_sole['assignments'][0]]
        no_dispatch_sole['assignment_records'] = [dict(no_dispatch_sole['assignment_records'][0], events=[])]
        res_no_disp_sole = r.assignment_roles_result(single, no_dispatch_sole)
        self.assertFalse(res_no_disp_sole.ok)
        self.assertEqual(res_no_disp_sole.roles, {})
        self.assertEqual(res_no_disp_sole.evidence['a1'], r.AssignmentEvidence('unavailable', 'record_dispatched_missing'))

        # 3. Deleting accepted event and setting nonnative accepted=True CANNOT clear stale binding
        forged_accepted = copy.deepcopy(live_and_accepted)
        forged_accepted['assignment_records'][1]['events'] = [
            ev for ev in forged_accepted['assignment_records'][1]['events'] if ev.get('kind') != 'accepted'
        ]
        forged_accepted['assignment_records'][1]['accepted'] = True
        res_forged_pair = r.assignment_roles_result(pair, forged_accepted)
        self.assertTrue(res_forged_pair.ok)
        self.assertEqual(set(res_forged_pair.roles), {'a1'})
        self.assertEqual(res_forged_pair.evidence['a1'], r.AssignmentEvidence('positive', 'ok'))
        self.assertEqual(res_forged_pair.evidence['a2'], r.AssignmentEvidence('unavailable', 'record_state_contradiction'))
        self.assertEqual(r.unavailable_assignments_from_reason(res_forged_pair.reason), frozenset({'a2'}))

        sole_forged = copy.deepcopy(forged_accepted)
        sole_forged['assignments'] = [sole_forged['assignments'][1].replace('a2 review', 'a1 implement', 1)]
        sole_forged['assignment_records'] = [dict(sole_forged['assignment_records'][1], assignment='a1', role='implement')]
        res_forged_sole = r.assignment_roles_result(single, sole_forged)
        self.assertFalse(res_forged_sole.ok)
        self.assertEqual(res_forged_sole.roles, {})
        self.assertEqual(res_forged_sole.evidence['a1'], r.AssignmentEvidence('unavailable', 'record_state_contradiction'))
        with self.assertRaises(r.Problem):
            r.unaccepted_assignments(
                dataclasses.replace(single, unaccepted=()),
                dict(sole_forged, state='open'),
            )

        # 4. Missing typed row in an existing Typed envelope with a summary is NOT proved absent
        for label, line_a2 in (
            ('missing_typed_accepted', 'a2 review accepted (read, succeeded): Second'),
            ('missing_typed_void', 'a2 review void: Second'),
            ('missing_typed_start_unknown', 'a2 review start unknown: Second'),
        ):
            with self.subTest(missing_typed_pair=label):
                det = copy.deepcopy(live_and_accepted)
                det['assignments'] = [det['assignments'][0], line_a2]
                det['assignment_records'] = [det['assignment_records'][0]]
                res_m = r.assignment_roles_result(pair, det)
                self.assertTrue(res_m.ok)
                self.assertEqual(set(res_m.roles), {'a1'})
                self.assertEqual(res_m.evidence['a1'], r.AssignmentEvidence('positive', 'ok'))
                self.assertEqual(res_m.evidence['a2'], r.AssignmentEvidence('unavailable', 'assignment_record_missing'))
                self.assertEqual(r.unavailable_assignments_from_reason(res_m.reason), frozenset({'a2'}))
            with self.subTest(missing_typed_sole=label):
                det_s = {
                    'objective': 'issue-590', 'state': 'open', 'branch': 'orca/wt', 'run': 'run_ok',
                    'assignments': [line_a2.replace('a2 review', 'a1 implement', 1)],
                    'assignment_records': [], 'events': [],
                }
                res_ms = r.assignment_roles_result(single, det_s)
                self.assertFalse(res_ms.ok)
                self.assertEqual(res_ms.roles, {})
                self.assertEqual(res_ms.evidence['a1'], r.AssignmentEvidence('unavailable', 'assignment_record_missing'))

        # 5. Legitimate historical pre-Typed evidence (no assignment_records and no events) carries no route
        pre_typed = {
            'objective': 'issue-590', 'state': 'open', 'branch': 'orca/wt', 'run': 'run_ok',
            'assignments': ['a1 implement running: First', 'a2 review accepted (read, succeeded): Second'],
        }
        res_pre = r.assignment_roles_result(pair, pre_typed)
        self.assertTrue(res_pre.ok)
        self.assertEqual(res_pre.reason, 'ok')
        self.assertEqual(set(res_pre.roles), {'a1'})
        self.assertNotIn('assignment_record', res_pre.roles['a1'])
        self.assertNotIn('effective_route', res_pre.roles['a1'])
        self.assertEqual(res_pre.evidence['a1'], r.AssignmentEvidence('positive', 'no_launch_record'))
        self.assertEqual(res_pre.evidence['a2'], r.AssignmentEvidence('absent', 'accepted'))

        # Omitted assignment_records with Typed `events` envelope present fails closed
        half_typed = dict(pre_typed, events=[])
        res_half = r.assignment_roles_result(pair, half_typed)
        self.assertFalse(res_half.ok)
        self.assertEqual(res_half.roles, {})

    def test_a15_2_huge_valid_json_int_timestamp_never_overflows_keeps_live_a1_no_route_and_clears_settled_a2(self):
        route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high', 'fallback_tag': None}
        pair = r.Row(
            objective='issue-590', repository='j3w1/os',
            worktree='/home/j3w1/worktrees/os/wt', branch='orca/wt', run='run_ok',
            pr=None, target='integration', opened='2026-11-27T10:00:00Z',
            unaccepted=(('a1', 'task_1', 'ctx_1'), ('a2', 'task_2', 'ctx_2')),
        )
        for label, huge_at in (('pos_10e400', 10**400), ('neg_10e400', -(10**400))):
            with self.subTest(huge_timestamp=label):
                raw = json.dumps({
                    'state': 'open', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt',
                    'assignments': [
                        'a1 implement not read: First',
                        'a2 review accepted (read, succeeded): Second',
                    ],
                    'assignment_records': [
                        {'assignment': 'a1', 'role': 'implement', 'profile': 'build-deep', 'title': 'First',
                         'void': False, 'requested_route': route, 'effective_route': route,
                         'events': [{'kind': 'dispatched', 'at': huge_at, 'detail': 'First'}]},
                        {'assignment': 'a2', 'role': 'review', 'profile': 'review-deep', 'title': 'Second',
                         'void': False, 'requested_route': route, 'effective_route': route,
                         'events': [
                             {'kind': 'dispatched', 'at': 1795784600, 'detail': 'Second'},
                             {'kind': 'accepted', 'at': 1795784650, 'detail': 'read, succeeded'},
                         ]},
                    ],
                    'events': [],
                })
                parsed_json = r.loads(raw)
                res = r.assignment_roles_result(pair, parsed_json)
                self.assertTrue(res.ok)
                self.assertEqual(res.reason, 'ok')
                self.assertEqual(set(res.roles), {'a1'})
                self.assertEqual((res.roles['a1']['role'], res.roles['a1']['title'],
                                  res.roles['a1']['task'], res.roles['a1']['dispatch']),
                                 ('implementer', 'First', 'task_1', 'ctx_1'))
                self.assertTrue(res.roles['a1']['assignment_record_invalid'])
                self.assertNotIn('effective_route', res.roles['a1'])
                self.assertNotIn('dispatched_at', res.roles['a1'])
                self.assertEqual(res.evidence['a1'], r.AssignmentEvidence('positive', 'assignment_record_invalid'))
                self.assertEqual(res.evidence['a2'], r.AssignmentEvidence('absent', 'accepted'))

        # Huge int timestamp on an accepted event also never raises OverflowError (marks that assignment unavailable)
        huge_acc_raw = json.dumps({
            'state': 'open', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt',
            'assignments': ['a1 implement not read: First', 'a2 review accepted (read, succeeded): Second'],
            'assignment_records': [
                {'assignment': 'a1', 'role': 'implement', 'void': False, 'requested_route': route,
                 'effective_route': route, 'events': [{'kind': 'dispatched', 'at': 1795784600}]},
                {'assignment': 'a2', 'role': 'review', 'void': False, 'requested_route': route,
                 'effective_route': route, 'events': [
                     {'kind': 'dispatched', 'at': 1795784600},
                     {'kind': 'accepted', 'at': 10**400, 'detail': 'read, succeeded'},
                 ]},
            ],
            'events': [],
        })
        res_acc_huge = r.assignment_roles_result(pair, r.loads(huge_acc_raw))
        self.assertTrue(res_acc_huge.ok)
        self.assertEqual(set(res_acc_huge.roles), {'a1'})
        self.assertEqual(res_acc_huge.evidence['a2'], r.AssignmentEvidence('unavailable', 'record_events_invalid'))
        self.assertEqual(r.unavailable_assignments_from_reason(res_acc_huge.reason), frozenset({'a2'}))

    def test_a18_1_successful_status_bounded_parse_int_handles_4301_digit_int_without_discarding_objective(self):
        import sys

        route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high', 'fallback_tag': None}
        pair = r.Row(
            objective='issue-590', repository='j3w1/os',
            worktree='/home/j3w1/worktrees/os/wt', branch='orca/wt', run='run_ok',
            pr=None, target='integration', opened='2026-11-27T10:00:00Z',
            unaccepted=(('a1', 'task_1', 'ctx_1'), ('a2', 'task_2', 'ctx_2')),
        )
        limit_before = sys.get_int_max_str_digits()
        huge_pos = '1' + ('0' * 4300)
        huge_neg = '-' + huge_pos
        self.assertEqual(len(huge_pos), 4301)

        # Ordinary valid ints stay exact ints; duplicate keys and byte limit remain enforced
        ordinary_raw = json.dumps({
            'state': 'open', 'pr': 2**53, 'zero': 0, 'neg': -42, 'ts': 1795784600,
        }).encode()
        ordinary = r.successful_status(0, ordinary_raw)
        self.assertEqual(ordinary, {'state': 'open', 'pr': 2**53, 'zero': 0, 'neg': -42, 'ts': 1795784600})
        self.assertIs(type(ordinary['pr']), int)
        self.assertIsNone(r.successful_status(0, b'{"a": 1, "a": 2}'))
        self.assertIsNone(r.successful_status(0, b'{"a": ' + huge_pos.encode() + b', "a": 2}'))
        self.assertIsNone(r.successful_status(0, huge_pos.encode()))
        self.assertIsNone(r.successful_status(0, b' ' * (r.LIMIT + 1)))
        self.assertFalse(hasattr(r, '_OversizedInt'))
        self.assertFalse(hasattr(r, '_OVERSIZED_INT'))

        for label, huge_token in (('pos_4301', huge_pos), ('neg_4301', huge_neg)):
            with self.subTest(huge_4301=label):
                template = json.dumps({
                    'state': 'open', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt',
                    'assignments': [
                        'a1 implement not read: First',
                        'a2 review accepted (read, succeeded): Second',
                    ],
                    'assignment_records': [
                        {'assignment': 'a1', 'role': 'implement', 'profile': 'build-deep', 'title': 'First',
                         'void': False, 'requested_route': route, 'effective_route': route,
                         'events': [{'kind': 'dispatched', 'at': '__HUGE_AT__', 'detail': 'First'}]},
                        {'assignment': 'a2', 'role': 'review', 'profile': 'review-deep', 'title': 'Second',
                         'void': False, 'requested_route': route, 'effective_route': route,
                         'events': [
                             {'kind': 'dispatched', 'at': 1795784600, 'detail': 'Second'},
                             {'kind': 'accepted', 'at': 1795784650, 'detail': 'read, succeeded'},
                         ]},
                    ],
                    'events': [],
                }).replace('"__HUGE_AT__"', huge_token).encode()
                detail = r.successful_status(0, template)
                self.assertIsInstance(detail, dict)
                self.assertEqual(sys.get_int_max_str_digits(), limit_before)
                a1_at = detail['assignment_records'][0]['events'][0]['at']
                self.assertIsNot(type(a1_at), int)
                self.assertIsNot(type(a1_at), float)
                self.assertIsNotNone(a1_at)
                self.assertEqual(a1_at, [r._OVERSIZED_INT_TAG])
                self.assertEqual(detail['assignment_records'][1]['events'][0]['at'], 1795784600)

                # JSON-safe public surfaces: json.dumps succeeds after successful_status and unaccepted_assignments
                # and never exposes unbounded raw numeric text.
                dumped_detail = json.dumps(detail, allow_nan=False)
                self.assertNotIn(huge_pos, dumped_detail)
                a1_only = dataclasses.replace(pair, unaccepted=(('a1', 'task_1', 'ctx_1'),))
                joined = r.unaccepted_assignments(a1_only, detail)
                self.assertEqual([item['assignment'] for item in joined], ['a1'])
                dumped_joined = json.dumps(joined, allow_nan=False)
                self.assertNotIn(huge_pos, dumped_joined)

                # Per-decode isolation: mutating one decoded unusable value never affects a subsequent decode.
                a1_at.append('mutated')
                fresh_detail = r.successful_status(0, template)
                self.assertEqual(fresh_detail['assignment_records'][0]['events'][0]['at'], [r._OVERSIZED_INT_TAG])

                res = r.assignment_roles_result(pair, fresh_detail)
                self.assertTrue(res.ok)
                self.assertEqual(res.reason, 'ok')
                self.assertEqual(set(res.roles), {'a1'})
                self.assertEqual((res.roles['a1']['role'], res.roles['a1']['title'],
                                  res.roles['a1']['task'], res.roles['a1']['dispatch']),
                                 ('implementer', 'First', 'task_1', 'ctx_1'))
                self.assertTrue(res.roles['a1']['assignment_record_invalid'])
                self.assertNotIn('effective_route', res.roles['a1'])
                self.assertNotIn('dispatched_at', res.roles['a1'])
                self.assertEqual(res.evidence['a1'], r.AssignmentEvidence('positive', 'assignment_record_invalid'))
                self.assertEqual(res.evidence['a2'], r.AssignmentEvidence('absent', 'accepted'))

        # Native adapter pod_objective(..., local=True) returns JSON-serializable detail for 4,301-digit payload.
        import ce_admin_fam_pod as pod
        native = pod.Native('os', run=lambda *_a, **_k: (0, template, b''))
        native_detail = native.pod_objective('issue-590', local=True)
        self.assertIsInstance(native_detail, dict)
        self.assertNotIn(huge_pos, json.dumps(native_detail, allow_nan=False))

        # 4,301-digit timestamp on accepted a2 marks only a2 unavailable while keeping valid a1,
        # and unaccepted_assignments refuses to treat invalid accepted event timestamp as settled.
        acc_huge_raw = json.dumps({
            'state': 'open', 'objective': 'issue-590', 'run': 'run_ok', 'branch': 'orca/wt',
            'assignments': ['a1 implement not read: First', 'a2 review accepted (read, succeeded): Second'],
            'assignment_records': [
                {'assignment': 'a1', 'role': 'implement', 'void': False, 'requested_route': route,
                 'effective_route': route, 'events': [{'kind': 'dispatched', 'at': 1795784600, 'detail': 'First'}]},
                {'assignment': 'a2', 'role': 'review', 'void': False, 'requested_route': route,
                 'effective_route': route, 'events': [
                     {'kind': 'dispatched', 'at': 1795784600, 'detail': 'Second'},
                     {'kind': 'accepted', 'at': '__HUGE_AT__', 'detail': 'read, succeeded'},
                 ]},
            ],
            'events': [],
        }).replace('"__HUGE_AT__"', huge_pos).encode()
        acc_detail = r.successful_status(0, acc_huge_raw)
        self.assertIsInstance(acc_detail, dict)
        self.assertNotIn(huge_pos, json.dumps(acc_detail, allow_nan=False))
        with self.assertRaises(r.Problem) as err_acc:
            r.unaccepted_assignments(dataclasses.replace(pair, unaccepted=(('a1', 'task_1', 'ctx_1'),)), acc_detail)
        self.assertEqual(err_acc.exception.code, 'pod_assignment_records_invalid')
        res_acc = r.assignment_roles_result(pair, acc_detail)
        self.assertTrue(res_acc.ok)
        self.assertEqual(set(res_acc.roles), {'a1'})
        self.assertEqual(res_acc.evidence['a1'], r.AssignmentEvidence('positive', 'ok'))
        self.assertEqual(res_acc.evidence['a2'], r.AssignmentEvidence('unavailable', 'record_events_invalid'))
        self.assertEqual(r.unavailable_assignments_from_reason(res_acc.reason), frozenset({'a2'}))

    def test_a18_2_typed_settled_effective_route_requires_dispatch_evidence_and_accepted_requires_valid_at(self):
        import importlib.util
        import sys

        def format_pod0237(entries):
            bundle = pathlib.Path.home() / '.agents/skills/pod'
            if not (bundle / '__init__.py').is_file():
                return None
            if 'pod' not in sys.modules:
                spec = importlib.util.spec_from_file_location(
                    'pod', bundle / '__init__.py', submodule_search_locations=[str(bundle)],
                )
                mod = importlib.util.module_from_spec(spec)
                sys.modules['pod'] = mod
                spec.loader.exec_module(mod)
            from pod import commands as pod_commands, gitio as pod_gitio, state as pod_state
            folded = pod_state.fold(entries)
            root = pathlib.Path('/nonexistent')
            with (
                mock.patch.object(pod_gitio, 'commit', return_value='a' * 40),
                mock.patch.object(pod_commands.log, 'every', return_value=()),
                mock.patch.object(pod_commands.routefile, 'load', return_value=pod_commands.routefile.Preferences(root)),
            ):
                out = pod_commands.view(root, folded, target=root / f'{folded.id}.jsonl', remote=False, gate=False)
            out['assignment_records'], out['events'] = pod_commands._assignment_records(folded)
            return out

        route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high', 'fallback_tag': None}
        pair = r.Row(
            objective='issue-590', repository='j3w1/os',
            worktree='/home/j3w1/worktrees/os/wt', branch='orca/wt', run='run_ok',
            pr=None, target='integration', opened='2026-11-27T10:00:00Z',
            unaccepted=(('a1', 'task_1', 'ctx_1'), ('a2', 'task_2', 'ctx_2')),
        )
        single = dataclasses.replace(pair, unaccepted=(('a1', 'task_1', 'ctx_1'),))
        obj_entry = {
            'n': 0, 'at': '2026-11-27T10:00:00Z', 'kind': 'objective', 'id': 'issue-590',
            'repository': 'j3w1/os', 'worktree': '/home/j3w1/worktrees/os/wt',
            'branch': 'orca/wt', 'run': 'run_ok', 'target': 'integration',
            'source': {'kind': 'issue', 'repository': 'j3w1/os', 'number': 590, 'title': 'Viewport time'},
        }
        a1_entry = {
            'n': 1, 'at': '2026-11-27T10:01:00Z', 'kind': 'assignment', 'id': 'a1',
            'role': 'implement', 'profile': 'build-deep', 'title': 'First',
            'task': 'task_1', 'dispatch': 'ctx_1',
            'route': 'codex/gpt-6.2-sol/high', 'effective': 'codex/gpt-6.2-sol/high',
        }
        a2_entry = {
            'n': 2, 'at': '2026-11-27T10:02:00Z', 'kind': 'assignment', 'id': 'a2',
            'role': 'review', 'profile': 'review-deep', 'title': 'Second',
            'task': 'task_2', 'dispatch': 'ctx_2',
            'route': 'codex/gpt-6.2-sol/high', 'effective': 'codex/gpt-6.2-sol/high',
        }
        a2_nolaunch_entry = {
            'n': 2, 'at': '2026-11-27T10:02:00Z', 'kind': 'assignment', 'id': 'a2',
            'role': 'review', 'profile': 'review-deep', 'title': 'Second',
            'route': 'codex/gpt-6.2-sol/high',
        }
        a2_accept_read = {
            'n': 3, 'at': '2026-11-27T10:03:00Z', 'kind': 'fact', 'fact': 'result',
            'assignment': 'a2', 'role': 'review', 'decision': 'read', 'outcome': 'succeeded',
        }
        a2_accept_nolaunch = {
            'n': 3, 'at': '2026-11-27T10:03:00Z', 'kind': 'fact', 'fact': 'result',
            'assignment': 'a2', 'role': 'review', 'decision': 'discarded', 'outcome': 'failed',
        }
        a1_accept_integrated = {
            'n': 2, 'at': '2026-11-27T10:03:00Z', 'kind': 'fact', 'fact': 'result',
            'assignment': 'a1', 'role': 'implement', 'decision': 'integrated', 'outcome': 'succeeded',
        }

        native_settled = format_pod0237([obj_entry, a1_entry, a2_entry, a2_accept_read]) or {
            'objective': 'issue-590', 'state': 'open', 'target': 'integration', 'branch': 'orca/wt', 'run': 'run_ok', 'pr': None,
            'assignments': ['a1 implement not read: First', 'a2 review accepted (read, succeeded): Second'],
            'assignment_records': [
                {'assignment': 'a1', 'role': 'implement', 'profile': 'build-deep', 'title': 'First', 'void': False,
                 'requested_route': route, 'effective_route': route,
                 'events': [{'kind': 'dispatched', 'at': 1795773660, 'detail': 'First'}]},
                {'assignment': 'a2', 'role': 'review', 'profile': 'review-deep', 'title': 'Second', 'void': False,
                 'requested_route': route, 'effective_route': route,
                 'events': [{'kind': 'dispatched', 'at': 1795773720, 'detail': 'Second'},
                            {'kind': 'accepted', 'at': 1795773780, 'detail': 'read, succeeded'}]},
            ],
            'events': [],
        }
        native_nolaunch_accepted = format_pod0237([obj_entry, a1_entry, a2_nolaunch_entry, a2_accept_nolaunch]) or {
            'objective': 'issue-590', 'state': 'open', 'target': 'integration', 'branch': 'orca/wt', 'run': 'run_ok', 'pr': None,
            'assignments': ['a1 implement not read: First', 'a2 review accepted (discarded, failed): Second'],
            'assignment_records': [
                {'assignment': 'a1', 'role': 'implement', 'profile': 'build-deep', 'title': 'First', 'void': False,
                 'requested_route': route, 'effective_route': route,
                 'events': [{'kind': 'dispatched', 'at': 1795773660, 'detail': 'First'}]},
                {'assignment': 'a2', 'role': 'review', 'profile': 'review-deep', 'title': 'Second', 'void': False,
                 'requested_route': route, 'effective_route': None,
                 'events': [{'kind': 'accepted', 'at': 1795773780, 'detail': 'discarded, failed'}]},
            ],
            'events': [],
        }
        native_impl_integrated = format_pod0237([obj_entry, a1_entry, a1_accept_integrated]) or {
            'objective': 'issue-590', 'state': 'open', 'target': 'integration', 'branch': 'orca/wt', 'run': 'run_ok', 'pr': None,
            'assignments': ['a1 implement accepted (integrated, succeeded): First'],
            'assignment_records': [
                {'assignment': 'a1', 'role': 'implement', 'profile': 'build-deep', 'title': 'First', 'void': False,
                 'requested_route': route, 'effective_route': route,
                 'events': [{'kind': 'dispatched', 'at': 1795773660, 'detail': 'First'},
                            {'kind': 'accepted', 'at': 1795773780, 'detail': 'integrated, succeeded'}]},
            ],
            'events': [],
        }

        # 1. Genuine native Pod 0.23.7 settled (with launch), implement/integrated, and no-launch accepted pass cleanly
        for label, row, det, expected_roles, absent_id in (
            ('native_settled_with_launch', pair, native_settled, {'a1'}, 'a2'),
            ('native_nolaunch_accepted', pair, native_nolaunch_accepted, {'a1'}, 'a2'),
            ('native_implement_integrated', single, native_impl_integrated, set(), 'a1'),
        ):
            with self.subTest(genuine=label):
                decoded = r.successful_status(0, json.dumps(det).encode())
                res = r.assignment_roles_result(row, decoded)
                self.assertTrue(res.ok)
                self.assertEqual(res.reason, 'ok')
                self.assertEqual(set(res.roles), expected_roles)
                self.assertEqual(res.evidence[absent_id], r.AssignmentEvidence('absent', 'accepted'))

        # 2. Reviewer shapes: (a) non-null effective_route without dispatched event on accepted,
        #    (b) accepted event missing own valid `at` (absent or None), (c) dispatched event invalid `at`
        bad_shapes = (
            ('accepted_effective_route_without_dispatched', 'record_dispatched_missing', [
                {'kind': 'accepted', 'at': 1795773780, 'detail': 'read, succeeded'},
            ]),
            ('accepted_missing_at', 'record_events_invalid', [
                {'kind': 'dispatched', 'at': 1795773720, 'detail': 'Second'},
                {'kind': 'accepted', 'detail': 'read, succeeded'},
            ]),
            ('accepted_none_at', 'record_events_invalid', [
                {'kind': 'dispatched', 'at': 1795773720, 'detail': 'Second'},
                {'kind': 'accepted', 'at': None, 'detail': 'read, succeeded'},
            ]),
            ('accepted_effective_route_with_bad_dispatched_at', 'record_events_invalid', [
                {'kind': 'dispatched', 'at': None, 'detail': 'Second'},
                {'kind': 'accepted', 'at': 1795773780, 'detail': 'read, succeeded'},
            ]),
        )
        for label, expected_reason, bad_events in bad_shapes:
            with self.subTest(pair_bad=label):
                det = copy.deepcopy(native_settled)
                det['assignment_records'][1]['events'] = bad_events
                decoded = r.successful_status(0, json.dumps(det).encode())
                res = r.assignment_roles_result(pair, decoded)
                self.assertTrue(res.ok)
                self.assertEqual(set(res.roles), {'a1'})
                self.assertEqual(res.evidence['a1'], r.AssignmentEvidence('positive', 'ok'))
                self.assertEqual(res.evidence['a2'], r.AssignmentEvidence('unavailable', expected_reason))
                self.assertEqual(r.unavailable_assignments_from_reason(res.reason), frozenset({'a2'}))
            with self.subTest(sole_bad=label):
                det_s = copy.deepcopy(native_settled)
                det_s['assignments'] = [det_s['assignments'][1].replace('a2 review', 'a1 implement', 1)]
                det_s['assignment_records'] = [dict(det_s['assignment_records'][1],
                                                    assignment='a1', role='implement', events=bad_events)]
                decoded_s = r.successful_status(0, json.dumps(det_s).encode())
                res_s = r.assignment_roles_result(single, decoded_s)
                self.assertFalse(res_s.ok)
                self.assertEqual(res_s.roles, {})
                self.assertEqual(res_s.evidence['a1'], r.AssignmentEvidence('unavailable', expected_reason))


class FolderObjectiveBindingTests(unittest.TestCase):
    """Pod 0.23.8 folder objective JSONL binding reader (commands.open_ / commands.place literal shape)."""

    PROJECT_UUID = '11111111-2222-3333-4444-5555555555aa'
    OTHER_PROJECT_UUID = '99999999-8888-7777-6666-5555555555bb'
    REPO_NS = f'folder-{PROJECT_UUID}'
    ROOT = '/home/j3w1/Analysts'
    INST_ROOT = 'aaaaaaaa-0000-4000-8000-000000000000'
    INST_A = 'aaaaaaaa-1111-4111-8111-111111111111'
    INST_B = 'bbbbbbbb-2222-4222-8222-222222222222'

    def setUp(self):
        from unittest.mock import patch

        self.enterContext(patch('ce_core.uidgid', return_value=(r.os.getuid(), r.os.getgid())))

    @classmethod
    def _entry0(cls, objective, *, workspace_id, workspace_instance_id, run='run_folder1',
                repository=None, worktree=None, **overrides):
        """Literal Pod 0.23.8 commands.open_ initial folder objective JSONL record."""
        record = {
            'n': 0,
            'at': '2026-11-28T00:10:00Z',
            'kind': 'objective',
            'id': objective,
            'source': {'kind': 'text', 'text': 'Analyst folder objective'},
            'repository': cls.REPO_NS if repository is None else repository,
            'target': None,
            'worktree': cls.ROOT if worktree is None else worktree,
            'branch': None,
            'pr': None,
            'workspace_id': workspace_id,
            'workspace_instance_id': workspace_instance_id,
            'workspace_kind': 'folder',
            'delivery': 'none',
            'base': None,
            'run': run,
            'continues': None,
        }
        record.update(overrides)
        return record

    @staticmethod
    def _write_entries(state_home, repository, objective, entries, *, trailing=b''):
        obj_dir = state_home / 'objectives' / repository
        obj_dir.mkdir(parents=True, exist_ok=True)
        path = obj_dir / f'{objective}.jsonl'
        payload = b''.join((json.dumps(item, sort_keys=True) + '\n').encode('utf-8') for item in entries) + trailing
        path.write_bytes(payload)
        return path

    def test_folder_objective_uses_ce_owner_uid_under_root_projection(self):
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import patch

        owner = 1000
        workspace_id = f'id:{self.PROJECT_UUID}::{self.ROOT}::workspace:{self.INST_A}'
        with tempfile.TemporaryDirectory() as tmp:
            state_home = pathlib.Path(tmp)
            path = self._write_entries(state_home, self.REPO_NS, 'uid-obj', [
                self._entry0('uid-obj', workspace_id=workspace_id, workspace_instance_id=self.INST_A),
            ])
            metadata = path.stat()
            for caller, log_owner, accepted in ((owner, owner, True), (0, owner, True),
                                                (0, 0, False), (0, owner + 1, False)):
                with self.subTest(caller=caller, log_owner=log_owner):
                    file_info = SimpleNamespace(st_mode=metadata.st_mode, st_size=metadata.st_size, st_uid=log_owner)
                    with patch('ce_core.uidgid', return_value=(owner, owner)), \
                            patch.object(r.os, 'getuid', return_value=caller), \
                            patch.object(r.os, 'fstat', return_value=file_info):
                        def read():
                            return r.read_folder_objective_binding(
                                self.REPO_NS, 'uid-obj', expected_worktree=self.ROOT,
                                expected_run='run_folder1', state_home=state_home,
                            )

                        if accepted:
                            self.assertEqual(read()['workspace_id'], workspace_id)
                        else:
                            with self.assertRaises(r.Problem) as caught:
                                read()
                            self.assertEqual(caught.exception.code, 'pod_log_unreadable')

                        # Other objective readers still compare ownership with the caller's UID.
                        if caller == log_owner:
                            self.assertTrue(r._open_no_follow_regular(path))
                        else:
                            with self.assertRaises(r.Problem) as caught:
                                r._open_no_follow_regular(path)
                            self.assertEqual(caught.exception.code, 'pod_log_unreadable')

    def test_positive_root_and_distinct_non_root_siblings_sharing_one_path(self):
        import tempfile

        ws_root = f'id:{self.PROJECT_UUID}::{self.ROOT}'
        ws_a = f'id:{self.PROJECT_UUID}::{self.ROOT}::workspace:{self.INST_A}'
        ws_b = f'id:{self.PROJECT_UUID}::{self.ROOT}::workspace:{self.INST_B}'
        crit = {'n': 1, 'at': '2026-11-28T00:10:00Z', 'kind': 'criterion', 'id': 'c1', 'text': 'Inspect', 'state': 'open'}

        with tempfile.TemporaryDirectory() as tmp:
            state_home = pathlib.Path(tmp) / 'pod-state'
            self._write_entries(state_home, self.REPO_NS, 'root-obj', [
                self._entry0('root-obj', workspace_id=ws_root, workspace_instance_id=self.INST_ROOT, run='run_root0'),
                crit,
            ])
            self._write_entries(state_home, self.REPO_NS, 'sibling-a', [
                self._entry0('sibling-a', workspace_id=ws_a, workspace_instance_id=self.INST_A, run='run_siba1'),
                crit,
                {'n': 2, 'at': '2026-11-28T00:11:00Z', 'kind': 'objective', 'note': 'progress'},
            ], trailing=b'{"n": 3, "kind": "fact"')  # partial crash line ignored like Pod log._entries
            self._write_entries(state_home, self.REPO_NS, 'sibling-b', [
                self._entry0('sibling-b', workspace_id=ws_b, workspace_instance_id=self.INST_B, run=None),
                crit,
            ])

            root_res = r.read_folder_objective_binding(
                self.REPO_NS, 'root-obj', expected_worktree=self.ROOT, expected_run='run_root0', state_home=state_home,
            )
            self.assertEqual(root_res, {
                'workspace_id': ws_root,
                'workspace_instance_id': self.INST_ROOT,
                'workspace_kind': 'folder',
                'run': 'run_root0',
                'objective': 'root-obj',
            })
            self.assertEqual(set(root_res), {'workspace_id', 'workspace_instance_id', 'workspace_kind', 'run', 'objective'})

            a_res = r.read_folder_objective_binding(
                self.REPO_NS, 'sibling-a', expected_worktree=self.ROOT, expected_run='run_siba1',
                env={'POD_STATE_HOME': str(state_home)},
            )
            self.assertEqual(set(a_res), {'workspace_id', 'workspace_instance_id', 'workspace_kind', 'run', 'objective'})
            self.assertEqual(a_res['workspace_id'], ws_a)
            self.assertEqual(a_res['workspace_instance_id'], self.INST_A)
            self.assertEqual(a_res['run'], 'run_siba1')

            # Generic sibling folder objective with no Run (expected_run=None).
            b_res = r.read_folder_objective_binding(
                self.REPO_NS, 'sibling-b', expected_worktree=self.ROOT, expected_run=None, state_home=state_home,
            )
            self.assertEqual(set(b_res), {'workspace_id', 'workspace_instance_id', 'workspace_kind', 'run', 'objective'})
            self.assertEqual(b_res['workspace_id'], ws_b)
            self.assertEqual(b_res['workspace_instance_id'], self.INST_B)
            self.assertIsNone(b_res['run'])
            self.assertNotEqual(a_res['workspace_id'], b_res['workspace_id'])
            self.assertNotEqual(a_res['workspace_instance_id'], b_res['workspace_instance_id'])

    def test_legacy_read_objective_delivery_proof_exact_serialized_bytes_unchanged(self):
        import tempfile

        wt = '/home/j3w1/worktrees/demo/topic-a'
        expected_bytes = (
            b'{"delivery":"none","objective":"analyst-topic-a-0123456789",'
            b'"repository":"j3w1/demo","run":"run_own1","schema":"pod-objective-jsonl/v1",'
            b'"worktree":"/home/j3w1/worktrees/demo/topic-a"}'
        )
        with tempfile.TemporaryDirectory() as tmp:
            state_home = pathlib.Path(tmp) / 'pod-state'
            self._write_entries(state_home, 'j3w1--demo', 'analyst-topic-a-0123456789', [
                {
                    'n': 0, 'at': '2026-11-27T10:00:00Z', 'kind': 'objective',
                    'id': 'analyst-topic-a-0123456789', 'repository': 'j3w1/demo',
                    'worktree': wt, 'run': 'run_own1', 'delivery': 'none', 'target': 'main',
                },
                {'n': 1, 'at': '2026-11-27T10:00:00Z', 'kind': 'criterion', 'id': 'c1', 'text': 'Analyst', 'state': 'open'},
            ])
            proof = r.read_objective_delivery_proof(
                'j3w1/demo', 'analyst-topic-a-0123456789',
                expected_worktree=wt, expected_run='run_own1', state_home=state_home,
            )
            actual_bytes = json.dumps(proof, sort_keys=True, separators=(',', ':')).encode('utf-8')
            self.assertEqual(actual_bytes, expected_bytes)

    def test_legitimate_run_attach_and_resume_update_must_match_final_open_list_run(self):
        import tempfile

        ws_a = f'id:{self.PROJECT_UUID}::{self.ROOT}::workspace:{self.INST_A}'
        with tempfile.TemporaryDirectory() as tmp:
            state_home = pathlib.Path(tmp) / 'pod-state'
            # Opened without a Run, then Pod attached run_attached1.
            self._write_entries(state_home, self.REPO_NS, 'attached-run', [
                self._entry0('attached-run', workspace_id=ws_a, workspace_instance_id=self.INST_A, run=None),
                {'n': 1, 'at': '2026-11-28T00:12:00Z', 'kind': 'objective', 'run': 'run_attached1'},
            ])
            res = r.read_folder_objective_binding(
                self.REPO_NS, 'attached-run', expected_worktree=self.ROOT, expected_run='run_attached1',
                state_home=state_home,
            )
            self.assertEqual(res['run'], 'run_attached1')
            with self.assertRaises(r.Problem) as err_stale:
                r.read_folder_objective_binding(
                    self.REPO_NS, 'attached-run', expected_worktree=self.ROOT, expected_run=None,
                    state_home=state_home,
                )
            self.assertEqual(err_stale.exception.code, 'pod_binding_mismatch')

            # Resumed onto a new Run: matches final Run, refuses old initial Run.
            self._write_entries(state_home, self.REPO_NS, 'resumed-run', [
                self._entry0('resumed-run', workspace_id=ws_a, workspace_instance_id=self.INST_A, run='run_old1'),
                {'n': 1, 'at': '2026-11-28T00:13:00Z', 'kind': 'objective', 'run': 'run_new2'},
            ])
            resumed = r.read_folder_objective_binding(
                self.REPO_NS, 'resumed-run', expected_worktree=self.ROOT, expected_run='run_new2',
                state_home=state_home,
            )
            self.assertEqual(resumed['run'], 'run_new2')
            with self.assertRaises(r.Problem) as err_old:
                r.read_folder_objective_binding(
                    self.REPO_NS, 'resumed-run', expected_worktree=self.ROOT, expected_run='run_old1',
                    state_home=state_home,
                )
            self.assertEqual(err_old.exception.code, 'pod_binding_mismatch')

    def test_refuses_invented_namespace_foreign_selector_cross_binding_and_mismatches(self):
        import tempfile

        ws_a = f'id:{self.PROJECT_UUID}::{self.ROOT}::workspace:{self.INST_A}'
        with tempfile.TemporaryDirectory() as tmp:
            state_home = pathlib.Path(tmp) / 'pod-state'

            # 1. Invented folder namespace or Git repository names fail closed before reading.
            for bad_repo in ('folder-demo', 'folder-1234', f'folder-{self.PROJECT_UUID.upper()}',
                             'j3w1/demo', 'j3w1--demo', '', None):
                with self.subTest(bad_repo=bad_repo), self.assertRaises(r.Problem) as caught:
                    r.read_folder_objective_binding(
                        bad_repo, 'sibling-a', expected_worktree=self.ROOT, expected_run='run_a1',
                        state_home=state_home,
                    )
                self.assertEqual(caught.exception.code, 'pod_repository_mismatch')

            # 2. Non-canonical worktree or bad expected_run fails closed.
            for bad_wt in ('relative/path', '/home/j3w1/Analysts/', '//home/j3w1/Analysts',
                           '/home/j3w1/../Analysts', '/home/j3w1/./Analysts', '/', ''):
                with self.subTest(bad_wt=bad_wt), self.assertRaises(r.Problem) as caught:
                    r.read_folder_objective_binding(
                        self.REPO_NS, 'sibling-a', expected_worktree=bad_wt, expected_run='run_a1',
                        state_home=state_home,
                    )
                self.assertEqual(caught.exception.code, 'pod_row_malformed')
            for bad_run in ('', 'ctx_123', 123):
                with self.subTest(bad_run=bad_run), self.assertRaises(r.Problem) as caught:
                    r.read_folder_objective_binding(
                        self.REPO_NS, 'sibling-a', expected_worktree=self.ROOT, expected_run=bad_run,
                        state_home=state_home,
                    )
                self.assertEqual(caught.exception.code, 'pod_row_malformed')

            # 3. Foreign/Git selectors, cross-bound instance UUIDs, invalid root instance, non-null Git fields.
            bad_records = {
                'foreign project selector': self._entry0(
                    'bad', workspace_id=f'id:{self.OTHER_PROJECT_UUID}::{self.ROOT}::workspace:{self.INST_A}',
                    workspace_instance_id=self.INST_A,
                ),
                'foreign path selector': self._entry0(
                    'bad', workspace_id=f'id:{self.PROJECT_UUID}::/home/j3w1/Other::workspace:{self.INST_A}',
                    workspace_instance_id=self.INST_A,
                ),
                'selector instance cross-binding': self._entry0(
                    'bad', workspace_id=f'id:{self.PROJECT_UUID}::{self.ROOT}::workspace:{self.INST_A}',
                    workspace_instance_id=self.INST_B,
                ),
                'raw id missing id prefix': self._entry0(
                    'bad', workspace_id=f'{self.PROJECT_UUID}::{self.ROOT}::workspace:{self.INST_A}',
                    workspace_instance_id=self.INST_A,
                ),
                'folder prefix selector': self._entry0(
                    'bad', workspace_id=f'folder:{self.ROOT}', workspace_instance_id=self.INST_A,
                ),
                'git path selector': self._entry0(
                    'bad', workspace_id=f'path:{self.ROOT}', workspace_instance_id=self.INST_A,
                ),
                'root with missing instance': self._entry0(
                    'bad', workspace_id=f'id:{self.PROJECT_UUID}::{self.ROOT}', workspace_instance_id=None,
                ),
                'root with non-uuid instance': self._entry0(
                    'bad', workspace_id=f'id:{self.PROJECT_UUID}::{self.ROOT}', workspace_instance_id='inst-1',
                ),
                'wrong workspace_kind': self._entry0(
                    'bad', workspace_id=ws_a, workspace_instance_id=self.INST_A, workspace_kind='git',
                ),
                'target none string instead of null': self._entry0(
                    'bad', workspace_id=ws_a, workspace_instance_id=self.INST_A, target='none',
                ),
                'branch non-null': self._entry0(
                    'bad', workspace_id=ws_a, workspace_instance_id=self.INST_A, branch='main',
                ),
                'pr non-null': self._entry0(
                    'bad', workspace_id=ws_a, workspace_instance_id=self.INST_A, pr=42,
                ),
                'base non-null': self._entry0(
                    'bad', workspace_id=ws_a, workspace_instance_id=self.INST_A, base='deadbeef',
                ),
                'missing branch key': {
                    k: v for k, v in self._entry0('bad', workspace_id=ws_a, workspace_instance_id=self.INST_A).items()
                    if k != 'branch'
                },
                'missing target key': {
                    k: v for k, v in self._entry0('bad', workspace_id=ws_a, workspace_instance_id=self.INST_A).items()
                    if k != 'target'
                },
                'missing pr key': {
                    k: v for k, v in self._entry0('bad', workspace_id=ws_a, workspace_instance_id=self.INST_A).items()
                    if k != 'pr'
                },
                'missing base key': {
                    k: v for k, v in self._entry0('bad', workspace_id=ws_a, workspace_instance_id=self.INST_A).items()
                    if k != 'base'
                },
                'missing run key': {
                    k: v for k, v in self._entry0('bad', workspace_id=ws_a, workspace_instance_id=self.INST_A).items()
                    if k != 'run'
                },
                'worktree mismatch': self._entry0(
                    'bad', workspace_id=ws_a, workspace_instance_id=self.INST_A, worktree='/home/j3w1/Other',
                ),
            }
            for name, entry in bad_records.items():
                self._write_entries(state_home, self.REPO_NS, 'bad', [entry])
                with self.subTest(case=name), self.assertRaises(r.Problem) as caught:
                    r.read_folder_objective_binding(
                        self.REPO_NS, 'bad', expected_worktree=self.ROOT, expected_run='run_folder1',
                        state_home=state_home,
                    )
                self.assertEqual(caught.exception.code, 'pod_binding_mismatch')

            # Delivery omitted/wrong and repository mismatch have specific codes.
            no_del = {k: v for k, v in self._entry0('bad-del', workspace_id=ws_a, workspace_instance_id=self.INST_A).items()
                      if k != 'delivery'}
            self._write_entries(state_home, self.REPO_NS, 'bad-del', [no_del])
            with self.assertRaises(r.Problem) as err_del:
                r.read_folder_objective_binding(
                    self.REPO_NS, 'bad-del', expected_worktree=self.ROOT, expected_run='run_folder1',
                    state_home=state_home,
                )
            self.assertEqual(err_del.exception.code, 'pod_delivery_not_none')

            wrong_repo = self._entry0('bad-repo', workspace_id=ws_a, workspace_instance_id=self.INST_A,
                                      repository=f'folder-{self.OTHER_PROJECT_UUID}')
            self._write_entries(state_home, self.REPO_NS, 'bad-repo', [wrong_repo])
            with self.assertRaises(r.Problem) as err_repo:
                r.read_folder_objective_binding(
                    self.REPO_NS, 'bad-repo', expected_worktree=self.ROOT, expected_run='run_folder1',
                    state_home=state_home,
                )
            self.assertEqual(err_repo.exception.code, 'pod_repository_mismatch')

    def test_refuses_dropped_contradictory_later_identity_duplicate_keys_symlink_and_bounds(self):
        import tempfile

        ws_a = f'id:{self.PROJECT_UUID}::{self.ROOT}::workspace:{self.INST_A}'
        ws_b = f'id:{self.PROJECT_UUID}::{self.ROOT}::workspace:{self.INST_B}'
        base0 = self._entry0('guard-obj', workspace_id=ws_a, workspace_instance_id=self.INST_A, run='run_guard1')

        with tempfile.TemporaryDirectory() as tmp:
            state_home = pathlib.Path(tmp) / 'pod-state'

            # 1. Dropped objective (even if a later entry attempts dropped=False) fails closed.
            self._write_entries(state_home, self.REPO_NS, 'guard-obj', [
                base0,
                {'n': 1, 'at': '2026-11-28T00:11:00Z', 'kind': 'objective', 'dropped': True, 'why': 'done'},
                {'n': 2, 'at': '2026-11-28T00:12:00Z', 'kind': 'objective', 'dropped': False},
            ])
            with self.assertRaises(r.Problem) as err_drop:
                r.read_folder_objective_binding(
                    self.REPO_NS, 'guard-obj', expected_worktree=self.ROOT, expected_run='run_guard1',
                    state_home=state_home,
                )
            self.assertEqual(err_drop.exception.code, 'pod_objective_dropped')

            # 2. Contradictory later identity fails closed even if reverted in a third entry.
            contradictions = (
                ({'workspace_id': ws_b}, 'pod_binding_mismatch'),
                ({'workspace_instance_id': self.INST_B}, 'pod_binding_mismatch'),
                ({'worktree': '/home/j3w1/Other'}, 'pod_binding_mismatch'),
                ({'workspace_kind': 'git'}, 'pod_binding_mismatch'),
                ({'branch': 'main'}, 'pod_binding_mismatch'),
                ({'target': 'main'}, 'pod_binding_mismatch'),
                ({'pr': 7}, 'pod_binding_mismatch'),
                ({'base': 'abc123'}, 'pod_binding_mismatch'),
                ({'run': None}, 'pod_binding_mismatch'),
                ({'run': 'not_a_run'}, 'pod_binding_mismatch'),
                ({'delivery': 'pr'}, 'pod_delivery_not_none'),
                ({'repository': f'folder-{self.OTHER_PROJECT_UUID}'}, 'pod_repository_mismatch'),
            )
            for patch, expected_code in contradictions:
                self._write_entries(state_home, self.REPO_NS, 'guard-obj', [
                    base0,
                    {'n': 1, 'at': '2026-11-28T00:11:00Z', 'kind': 'objective', **patch},
                    {'n': 2, 'at': '2026-11-28T00:12:00Z', 'kind': 'objective',
                     **{k: base0[k] for k in patch if k in base0}},
                ])
                with self.subTest(patch=patch), self.assertRaises(r.Problem) as caught:
                    r.read_folder_objective_binding(
                        self.REPO_NS, 'guard-obj', expected_worktree=self.ROOT, expected_run='run_guard1',
                        state_home=state_home,
                    )
                self.assertEqual(caught.exception.code, expected_code)

            # 3. Duplicate JSON keys fail closed.
            raw_dup = json.dumps(base0).replace(
                f'"workspace_id": "{ws_a}"',
                f'"workspace_id": "{ws_b}", "workspace_id": "{ws_a}"',
                1,
            )
            self.assertIn(ws_b, raw_dup)
            log_path = state_home / 'objectives' / self.REPO_NS / 'guard-obj.jsonl'
            log_path.write_text(raw_dup + '\n', encoding='utf-8')
            with self.assertRaises(r.Problem) as err_dup:
                r.read_folder_objective_binding(
                    self.REPO_NS, 'guard-obj', expected_worktree=self.ROOT, expected_run='run_guard1',
                    state_home=state_home,
                )
            self.assertEqual(err_dup.exception.code, 'pod_log_unreadable')

            # 4. Symlinked log file and symlinked parent directory fail closed (O_NOFOLLOW).
            outside = pathlib.Path(tmp) / 'outside.jsonl'
            outside.write_text(json.dumps(base0) + '\n', encoding='utf-8')
            log_path.unlink()
            log_path.symlink_to(outside)
            with self.assertRaises(r.Problem) as err_sym:
                r.read_folder_objective_binding(
                    self.REPO_NS, 'guard-obj', expected_worktree=self.ROOT, expected_run='run_guard1',
                    state_home=state_home,
                )
            self.assertEqual(err_sym.exception.code, 'pod_log_unreadable')

            real_dir = pathlib.Path(tmp) / 'real-folder-dir'
            real_dir.mkdir()
            (real_dir / 'sym-dir-obj.jsonl').write_text(json.dumps(
                self._entry0('sym-dir-obj', workspace_id=ws_a, workspace_instance_id=self.INST_A, run='run_guard1')
            ) + '\n', encoding='utf-8')
            sym_state = pathlib.Path(tmp) / 'sym-state'
            (sym_state / 'objectives').mkdir(parents=True)
            (sym_state / 'objectives' / self.REPO_NS).symlink_to(real_dir)
            with self.assertRaises(r.Problem) as err_sym_dir:
                r.read_folder_objective_binding(
                    self.REPO_NS, 'sym-dir-obj', expected_worktree=self.ROOT, expected_run='run_guard1',
                    state_home=sym_state,
                )
            self.assertEqual(err_sym_dir.exception.code, 'pod_log_unreadable')

            # 5. Over-bound file and missing file fail closed.
            log_path.unlink()
            log_path.write_bytes(b' ' * (r.LIMIT + 1))
            with self.assertRaises(r.Problem) as err_big:
                r.read_folder_objective_binding(
                    self.REPO_NS, 'guard-obj', expected_worktree=self.ROOT, expected_run='run_guard1',
                    state_home=state_home,
                )
            self.assertEqual(err_big.exception.code, 'pod_log_unreadable')

            with self.assertRaises(r.Problem) as err_miss:
                r.read_folder_objective_binding(
                    self.REPO_NS, 'no-such-objective', expected_worktree=self.ROOT, expected_run='run_guard1',
                    state_home=state_home,
                )
            self.assertEqual(err_miss.exception.code, 'pod_log_missing')

    def test_validates_pod_log_stamp_sequence_and_timestamps_before_folding(self):
        import tempfile

        ws_a = f'id:{self.PROJECT_UUID}::{self.ROOT}::workspace:{self.INST_A}'
        base0 = self._entry0('stamp-obj', workspace_id=ws_a, workspace_instance_id=self.INST_A, run='run_init1')

        with tempfile.TemporaryDirectory() as tmp:
            state_home = pathlib.Path(tmp) / 'pod-state'

            # 1. Exact a184.6 repro: later objective row with duplicate n=0 and no at attempting Run replacement.
            self._write_entries(state_home, self.REPO_NS, 'stamp-obj', [
                base0,
                {'n': 0, 'kind': 'objective', 'run': 'run_hijack2'},
            ])
            with self.assertRaises(r.Problem) as err_hijack:
                r.read_folder_objective_binding(
                    self.REPO_NS, 'stamp-obj', expected_worktree=self.ROOT, expected_run='run_hijack2',
                    state_home=state_home,
                )
            self.assertEqual(err_hijack.exception.code, 'pod_log_unreadable')

            # 2. Missing/invalid/duplicate/skipped n and missing/malformed at fail closed on any committed entry.
            bad_sequences = {
                'duplicate n=0 with valid at': [
                    base0,
                    {'n': 0, 'at': '2026-11-28T00:11:00Z', 'kind': 'objective', 'run': 'run_next2'},
                ],
                'skipped n (0 then 2)': [
                    base0,
                    {'n': 2, 'at': '2026-11-28T00:11:00Z', 'kind': 'objective', 'run': 'run_next2'},
                ],
                'missing n on later objective': [
                    base0,
                    {'at': '2026-11-28T00:11:00Z', 'kind': 'objective', 'run': 'run_next2'},
                ],
                'bool n False on entry 0': [
                    dict(base0, n=False),
                ],
                'bool n True on entry 1': [
                    base0,
                    {'n': True, 'at': '2026-11-28T00:11:00Z', 'kind': 'objective', 'run': 'run_next2'},
                ],
                'string n on entry 1': [
                    base0,
                    {'n': '1', 'at': '2026-11-28T00:11:00Z', 'kind': 'objective', 'run': 'run_next2'},
                ],
                'missing at on entry 0': [
                    {k: v for k, v in base0.items() if k != 'at'},
                ],
                'missing at on later objective': [
                    base0,
                    {'n': 1, 'kind': 'objective', 'run': 'run_next2'},
                ],
                'invalid stamp on non-objective criterion entry': [
                    base0,
                    {'n': 0, 'at': '2026-11-28T00:10:30Z', 'kind': 'criterion', 'id': 'c1', 'text': 'Inspect', 'state': 'open'},
                ],
                'missing at on non-objective fact entry': [
                    base0,
                    {'n': 1, 'kind': 'fact', 'text': 'Observed'},
                ],
                'non-UTC offset timestamp': [
                    base0,
                    {'n': 1, 'at': '2026-11-28T00:11:00+00:00', 'kind': 'objective', 'run': 'run_next2'},
                ],
                'fractional seconds timestamp': [
                    base0,
                    {'n': 1, 'at': '2026-11-28T00:11:00.123Z', 'kind': 'objective', 'run': 'run_next2'},
                ],
                'missing seconds timestamp': [
                    base0,
                    {'n': 1, 'at': '2026-11-28T00:11Z', 'kind': 'objective', 'run': 'run_next2'},
                ],
                'space separator timestamp': [
                    base0,
                    {'n': 1, 'at': '2026-11-28 00:11:00Z', 'kind': 'objective', 'run': 'run_next2'},
                ],
                'lowercase z timestamp': [
                    base0,
                    {'n': 1, 'at': '2026-11-28T00:11:00z', 'kind': 'objective', 'run': 'run_next2'},
                ],
                'impossible calendar date': [
                    base0,
                    {'n': 1, 'at': '2026-02-30T00:11:00Z', 'kind': 'objective', 'run': 'run_next2'},
                ],
                'integer epoch timestamp': [
                    base0,
                    {'n': 1, 'at': 1795773600, 'kind': 'objective', 'run': 'run_next2'},
                ],
            }
            for label, entries in bad_sequences.items():
                expected_run = 'run_next2' if any(e.get('run') == 'run_next2' for e in entries) else 'run_init1'
                self._write_entries(state_home, self.REPO_NS, 'stamp-obj', entries)
                with self.subTest(case=label), self.assertRaises(r.Problem) as caught:
                    r.read_folder_objective_binding(
                        self.REPO_NS, 'stamp-obj', expected_worktree=self.ROOT, expected_run=expected_run,
                        state_home=state_home,
                    )
                self.assertEqual(caught.exception.code, 'pod_log_unreadable')

            # 3. Legitimate stamped Pod 0.23.8 sequence with mixed kinds, non-monotonic wall time,
            #    legitimate Run change, and partial trailing crash line succeeds with exact five fields.
            self._write_entries(state_home, self.REPO_NS, 'stamp-obj', [
                base0,
                {'n': 1, 'at': '2026-11-28T00:12:00Z', 'kind': 'criterion', 'id': 'c1', 'text': 'Inspect', 'state': 'open'},
                {'n': 2, 'at': '2026-11-28T00:09:30Z', 'kind': 'fact', 'text': 'Clock step back is allowed'},
                {'n': 3, 'at': '2026-11-28T00:11:00Z', 'kind': 'objective', 'run': 'run_resumed2'},
                {'n': 4, 'at': '2026-11-28T00:11:00Z', 'kind': 'effect', 'text': 'Recorded'},
            ], trailing=b'{"n": 99, "kind": "objective"')
            binding = r.read_folder_objective_binding(
                self.REPO_NS, 'stamp-obj', expected_worktree=self.ROOT, expected_run='run_resumed2',
                state_home=state_home,
            )
            self.assertEqual(binding, {
                'workspace_id': ws_a,
                'workspace_instance_id': self.INST_A,
                'workspace_kind': 'folder',
                'run': 'run_resumed2',
                'objective': 'stamp-obj',
            })
            self.assertEqual(set(binding), {'workspace_id', 'workspace_instance_id', 'workspace_kind', 'run', 'objective'})

    def test_frames_folder_log_only_by_literal_lf(self):
        import tempfile

        ws_a = f'id:{self.PROJECT_UUID}::{self.ROOT}::workspace:{self.INST_A}'
        base0 = self._entry0('lf-obj', workspace_id=ws_a, workspace_instance_id=self.INST_A, run='run_init1')
        row0 = json.dumps(base0).encode('utf-8')

        with tempfile.TemporaryDirectory() as tmp:
            state_home = pathlib.Path(tmp) / 'pod-state'
            log_path = state_home / 'objectives' / self.REPO_NS / 'lf-obj.jsonl'
            log_path.parent.mkdir(parents=True, exist_ok=True)

            # 1. Exact a189.1 repro: valid n=0 + LF, then bare CR + stamped n=1 committed metadata + LF
            #    must be validated/refused rather than skipped by bytes.splitlines(keepends=True).
            cr_hidden_cases = (
                (
                    'bare CR + stamped n=1 delivery=enabled',
                    row0 + b'\n\r' + json.dumps({
                        'n': 1, 'at': '2026-11-28T00:11:00Z', 'kind': 'objective', 'delivery': 'enabled',
                    }).encode('utf-8') + b'\n',
                    'pod_delivery_not_none',
                ),
                (
                    'bare CR + stamped n=1 dropped=true',
                    row0 + b'\n\r' + json.dumps({
                        'n': 1, 'at': '2026-11-28T00:11:00Z', 'kind': 'objective', 'dropped': True, 'why': 'done',
                    }).encode('utf-8') + b'\n',
                    'pod_objective_dropped',
                ),
                (
                    'bare CR + stamped n=1 run update mismatch',
                    row0 + b'\n\r' + json.dumps({
                        'n': 1, 'at': '2026-11-28T00:11:00Z', 'kind': 'objective', 'run': 'run_other2',
                    }).encode('utf-8') + b'\n',
                    'pod_binding_mismatch',
                ),
                (
                    'bare CR + bad sequence stamp',
                    row0 + b'\n\r' + json.dumps({
                        'n': 9, 'at': '2026-11-28T00:11:00Z', 'kind': 'fact', 'text': 'Bad n',
                    }).encode('utf-8') + b'\n',
                    'pod_log_unreadable',
                ),
                (
                    'bare CR-only committed line before stamped n=1',
                    row0 + b'\n\r\n' + json.dumps({
                        'n': 1, 'at': '2026-11-28T00:11:00Z', 'kind': 'fact', 'text': 'After CR line',
                    }).encode('utf-8') + b'\n',
                    'pod_log_unreadable',
                ),
                (
                    'bare CR + malformed committed line',
                    row0 + b'\n\rnot-json\n',
                    'pod_log_unreadable',
                ),
                (
                    'two JSON objects separated by bare CR on one LF line',
                    row0 + b'\n' + json.dumps({
                        'n': 1, 'at': '2026-11-28T00:11:00Z', 'kind': 'fact', 'text': 'First',
                    }).encode('utf-8') + b'\r' + json.dumps({
                        'n': 2, 'at': '2026-11-28T00:11:01Z', 'kind': 'objective', 'delivery': 'enabled',
                    }).encode('utf-8') + b'\n',
                    'pod_log_unreadable',
                ),
            )
            for label, payload, expected_code in cr_hidden_cases:
                log_path.write_bytes(payload)
                with self.subTest(case=label):
                    with self.assertRaises(r.Problem) as caught:
                        r.read_folder_objective_binding(
                            self.REPO_NS, 'lf-obj', expected_worktree=self.ROOT, expected_run='run_init1',
                            state_home=state_home,
                        )
                    self.assertEqual(caught.exception.code, expected_code)

            # 2. Normal committed LF-terminated rows succeed with exact five fields.
            row1 = json.dumps({
                'n': 1, 'at': '2026-11-28T00:11:00Z', 'kind': 'fact', 'text': 'Normal committed row',
            }).encode('utf-8')
            row2 = json.dumps({
                'n': 2, 'at': '2026-11-28T00:12:00Z', 'kind': 'objective', 'run': 'run_resumed2',
            }).encode('utf-8')
            log_path.write_bytes(row0 + b'\n' + row1 + b'\n' + row2 + b'\n')
            normal = r.read_folder_objective_binding(
                self.REPO_NS, 'lf-obj', expected_worktree=self.ROOT, expected_run='run_resumed2',
                state_home=state_home,
            )
            self.assertEqual(normal, {
                'workspace_id': ws_a,
                'workspace_instance_id': self.INST_A,
                'workspace_kind': 'folder',
                'run': 'run_resumed2',
                'objective': 'lf-obj',
            })
            self.assertEqual(set(normal), {'workspace_id', 'workspace_instance_id', 'workspace_kind', 'run', 'objective'})

            # 3. Harmless truly incomplete final fragment lacking literal LF (Pod crash tail) is ignored.
            for tail in (b'{"n": 3, "kind": "objective"', b'\r{"n": 3, "at": "2026-11-28T00:13:00Z"'):
                log_path.write_bytes(row0 + b'\n' + row1 + b'\n' + row2 + b'\n' + tail)
                with self.subTest(tail=tail):
                    res = r.read_folder_objective_binding(
                        self.REPO_NS, 'lf-obj', expected_worktree=self.ROOT, expected_run='run_resumed2',
                        state_home=state_home,
                    )
                    self.assertEqual(res, normal)

            # 4. Legacy read_objective_delivery_proof keeps its default byte/framing behavior unchanged.
            wt = '/home/j3w1/worktrees/demo/topic-a'
            legacy_path = state_home / 'objectives' / 'j3w1--demo' / 'legacy-cr.jsonl'
            legacy_path.parent.mkdir(parents=True, exist_ok=True)
            legacy_row0 = json.dumps({
                'n': 0, 'at': '2026-11-27T10:00:00Z', 'kind': 'objective',
                'id': 'legacy-cr', 'repository': 'j3w1/demo',
                'worktree': wt, 'run': 'run_own1', 'delivery': 'none', 'target': 'main',
            }).encode('utf-8')
            legacy_row1 = json.dumps({
                'n': 1, 'at': '2026-11-27T10:01:00Z', 'kind': 'objective', 'delivery': 'enabled',
            }).encode('utf-8')
            legacy_path.write_bytes(legacy_row0 + b'\n\r' + legacy_row1 + b'\n')
            legacy_proof = r.read_objective_delivery_proof(
                'j3w1/demo', 'legacy-cr', expected_worktree=wt, expected_run='run_own1', state_home=state_home,
            )
            self.assertEqual(legacy_proof, {
                'schema': r.OBJECTIVE_LOG_SCHEMA,
                'objective': 'legacy-cr',
                'repository': 'j3w1/demo',
                'worktree': wt,
                'run': 'run_own1',
                'delivery': 'none',
            })

    def test_read_folder_objective_binding_assignment_ledger_reason_and_fail_closed(self):
        import tempfile

        ws_a = f'id:{self.PROJECT_UUID}::{self.ROOT}::workspace:{self.INST_A}'
        with tempfile.TemporaryDirectory() as tmp:
            state_home = pathlib.Path(tmp) / 'pod-state'
            entry0 = self._entry0('asg-obj', workspace_id=ws_a, workspace_instance_id=self.INST_A, run='run_asg1')

            # 1. Pending initial assignment WITH reason + another WITHOUT reason; default read stays 5-key.
            self._write_entries(state_home, self.REPO_NS, 'asg-obj', [
                entry0,
                {
                    'n': 1, 'at': '2026-11-28T00:11:00Z', 'kind': 'assignment', 'id': 'a1',
                    'role': 'implement', 'profile': 'ui-light', 'title': 'Named Override',
                    'route': 'claude/claude-fable-5-2/high', 'reason': 'j3w1 named Fable',
                },
                {
                    'n': 2, 'at': '2026-11-28T00:12:00Z', 'kind': 'assignment', 'id': 'a2',
                    'role': 'implement', 'profile': 'ui-design', 'title': 'Default Seat',
                    'route': 'claude/claude-opus-5-5/high',
                },
                {
                    'n': 3, 'at': '2026-11-28T00:13:00Z', 'kind': 'assignment', 'id': 'a2',
                    'task': 'task_a2', 'dispatch': 'ctx_a2', 'effective_seen': True,
                },
                {
                    'n': 4, 'at': '2026-11-28T00:14:00Z', 'kind': 'fact', 'fact': 'result',
                    'assignment': 'a2', 'decision': 'read', 'outcome': 'succeeded',
                },
                {
                    'n': 5, 'at': '2026-11-28T00:15:00Z', 'kind': 'assignment', 'id': 'a3',
                    'role': 'implement', 'profile': 'ui-design', 'title': 'Voided Seat',
                    'route': 'claude/claude-opus-5-5/high',
                },
                {
                    'n': 6, 'at': '2026-11-28T00:16:00Z', 'kind': 'assignment', 'id': 'a3',
                    'void': True, 'task': None, 'refused': 'start_not_recorded',
                },
            ])

            base = r.read_folder_objective_binding(
                self.REPO_NS, 'asg-obj', expected_worktree=self.ROOT, expected_run='run_asg1',
                state_home=state_home,
            )
            self.assertEqual(set(base), {'workspace_id', 'workspace_instance_id', 'workspace_kind', 'run', 'objective'})

            with_reason = r.read_folder_objective_binding(
                self.REPO_NS, 'asg-obj', expected_worktree=self.ROOT, expected_run='run_asg1',
                assignment='a1', state_home=state_home,
            )
            self.assertEqual(with_reason['assignment'], {
                'id': 'a1', 'role': 'implement', 'profile': 'ui-light', 'title': 'Named Override',
                'route': 'claude/claude-fable-5-2/high', 'reason': 'j3w1 named Fable',
                'void': False, 'accepted': False, 'task': None, 'dispatch': None,
            })

            without_reason = r.read_folder_objective_binding(
                self.REPO_NS, 'asg-obj', expected_worktree=self.ROOT, expected_run='run_asg1',
                assignment='a2', state_home=state_home,
            )
            self.assertEqual(without_reason['assignment'], {
                'id': 'a2', 'role': 'implement', 'profile': 'ui-design', 'title': 'Default Seat',
                'route': 'claude/claude-opus-5-5/high', 'reason': None,
                'void': False, 'accepted': True, 'task': 'task_a2', 'dispatch': 'ctx_a2',
            })

            voided = r.read_folder_objective_binding(
                self.REPO_NS, 'asg-obj', expected_worktree=self.ROOT, expected_run='run_asg1',
                assignment='a3', state_home=state_home,
            )
            self.assertTrue(voided['assignment']['void'])
            self.assertIsNone(voided['assignment']['reason'])

            # 2. Invalid or missing assignment ids fail closed.
            with self.assertRaises(r.Problem) as err_bad_id:
                r.read_folder_objective_binding(
                    self.REPO_NS, 'asg-obj', expected_worktree=self.ROOT, expected_run='run_asg1',
                    assignment='bad', state_home=state_home,
                )
            self.assertEqual(err_bad_id.exception.code, 'pod_row_malformed')

            with self.assertRaises(r.Problem) as err_missing:
                r.read_folder_objective_binding(
                    self.REPO_NS, 'asg-obj', expected_worktree=self.ROOT, expected_run='run_asg1',
                    assignment='a99', state_home=state_home,
                )
            self.assertEqual(err_missing.exception.code, 'pod_assignment_missing')

            # 3. Malformed/rewritten reason or contradictory follow-up entries fail closed without echoing reason.
            secret_reason = 'secret-phrase-do-not-echo\x07'
            bad_entry0 = self._entry0('bad-asg', workspace_id=ws_a, workspace_instance_id=self.INST_A, run='run_asg1')
            bad_cases = (
                ('null_reason', [
                    bad_entry0,
                    {'n': 1, 'at': '2026-11-28T00:11:00Z', 'kind': 'assignment', 'id': 'a1',
                     'role': 'implement', 'profile': 'ui-light', 'title': 'T',
                     'route': 'claude/claude-fable-5-2/high', 'reason': None},
                ]),
                ('control_reason', [
                    bad_entry0,
                    {'n': 1, 'at': '2026-11-28T00:11:00Z', 'kind': 'assignment', 'id': 'a1',
                     'role': 'implement', 'profile': 'ui-light', 'title': 'T',
                     'route': 'claude/claude-fable-5-2/high', 'reason': secret_reason},
                ]),
                ('later_rewrites_reason', [
                    bad_entry0,
                    {'n': 1, 'at': '2026-11-28T00:11:00Z', 'kind': 'assignment', 'id': 'a1',
                     'role': 'implement', 'profile': 'ui-light', 'title': 'T',
                     'route': 'claude/claude-fable-5-2/high', 'reason': 'j3w1 original'},
                    {'n': 2, 'at': '2026-11-28T00:12:00Z', 'kind': 'assignment', 'id': 'a1',
                     'reason': 'injected later'},
                ]),
                ('later_contradicts_route', [
                    bad_entry0,
                    {'n': 1, 'at': '2026-11-28T00:11:00Z', 'kind': 'assignment', 'id': 'a1',
                     'role': 'implement', 'profile': 'ui-light', 'title': 'T',
                     'route': 'claude/claude-fable-5-2/high'},
                    {'n': 2, 'at': '2026-11-28T00:12:00Z', 'kind': 'assignment', 'id': 'a1',
                     'route': 'claude/claude-opus-5-5/high'},
                ]),
                ('unvoid_forbidden', [
                    bad_entry0,
                    {'n': 1, 'at': '2026-11-28T00:11:00Z', 'kind': 'assignment', 'id': 'a1',
                     'role': 'implement', 'profile': 'ui-light', 'title': 'T',
                     'route': 'claude/claude-fable-5-2/high', 'void': True},
                    {'n': 2, 'at': '2026-11-28T00:12:00Z', 'kind': 'assignment', 'id': 'a1',
                     'void': False},
                ]),
            )
            for label, rows in bad_cases:
                with self.subTest(case=label):
                    self._write_entries(state_home, self.REPO_NS, 'bad-asg', rows)
                    with self.assertRaises(r.Problem) as err_bad:
                        r.read_folder_objective_binding(
                            self.REPO_NS, 'bad-asg', expected_worktree=self.ROOT, expected_run='run_asg1',
                            assignment='a1', state_home=state_home,
                        )
                    self.assertEqual(err_bad.exception.code, 'pod_assignment_records_invalid')
                    self.assertNotIn('secret-phrase-do-not-echo', str(err_bad.exception))
                    self.assertNotIn('injected later', str(err_bad.exception))


class ProviderRefusalRecordTests(unittest.TestCase):
    """Pod 0.23.36 provider-refused void and retry (hop) assignment_records parsing (issue #812, mocked)."""

    REFUSED = {
        'assignment': 'a2',
        'role': 'review',
        'profile': 'review-deep',
        'review_independence': 'cross_provider',
        'refusal': {
            'kind': 'provider_refusal',
            'task': 'task_2',
            'dispatch': 'ctx_2',
            'why': 'Codex content refusal',
        },
        'title': 'deep rev',
        'void': True,
        'requested_route': {
            'agent': 'codex',
            'model': 'gpt-6.2-sol',
            'effort': 'high',
            'fallback_tag': None,
        },
        'effective_route': {
            'agent': 'codex',
            'model': 'gpt-6.2-sol',
            'effort': 'high',
            'fallback_tag': 'cross_provider',
        },
        'events': [
            {'kind': 'dispatched', 'at': 1796406943, 'detail': 'deep rev'},
        ],
    }

    HOP = {
        'assignment': 'a3',
        'role': 'review',
        'profile': 'review-deep',
        'review_independence': 'cross_provider_fallback',
        'refusal_of': {
            'assignment': 'a2',
            'dispatch': 'ctx_2',
            'task': 'task_2',
        },
        'title': 'deep rev retry',
        'void': False,
        'requested_route': {
            'agent': 'claude',
            'model': 'claude-opus-5-5',
            'effort': 'high',
            'fallback_tag': None,
        },
        'effective_route': {
            'agent': 'claude',
            'model': 'claude-opus-5-5',
            'effort': 'high',
            'fallback_tag': 'cross_provider_fallback',
        },
        'events': [
            {'kind': 'dispatched', 'at': 1796406944, 'detail': 'deep rev retry'},
            {'kind': 'accepted', 'at': 1796406944, 'detail': 'read, succeeded'},
            {'kind': 'review_verdict', 'at': 1796406944, 'detail': 'pass'},
        ],
    }

    def _active_a1(self):
        route = {'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high', 'fallback_tag': None}
        return {
            'assignment': 'a1', 'role': 'implement', 'profile': 'build-deep', 'title': 'First',
            'void': False, 'requested_route': route, 'effective_route': route,
            'events': [{'kind': 'dispatched', 'at': 1796406900, 'detail': 'First'}],
        }

    def _detail(self, assignments, records):
        return {
            'objective': 'issue-812', 'state': 'open', 'run': 'run_812', 'branch': 'orca/wt',
            'assignments': assignments, 'assignment_records': records,
        }

    def _row(self, unaccepted=(('a1', 'task_1', 'ctx_1'),)):
        return r.Row(
            objective='issue-812', repository='j3w1/os',
            worktree='/home/j3w1/worktrees/os/wt', branch='orca/wt', run='run_812',
            pr=None, target='integration', opened='2026-12-04T18:00:00Z',
            unaccepted=unaccepted,
        )

    def test_live_review_refusal_exception_requires_the_exact_settled_source(self):
        refused = dict(self.REFUSED, refusal=dict(self.REFUSED['refusal'], why=None))
        active_hop = dict(self.HOP, events=self.HOP['events'][:1])
        row = self._row(unaccepted=(('a3', 'task_3', 'ctx_3'),))
        summaries = ['a2 review void (refused): deep rev', 'a3 review not read: deep rev retry']
        for label, sources, hop, exception in (
            ('matched', [refused], active_hop, 'provider_refusal'),
            ('multiline reason', [dict(refused, refusal=dict(refused['refusal'],
                why='Provider declined the request.\nThe reviewer sent no report.'))], active_hop, 'provider_refusal'),
            ('missing', [], active_hop, None),
            ('duplicate', [refused, refused], active_hop, None),
            ('different profile', [dict(refused, profile='review-fast')], active_hop, None),
            ('different dispatch', [refused], dict(active_hop, refusal_of=dict(
                active_hop['refusal_of'], dispatch='ctx_elsewhere')), None),
            ('different task', [refused], dict(active_hop, refusal_of=dict(
                active_hop['refusal_of'], task='task_elsewhere')), None),
            ('unsettled source', [dict(refused, void=False)], active_hop, None),
            ('no typed refusal', [{k: v for k, v in refused.items() if k != 'refusal'}], active_hop, None),
            ('no dispatch event', [dict(refused, effective_route=None, events=[])], active_hop, None),
        ):
            with self.subTest(label=label):
                records = [*sources, hop]
                local = r.assignment_roles_result(row, self._detail(summaries, records))
                batch = r.batch_assignment_roles_result(dataclasses.replace(row, assignment_records=tuple(records)),
                                                        row.repository)
                for result in (local, batch):
                    self.assertTrue(result.ok)
                    self.assertEqual(result.roles['a3'].get('reviewer_exception'), exception)

    def test_refused_summary_requires_typed_proof_even_without_observed_route(self):
        row = self._row(unaccepted=(('a2', 'task_2', 'ctx_2'),))
        summaries = ['a2 review void (refused): deep rev']
        refused = dict(self.REFUSED, effective_route=None, refusal=dict(self.REFUSED['refusal'], why=None))
        for records, evidence in (
            ([refused], r.AssignmentEvidence('absent', 'void')),
            ([dict(refused, refusal=None)], r.AssignmentEvidence('unavailable', 'record_state_contradiction')),
            ([], r.AssignmentEvidence('unavailable', 'assignment_record_missing')),
        ):
            with self.subTest(evidence=evidence):
                result = r.assignment_roles_result(row, self._detail(summaries, records))
                self.assertEqual(result.evidence['a2'], evidence)

    def test_pod_02336_real_refused_and_hop_samples_read_as_consistent(self):
        refused = copy.deepcopy(self.REFUSED)
        hop = copy.deepcopy(self.HOP)
        active = self._active_a1()

        # 1. Local status detail read with active a1 plus settled refused a2 and hop a3
        row = self._row()
        detail = self._detail(
            [
                'a1 implement not read: First',
                'a2 review void: deep rev',
                'a3 review accepted (read, succeeded): deep rev retry',
            ],
            [active, refused, hop],
        )
        res = r.assignment_roles_result(row, detail)
        self.assertTrue(res.ok)
        self.assertEqual(res.reason, 'ok')
        self.assertEqual(set(res.roles), {'a1'})
        self.assertEqual(res.evidence['a1'], r.AssignmentEvidence('positive', 'ok'))
        self.assertEqual(res.evidence['a2'], r.AssignmentEvidence('absent', 'void'))
        self.assertEqual(res.evidence['a3'], r.AssignmentEvidence('absent', 'accepted'))

        # 2. Stale pod.unaccepted still listing refused a2 with matching task/dispatch supersedes cleanly
        stale_row = self._row(unaccepted=(('a1', 'task_1', 'ctx_1'), ('a2', 'task_2', 'ctx_2')))
        res_stale = r.assignment_roles_result(stale_row, detail)
        self.assertTrue(res_stale.ok)
        self.assertEqual(res_stale.reason, 'ok')
        self.assertEqual(set(res_stale.roles), {'a1'})
        self.assertEqual(res_stale.evidence['a2'], r.AssignmentEvidence('absent', 'void'))

        # 3. Record carrying explicit matching task/dispatch and additive fields reads cleanly
        with_ids = dict(refused, task='task_2', dispatch='ctx_2', review_independence='any_future_value')
        hop_extra = dict(hop, refusal_of={'assignment': 'a2', 'extra': True})
        res_ids = r.assignment_roles_result(stale_row, self._detail(detail['assignments'], [active, with_ids, hop_extra]))
        self.assertTrue(res_ids.ok)
        self.assertEqual(res_ids.evidence['a2'], r.AssignmentEvidence('absent', 'void'))
        self.assertEqual(res_ids.evidence['a3'], r.AssignmentEvidence('absent', 'accepted'))

        # 4. Batch inventory read accepts both verbatim samples
        batch_row = dataclasses.replace(row, assignment_records=(active, refused, hop))
        batch_res = r.batch_assignment_roles_result(batch_row, batch_row.repository)
        self.assertTrue(batch_res.ok)
        self.assertEqual(set(batch_res.roles), {'a1'})
        self.assertEqual(batch_res.evidence['a2'], r.AssignmentEvidence('absent', 'void'))
        self.assertEqual(batch_res.evidence['a3'], r.AssignmentEvidence('absent', 'accepted'))

    def test_batch_settled_refusal_checks_explicit_ids(self):
        row = self._row()
        refused = dict(self.REFUSED, task='task_2', dispatch='ctx_2')
        for record, expected in (
            (refused, r.AssignmentEvidence('absent', 'void')),
            (dict(refused, task='task_other'), r.AssignmentEvidence('unavailable', 'record_state_contradiction')),
            (dict(refused, dispatch='ctx_other'), r.AssignmentEvidence('unavailable', 'record_state_contradiction')),
        ):
            with self.subTest(task=record['task'], dispatch=record['dispatch']):
                batch_row = dataclasses.replace(row, assignment_records=(self._active_a1(), record))
                self.assertEqual(
                    r.batch_assignment_roles_result(batch_row, row.repository).evidence['a2'], expected,
                )

    def test_refused_void_negative_cases_and_bounds_are_rejected(self):
        active = self._active_a1()
        row = self._row()
        stale_row = self._row(unaccepted=(('a1', 'task_1', 'ctx_1'), ('a2', 'task_2', 'ctx_2')))
        lines = ['a1 implement not read: First', 'a2 review void: deep rev']

        def mutated(**changes):
            rec = copy.deepcopy(self.REFUSED)
            rec.update(changes)
            return rec

        def with_refusal(**changes):
            rec = copy.deepcopy(self.REFUSED)
            rec['refusal'].update(changes)
            return rec

        no_refusal = copy.deepcopy(self.REFUSED)
        del no_refusal['refusal']

        cases = (
            ('void_with_route_no_refusal', row, no_refusal, 'record_state_contradiction'),
            ('refusal_none', row, mutated(refusal=None), 'record_state_contradiction'),
            ('refusal_not_dict', row, mutated(refusal=['provider_refusal']), 'record_state_contradiction'),
            ('refusal_wrong_kind', row, with_refusal(kind='content_refusal'), 'record_state_contradiction'),
            ('refusal_empty_task', row, with_refusal(task=''), 'record_state_contradiction'),
            ('refusal_empty_dispatch', row, with_refusal(dispatch=''), 'record_state_contradiction'),
            ('refusal_why_wrong_type', row, with_refusal(why=['reason']), 'record_state_contradiction'),
            ('refusal_task_overlong', row, with_refusal(task='t' * 129), 'record_state_contradiction'),
            ('refusal_dispatch_overlong', row, with_refusal(dispatch='d' * 129), 'record_state_contradiction'),
            ('refusal_mismatched_record_task', row, mutated(task='task_other'), 'record_state_contradiction'),
            ('refusal_mismatched_record_dispatch', row, mutated(dispatch='ctx_other'), 'record_state_contradiction'),
            ('refusal_mismatched_expected_dispatch', stale_row, with_refusal(dispatch='ctx_other'), 'record_state_contradiction'),
            ('refusal_mismatched_expected_task', stale_row, with_refusal(task='task_other'), 'record_state_contradiction'),
            ('refused_with_accepted_event', row, mutated(events=[
                {'kind': 'dispatched', 'at': 1796406943, 'detail': 'deep rev'},
                {'kind': 'accepted', 'at': 1796406945, 'detail': 'read, succeeded'},
            ]), 'record_state_contradiction'),
            ('refused_with_accepted_flag', row, mutated(accepted=True), 'record_state_contradiction'),
            ('refused_missing_dispatched_event', row, mutated(events=[]), 'record_dispatched_missing'),
            ('refused_bad_dispatched_at_zero', row, mutated(
                events=[{'kind': 'dispatched', 'at': 0, 'detail': 'deep rev'}],
            ), 'record_events_invalid'),
            ('refused_bad_dispatched_at_bool', row, mutated(
                events=[{'kind': 'dispatched', 'at': True, 'detail': 'deep rev'}],
            ), 'record_events_invalid'),
            ('refused_duplicate_dispatched_event', row, mutated(events=[
                {'kind': 'dispatched', 'at': 1796406943, 'detail': 'deep rev'},
                {'kind': 'dispatched', 'at': 1796406944, 'detail': 'deep rev'},
            ]), 'record_events_invalid'),
            ('refused_malformed_route_unknown_agent', row, mutated(
                effective_route={'agent': 'unknown', 'model': 'm', 'effort': 'high'},
            ), 'record_route_invalid'),
            ('refused_malformed_route_extra_key', row, mutated(
                effective_route={'agent': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'high', 'extra': 1},
            ), 'record_route_invalid'),
            ('refused_malformed_route_non_dict', row, mutated(effective_route='codex/gpt-6.2-sol/high'), 'record_route_invalid'),
        )

        for label, target_row, bad_rec, expected_reason in cases:
            with self.subTest(case=label):
                res = r.assignment_roles_result(target_row, self._detail(lines, [active, bad_rec]))
                self.assertEqual(res.evidence['a2'], r.AssignmentEvidence('unavailable', expected_reason))

    def test_assignment_roles_maps_validated_ui_design_profile_to_designer_and_investigate_to_scout(self):
        route = {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'high'}
        build_route = {'agent': 'antigravity', 'model': 'gemini-4-neon', 'effort': 'high'}
        row = r.Row(
            objective='issue-861', repository='j3w1/os',
            worktree='/home/j3w1/worktrees/os/agents-workers-861', branch='orca/agents-workers-861',
            run='run_861', pr=None, target='integration', opened='2026-12-06T06:05:55Z',
            unaccepted=(
                ('a1', 'task_1', 'ctx_1'),
                ('a2', 'task_2', 'ctx_2'),
                ('a3', 'task_3', 'ctx_3'),
                ('a4', 'task_4', 'ctx_4'),
                ('a5', 'task_5', 'ctx_5'),
                ('a6', 'task_6', 'ctx_6'),
            ),
            assignment_records=(
                {'assignment': 'a1', 'role': 'implement', 'profile': 'ui-design', 'title': 'Design cards',
                 'void': False, 'requested_route': route, 'effective_route': route,
                 'events': [{'kind': 'dispatched', 'at': 1796537220, 'detail': 'Design cards'}]},
                {'assignment': 'a2', 'role': 'implement', 'profile': 'build-deep', 'title': 'Build merge',
                 'void': False, 'requested_route': build_route, 'effective_route': build_route,
                 'events': [{'kind': 'dispatched', 'at': 1796537221, 'detail': 'Build merge'}]},
                {'assignment': 'a3', 'role': 'implement', 'profile': 'ui-light', 'title': 'Light restyle',
                 'void': False, 'requested_route': route, 'effective_route': route,
                 'events': [{'kind': 'dispatched', 'at': 1796537222, 'detail': 'Light restyle'}]},
                {'assignment': 'a4', 'role': 'investigate', 'profile': 'scout-deep', 'title': 'Probe map',
                 'void': False, 'requested_route': build_route, 'effective_route': build_route,
                 'events': [{'kind': 'dispatched', 'at': 1796537223, 'detail': 'Probe map'}]},
                {'assignment': 'a5', 'role': 'review', 'profile': 'ui-design', 'title': 'Review design',
                 'void': False, 'requested_route': route, 'effective_route': route,
                 'events': [{'kind': 'dispatched', 'at': 1796537224, 'detail': 'Review design'}]},
                {'assignment': 'a6', 'role': 'implement', 'profile': ['bad'], 'title': 'Invalid profile type',
                 'void': False, 'requested_route': route, 'effective_route': route,
                 'events': [{'kind': 'dispatched', 'at': 1796537225, 'detail': 'Invalid profile type'}]},
            ),
        )
        detail = {
            'objective': row.objective, 'state': 'open', 'run': row.run, 'branch': row.branch,
            'assignments': [
                'a1 implement running: Design cards',
                'a2 implement running: Build merge',
                'a3 implement running: Light restyle',
                'a4 investigate running: Probe map',
                'a5 review running: Review design',
                'a6 implement running: Invalid profile type',
            ],
            'assignment_records': list(row.assignment_records),
        }
        for mode, res in (
            ('detail', r.assignment_roles_result(row, detail)),
            ('batch', r.batch_assignment_roles_result(row, 'j3w1/os')),
        ):
            with self.subTest(mode=mode):
                self.assertTrue(res.ok)
                self.assertEqual(res.roles['a1']['role'], 'designer')
                self.assertEqual(res.roles['a2']['role'], 'implementer')
                self.assertEqual(res.roles['a3']['role'], 'implementer')
                self.assertEqual(res.roles['a4']['role'], 'scout')
                self.assertEqual(res.roles['a5']['role'], 'reviewer')
                # Malformed profile fails closed as assignment_record_invalid and never maps to designer.
                self.assertEqual(res.roles['a6']['role'], 'implementer')
                self.assertTrue(res.roles['a6'].get('assignment_record_invalid'))


class StreamingObjectiveLogAndWaitContractTests(unittest.TestCase):
    """a4.10 (zero-byte & >2 MiB streaming logs, O_NOFOLLOW/ownership) and a4.11 (private-use Unicode waits)."""

    def test_streaming_reads_handle_zero_byte_and_multi_mb_logs_and_refuse_symlinks(self):
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / 'objectives'
            ns = root / 'j3w1--os'
            ns.mkdir(parents=True)

            # 1. Legitimate zero-byte file left by a refused `pod open` is skipped cleanly without error.
            (ns / 'empty-refused.jsonl').write_bytes(b'')

            # 2. Real-size >2 MiB ledger (>LIMIT) streams cleanly with bounded memory and folds all fields.
            big_path = ns / 'issue-875.jsonl'
            pad_text = 'x' * 4096
            lines = [
                json.dumps({
                    'n': 0, 'at': '2026-12-06T01:00:00Z', 'kind': 'objective', 'id': 'issue-875',
                    'repository': 'j3w1/os', 'worktree': '/home/j3w1/worktrees/os/pes-sweep-875',
                    'branch': 'orca/pes-sweep-875', 'run': 'run_big875', 'target': 'integration',
                    'source': {'kind': 'issue', 'repository': 'j3w1/os', 'number': 875, 'title': 'PES #875'},
                }),
                json.dumps({'n': 1, 'at': '2026-12-06T01:01:00Z', 'kind': 'criterion', 'id': 'c1', 'state': 'met'}),
                json.dumps({
                    'n': 2, 'at': '2026-12-06T01:02:00Z', 'kind': 'assignment', 'id': 'a1',
                    'role': 'implement', 'task': 'task_1', 'dispatch': 'ctx_1',
                }),
                json.dumps({
                    'n': 3, 'at': '2026-12-06T01:03:00Z', 'kind': 'fact', 'fact': 'result',
                    'assignment': 'a1', 'decision': 'integrated', 'outcome': 'succeeded',
                }),
            ]
            # Append ~2.6 MiB of unrelated note facts so the file exceeds `r.LIMIT` (2 MiB).
            for idx in range(660):
                lines.append(json.dumps({
                    'n': idx + 4, 'at': '2026-12-06T01:04:00Z', 'kind': 'fact', 'fact': 'note', 'text': pad_text,
                }))
            big_raw = ('\n'.join(lines) + '\n{"n":999,"kind":"fact"').encode('utf-8')
            self.assertGreater(len(big_raw), r.LIMIT)
            big_path.write_bytes(big_raw)

            folded_list, problems = r.read_all_objective_logs(root, owner_uid=os.getuid())
            self.assertEqual(problems, [])
            self.assertEqual(len(folded_list), 1)
            rec = folded_list[0]
            self.assertEqual(rec['objective'], 'issue-875')
            self.assertEqual(rec['state'], 'open')
            self.assertTrue(rec['criteria_all_met'])
            self.assertEqual(rec['unsettled_assignments'], [])
            self.assertEqual(len(rec['accepted_dispatches']), 1)
            self.assertEqual(rec['accepted_dispatches'][0]['dispatch'], 'ctx_1')
            self.assertEqual(rec['source']['number'], 875)

            # Direct read_objective_log also supports >2 MiB logs and allow_empty=True for zero-byte.
            single = r.read_objective_log(root, 'j3w1--os', 'issue-875', owner_uid=os.getuid())
            self.assertEqual(single['objective'], 'issue-875')
            self.assertIsNone(r.read_objective_log(root, 'j3w1--os', 'empty-refused',
                                                   owner_uid=os.getuid(), allow_empty=True))

            # 3. Wrong owner UID fails closed.
            _, wrong_owner_probs = r.read_all_objective_logs(root, owner_uid=os.getuid() + 1)
            self.assertTrue(any(p['objective'] == 'issue-875' and p['code'] == 'pod_log_unreadable'
                                for p in wrong_owner_probs))

            # 4. Symlinked log fails closed via O_NOFOLLOW.
            (ns / 'symlinked-obj.jsonl').symlink_to(big_path)
            _, sym_probs = r.read_all_objective_logs(root, owner_uid=os.getuid())
            self.assertTrue(any(p['objective'] == 'symlinked-obj' and p['code'] == 'pod_log_unreadable'
                                for p in sym_probs))

    def test_private_use_unicode_wait_values_and_refusal_unwrap(self):
        # a4.11: Private-use Unicode (category Co, e.g. U+E000 / U+F8FF) is accepted; whitespace & Cc/Cf/Cs rejected.
        self.assertTrue(r._wait_value('v\ue000r1'))
        self.assertTrue(r._wait_value('tag\uf8ff9'))
        for bad in ('', 'has space', 'line1\nline2', 'ctrl\x07x', 'bidi\u202ex', 'x' * 121):
            self.assertFalse(r._wait_value(bad), msg=f'expected reject for {bad!r}')
        self.assertEqual(
            r.unwrap_refusal(2, json.dumps({'refused': {'code': 'pod_locked', 'message': 'busy'}})),
            ('pod_locked', 'busy'),
        )
        self.assertIsNone(r.unwrap_refusal(0, '{"ok": true}'))


if __name__ == '__main__':
    unittest.main()
