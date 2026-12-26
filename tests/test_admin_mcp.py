"""Concierge MCP: six fixed tools, source-bound handover, schema and private refusals.

Typed operation/source/secret-stdin/lifecycle checks now use the caller endpoint
and existing family suites. Historical guide and fresh result-contract checks
remain here; no native tool, provider or live broker is invoked.
"""
from importlib import machinery, util
import json
import pathlib
import re
import tempfile
import unittest
from unittest.mock import patch

import support  # noqa: F401
from support import ROOT
import ce_admin
import ce_admin_capabilities as caps
import ce_core as c
import ce_hermes_paths as hp
from ce_dev import model


def setUpModule():
    p = patch.object(hp, 'GUIDE_SOURCE', ROOT / 'kit/templates/hermes-seed/skills/ce-operator')
    p.start()
    unittest.addModuleCleanup(p.stop)


def load(name):
    loader = machinery.SourceFileLoader(name.replace('-', '_'), str(ROOT / 'kit/bin' / name))
    spec = util.spec_from_loader(loader.name, loader)
    module = util.module_from_spec(spec)
    loader.exec_module(module)
    return module


mcp = load('ce-hermes-mcp')
CTX = {'projects': {'os', 'example.com'}, 'policy': dict(ce_admin.POLICY_DEFAULT)}
OP = 'op-0123456789ab'
TELEGRAM = {'kind': 'telegram'}
#: A GitHub source as Hermes cites it: a comment by its id, with the content digest github.read reported.
GITHUB = {'kind': 'github', 'repo': 'j3w1/os', 'object': 'issue_comment', 'id': 3141,
          'content_sha256': 'c' * 64, 'updated_at': '2026-10-05T09:00:00Z'}

NOTE = {'summary': 'Please handle this exact request.', 'owner_words': 'Please handle this exact request.',
        'kind': 'new-task', 'references': [], 'source': TELEGRAM, 'client_ref': 'handover-1'}
CALLS = (
    ('work_handover', NOTE, {'v': 3, 'capability': 'work.handover',
        'args': {k: v for k, v in NOTE.items() if k not in ('source', 'client_ref')},
        'source': TELEGRAM, 'client_ref': 'handover-1'}),
    ('work_how_decided', {'summary': 'Why this design?', 'project': 'os',
        'source': TELEGRAM, 'client_ref': 'explain-1'}, {'v': 3, 'capability': 'work.how_decided',
        'args': {'summary': 'Why this design?', 'project': 'os'},
        'source': TELEGRAM, 'client_ref': 'explain-1'}),
    ('work_overview', {}, {'v': 3, 'capability': 'work.overview', 'args': {}}),
    ('work_decisions', {'project': 'os'},
        {'v': 3, 'capability': 'work.decisions', 'args': {'project': 'os'}}),
    ('admin_capabilities', {}, {'v': 3, 'capability': 'admin.capabilities', 'args': {}}),
    ('admin_operations', {'op': OP}, {'v': 3, 'capability': 'admin.ops', 'args': {'op': OP}}),
)


def call(name, arguments):
    return mcp.answer({'id': 9, 'method': 'tools/call', 'params': {'name': name, 'arguments': arguments}})


def listed():
    return {t['name']: t for t in mcp.answer({'id': 2, 'method': 'tools/list'})['tools']}


class GovernedRequestTests(unittest.TestCase):
    def test_each_tool_sends_exactly_its_documented_v3_request(self):
        self.assertEqual({name for name, _, _ in CALLS}, set(mcp.GOVERNED))
        self.assertEqual({row[0] for row in mcp.GOVERNED.values()}, caps.HERMES_CAPABILITIES)
        for name, arguments, want in CALLS:
            with self.subTest(name=name), patch.object(mcp, 'send', return_value={'ok': True}) as send:
                out = call(name, dict(arguments))
            send.assert_called_once_with(want)
            self.assertFalse(out['isError'])

    def test_every_request_is_one_admission_accepts_in_shape(self):
        for name, _, req in CALLS:
            with self.subTest(name):
                c.checked_keys(req, {'v', 'capability'}, {'args', 'client_ref', 'source'})
                self.assertEqual(req['v'], 3)
                caps.get(req['capability']).validate(req['args'], CTX)
                self.assertIn(req['capability'], caps.HERMES_CAPABILITIES)

    def test_source_and_client_ref_pass_through_unchanged_and_never_become_inputs(self):
        original = dict(NOTE, source=GITHUB)
        req = mcp.governed_request('work_handover', original)
        self.assertEqual(req['source'], GITHUB)
        self.assertEqual(req['client_ref'], 'handover-1')
        self.assertNotIn('source', req['args'])
        self.assertNotIn('client_ref', req['args'])
        self.assertEqual(original, dict(NOTE, source=GITHUB))
        self.assertEqual(req, mcp.governed_request('work_handover', original))

    def test_an_unknown_input_is_refused_never_dropped(self):
        for name, arguments, _ in CALLS:
            for key in ('capability', 'argv', 'ephemeral', 'force', 'role', 'approved', 'wait_seconds'):
                with self.subTest(name=name, key=key), patch.object(mcp, 'send') as send:
                    self.assertTrue(call(name, dict(arguments, **{key: 'claim'}))['isError'])
                send.assert_not_called()

    def test_a_reference_is_required_and_repeated_calls_keep_it(self):
        for field in ('owner_words', 'kind', 'references', 'source', 'client_ref'):
            args = {k: v for k, v in NOTE.items() if k != field}
            with self.subTest(field), patch.object(mcp, 'send') as send:
                self.assertTrue(call('work_handover', args)['isError'])
                send.assert_not_called()
        for reference in ('', 'bad ref', 'x' * 65, 7):
            with self.subTest(reference), patch.object(mcp, 'send') as send:
                self.assertTrue(call('work_handover', dict(NOTE, client_ref=reference))['isError'])
                send.assert_not_called()

    def test_removed_public_and_private_tools_never_reach_the_socket(self):
        retired = {'admin_request', 'admin_run', 'admin_stop', 'admin_resume', 'admin_cancel', 'admin_resolve'}
        retired |= {hp.tool_name(action) for action in hp.ACTIONS}
        self.assertFalse(retired & set(listed()))
        with patch.object(mcp, 'send', side_effect=AssertionError('removed tool sent an operation')):
            for name in retired:
                with self.subTest(name):
                    self.assertTrue(call(name, {'capability': 'owner.exec', 'argv': ['id'], 'source': TELEGRAM})['isError'])
                    with self.assertRaises(ValueError):
                        mcp.governed_request(name, {})
            for action in hp.ACTIONS:
                with self.subTest(action), self.assertRaises(ValueError):
                    mcp.broker(action, {})

    def test_shared_allowlist_is_enforced_at_call_time(self):
        with patch.object(caps, 'HERMES_CAPABILITIES', frozenset()), patch.object(mcp, 'send') as send:
            self.assertEqual(listed(), {})
            self.assertTrue(call('work_overview', {})['isError'])
            with self.assertRaises(ValueError):
                mcp.governed_request('work_overview', {})
        send.assert_not_called()


class GovernedSchemaTests(unittest.TestCase):
    def test_schemas_refuse_unknown_inputs_and_follow_the_table(self):
        tools = listed()
        for name, (capability, read_only, _, _) in mcp.GOVERNED.items():
            schema = tools[name]['inputSchema']
            inputs = {k: spec for k, spec in caps.get(capability).inputs.items() if k != 'wait_seconds'}
            with self.subTest(name):
                self.assertIs(schema['additionalProperties'], False)
                self.assertEqual(set(schema['properties']), set(inputs) | (set() if read_only else {'source', 'client_ref'}))
                required = {k for k, f in inputs.items() if f.required}
                if not read_only:
                    required |= {'source', 'client_ref'}
                if capability == 'work.handover':
                    required |= {'owner_words', 'kind', 'references'}
                self.assertEqual(set(schema['required']), required)
                for prop in schema['properties'].values():
                    for pattern in (prop.get('pattern'), (prop.get('items') or {}).get('pattern')):
                        if pattern:
                            self.assertNotIn(chr(92) + 'Z', pattern, 'Python anchors cannot be exported as JSON Schema')
                            re.compile(pattern)
        pattern = re.compile(tools['work_handover']['inputSchema']['properties']['client_ref']['pattern'])
        self.assertTrue(pattern.fullmatch('act-0123456789abcdef'))
        self.assertFalse(pattern.fullmatch('bad ref!'))

    def test_change_tools_expose_source_and_client_ref_and_reads_do_not(self):
        for name, tool in listed().items():
            props, required = tool['inputSchema']['properties'], tool['inputSchema']['required']
            with self.subTest(name):
                if tool['annotations']['readOnlyHint']:
                    self.assertNotIn('source', props)
                    self.assertNotIn('client_ref', props)
                else:
                    self.assertEqual(props['source'], mcp.SOURCE_SCHEMA)
                    self.assertIn('source', required)
                    self.assertIn('client_ref', required)
        self.assertEqual(mcp.SOURCE_SCHEMA['properties']['kind']['enum'], list(ce_admin.SOURCE_KINDS))
        self.assertIs(mcp.SOURCE_SCHEMA['additionalProperties'], False)

    def test_only_reads_are_read_only_and_the_retired_tools_are_gone(self):
        tools = listed()
        self.assertEqual({n for n, t in tools.items() if t['annotations']['readOnlyHint']},
                         {'admin_capabilities', 'admin_operations', 'work_overview', 'work_decisions'})
        self.assertFalse(mcp.READ_ONLY, 'legacy probes are not record reads')
        self.assertEqual(set(tools), {name for name, _, _ in CALLS})

    def test_every_description_links_the_role_contract(self):
        for tool in listed().values():
            self.assertIn('docs/agents/ROLES.md', tool['description'])
            self.assertNotIn('admin_run', tool['description'])


class ContractTests(unittest.TestCase):
    def test_every_admin_result_names_the_release_and_guide_it_came_from(self):
        """A long chat keeps its first tool notes; the results it gets are always fresh."""
        from unittest.mock import patch
        root = pathlib.Path(mcp.__file__).resolve().parents[2]
        source = root / 'kit/templates/hermes-seed/skills/ce-operator'      # this tree's guide, never the machine's
        for reply in ({'ok': True, 'op': {}}, {'ok': False, 'error': 'stopped'}):
            with self.subTest(reply=reply), patch.object(mcp, 'send', return_value=dict(reply)), \
                    patch.object(mcp.hp, 'GUIDE_SOURCE', source):
                out = json.loads(mcp.governed_call('admin_capabilities', {})['content'][0]['text'])
            self.assertEqual(out['contract']['release'], (root / 'VERSION').read_text().strip())
            self.assertEqual(out['contract']['guide'], (source / 'SKILL.md').read_text().rstrip('\n').splitlines()[-1])
            self.assertRegex(out['contract']['catalog'], r'^[0-9a-f]{12}$')

    def test_every_tool_result_carries_the_contract_without_changing_the_broker_reply(self):
        reply = {'ok': True, 'result': {'observed': 'now'}}
        calls = [(n, a) for n, a, _ in CALLS]
        self.assertEqual({n for n, _ in calls}, set(listed()))
        for name, arguments in calls:
            with self.subTest(name=name), patch.object(mcp, 'send', return_value=reply):
                result = call(name, arguments)
            out = json.loads(result['content'][0]['text'])
            self.assertFalse(result['isError'])
            self.assertEqual(out.pop('contract'), caps.contract())
            self.assertEqual(out, reply)
            self.assertNotIn('contract', reply)

    def test_errors_and_broker_unavailable_replies_carry_the_contract(self):
        for name in ('admin_capabilities', 'work_overview', 'work_decisions', 'admin_operations'):
            with self.subTest(name=name), patch.object(mcp, 'send', return_value={'ok': False, 'error': 'scope'}):
                result = call(name, {})
                self.assertTrue(result['isError'])
                self.assertEqual(json.loads(result['content'][0]['text'])['contract'], caps.contract())
            for error in (OSError('no socket'), ValueError('bad reply')):
                with self.subTest(name=name, error=error), patch.object(mcp, 'send', side_effect=error):
                    result = call(name, {})
                out = json.loads(result['content'][0]['text'])
                self.assertTrue(result['isError'])
                self.assertEqual(out['error'], 'unavailable')
                self.assertEqual(out['contract'], caps.contract())
        with patch.object(mcp, 'send') as send:
            result = call('admin_request', {'extra': True})
        send.assert_not_called()
        self.assertEqual(json.loads(result['content'][0]['text'])['contract'], caps.contract())

    def test_non_object_tool_replies_and_unknown_tool_text_keep_their_shape(self):
        for name in ('admin_capabilities', 'work_overview'):
            with self.subTest(name=name), patch.object(mcp, 'send', return_value=['unexpected reply']):
                result = call(name, {})
            self.assertEqual(json.loads(result['content'][0]['text']), ['unexpected reply'])
            self.assertTrue(result['isError'])
        self.assertTrue(call('unknown_tool', {})['isError'])

    def test_contract_reads_changed_release_guide_and_catalog_in_one_process(self):
        from dataclasses import replace
        with tempfile.TemporaryDirectory() as folder:
            root = pathlib.Path(folder)
            version = root / 'VERSION'
            guide = root / 'SKILL.md'
            with patch.object(model, '__file__', str(root / 'kit/lib/ce_dev/model.py')), \
                    patch.object(hp, 'GUIDE_SOURCE', root), patch.object(mcp, 'send', return_value={'ok': True}):
                version.write_text('4.3.41\n')
                guide.write_text('---\nversion: 4.3.39\n---\n')
                first = json.loads(call('admin_capabilities', {})['content'][0]['text'])['contract']
                version.write_text('4.3.42\n')
                guide.write_text('---\nversion: 4.3.42\n---\n')
                changed = (replace(caps.CAPABILITIES[0], implemented=''),) + caps.CAPABILITIES[1:]
                with patch.object(caps, 'CAPABILITIES', changed):
                    second = json.loads(call('work_overview', {})['content'][0]['text'])['contract']
        self.assertEqual((first['release'], first['guide']), ('4.3.41', 'CE guide for omctl 4.3.39'))
        self.assertEqual((second['release'], second['guide']), ('4.3.42', 'CE guide for omctl 4.3.42'))
        self.assertNotEqual(first['catalog'], second['catalog'])


if __name__ == '__main__':
    unittest.main()
