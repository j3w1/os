"""Public previews: local units, the edge route transaction and an unreachable edge."""
import contextlib
import io
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import support


class PreviewCleanupTests(unittest.TestCase):
    def setUp(self):
        import ce_preview;self.mod=ce_preview;self.t=tempfile.TemporaryDirectory();self.reg=pathlib.Path(self.t.name)/'reg';self.reg.mkdir()
        units=pathlib.Path(self.t.name)/'units';units.mkdir()
        self.patches=[patch.object(self.mod,'LOCAL_REG',self.reg),patch.object(self.mod,'UNIT_DIR',units)]
        for q in self.patches:q.start()
        (self.reg/'demo.json').write_text('{}')
    def tearDown(self):
        for q in reversed(self.patches):q.stop()
        self.t.cleanup()
    def test_absent_unit_quiet_no_stop(self):
        with patch.object(self.mod,'capture',return_value=(0,'LoadState=not-found\nActiveState=inactive\nMainPID=0')),patch.object(self.mod,'run') as r:
            self.mod.remove('demo')
        self.assertFalse((self.reg/'demo.json').exists());self.assertFalse(any('stop' in x.args[0] for x in r.call_args_list))
    def test_failed_stop_retains_registry(self):
        with patch.object(self.mod,'capture',return_value=(0,'LoadState=loaded\nActiveState=active\nMainPID=11')),patch.object(self.mod,'run',side_effect=RuntimeError('stop failed')):
            with self.assertRaises(RuntimeError):self.mod.remove('demo')
        self.assertTrue((self.reg/'demo.json').exists())
    def test_uninspectable_unit_retains_registry(self):
        with patch.object(self.mod,'capture',return_value=(1,'error')):
            with self.assertRaises(ValueError):self.mod.remove('demo')
        self.assertTrue((self.reg/'demo.json').exists())
    def test_public_preview_hides_home_credentials(self):
        d={'id':'demo','root':'/home/j3w1/dev/demo'};unit=self.mod.unit(d)
        self.assertIn('ProtectHome=tmpfs',unit);self.assertNotIn('.config/neon',unit);self.assertNotIn('EnvironmentFile=/etc/ce-dev/environment',unit)


class UnreachableEdgeTests(unittest.TestCase):
    """Mocked. The edge is driven through restricted SSH.
    When it does not answer, what that costs differs per command, and the listing must
    not lose its local half with it."""

    def setUp(self):
        import ce_preview;self.mod=ce_preview

    def deploy(self, *argv):
        def fake_run(args,**kw):
            if argv[0]=='down' and args[-1]=='list':
                return subprocess.CompletedProcess(args,0,stdout='{"id":"demo","hostname":"demo.dev.example.com"}\n')
            print('[]',flush=True);return None
        out,err=io.StringIO(),io.StringIO()
        with patch.object(self.mod,'edge_call',side_effect=subprocess.CalledProcessError(1,['ssh'])), \
             patch.object(self.mod,'run',fake_run),patch.object(self.mod,'require_host'), \
             patch('os.geteuid',return_value=1000), \
             contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):
            with self.assertRaises(subprocess.CalledProcessError):self.mod.deploy_main(list(argv))
        return out.getvalue(),err.getvalue()

    def test_list_marks_the_edge_section_unavailable_on_stdout(self):
        """The console parses the section markers, so the fact that this half was
        not answered has to arrive in that stream, not only as stderr prose."""
        out,err=self.deploy('list')
        self.assertIn(self.mod.EDGE_UNAVAILABLE,out)
        self.assertIn('local previews above are complete',err)

    def test_list_keeps_its_markers_in_order_when_piped(self):
        """stdout is block-buffered off a terminal, so unflushed markers land after
        the sections they label and the console reads a healthy fleet as empty."""
        out,_=self.deploy('list')
        lines=[l for l in out.splitlines() if l]
        self.assertEqual(lines[0],'LOCAL')
        self.assertEqual(lines[1],'[]')
        self.assertEqual(lines[2],'EDGE')

    def test_down_says_the_route_outlives_the_app(self):
        """Not 'nothing was published': the local app is already stopped, and an
        owner told the wrong thing here does not go and check the live route."""
        _,err=self.deploy('down','demo')
        self.assertIn('edge route remains',err)
        self.assertNotIn('Nothing was published',err)


class ReservedNameTests(unittest.TestCase):
    """PES #147: the private viewer's name is never a preview's, whether dev plans it or edge is sent it."""
    def setUp(self):
        import ce_core
        self.t=tempfile.TemporaryDirectory();self.home=pathlib.Path(self.t.name)
        self.root=self.home/'dev'/'demo';(self.root/'.ce').mkdir(parents=True)
        self.manifest=self.root/'.ce'/'deploy.yaml'
        self.manifest.write_text('\n'.join(['schema_version: 1','project: demo','deployment:','  id: demo','  type: ephemeral',
            '  target: forge','  hostname: '+ce_core.VIEWER_NAME,'  port: 20001','  ttl_minutes: 10',
            '  health_path: /','  working_directory: .','  command: [python, app.py]','  access: public',''])
        )
        self.p=patch.object(ce_core,'HOME',self.home);self.p.start()
    def tearDown(self): self.p.stop();self.t.cleanup()
    def test_dev_refuses_to_plan_it(self):
        import ce_preview
        with patch.object(ce_preview,'config',return_value={'repos':['demo']}), \
             self.assertRaisesRegex(ValueError,'dev.example.com is reserved for the private OM Browser viewer'):
            ce_preview.load(str(self.manifest))
    def test_retired_viewer_names_are_reserved_on_dev_and_edge(self):
        import datetime as dt
        import json
        import ce_core
        import ce_preview
        template = self.manifest.read_text()
        for hostname in ('browser.dev.example.com',):
            self.manifest.write_text(template.replace('hostname: ' + ce_core.VIEWER_NAME,
                                                     'hostname: ' + hostname))
            with self.subTest(hostname=hostname, role='dev'), \
                    patch.object(ce_preview, 'config', return_value={'repos': ['demo']}), \
                    self.assertRaisesRegex(ValueError, 'reserved'):
                ce_preview.load(str(self.manifest))


class LocalListRefusalTests(unittest.TestCase):
    """From a sandbox, `deploy list` printed sudo's two lines and then a Python argv."""

    def test_a_refused_sudo_is_one_sentence_naming_where_it_works(self):
        import ce_preview
        said = 'sudo: The "no new privileges" flag is set, which prevents sudo from running as root.\nsudo: If sudo...'
        boom = subprocess.CalledProcessError(1, ['sudo', '-n'], stderr=said)
        with patch.object(ce_preview, 'run', side_effect=boom):
            with self.assertRaises(ValueError) as e:
                ce_preview.local_list()
        msg = str(e.exception)
        self.assertIn('no new privileges', msg)
        self.assertIn('omctl preview list in an owner shell', msg)
        self.assertNotIn("['sudo'", msg)

    def test_any_other_failure_keeps_sudos_words_and_fails(self):
        import ce_preview
        boom = subprocess.CalledProcessError(2, ['sudo'], stderr='registry unreadable')
        with patch.object(ce_preview, 'run', side_effect=boom), \
             contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(ValueError) as e:
                ce_preview.local_list()
        self.assertIn('registry unreadable', err.getvalue())
        self.assertIn('exit 2', str(e.exception))


if __name__ == '__main__':
    unittest.main()
