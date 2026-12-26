"""The Concierge MCP publishes fixed record/handover tools and cannot run legacy operations."""
import support
import importlib.machinery
import importlib.util
import pathlib
import re
import unittest
from unittest.mock import patch

def load_server():
    path = pathlib.Path(__file__).resolve().parents[1] / 'kit/bin/ce-hermes-mcp'
    loader = importlib.machinery.SourceFileLoader('concierge_mcp', str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class ConciergeToolsTests(unittest.TestCase):
    def setUp(self):
        self.server = load_server()

    def call(self, name, arguments=None):
        return self.server.answer({'id': 1, 'method': 'tools/call',
            'params': {'name': name, 'arguments': arguments or {}}})

    def test_removed_execution_tools_refuse_before_transport(self):
        removed = {
            'admin_request': {'capability': 'dev.host.check', 'args': {}, 'client_ref': 'probe-1'},
            'admin_run': {'argv': ['true'], 'client_ref': 'run-1'},
            'admin_cancel': {'op': 'op-' + '1' * 12},
            'admin_stop': {'reason': 'Stop now'},
            'admin_resume': {'reason': 'Resume'},
            'admin_resolve': {'op': 'op-' + '1' * 12, 'outcome': 'failed', 'evidence': 'Recorded refusal'},
            'task_ensure': {'project': 'os', 'task': 'probe'},
            'observe_host': {},
        }
        for tool, arguments in removed.items():
            with self.subTest(tool=tool), patch.object(self.server, 'send', return_value={'ok': True}) as send:
                self.assertTrue(self.call(tool, arguments)['isError'])
                send.assert_not_called()

    def test_tool_list_has_only_fixed_handover_and_record_read_tools(self):
        tools = self.server.answer({'id': 1, 'method': 'tools/list'})['tools']
        self.assertEqual({row['name'] for row in tools}, {
            'work_handover', 'work_how_decided', 'work_overview', 'work_decisions',
            'admin_capabilities', 'admin_operations'})
        self.assertTrue(all('capability' not in row['inputSchema']['properties'] for row in tools))

    def test_private_legacy_dispatch_is_also_refused(self):
        with patch.object(self.server, 'send', return_value={'ok': True}) as send:
            self.assertTrue(self.server.governed_call('admin_request',
                {'capability': 'owner.exec', 'args': {'argv': ['true']}, 'client_ref': 'private-1'})['isError'])
            with self.assertRaises(ValueError):
                self.server.broker('observe.host', {})
            send.assert_not_called()

    def test_record_reads_cannot_wait_on_an_operation(self):
        tools = {row['name']: row for row in self.server.tools()}
        self.assertNotIn('wait_seconds', tools['admin_operations']['inputSchema']['properties'])
        with patch.object(self.server, 'send', return_value={'ok': True}) as send:
            self.assertTrue(self.call('admin_operations', {'wait_seconds': 30})['isError'])
            send.assert_not_called()

    def test_schema_uses_ecma_end_anchor_for_compiled_python_patterns(self):
        pattern = self.server.ecma(re.compile(r'T[1-9][0-9]*\Z'))
        self.assertEqual(pattern, '^(?:T[1-9][0-9]*)$')
        self.assertNotIn(r'\Z', pattern)


if __name__ == '__main__':
    unittest.main()
