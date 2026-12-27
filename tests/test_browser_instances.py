"""The OM Browser instance registry (ce_browser_instances, PES #194), mocked: pure data, no machine state.

What must hold: main keeps every name and path it had before instances existed. The instance comes
only from an explicit `--instance NAME` (absent = main) and an unknown or repeated one is refused; templates render
every placeholder and refuse an unknown one.
"""
import pathlib
import base64
import contextlib
import dataclasses
import io
import json
import os
import tempfile
import zlib
from unittest.mock import AsyncMock, Mock, patch
import unittest

import support  # noqa: F401
import ce_browser_instances as I

class TemplateIsolationTests(unittest.TestCase):
    def test_main_controller_cannot_connect_to_admission(self):
        import shlex

        import ce_browser as B
        from ce_telegram_relay import CONTROL_GROUP
        from support import ROOT

        templates = ROOT / 'kit/templates'
        readers = {}
        for instance in (I.MAIN,):
            docs = B.documents(templates, 62.8, instance=instance)
            unit = docs['/etc/systemd/system/' + instance.unit_prefix + '-controller.service']
            self.assertNotIn('/run/ce-telegram/control.sock', unit)
            groups = {line.partition('=')[2] for line in unit.splitlines() if line.startswith('Group=')}
            for line in unit.splitlines():
                if line.startswith('SupplementaryGroups='):
                    groups.update(line.partition('=')[2].split())
            readers[instance.name] = groups

        self.assertNotIn(CONTROL_GROUP, readers['main'])
        socket = (templates / 'ce-gov-admission.socket').read_text().splitlines()
        self.assertIn('SocketGroup=' + CONTROL_GROUP, socket)
        self.assertIn('SocketMode=0660', socket)
        hooks = [shlex.split(line.partition('=')[2]) for line in socket if line.startswith('ExecStartPost=')]
        self.assertEqual(hooks, [])
    def test_every_main_template_retains_the_frozen_text_with_explicit_process_view_correction(self):
        from support import ROOT
        templates = ROOT / 'kit/templates'
        self.assertEqual({p.name for p in templates.glob('ce-browser*')}, set(FROZEN_MAIN_TEXT))
        for name, expected in FROZEN_MAIN_TEXT.items():
            with self.subTest(template=name):
                expected = (expected
                            .replace('/usr/local/lib/ce-devbox/', '/usr/local/lib/ce-dev/')
                            .replace('/etc/ce-devbox/', '/etc/ce-dev/')
                            .replace('/.cache/ce-devbox/', '/.cache/ce-dev/')
                            .replace('ce-devbox', 'omctl'))
                expected = expected.replace('CE Browser', 'OM Browser').replace('CE Hermes', 'OM Hermes')
                if name in ('ce-browser-tls.socket', 'ce-browser-ui.socket'):
                    # #776 retargets the guide named in the frozen socket comments.
                    guide = 'BROWSER-UI.md'
                    expected = expected.replace('docs/' + guide, 'docs/site/' + guide)
                # Root35 corrects the literal byte freeze, retaining this original corpus as history.
                # Only these exact process-view additions are allowed; every old security line stays.
                if name in ('ce-browser.service', 'ce-browser-session.service', 'ce-browser-display.service'):
                    expected = expected.replace('PrivateTmp=yes\n', 'PrivateTmp=yes\nPrivatePIDs=yes\n')
                if name == 'ce-browser-controller.service':
                    expected = expected.replace('ReadWritePaths=/run/ce-browser\n',
                                                'ReadWritePaths=/run/ce-browser -/run/ce-admin/om-refresh\n')
                    # #681: main controller runs state-gated download-mount-check and binds Downloads mandatorily;
                    # mount unit Requires/After/RequiresMountsFor are added by committed drop-ins upon explicit migration.
                    expected = expected.replace(
                        'ExecStart=/usr/bin/python3 -I /usr/local/lib/ce-dev/bin/ce-browser-controller\n',
                        'ExecStartPre=+/usr/bin/python3 -I /usr/local/lib/ce-dev/bin/ce-browser-launch download-mount-check\n'
                        'ExecStart=/usr/bin/python3 -I /usr/local/lib/ce-dev/bin/ce-browser-controller\n',
                    ).replace(
                        'BindPaths=-/home/j3w1/.local/state/ce-browser -/home/j3w1/Downloads/ce-browser\n',
                        'BindPaths=-/home/j3w1/.local/state/ce-browser /home/j3w1/Downloads/ce-browser\n',
                    )
                    # #787: each controller serves Evidence on its own Files origin.
                    expected = expected.replace(
                        'InaccessiblePaths=-/run/dbus -/run/user\n',
                        'BindReadOnlyPaths=-/home/j3w1/.local/state/ce-dev/reports\n'
                        'InaccessiblePaths=-/run/dbus -/run/user\n',
                    )
                if name == 'ce-browser.service':
                    condition = ('# The fixed root entry proves the manager PID view before dropping privileges. Only namespace\n'
                                 '# kernel facts are read as root; the profile reader runs after permanent owner/capability drop.\n'
                                 'ExecCondition=+/usr/bin/python3 -I '
                                 '/usr/local/lib/ce-dev/bin/ce-browser-launch profile-check\n')
                    expected = expected.replace('ExecStart=', condition + 'ExecStart=', 1)
                    # #681: main browser runs state-gated download-mount-check and binds Downloads mandatorily;
                    # mount unit Requires/After/RequiresMountsFor are added by committed drop-ins upon explicit migration.
                    expected = expected.replace(
                        'ExecStart=/usr/bin/python3 -I /usr/local/lib/ce-dev/bin/ce-browser-launch browser\n',
                        'ExecStartPre=+/usr/bin/python3 -I /usr/local/lib/ce-dev/bin/ce-browser-launch download-mount-check\n'
                        'ExecStart=/usr/bin/python3 -I /usr/local/lib/ce-dev/bin/ce-browser-launch browser\n',
                    ).replace(
                        'BindPaths=-/home/j3w1/.local/share/ce-browser -/home/j3w1/Downloads/ce-browser\n',
                        'BindPaths=-/home/j3w1/.local/share/ce-browser /home/j3w1/Downloads/ce-browser\n',
                    )
                if name == 'ce-browser.slice':
                    # #44 documents the main browser's new memory budget in the shared slice.
                    expected = expected.replace(
                        "# The limits come from the host's visible memory (ce_browser.memory_budget): MemoryMax is an eighth\n"
                        '# of it, at least 4G and at most 16G, and MemoryHigh is 1G below that. 62.8 GiB visible: 6G and 7G.\n',
                        '# MemoryMax is 15% of visible memory for the main browser and one eighth for other instances\n'
                        '# (ce_browser.memory_budget). Round down to whole GiB, with a minimum of 4G and a maximum of 16G.\n'
                        '# MemoryHigh is 1G below MemoryMax.\n',
                    )
                if name == 'ce-browser.tmpfiles':
                    # #335 corrects the freeze with exactly these lines: the 10-day private /tmp cleanup must never
                    # remove the X11 mountpoint folder of a unit that binds the display's sockets there.
                    expected += X11_CLEANUP_RULES_MAIN
                self.assertEqual(I.render((templates / name).read_text(), I.MAIN).encode(), expected.encode())

    def test_main_templates_are_staged(self):
        import ce_browser as B
        from support import ROOT
        folder = ROOT / 'kit/templates'
        main = B.documents(folder, 62.8)
        for name in I.MAIN_ONLY:
            self.assertIn('/etc/systemd/system/' + name, main)
        self.assertNotIn('@I_', ''.join(main.values()))


class AdmissionIsolationTests(unittest.TestCase):
    def test_config_for_instance_keeps_main_defaults(self):
        from ce_browser_ctl import Config
        self.assertEqual(Config(), Config.for_instance(I.MAIN))


    def test_native_host_classification_requires_isolation(self):
        import ce_context
        import ce_peer
        from ce_browser_ctl import peers
        uids = {'j3w1': 1000, 'ce-hermes': 999, 'ce-telegram': 998, 'root': 0}
        for instance in (I.MAIN,):
            cgroup = '0::/ce.slice/' + instance.slice + '/' + instance.unit() + '/child'
            facts = {'uids': [1000] * 4, 'no_new_privileges': 1, 'cgroup': cgroup}
            self.assertEqual(ce_context.classify(cgroup, 1, 1000), instance.context)
            self.assertEqual(peers.principal_of(facts, uids, instance), 'native_host')
            facts['no_new_privileges'] = 0
            with self.assertRaises(ce_peer.Refusal):
                peers.principal_of(facts, uids, instance)
        self.assertNotIn('gateway', peers.AGENTS)

    def test_facts_rechecks_with_its_explicit_instance(self):
        import ce_peer
        from ce_browser_ctl import peers
        facts = {'uids': [1000] * 4, 'no_new_privileges': 1,
                 'cgroup': '0::/ce.slice/ce-browser.slice/ce-browser.service'}
        with patch.object(ce_peer, 'proc_facts', return_value=facts.copy()):
            self.assertEqual(peers.Facts({'j3w1': 1000}, instance=I.MAIN)(123, 1000)['principal'], 'native_host')
        with patch.object(ce_peer, 'proc_facts', return_value=dict(facts, no_new_privileges=0)):
            with self.assertRaises(ce_peer.Refusal):
                peers.Facts({'j3w1': 1000})(123, 1000)

    def test_vault_label_helpers_are_anchored_and_certificate_windows_are_main_only(self):
        import ce_pm_api as api
        for instance in (I.MAIN,):
            cgroup = '0::/ce.slice/' + instance.slice + '/' + instance.unit('-controller')
            self.assertEqual(api.principal(instance.controller_context, cgroup), api.CONTROLLER)
            self.assertEqual(api.principal(instance.controller_context, cgroup, 'owner_ui'), api.OWNER_UI)
            self.assertIs(api.controller_instance(instance.controller_context, cgroup), instance)
            self.assertEqual(api.certificate_window_allowed(instance.controller_context, cgroup), instance.cert_window)
            self.assertIsNone(api.controller_instance(instance.controller_context, '/other.service' + cgroup))

    def test_native_host_finds_only_its_own_anchored_browser_cgroup(self):
        import ce_browser_native as N
        with tempfile.TemporaryDirectory() as d:
            proc = pathlib.Path(d)
            (proc / 'self').mkdir()
            for instance in (I.MAIN,):
                (proc / 'self/cgroup').write_text('0::/ce.slice/' + instance.slice + '/' + instance.unit() + '/child')
                self.assertIs(N.instance_from_self(proc), instance)
            for cgroup in ('0::/user.slice/ce-browser.service', '0::/other.service/ce.slice/ce-browser.slice/ce-browser.service',
                           '0::/ce.slice/ce-browser.slice/ce-browser-controller.service'):
                (proc / 'self/cgroup').write_text(cgroup)
                with self.assertRaises(ValueError):
                    N.instance_from_self(proc)

    def test_native_entry_ignores_the_socket_environment_and_refuses_an_unknown_cgroup(self):
        import ce_browser_native as N
        with patch.dict(os.environ, {N.SOCKET_ENV: '/synthetic/other.sock'}), \
                patch.object(N, 'instance_from_self', return_value=I.MAIN), patch.object(N, 'serve', return_value=0) as serve:
            self.assertEqual(N.main([N.CALLER]), 0)
            serve.assert_called_once_with(path=str(I.MAIN.control_socket))
        with patch.object(N, 'instance_from_self', side_effect=ValueError('synthetic')), \
                patch.object(N, 'serve') as serve, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(N.main([N.CALLER]), 2)
            serve.assert_not_called()


class HostInvocationTests(unittest.TestCase):
    def test_launcher_renders_private_bus_and_openbox_configs_for_each_instance(self):
        import ce_browser_launch as L
        from xml.dom import minidom
        with tempfile.TemporaryDirectory() as d:
            for instance in (I.MAIN,):
                instance = dataclasses.replace(instance, runtime=pathlib.Path(d) / instance.unit_prefix)
                (instance.runtime / 'runtime').mkdir(parents=True)
                with I.selected(instance):
                    bus = L.rendered_config(L.BUS_CONFIG, 'bus.conf')
                    desktop = L.rendered_config(L.OPENBOX_CONFIG, 'openbox.xml')
                    self.assertIn('unix:path=' + str(instance.runtime / 'bus'), bus.read_text())
                    self.assertNotIn('@I_', desktop.read_text())
                    doc = minidom.parseString(desktop.read_text())
                    xephyr = [node for node in doc.getElementsByTagName('application') if node.getAttribute('class') == 'Xephyr']
                    self.assertEqual(len(xephyr), 0)
                    self.assertEqual(bus.stat().st_mode & 0o777, 0o600)

class MoreRegistryTests(unittest.TestCase):
    def test_main_keeps_messages_and_shared_executables_literal(self):
        text = 'OM Browser: omctl host browser restart apply'
        self.assertEqual(I.prose(text), text)
        program = '/usr/local/lib/ce-dev/bin/ce-browser-launch'
        self.assertEqual(I.prose(program), program)

    def test_main_backup_branch_and_foreign_manifest_refusal(self):
        import ce_browser_preserve as P
        self.assertEqual(P.paths().BRANCH, 'ce-browser')
        self.assertIn('another', P.manifest_problem({'kind': P.KIND, 'schema': 1, 'instance': 'other'}))


class RegistryTests(unittest.TestCase):
    def test_main_keeps_todays_names(self):
        m = I.MAIN
        self.assertEqual(
            (m.unit_prefix, m.slice, m.group, str(m.runtime), str(m.api), m.display, str(m.data), str(m.state),
             str(m.downloads), m.mcp_name, m.hermes_name, str(m.settings), str(m.ui_settings), str(m.policies),
             str(m.credential), m.context, m.controller_context, m.tls_port, m.cookie_suffix, m.argv),
            ('ce-browser', 'ce-browser.slice', 'ce-browser', '/run/ce-browser', '/run/ce-browser-api', ':47',
             '/home/j3w1/.local/share/ce-browser', '/home/j3w1/.local/state/ce-browser', '/home/j3w1/Downloads/ce-browser',
             'ce-browser', 'CE-Browser', '/etc/ce-dev/browser.json', '/etc/ce-dev/browser-ui.json',
             '/etc/ce-dev/browser-policies', '/etc/ce-dev/browser/keyring.cred', 'CE BROWSER',
             'CE BROWSER CONTROLLER', 443, '', ''))
        self.assertEqual(str(m.control_socket), '/run/ce-browser-api/control.sock')
        self.assertEqual((m.unit(), m.unit('-display'), m.file_name('ce-browser-controller.socket')),
                         ('ce-browser.service', 'ce-browser-display.service', 'ce-browser-controller.socket'))

    def test_main_matches_the_modules_that_still_spell_it_out(self):
        import ce_browser_launch as launch
        import ce_browser_agents as agents
        from ce_browser_ctl import Config
        m, c = I.MAIN, Config()
        self.assertEqual((launch.RUNTIME, launch.DISPLAY, launch.DATA, launch.STATE, launch.DOWNLOADS),
                         (m.runtime, m.display, m.data, m.state, m.downloads))
        self.assertEqual((c.state, c.downloads, c.control_socket, c.display), (m.state, m.downloads, m.control_socket,
                                                                              m.display))
        self.assertEqual((agents.NAME, agents.HERMES_NAME), (m.mcp_name, m.hermes_name))

    def test_main_allows_certificate_windows(self):
        self.assertTrue(I.MAIN.cert_window)

    def test_instance_only_from_an_explicit_argument(self):
        self.assertEqual(I.from_argv(['display']), (I.MAIN, ['display']))
        self.assertEqual(I.from_argv(['browser', '--instance=main']), (I.MAIN, ['browser']))
        for bad in (['--instance'], ['--instance', 'Other'], ['--instance', ''], ['--instance=../main'],
                    ['--instance', 'main', '--instance', 'main']):
            with self.subTest(argv=bad):
                with self.assertRaises(I.UnknownInstance):
                    I.from_argv(bad)
        self.assertIs(I.get(None), I.MAIN)
        with self.assertRaises(I.UnknownInstance):
            I.get(['other'])

    def test_render_fills_every_placeholder_and_refuses_unknown_ones(self):
        text = ' '.join(I.MAIN.placeholders())
        for inst in I.INSTANCES.values():
            out = I.render(text, inst)
            self.assertNotIn('@I_', out)
            self.assertIn(str(inst.runtime), out)
        self.assertEqual(I.render('ExecStart=x display@I_ARGV@', I.MAIN), 'ExecStart=x display')
        with self.assertRaises(ValueError):
            I.render('Slice=@I_SLCIE@', I.MAIN)

    def test_file_names(self):
        with self.assertRaises(ValueError):
            I.MAIN.file_name('chromium-policy-ce-browser.json')

    def test_context_labels_name_one_instance(self):
        self.assertIs(I.of_context('CE BROWSER'), I.MAIN)
        self.assertIsNone(I.of_context('CE BROWSER — ISOLATION MISMATCH'))
        self.assertIsNone(I.of_context('ORCA TRUSTED OWNER'))

# Frozen main template text from e96a344c9c8c21c8bd88338f1a3eb80ca8877323, before placeholder conversion.
# Inline compressed JSON keeps every expected byte available in shallow CI checkouts and source archives.
FROZEN_MAIN_TEXT = json.loads(zlib.decompress(base64.b85decode(
    'c-rk;3v=7Zk^U<a`>HIa_>^tgp+#NvvdvmOSbAi=6{S=VFe0%60R|6AysNw4eqVRb3;>dPc%$8HDwkAZ5s#Uko_>7Y(~bXr<?Gf}'
    'n%reNZCw>v+fU-_SAF$r^ACH+yJtU*_7$$u#c-@f=Q{_(U3KxQ)#+TPS_eA2$&*>9vv;<q_F6kdrs#jW{B)6ed6>ki*Y0*Y`$reA'
    'E@Hen$@5vi)4995Yga~SC+WD8<z5_kX^?dSOxdCL+|=zL4=!G9UBsJzXtmVtzS<Fz-(+f*hPPg>Ri?9y=EFN`ZR*9|SO@BAuCTs9'
    '-(Ds6jkX%*naUFXM&~NbR2ZvHTEv}_15I@|3H=EurT-*xG*|gVSLRbi9AXULi&ZkyaZ`b0dG6=8cRe-rFkceK+RxkSY@$<5^TY{='
    'OK(G8E6>k~TF}`ylax1u5c6jVuH=(29xL!8#aviYpr<qs{g22w)qaW<oSHE)16>`*$yB#)^gN}P>5AcqnTRNtF?G;%ljtbZZPjWK'
    'YaO?@=#|ZUKGR!fjLi=J;_FeE<vQNNc=!F8mrn)@Or%}g?3kzc4X?;2Tl?S6_D_zs4>mjelW)wDDD;_SxxUW_7q0?+?G;hZTTMi7'
    'dQp_zVI^^J30cX*n3;zs|9J6AY428NL7L3)J5LLJ@v2jQ@5u*}J2RGC-|PrQ#Enjs9j}_Iswlor^VVG$2gzOA>>laNU(dngzg@(8'
    'I`h+T#*|iMhu#XWL!YEoURL7*0^e7Dlz`E^Y1M}ed(5*QgckC!(N!5F!V97>))(<>HQGN_uY2$Qq)vM4%5SRCiP}-Az76%A+S%wE'
    'Q6Q1Y6c%s;N=SAy<w3S|Ym#KSnSw@J>*(C?IHl>>B{MCd&gfQk`9Eh#+#t1yw9t>eOp_?WEZ%Gu;SI<w<lfga2%ggS^amItsv`@h'
    'c|%^Ej;=pp7>KlC2`E&NzRsCswdPgF&nI9>5Ry21^1NJ%^)1bw!Z7HdVfkiR1|1Lc2^4^4HT+2R-wQ|=-h@R8+G<B%C#kH*Sq5mP'
    'NBR@F&9hX(%*gY*lQfxz#nh;7`y!Ts2Bqj&ak+q6{?%wOB<2j-HORv0EW(|0JTpj>B)^FF@3ntQgAF=G2F(iN&TO7flK8D^4HaLD'
    '65orUZdcV!3t1t}uD8r8h3po~+(mq%naY6|-FfrO{f2QFtY5^Z#uyLdS&<LoB8tju$3?z;aX(FybntUhq_Ky~2g&#V+YlXk_XF4('
    'Uh$!xCh456Y`i<fn!W5MqhFZrAe@Hz?(xa~pnDPTdNc1TjKX}rlN50PGj*zA9O9$oNZ*aHtB|#^&IWUmoKc$OFt?|3n49S!%hS-$'
    '-PNx!iS{w}5@*v{?f0Ih4ajQOj&y#Pq&ISnxI#m22SEx`_}QC=B-4ZK&zI*%!*AsSr{}}H(=Wrl8dX2&G}h5s5qnqB0>N_YFbRsq'
    'JG&y`U(%$QWpyf!ys6G+o}>5xzHFpZsGvvel8eKbv<+q(bB<u2vq6h3G<j7ee`d_BpksZfTrJ2*;ZK&l*W|yfq+gSElbdTgCnPcj'
    '{|l+X2oQ7Dvb!|IFUaJLd(tZcC^xB|O0LNm==)ii&fBysFZhvOuw*`NdY~DHkeNZZ`{4r%9`-Lx!7)hHU`gB;p8%`%p!=cQWz`$T'
    'q{<Og??(^LC)k+}rf@uAi<r=cB8+vuZ1$b)`5vq9Uh2b=c`#~V;#kLd_C_7<jw)=*lc_)^9gm4yt5FQG?e7Ivl?@&sjR6krAX|=N'
    'rltjK+qI4X7Lq8axfo;lG6iLg32S)P;#o7Pd;{k|$jHkw=tiIpnX<I4jtxel>26r0TV4QNCR+~@wb)d~K)2-C-DtehPYQ#<r>Aps'
    '7gk>GWEf4)6t;*)4^s$DNbY~E#vq$aEA3mhyzQ0cAE$vPs=e!+y+y^Ci;I}Sg3*xVd*EC^qYT<qj>RBQ?LY~#vt-cdFM7Dp!pRoR'
    'XTTl#BXSn8!-BM@cS!-(19j>2E`+CIV_V@ijSMt`zcK*g89Oz?eC~l%?6YiUEGlZR)yXm_7I)43nQ^U*N!@@3U&1|JLF3gmd>5-Q'
    's8CKn2stqQAckgSp~#9LDJ4=df~bwkuAek~n^^y-oT|#rB3yZ~l}Fj~4Xc9cVG*#qcnCL=XP@DpIum#VwhU>`K4%E!Pj9`5+}>NV'
    '4dtz!BF*x_`&FKrJlge~JQDr8&E|G6^}^UVZwdx3Vz%Js@7EQ|MT~a$Mm83)Cg2-~0wh;Ukx9GC5(3aNNU9@m{w6EA?}UHN4v=ej'
    '%ha289N+LvgJeXf%a9E&xgv^W)z?37<B5QATtFL}Cg2xo;Aw$f)>D`=D6nx?C6$W=<9V3zIu?o;7yJls3pFflc?ZBJz75kProjgX'
    '+ecppyY2I{&#jMYw0-u~fg$zv_;6n~wZj3}-tcsEu>I4Z|L%kOwtar~_4s6X_R~^?a!&-QqvO5(%j416@c8I-U_D-i8N3<U;!d=@'
    'S=cd8F)!5`tIlIW-eBHg909aq-&rVtn}PowxQoH)M_`>HU*0$W0D&WZn+lMiF-vxI+VO1K8b`?$hN{qK-uH_%1%G+cOEZ8$$K<8U'
    '9Y9PSM#e&zz_Cp;4I#QwmRLqPxv50u=R<NTt5|51U9GJ$01Y0$qWTMuRZK!d<=zcuADtY3`$^rd3z@7OWY*3OP8C#qN|9p%H9F;&'
    'VAx~AQsiK0CK(FwWkOLzU_5z}lI0{jszX}fT2Ag0=oA(XKKV0H(Vlyhu-QO1n*0j0V@jIL3>C-1cf}^MF`dBYN_gf%c@v={t|4uJ'
    '5oM_a8*wjTaN$LLRg*t@i*_L3sgi=?9rs!aj3r{R8eD<p6vC-Bda%W*40@6V)p1gcCuAxJqh+d?MF|GOn(~Cn1~iQ2(lr<ZjkzMc'
    'j%Wy>b(1|JenrU`ypR`6c!0lC8hXL{Fqp(JDcKgYO)uv<{?TA+nT#@qO5)bF7e>HHwK(c6@nF5%cbn>EER>(rdaqBANRlL+>=EKw'
    'b`3gjD>D?`_q{kKCmr4^9TJFWyO~BQVYht$KFkU67TI9EiwPJ24!@l3pB$19_!FC8s95_5)~HV+?(DvSp4hJ-%nW>h+*e=&;j)Zu'
    '8PQF8`a>8+46di)y#`1)3#S@FcnTOJUbT+fYoVUl+`5i(c5OnM*6XgnBN;AXRMu7pl++<MPT4&PI{eGguGQhDg`?!NNd=mA$!ew%'
    'D_L)gw`O5*9mor2;Z3t8_BqCDRhCgCM81z#adiB7c(6Zs*ZtGRFOE+0>Fjz%eEM4L0|?ArwlY@*r9(o>+92MzcQ?d<aDXOqBfI6G'
    'gsg|th!8mM3N!$xs?yA^ihBQ%@Kx?0{(my6wRb35tX=sEKuPAg9{koLY<m?kB*M1EXP*@)Ka^+Ko?eAeD0iFUeOM&s?k*h0b_%ym'
    'bQTmLP)71rKba{|_;+};e`f#Ppg-{M!SLt@+HOEeMd1?mX;!2&xS_r>?7%<%AcQ;SkY25kGP5j81`075qB&R>hu{&{Cw^x%-0S#b'
    ';&)TrGz+r?Dn29PH=+@+@RFL@)A5|+ak7*}t_LDZ#wIX)If9}$Bs4j}5MX>Q1h+<F&Db#Zavb>tfT6$x%L#Y#j*J{w)i}TYrqpHU'
    'BCEIzmL+Q}=MNUfzKAJsTY0PVt=H>!pn9D){%TPw+u9-mPpoD@K+{=1SEXNMRqd~GT7+~gh%cR@2YgMg)8k#kQxwY^CrZ<e*(s*F'
    'ip3px#{4uhqlm^QzK31?nW8y74^7Qet(`G5d-R6VoHHE<i1j)1nra?}C~yv$VpB7lz76S7P~eeF-<nmxSS!F9FNd6oXU|N^f=@VP'
    '2`p}H^}n5VmQCcCBbW8GtDJ9D;i$M*=2vAmRP~uX%f6+Zq}`@;!}7Rr)U`26_OzZ0hM$_ka;i3>Wm;_(pImJPJ`gvbmz67csV|Y7'
    'V(s~^+?3iL4IfN6Q2@+C{*7elgkUw|ZOX$4dUdX71<tq0h)|#pBy_F&;r;st;~$AK$y$LkM&@UcM@Trg83!_j1e_L(0I;|P=9Lh&'
    '#Qqc*HyI)5dyn$!jrL-EH`bgPq1Bdgb9q9?x*&-nyIRk#HJ7tJ$*K?<ASZhYne(QDr{YC87(NXd$PvT>Q3%%~&eyn@#Kjxr68myG'
    'LQ$kS_ru0DS0iDu88!|BnJWSoGcysg9nWdl${A+A7SfrcK(RT;sqd*Zl6ZInNYq!rH;Rxz$b|oFIMc*i!FOybLZZ9X(Y8Bu1?4be'
    'Gmp7Zy1B|8OTH15@ljWDtxCtZc6xj{+TTCfJ=x!D%JEVraF5C2GhB9!CNkI846ig}F7ZT0DqSp6IhBzMlHRFakreaB2GHPQ+WGza'
    'hcw%4^FwM47!Hk?e@DXEywO)@;aI1HjKAH+J^>5LiZH5$i=f2aQwiqZMc!;dovb10S1zr8_<$gbB}dNZ4XD7Qyvf#^k{PNhmP@<&'
    'NpchFCsSH4lft4!@s7}TtbL=6A*xIWZFE--TZAr7(qrV{lREjlvm&3;!Dy`Xbgr+?c1I0sJl#&aqsggvk4^e7$}b0@$HBRg0vJe&'
    'ArW=8dLJdyV7;JxL%K2&4fFO(Mb(j4#MmAqyU&TNAB=u`UDfNU-n#0&RlRqr_g?ijRPTf8ef-B_)t3$MRvkc66abIIff(iGVJZ5M'
    'P6pf9ctUNJ*l%?K3(y@O<#;3qE}DfT5eTP^yV52d5Ii3I)uWEzX-v2n=Y3DC_<N5DpNek8gMM?VBeoxXl})_VqylRZ1(#ct?p6$?'
    'O~fspHhgdF^f=xpimD^H!lcJQ@h?Zh#^|;0rx91O{U`oV@a&mX4)xkysvU}f7_q&$AXfR+f37SqGbi9;Bhv?5W}g9>DQ06M%(-Wn'
    '{z6b>0<bbSg;=nBG;u};j#7jLC~NGW!!~9t0$0XzJ6f{RhP#Asp#4M+PR%519P!J^r^f(Eju7#dz(!+f8>Jf{LOGA*PZD5m#C$#^'
    'o@6Px)i%*)s(wtxnBnxLsSgC7W2l8K^0WIu#eHwv?>eb(>bf?G5GwccwJpbjo*)p*CtJPlX2<=oH-W!(e5r%6zI6B2>A_Vuq>yW2'
    'ip}f9FETqI|9~~$g3fPt+%I>RYQq42GQAZibie#9gO`JCa=1c1-o9-r$WEtlPL+BxzDEqzsmyBrHg~28^f5`dV36_Re6wROn6k9m'
    'ESr=RaIDM2Jkkf=9CEOAu)Eo*{x*+L&UPoE<8Ya~@>|9)2i!E0=Xezt(<?mJ+w7RXESJKRvh~>w-70@LF3gG<dDpEjF~R<j*=kdO'
    'xcOD$rGdFw|2cJBC(=@Hd^W+(Qg(RjBL=Enuumlg%*ihJe#3LV?}CKIi*`e#@{mI-2<~SDC)yPs+UZGQ)m4$_Y(BPI2l_gP1@U}S'
    'ins?V@Y1GSuwxxUYpAY}w$cn@XYH72AE4rlHt@<zpCDwBj1jq*Wja2StTG|>>nC2AJwV{|=6mU7V{;(jzq3UjhCu-I^Bc~15{@Uo'
    '(h{HEfh5!4xdE(F%hZ{no~FXwH-*AfG3rYJkSo+JuSphwMmIhYgiu{FuEa??^`a{6>=N02%U|W9toIaKSpIZRh<Pu4gCo2`%PR5='
    'E#gp@Y2g7Eh<RWtwxC(aqh2SePs0*E1)uM?#B*$R?zcAQ?#FzK?5w=<AicFK8CN;iUHEdTv%zZLk$*66^np8U_DOmJsulV+_O4g0'
    'FI2Yw3*;w$tAxQB=ey=~_JJsHX6o?zCNoJr2;dhbGBp+a+2fZMZU=Ob@2B%w-jqr$3<K0h0JSyI2nuO+50wYB?O`+_Od2DTVmUs~'
    '4>OJ;D%Bn|9jJ%=n{Y%9E(F|4%re2w^B@?aw)w5V(*Qj{mPO3<qxc(`B8)kv4Y^}Ovatwz0sL?6xougdk`UH~>QP2E@q%4P&Au=|'
    '2Lm%%fAw-Z=60JF!ntn5U~|bVF^2`3bC1HJu=*5Ni4A1N&>ARZ<5ll)eL7(2JX3O?bCZ=+i(1p1gL!X@4NHzvy+9I=UHN{PH%)LM'
    'QA8;DOPfLuUOG49qPBm_+|2)HN)|FD4;&f)_F0tYW=f21L-Xj&2u9@F-j~b0?X&Gmsv@NGgN0r%Bk<fTWeY9rVF(q;TCXLhuKhd9'
    'g5*)wLPV^e>`*$PhgSF0nY=-zU_5)!DZf_RY8qzL4l|=%3nd<@b`FEXc-bmrsRk!bx;!VJIEPUNCQ%UsMUt+(+dM?)?^Nn&mntQ6'
    'D{ofDdaTzbi79BzYt1&b1D%(xRTU9{UF};#ykwjoF~qCttX)cnHjm4#X$$s_PFvj`on6hmvBAt<%oUP~tE!5Wc1LmS|B3n$7HX-O'
    'eKD8Ol}!S2MCJuoo_|9JV$L$#exXUPJ7tjckbQnoHp$4OFC>`(NS{A;h)r~-e1^S!=gpNZ+okjoXV;>@_tKy$v)y<7Zub+P&rp#X'
    '<B}|gqoU(VIAu<!$*Cb&FNKm|&@n7vq^U1z@W&SZ3wMWc`h-JIz|4f>jXgRSCHD0uu-#5&2HdDvSNqq>{4L9J)!qd5nt(v$VN4$?'
    'ZX4dnWinjk4b&8_wOz3w%=zpQ>+v0se_>Y^>iNE>kEL3#xzs#Rz4>cH{a@WAunkyI=KAs#s~Ay+I?+^FGvNC-B*d++=OgtWhug!W'
    '(Qxni<*einYjv#Pei*oJ23J9`s)7~h)T4Hu&{kFk9I`&6oORLa5FlK@h`slZ)|zrXX{DHyYAO|cNUh+TkBQd;E&bZCeCNZ)N=s?a'
    '*0{caX@-5E^gjYH1UH)UILwpFAoRxS?*%M|so1I-SK1OOsDEZn>Gy%F7wwPycc=<|4A(w|RLlFH!-$O6pCx>5IVAFM$l#wAS1{;<'
    'Sr|O);IL9VIvknjw&|dvL$s?P(NdBJd8e9RgI`U%nrl^aQruS6A|?ZO%hm|_e1Oz`hg_vfvQB^if?J<|z$S^nO63mGH1OiND<I>('
    '1hu;X$J^cLcI$obun-hNQ$0lI)=RB<s~9wUoGI;XroEtAmC5aKl;e=Hkg^kiz5-D;CHfU@;W16G18zyFxB7wl5Ob~!<qmN{t+5p)'
    'nuja`_q9@Gwb_@;)8pMAF87ApU!)=lkSw|WMB_?zZp@aF>)!A-;hf>9tV~I@?L~if<=~^Oy$%%Pw`FMc8f8PMjMMxz@%U>1t1!WH'
    'OAD=dFc@%0)W8OAR;kZ_Ud`c|DP?0j7?gw0l9UrezP|L6RJZ>!-2ZX^<PvjUZtv}#?4O>R7FC<ZqC7N7aG$?QKsBw#F>xYhIumP<'
    'OQxrSVYm)il2BCOE475K1977L8&{#o-o>?ayva<R8f1{OJ?2{hB>#N&>%x^cl^&)E?$T*<koZ|==j8au)BTgy`LI0=8jIzIz4Z_6'
    'F8<r=zkBz#R$F+KFvJwowW9Wqalx;SGoPq$tM%x72h=<tR;4Om?jrd`#jKoTyyxVksiXX~s?AG?245mEKbYNZ9c*o!iCivLu0N+z'
    'w8D?tW*Yc9c(fgT<u=QR+z@SRD_3;JIb-TN$GC#Ph<3G{va;M+s;@l*lOzf<{p7!(YLbxqi&ag!BG_LnQNPSiy-aO%(+Od<Zg{z3'
    'nmb6Bil%E7(^!;ojy7{8$ToYr8oC1Hn{*XHFiprxzP3`%Ok+r;9kkvCiqW5A(H`j*eKD1An?=T~Urj)*E$n>b0nMn_46~1y?orrz'
    '+YZrXWr>Xz(VW$tC?|@NF`aX8ajH!^ax(Jt<TLi~M#t{JEJ;H=`%l)d=cfkx<wtQ6F^Alz4FM*2)#NUC{^|sMipb{*04sjqlQvkW'
    'l2#8NV6I3jJpX0&KtA%(WaYo<X{9~%bBf||dKklSTL!{olK7Z%*o1%yRgF`ip1=x+`Tm8RlT{8s`Gicu`Bv|v{g#KRP}V`i=p47J'
    'Ns5G`2P1{<55-4~DT2M6Wb3LJkLeI{7S43Vh*_28%PR`6{a_|N*f6qG0%#<dYIhaIpY2loOCQNi|H^)iEtAG9B{5_RVMXQ<DH3ml'
    'u^$xye^Mm(<^n0ob64qMc<F<_%DKrloSBEXU=2IuRzmzI0!`sMHm+gWPacGhJOho1=u<A5yY<Rwbgg<G%p)QGYqX!tJ-z>hhl;Cv'
    'pdA4V9nfxx<a+soVz%^=C4f(&D__>*&U^2cqqGN4FU<ma>&xk?ckhMADRu0n)LR`g^d|f<<urtx4f7soIwrZ2!zel~_NZ$gbTWS{'
    'g}#)2K0X|A-66O4gfZolf3u_0f6*M#@4rKsDzBjU^(J8!$x4YZol9mgHFRD?&M51v71=Mf28o~YXEO@!8W;`tY|F?}hJ*Tpml9h%'
    'LMXT)bDs^$wC^X=S!-wX*>ulQnuSbmBG44%(=lj+ZQg@T$A9^#Xc)@Ba9<w?Sjb26VCLFzw2OC4*}G92u70N`n}2Sbu!A|)U=Z1>'
    '8-$y+7GK+|TXwSAHeR(>#MqS^{+1$j_Ddq0b7cX2aW9#XOK#L_L+CS~biz$A;7!&vUAvs~a1KWL37^rvyKs>G>$UF^eYMj+iwK>a'
    'mh$SR$pM5}6>VZG9B8H=_GR-`&Cui^`z~_jud{K=lUlV+rIUK%qjYWR*|~Vtx&Rio)%aZHWBR$AyDohoyD|4AJ(_R{E14>wjRs6T'
    'IN)}gbA@b91RmJ5R5`ZRRPWE{F=nBaJ+1G-6Du<{QWiM54}cmz{z`QV0y&=%wqF&&_>m}q;Bq8jnOrOp$(ZGuo+1fjDV5pGnT+XN'
    'HP=L?d@VowwO$%misnyf5!gp=<uy&PCLbmJC9J~mE9P@<*uf%iCD$!usQ4Hzj2S%2ycW(1TJhq<eC@@cYI5CV6=8l{vj~X-x53H>'
    'BFxZhzP_|fl}nexvqoRJPjOlsMu$~w55OQUEX(<0g}Hk7MF@w#Ac5;`e36yN2w(9Y4bl4|U;SaxZ>x><_DA(4+_5C})rJi7;Y-_|'
    'ux!gmD5wR8eJy_ubn)Wu==?{f4Ir;;-=s+ge?HtlJU;p9^6T)+*FS%$eq7YvIo$q6H{54NKlc8#zASC?jD#^GfqT8W)F74bTu3Wv'
    '`NhLkUxiLnwkvCo$61X}>}M1E9S#9`*rF@bz$Zx_P6|M7sMWe@Wy?ARZqJbuRsJ&Was$_E^O457X5hwHRc-eYN63AV=UwE8{Srj`'
    'p>fMBeU)prEzNxLu1TGYP1Dq9ydr&f{Nbit%07=n`KIC>q|1h6hUc7XGyV7^f^qq^Dc&$Ta=A)^xwyc!hgsX;R9b{d3D<<2#159a'
    'kEzvI(x-JMx@J87>du?2-j&xhU&czPaJCL8Ncs85c|n|3%}#g(fz3k{P(9np`O(?%aQ|{|c=B*XTi>+LbNL#Dk>>kILi5U*?RL@!'
    'R3(MO|JPb><R{H3U~GN<q=YR4wg_=?*Q&j&s~1h_KSil3Sv3D&%ck#ICVj_+z^2Bxk}4>xXJzD-4o}up8~oM({2z>dUMv'
)))



#: What #335 adds to main's frozen ce-browser.tmpfiles, rendered for main.
X11_CLEANUP_RULES_MAIN = (
    '# systemd-tmpfiles-clean empties each unit\'s private /tmp after 10 days (systemd\'s own tmp.conf), and an\n'
    '# empty folder there that a bind is mounted on goes too: with /tmp/.X11-unix gone, no new X client of that\n'
    '# unit (xclip, xdotool) reaches the display (#335). Excluded for every OM Browser unit that binds it; %b is the\n'
    '# boot ID in the private folder\'s name.\n'
    'x /tmp/systemd-private-%b-ce-browser.service-*/tmp/.X11-unix\n'
    'x /tmp/systemd-private-%b-ce-browser-display.service-*/tmp/.X11-unix\n'
    'x /tmp/systemd-private-%b-ce-browser-controller.service-*/tmp/.X11-unix\n')

#: The audit (#335): every CE unit with PrivateTmp=yes that binds something into its private /tmp.
TMP_BIND_UNITS = {'ce-browser.service', 'ce-browser-display.service', 'ce-browser-controller.service'}
BOOT_ID = '0123456789abcdef0123456789abcdef'


def tmp_bind_targets(text: str) -> list:
    """The /tmp paths a unit with PrivateTmp=yes mounts something on (BindPaths, BindReadOnlyPaths)."""
    import re
    lines = [re.sub(r'^(?:@[A-Z_]+@)+', '', line.strip()) for line in text.splitlines()]
    if 'PrivateTmp=yes' not in lines:
        return []
    targets = []
    for line in lines:
        key, _, value = line.partition('=')
        if key not in ('BindPaths', 'BindReadOnlyPaths'):
            continue
        for item in value.split():
            parts = item.lstrip('-+').split(':')
            dest = parts[1] if len(parts) > 1 and parts[1] else parts[0]
            if dest == '/tmp' or dest.startswith('/tmp/'):
                targets.append(dest)
    return targets


def tmpfiles_ignores(globs: list, path: str) -> bool:
    """Whether systemd-tmpfiles' cleaning skips `path`: an `x` glob matches it or a folder above it. Matched as
    tmpfiles does (fnmatch with FNM_PATHNAME | FNM_PERIOD): component by component, `*` never crosses a slash."""
    import fnmatch
    parts = path.split('/')
    for glob in globs:
        pattern = glob.replace('%b', BOOT_ID).split('/')
        if len(pattern) <= len(parts) and all(
                fnmatch.fnmatchcase(part, want) and (want.startswith('.') or not part.startswith('.'))
                for part, want in zip(parts, pattern)):
            return True
    return False


def uncovered_tmp_binds(docs: dict) -> dict:
    """{unit: [targets]} for every unit doc whose private /tmp bind target no tmpfiles `x` rule protects."""
    globs = [line.split()[1] for dest, text in docs.items() if dest.startswith('/etc/tmpfiles.d/')
             for line in text.splitlines() if line.startswith('x ')]
    out = {}
    for dest, text in docs.items():
        if not dest.endswith('.service'):
            continue
        unit = pathlib.PurePosixPath(dest).name.replace('@.service', '@instance.service')
        missing = [target for target in tmp_bind_targets(text)
                   if not tmpfiles_ignores(globs, '/tmp/systemd-private-' + BOOT_ID + '-' + unit + '-Ab3xYz' + target)]
        if missing:
            out[unit] = missing
    return out


def every_unit_document() -> dict:
    """Rendered main documents and every other kit template, as installed paths."""
    import ce_browser
    from support import ROOT
    docs = {}
    for inst in I.INSTANCES.values():
        docs.update(ce_browser.documents(ROOT / 'kit/templates', 62.8, instance=inst))
    for path in sorted((ROOT / 'kit/templates').iterdir()):
        if path.is_file() and not path.name.startswith('ce-browser'):
            if path.name.endswith('.service'):
                docs['/etc/systemd/system/' + path.name] = path.read_text()
            elif path.name.endswith('.tmpfiles'):
                docs['/etc/tmpfiles.d/' + path.name.removesuffix('.tmpfiles') + '.conf'] = path.read_text()
    return docs


class PrivateTmpCleanupTests(unittest.TestCase):
    """#335: a bind into a unit's private /tmp must survive systemd-tmpfiles-clean's 10-day cleanup."""

    def test_every_unit_that_binds_into_its_private_tmp_has_a_cleanup_exclusion(self):
        docs = every_unit_document()
        found = {pathlib.PurePosixPath(dest).name for dest, text in docs.items()
                 if dest.endswith('.service') and tmp_bind_targets(text)}
        self.assertEqual(found, TMP_BIND_UNITS, 'the audit: a new /tmp bind needs its own exclusion and review')
        self.assertEqual(uncovered_tmp_binds(docs), {})

    def test_the_rendered_rules_name_each_unit_of_each_instance_exactly(self):
        import ce_browser
        main = ce_browser.documents(visible_gib=62.8)['/etc/tmpfiles.d/ce-browser.conf']
        self.assertTrue(main.endswith(X11_CLEANUP_RULES_MAIN))
        for line in main.splitlines():
            self.assertNotIn('ce-browser*', line, 'one exact rule per unit, never a prefix glob')

    def test_the_check_fails_for_an_uncovered_bind_and_for_each_removed_rule(self):
        docs = every_unit_document()
        extra = dict(docs, **{'/etc/systemd/system/ce-new.service':
                              '[Service]\nPrivateTmp=yes\nBindPaths=-/run/x:/tmp/.new-sock\n'})
        self.assertEqual(uncovered_tmp_binds(extra), {'ce-new.service': ['/tmp/.new-sock']})
        for dest, text in docs.items():
            if not dest.startswith('/etc/tmpfiles.d/'):
                continue
            for line in [line for line in text.splitlines() if line.startswith('x ')]:
                with self.subTest(rule=line):
                    unit = line.split('%b-', 1)[1].split('-*/', 1)[0]
                    cut = dict(docs, **{dest: text.replace(line + '\n', '')})
                    self.assertIn(unit, uncovered_tmp_binds(cut))

    def test_the_glob_matches_as_tmpfiles_does(self):
        rule = ['x /tmp/systemd-private-%b-ce-browser.service-*/tmp/.X11-unix'.split()[1]]
        base = '/tmp/systemd-private-' + BOOT_ID + '-'
        self.assertTrue(tmpfiles_ignores(rule, base + 'ce-browser.service-Ab3xYz/tmp/.X11-unix'))
        self.assertTrue(tmpfiles_ignores(rule, base + 'ce-browser.service-Ab3xYz/tmp/.X11-unix/X47'), 'contents too')
        for other in ('ce-browser-controller.service-Ab3xYz/tmp/.X11-unix',     # another unit
                      'ce-browser.service-Ab3xYz/tmp/other',
                      'ce-browser.service-Ab/c/tmp/.X11-unix'):                    # * never crosses a slash
            self.assertFalse(tmpfiles_ignores(rule, base + other), other)
        self.assertFalse(tmpfiles_ignores(rule, '/tmp/systemd-private-' + 'f' * 32 + '-ce-browser.service-A/tmp/.X11-unix'),
                         '%b is this boot only')


class StagedDocumentTests(unittest.TestCase):
    def test_every_staged_document_is_fully_rendered(self):
        import re
        import ce_browser
        for inst in I.INSTANCES.values():
            docs = ce_browser.documents(visible_gib=62.8, instance=inst)
            self.assertTrue(docs)
            for dest, text in docs.items():
                with self.subTest(instance=inst.name, dest=dest):
                    self.assertIsNone(re.search(r'@(?:I|MEMORY)_[A-Z_]*@', text))


class ControllerEntryBindingTests(unittest.TestCase):
    # The account that owns this test's own hold and records folders (tests/support), never root: 1000 here, 1001 on a
    # hosted runner.
    OWNER_UID = os.getuid() or 1000

    def test_entrypoint_binds_config_from_argv_only(self):
        from ce_browser_ctl import server
        for argv, instance in (([], I.MAIN), (['--instance', 'main'], I.MAIN)):
            controller = Mock(run=AsyncMock(return_value=0))
            with self.subTest(instance=instance.name), patch.object(server.os, 'geteuid', return_value=self.OWNER_UID), \
                    patch.object(server.os, 'umask'), patch.object(server, 'journal_ui_logs'), \
                    patch.object(server, 'listen_sockets', return_value=[('control', Mock())]), \
                    patch.object(server.launch, 'read_settings', return_value={}) as settings, \
                    patch.object(server, 'Controller', return_value=controller) as constructor:
                self.assertEqual(server.main(argv), 0)
                self.assertEqual(constructor.call_args.args[0].instance, instance)
                self.assertEqual(constructor.call_args.args[0].control_socket, instance.control_socket)
                settings.assert_called_once_with()

    def test_main_with_a_missing_or_unreadable_phone_list_still_starts_the_browser_controller(self):
        from ce_browser_ctl import server
        for result, error in (({}, None), ({'phones': {'invalid': 'list'}}, None),
                              (None, server.launch.Refusal(10, 'unreadable settings'))):
            with self.subTest(result=result, error=error), patch.object(server.os, 'geteuid', return_value=self.OWNER_UID), \
                    patch.object(server.os, 'umask'), patch.object(server, 'journal_ui_logs'), \
                    patch.object(server, 'listen_sockets', return_value=[('control', Mock())]), \
                    patch.object(server.launch, 'read_settings', return_value=result, side_effect=error) as settings, \
                    patch.object(server, 'Controller', return_value=Mock(run=AsyncMock(return_value=0))) as controller:
                self.assertEqual(server.main([]), 0)
                settings.assert_called_once_with()
                config = controller.call_args.args[0]
                self.assertEqual(config.instance, I.MAIN)
                self.assertIsNone(config.fold)

    def test_kernel_peer_classification_uses_the_bound_instance(self):
        from ce_browser_ctl import server, Config
        for instance in (I.MAIN,):
            controller = server.Controller.__new__(server.Controller)
            controller.config, controller._facts = Config.for_instance(instance), None
            sock = Mock()
            with self.subTest(instance=instance.name), patch.object(server, 'Facts') as facts, \
                    patch.object(server, 'PinnedPeer') as peer:
                controller._pin(sock)
                facts.assert_called_once_with(instance=instance)
                peer.assert_called_once_with(sock, facts.return_value)


class StageDControllerSocketTemplateTests(unittest.TestCase):
    def test_main_controller_socket_has_no_stage_d_conditions(self):
        from support import ROOT
        template = (ROOT / 'kit/templates/ce-browser-controller.socket').read_text()
        main = I.render(template, I.MAIN)
        self.assertNotIn('ce-dev-stage-d', main)
        self.assertNotIn('ConditionPath', main)

    def test_main_controller_service_preserves_restart_policy(self):
        from support import ROOT
        from ce_browser_ctl import server as ctl_server
        template = (ROOT / 'kit/templates/ce-browser-controller.service').read_text()
        main = I.render(template, I.MAIN)
        self.assertIn(f'RestartPreventExitStatus={ctl_server.EXIT_ROOT} {ctl_server.EXIT_NO_SOCKET}\n', main)
        self.assertNotIn(' 23\n', main)

    def test_download_cap_mount_on_main(self):
        import ce_browser as B
        import ce_browser_download_cap as cap
        from support import ROOT
        templates = ROOT / 'kit/templates'
        main_docs = B.documents(templates, 62.8, instance=I.MAIN)
        self.assertIn(str(cap.MOUNT_UNIT_PATH), main_docs)
        self.assertIn(str(cap.UDEV_RULE_PATH), main_docs)
        self.assertNotIn(cap.MOUNT_UNIT, main_docs['/etc/systemd/system/ce-browser.service'])
        self.assertNotIn(cap.MOUNT_UNIT, main_docs['/etc/systemd/system/ce-browser-controller.service'])
        self.assertIn('download-mount-check', main_docs['/etc/systemd/system/ce-browser.service'])
        self.assertIn('download-mount-check', main_docs['/etc/systemd/system/ce-browser-controller.service'])
        self.assertNotIn(str(cap.BROWSER_DROPIN_PATH), main_docs)
        self.assertNotIn(str(cap.CONTROLLER_DROPIN_PATH), main_docs)
        dp = cap.dropin_text()
        self.assertIn('Requires=' + cap.MOUNT_UNIT + '\n', dp)
        self.assertIn('After=' + cap.MOUNT_UNIT + '\n', dp)
        self.assertIn('RequiresMountsFor=/home/j3w1/Downloads/ce-browser\n', dp)

    def test_stage_d_hold_blocks_release_apply(self):
        import ce_stage_d
        import ce_release

        with (patch.object(ce_release, 'require_host'),
              patch.object(ce_stage_d, 'probe',
                           return_value=ce_stage_d.HoldState(False, 'hold-present'))):
            with self.assertRaises(ce_stage_d.StageDHoldError) as rel_ctx:
                ce_release.apply('dev')
            self.assertEqual('hold-present', rel_ctx.exception.reason)
            self.assertEqual('release.apply', rel_ctx.exception.boundary)

    def test_release_2_records_endpoint_symlink_and_custody_guards(self):
        import stat
        import ce_stage_d
        expected_conditions = (
            'ConditionPathIsSymbolicLink=!/home/j3w1',
            'ConditionPathIsSymbolicLink=!/home/j3w1/.local',
            'ConditionPathIsSymbolicLink=!/home/j3w1/.local/state',
        )
        ctl_tpl = (support.ROOT / 'kit/templates/ce-browser-controller.service').read_text()
        main_ctl = I.render(ctl_tpl, I.MAIN)
        for cond in expected_conditions:
            self.assertNotIn(cond, main_ctl)

        # Startup custody guard admits absent endpoints and owner-owned 0700 directories,
        # and refuses symlinks, non-directories, foreign owners, and group/world-writable endpoints.
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp).resolve() / 'home'
            home.mkdir(mode=0o700)
            records_root = home / 'records'
            records_state = home / '.local' / 'state' / 'records'
            uid = os.geteuid()

            # Absent optional endpoints admitted.
            ce_stage_d.assert_records_endpoints_custody(
                records_root, records_state, boundary='test', owner_uid=uid, home_root=home,
            )

            # Valid owner-owned 0700 endpoints admitted.
            records_root.mkdir(mode=0o700)
            (home / '.local').mkdir(mode=0o700)
            (home / '.local' / 'state').mkdir(mode=0o700)
            records_state.mkdir(mode=0o700)
            ce_stage_d.assert_records_endpoints_custody(
                records_root, records_state, boundary='test', owner_uid=uid, home_root=home,
            )

            # Root-owned 0755 ~/.local intermediate (live dev host layout) admitted;
            # foreign-owned or group-writable ~/.local refused.
            real_fstat = os.fstat
            dot_local_ino = (home / '.local').stat().st_ino
            records_ino = records_root.stat().st_ino

            def spoof_ino(target_ino: int, *, spoof_uid: int, mode_bits: int | None = None):
                def _fake_fstat(fd):
                    st = real_fstat(fd)
                    if st.st_ino == target_ino:
                        mode = st.st_mode if mode_bits is None else (stat.S_IFMT(st.st_mode) | mode_bits)
                        return os.stat_result((
                            mode, st.st_ino, st.st_dev, st.st_nlink,
                            spoof_uid, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime,
                        ))
                    return st
                return _fake_fstat

            with patch.object(ce_stage_d.os, 'fstat', side_effect=spoof_ino(dot_local_ino, spoof_uid=0, mode_bits=0o755)):
                ce_stage_d.assert_records_endpoints_custody(
                    records_root, records_state, boundary='test', owner_uid=uid, home_root=home,
                )
            with patch.object(ce_stage_d.os, 'fstat', side_effect=spoof_ino(dot_local_ino, spoof_uid=uid + 1, mode_bits=0o755)):
                with self.assertRaises(ce_stage_d.StageDHoldError) as local_foreign_ctx:
                    ce_stage_d.assert_records_endpoints_custody(
                        records_root, records_state, boundary='test', owner_uid=uid, home_root=home,
                    )
            self.assertEqual('records-endpoint-foreign-custody', local_foreign_ctx.exception.reason)
            with patch.object(ce_stage_d.os, 'fstat', side_effect=spoof_ino(dot_local_ino, spoof_uid=0, mode_bits=0o775)):
                with self.assertRaises(ce_stage_d.StageDHoldError) as local_write_ctx:
                    ce_stage_d.assert_records_endpoints_custody(
                        records_root, records_state, boundary='test', owner_uid=uid, home_root=home,
                    )
            self.assertEqual('records-endpoint-writable-custody', local_write_ctx.exception.reason)

            # Foreign owner on final endpoint refused (while home ancestor stays admissible).
            with patch.object(ce_stage_d.os, 'fstat', side_effect=spoof_ino(records_ino, spoof_uid=uid + 1)):
                with self.assertRaises(ce_stage_d.StageDHoldError) as foreign_ctx:
                    ce_stage_d.assert_records_endpoints_custody(
                        records_root, records_state, boundary='test', owner_uid=uid, home_root=home,
                    )
            self.assertEqual('records-endpoint-foreign-custody', foreign_ctx.exception.reason)

            # Group-writable endpoint refused.
            os.chmod(records_root, 0o770)
            try:
                with self.assertRaises(ce_stage_d.StageDHoldError) as write_ctx:
                    ce_stage_d.assert_records_endpoints_custody(
                        records_root, records_state, boundary='test', owner_uid=uid, home_root=home,
                    )
                self.assertEqual('records-endpoint-writable-custody', write_ctx.exception.reason)
            finally:
                os.chmod(records_root, 0o700)

            # Regular file at endpoint refused.
            records_root.rmdir()
            records_root.write_text('not-a-dir')
            with self.assertRaises(ce_stage_d.StageDHoldError) as file_ctx:
                ce_stage_d.assert_records_endpoints_custody(
                    records_root, records_state, boundary='test', owner_uid=uid, home_root=home,
                )
            self.assertEqual('records-endpoint-non-directory', file_ctx.exception.reason)

            # Symlink at the records root refused.
            outside = pathlib.Path(tmp).resolve() / 'outside'
            outside.mkdir(mode=0o700)
            records_root.unlink()
            records_root.symlink_to(outside)
            with self.assertRaises(ce_stage_d.StageDHoldError) as link_ctx:
                ce_stage_d.assert_records_endpoints_custody(
                    records_root, records_state, boundary='test', owner_uid=uid, home_root=home,
                )
            self.assertEqual('records-endpoint-symlink', link_ctx.exception.reason)

            # Symlink at ~/.local/state ancestor refused.
            records_root.unlink()
            records_root.mkdir(mode=0o700)
            records_state.rmdir()
            (home / '.local' / 'state').rmdir()
            (home / '.local' / 'state').symlink_to(outside)
            with self.assertRaises(ce_stage_d.StageDHoldError) as anc_ctx:
                ce_stage_d.assert_records_endpoints_custody(
                    records_root, records_state, boundary='test', owner_uid=uid, home_root=home,
                )
            self.assertEqual('records-endpoint-symlink', anc_ctx.exception.reason)


if __name__ == '__main__':
    unittest.main()
