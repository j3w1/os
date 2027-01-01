"""Clipboard routing and owner-command preservation; no real clipboard or service."""
import os
import pathlib
import tempfile
import unittest
from unittest.mock import patch

import support
import om_codex_clipboard as clipboard
import om_orca as orca


class ClipboardRoutingTests(unittest.TestCase):
    def setUp(self):
        self.environment={'DISPLAY':':99','WAYLAND_DISPLAY':'virtual',
                          'ORCA_TERMINAL_HANDLE':'fixture-terminal','PATH':'fixture-path',
                          'CODEX_HOME':'fixture-profile','MODEL_SETTING':'unchanged'}
        self.cgroup='0::/om.slice/om-workloads.slice/orca-serve.service'

    def test_interactive_headless_orca_loses_only_display_variables(self):
        for args in ([],['resume','fixture'],['fork','fixture'],['-m','gpt-6-sol'],
                     ['-c','model=fixture','--sandbox','read-only','fork','fixture']):
            with self.subTest(args=args):
                result=clipboard.launch_environment(self.environment,args,self.cgroup)
                expected={k:v for k,v in self.environment.items()
                          if k not in ('DISPLAY','WAYLAND_DISPLAY')}
                expected.update(OM_CODEX_SERVER_DISPLAY=':99',OM_CODEX_SERVER_WAYLAND_DISPLAY='virtual')
                self.assertEqual(result,expected)
                self.assertIn('DISPLAY',self.environment,'do not mutate the caller snapshot')

    def test_local_gui_other_services_and_unmarked_shells_keep_displays(self):
        for environment,cgroup in ((self.environment,'0::/user.slice/gui'),
                                   (self.environment,'0::/orca-serve.service-other'),
                                   ({k:v for k,v in self.environment.items()
                                     if k!='ORCA_TERMINAL_HANDLE'},self.cgroup)):
            self.assertEqual(clipboard.launch_environment(environment,[],cgroup),environment)

    def test_api_batch_login_and_version_commands_keep_their_environment(self):
        for args in (['app-server'],['exec-server'],['review','fixture'],['exec','fixture'],
                     ['doctor'],['queue','fixture'],['login','status'],['--version'],
                     ['-c','model=fixture','app-server'],['--profile=fixture','mcp-server'],
                     ['-a','never','exec','fixture'],['--local-provider','ollama','exec','fixture'],
                     ['-i','a.png','--model','fixture','exec','fixture']):
            with self.subTest(args=args):
                self.assertEqual(clipboard.launch_environment(self.environment,args,self.cgroup),
                                 self.environment)

    def test_image_values_follow_the_native_clap_global_option(self):
        # Native0.157.1 --help probes show that these subcommand-looking values
        # are consumed by the global image option, not dispatched as exec.
        for args in (['-i','a.png','exec'],['-i','a.png','b.png','exec']):
            with self.subTest(args=args):self.assertTrue(clipboard.interactive(args))
        for args in (['--image=a.png','exec'],['-ia.png','exec'],['-i=a.png','exec']):
            with self.subTest(args=args):self.assertFalse(clipboard.interactive(args))
        self.assertFalse(clipboard.interactive(['exec','-i','a.png','b.png']))

    def test_descendant_mask_is_recoverable_not_automatically_restored(self):
        daemon=clipboard.launch_environment(self.environment,[],self.cgroup)
        tool=dict(daemon)
        self.assertNotIn('DISPLAY',tool)
        self.assertEqual(tool['OM_CODEX_SERVER_DISPLAY'],self.environment['DISPLAY'])
        tool['DISPLAY']=tool['OM_CODEX_SERVER_DISPLAY']
        self.assertEqual(tool['DISPLAY'],':99')
        self.assertNotIn('DISPLAY',daemon,'explicit tool restoration does not change its parent')
        api=clipboard.launch_environment(self.environment,['app-server'],self.cgroup)
        self.assertIn('DISPLAY',api,'direct API invocation retains its own environment')

    def test_main_preserves_arguments_and_authentication_environment(self):
        arguments=['codex','--model','fixture-model','resume','fixture-session']
        original=pathlib.Path('/fixture/codex')
        class Transferred(Exception):pass
        with patch.dict(os.environ,self.environment,clear=True), \
             patch.object(clipboard.sys,'argv',arguments), \
             patch.object(clipboard,'delegate',return_value=original), \
             patch.object(pathlib.Path,'read_text',return_value=self.cgroup), \
             patch.object(clipboard.os,'execve',side_effect=Transferred) as execute:
            with self.assertRaises(Transferred):clipboard.main()
        command,argv,environment=execute.call_args.args
        self.assertEqual(command,original)
        self.assertEqual(argv,[str(original),*arguments[1:]])
        self.assertEqual(environment['CODEX_HOME'],'fixture-profile')
        self.assertNotIn('DISPLAY',environment)


class InstalledAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temporary=tempfile.TemporaryDirectory();self.addCleanup(self.temporary.cleanup)
        self.home=pathlib.Path(self.temporary.name)
        self.adapter=self.home/'kit/orca-terminal/codex'
        self.adapter.parent.mkdir(parents=True)
        lib=self.home/'kit/lib';lib.mkdir()
        self.adapter.write_bytes((support.ROOT/'kit/orca-terminal/codex').read_bytes());self.adapter.chmod(0o755)
        (lib/'om_codex_clipboard.py').write_bytes(pathlib.Path(clipboard.__file__).read_bytes())
        self.owner=self.home/'owner-bin';self.owner.mkdir()
        self.tool=self.owner/'codex'
        self.tool.write_text('#!/usr/bin/python3\nimport json,os,sys\n'
                             'print(json.dumps({"arguments":sys.argv[1:],"home":os.environ.get("HOME"),'
                             '"codex_home":os.environ.get("CODEX_HOME"),"claude_dir":os.environ.get("CLAUDE_CONFIG_DIR"),'
                             '"display":os.environ.get("DISPLAY"),"version":"one"}))\n')
        self.tool.chmod(0o755)
        self.environment=dict(os.environ,HOME=str(self.home),CODEX_HOME=str(self.home/'codex-state'),
                              CLAUDE_CONFIG_DIR=str(self.home/'claude-state'),DISPLAY=':99',
                              PATH=str(self.adapter.parent)+os.pathsep+str(self.owner)+os.pathsep+'/usr/bin')

    def invoke(self,command):
        import json,subprocess
        completed=subprocess.run(['/usr/bin/bash','-c',command],env=self.environment,text=True,capture_output=True,check=True)
        return json.loads(completed.stdout)

    def test_native_command_function_and_exec_both_reach_the_current_owner_tool(self):
        # Orca's native function runs prepare-codex, adds --no-daemon, then uses command codex.
        # A CE shell function would be bypassed; the installed single-command adapter is not.
        for command in ('function codex { command codex --no-daemon "$@"; }; codex --version',
                        'exec codex --version'):
            before=self.tool.read_bytes()
            result=self.invoke(command)
            self.assertEqual(result['home'],str(self.home))
            self.assertEqual(result['codex_home'],self.environment['CODEX_HOME'])
            self.assertEqual(result['claude_dir'],self.environment['CLAUDE_CONFIG_DIR'])
            self.assertEqual(result['display'],':99','version/API commands keep their environment')
            self.assertEqual(self.tool.read_bytes(),before,'no owner launcher is overwritten')
        self.tool.write_text(self.tool.read_text().replace('"one"','"two"'))
        self.assertEqual(self.invoke('codex --version')['version'],'two','no refresh or service restart')

    def test_adapter_and_old_copied_shims_are_skipped_without_a_preserved_tool_copy(self):
        stale=self.home/'old-bin';stale.mkdir()
        (stale/'codex').write_bytes(pathlib.Path(clipboard.__file__).read_bytes());(stale/'codex').chmod(0o755)
        environment={'PATH':os.pathsep.join(map(str,(self.adapter.parent,stale,self.owner)))}
        self.assertEqual(clipboard.delegate(self.adapter,environment),self.tool)
        self.assertFalse((self.adapter.parent/'.om-codex-original').exists())

    def test_orca_scope_is_independent_of_native_command_shape(self):
        env=dict(self.environment,ORCA_TERMINAL_HANDLE='fixture')
        with patch.object(clipboard.pathlib.Path,'read_text',return_value='0::/om.slice/om-workloads.slice/orca-serve.service'), \
             patch.object(clipboard.os,'execve') as execute, patch.dict(os.environ,env,clear=True), \
             patch.object(clipboard.sys,'argv',[str(self.adapter),'--no-daemon','resume','fixture']):
            clipboard.main()
        called=execute.call_args.args
        self.assertEqual(called[0],self.tool)
        self.assertNotIn('DISPLAY',called[2])
        self.assertEqual(called[2]['OM_CODEX_SERVER_DISPLAY'],':99')
        self.assertEqual(called[1][1:],['--no-daemon','resume','fixture'])


if __name__=='__main__':unittest.main()
