"""The OM Browser instance registry (om_browser_instances, PES #194), mocked: pure data, no machine state.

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
import om_browser_instances as I
import om_core

class TemplateIsolationTests(unittest.TestCase):
    def test_main_controller_cannot_connect_to_admission(self):
        import shlex

        import om_browser as B
        from om_telegram_relay import CONTROL_GROUP
        from support import ROOT

        templates = ROOT / 'kit/templates'
        readers = {}
        for instance in (I.MAIN,):
            docs = B.documents(templates, 62.8, instance=instance)
            unit = docs['/etc/systemd/system/' + instance.unit_prefix + '-controller.service']
            self.assertNotIn('/run/om-telegram/control.sock', unit)
            groups = {line.partition('=')[2] for line in unit.splitlines() if line.startswith('Group=')}
            for line in unit.splitlines():
                if line.startswith('SupplementaryGroups='):
                    groups.update(line.partition('=')[2].split())
            readers[instance.name] = groups

        self.assertNotIn(CONTROL_GROUP, readers['main'])
        socket = (templates / 'om-gov-admission.socket').read_text().splitlines()
        self.assertIn('SocketGroup=' + CONTROL_GROUP, socket)
        self.assertIn('SocketMode=0660', socket)
        hooks = [shlex.split(line.partition('=')[2]) for line in socket if line.startswith('ExecStartPost=')]
        self.assertEqual(hooks, [])
    def test_every_main_template_retains_the_frozen_text_with_explicit_process_view_correction(self):
        from support import ROOT
        templates = ROOT / 'kit/templates'
        self.assertEqual({p.name for p in templates.glob('om-browser*')}, set(FROZEN_MAIN_TEXT))
        for name, expected in FROZEN_MAIN_TEXT.items():
            with self.subTest(template=name):
                expected = (expected
                            .replace('/usr/local/lib/ce-devbox/', '/usr/local/lib/om/')
                            .replace('/etc/ce-devbox/', '/etc/om/')
                            .replace('/.cache/ce-devbox/', '/.cache/om/')
                            .replace('ce-devbox', 'omctl'))
                expected = expected.replace('CE Browser', 'OM Browser').replace('CE Hermes', 'OM Hermes')
                if name in ('om-browser-tls.socket', 'om-browser-ui.socket'):
                    # #776 retargets the guide named in the frozen socket comments.
                    guide = 'BROWSER-UI.md'
                    expected = expected.replace('docs/' + guide, 'docs/browser/' + guide)
                # Root35 corrects the literal byte freeze, retaining this original corpus as history.
                # Only these exact process-view additions are allowed; every old security line stays.
                if name in ('om-browser.service', 'om-browser-session.service', 'om-browser-display.service'):
                    expected = expected.replace('PrivateTmp=yes\n', 'PrivateTmp=yes\nPrivatePIDs=yes\n')
                if name == 'om-browser-controller.service':
                    expected = expected.replace('ReadWritePaths=/run/om-browser\n',
                                                'ReadWritePaths=/run/om-browser -/run/om-admin/om-refresh\n')
                    # #681: main controller runs state-gated download-mount-check and binds Downloads mandatorily;
                    # mount unit Requires/After/RequiresMountsFor are added by committed drop-ins upon explicit migration.
                    expected = expected.replace(
                        'ExecStart=/usr/bin/python3 -I /usr/local/lib/om/bin/om-browser-controller\n',
                        'ExecStartPre=+/usr/bin/python3 -I /usr/local/lib/om/bin/om-browser-launch download-mount-check\n'
                        'ExecStart=/usr/bin/python3 -I /usr/local/lib/om/bin/om-browser-controller\n',
                    ).replace(
                        'BindPaths=-/home/j3w1/.local/state/om-browser -/home/j3w1/Downloads/om-browser\n',
                        'BindPaths=-/home/j3w1/.local/state/om-browser /home/j3w1/Downloads/om-browser\n',
                    )
                    # #787: each controller serves Evidence on its own Files origin.
                    expected = expected.replace(
                        'InaccessiblePaths=-/run/dbus -/run/user\n',
                        'BindReadOnlyPaths=-/home/j3w1/.local/state/om/reports\n'
                        'InaccessiblePaths=-/run/dbus -/run/user\n',
                    )
                if name == 'om-browser.service':
                    condition = ('# The fixed root entry proves the manager PID view before dropping privileges. Only namespace\n'
                                 '# kernel facts are read as root; the profile reader runs after permanent owner/capability drop.\n'
                                 'ExecCondition=+/usr/bin/python3 -I '
                                 '/usr/local/lib/om/bin/om-browser-launch profile-check\n')
                    expected = expected.replace('ExecStart=', condition + 'ExecStart=', 1)
                    # #681: main browser runs state-gated download-mount-check and binds Downloads mandatorily;
                    # mount unit Requires/After/RequiresMountsFor are added by committed drop-ins upon explicit migration.
                    expected = expected.replace(
                        'ExecStart=/usr/bin/python3 -I /usr/local/lib/om/bin/om-browser-launch browser\n',
                        'ExecStartPre=+/usr/bin/python3 -I /usr/local/lib/om/bin/om-browser-launch download-mount-check\n'
                        'ExecStart=/usr/bin/python3 -I /usr/local/lib/om/bin/om-browser-launch browser\n',
                    ).replace(
                        'BindPaths=-/home/j3w1/.local/share/om-browser -/home/j3w1/Downloads/om-browser\n',
                        'BindPaths=-/home/j3w1/.local/share/om-browser /home/j3w1/Downloads/om-browser\n',
                    )
                if name == 'om-browser.slice':
                    # #44 documents the main browser's new memory budget in the shared slice.
                    expected = expected.replace(
                        "# The limits come from the host's visible memory (om_browser.memory_budget): MemoryMax is an eighth\n"
                        '# of it, at least 4G and at most 16G, and MemoryHigh is 1G below that. 62.8 GiB visible: 6G and 7G.\n',
                        '# MemoryMax is 15% of visible memory for the main browser and one eighth for other instances\n'
                        '# (om_browser.memory_budget). Round down to whole GiB, with a minimum of 4G and a maximum of 16G.\n'
                        '# MemoryHigh is 1G below MemoryMax.\n',
                    )
                if name == 'om-browser.tmpfiles':
                    # #335 corrects the freeze with exactly these lines: the 10-day private /tmp cleanup must never
                    # remove the X11 mountpoint folder of a unit that binds the display's sockets there.
                    expected += X11_CLEANUP_RULES_MAIN
                if name == 'om-browser-bus.conf':
                    # os#2 Piece D4: comment-only owner rewording (approved by OS lead).
                    old = 'only j3w1 may connect.'
                    self.assertEqual(expected.count(old), 1)
                    expected = expected.replace(old, 'only the owner may connect.', 1)
                if name == 'om-browser-controller.socket':
                    # os#2 Piece D4: comment-only owner rewording (approved by OS lead).
                    old = "# Anyone may connect: the owner's sessions and Orca (j3w1),"
                    self.assertEqual(expected.count(old), 1)
                    expected = expected.replace(old, "# Anyone may connect: the owner's sessions and Orca,", 1)
                if name == 'om-browser-tls-renew.timer':
                    # os#2 c1: comment-only gateway rewording (approved by OS lead, msg_3f740cbc893f).
                    old = "# Away from ce-edge's wildcard renewal at 04:00;"
                    self.assertEqual(expected.count(old), 1)
                    expected = expected.replace(old, "# Away from the gateway's wildcard renewal at 04:00;", 1)
                # Only the deployment fields in the historic bytes vary. The complete rendered
                # document, including every confinement directive, must still match.
                display = om_core._DEPLOY['owner_name']
                expected = (expected.replace('/home/j3w1', str(om_core.HOME))
                            .replace('User=j3w1\n', f'User={om_core.OWNER}\n')
                            .replace('Group=j3w1\n', f'Group={om_core.OWNER}\n')
                            .replace('0700 j3w1 j3w1 -', f'0700 {om_core.OWNER} {om_core.OWNER} -')
                            .replace('on the j3w1 profile', f'on the {display} profile')
                            .replace("nothing else of j3w1's", f"nothing else of {display}'s"))
                self.assertEqual(I.render((templates / name).read_text(), I.MAIN).encode(), expected.encode())

    def test_main_templates_are_staged(self):
        import om_browser as B
        from support import ROOT
        folder = ROOT / 'kit/templates'
        main = B.documents(folder, 62.8)
        for name in I.MAIN_ONLY:
            self.assertIn('/etc/systemd/system/' + name, main)
        self.assertNotIn('@I_', ''.join(main.values()))


class AdmissionIsolationTests(unittest.TestCase):
    def test_config_for_instance_keeps_main_defaults(self):
        from om_browser_ctl import Config
        self.assertEqual(Config(), Config.for_instance(I.MAIN))


    def test_native_host_classification_requires_isolation(self):
        import om_context
        import om_peer
        from om_browser_ctl import peers
        uids = {om_core.OWNER: 1000, 'om-hermes': 999, 'om-telegram': 998, 'root': 0}
        for instance in (I.MAIN,):
            cgroup = '0::/om.slice/' + instance.slice + '/' + instance.unit() + '/child'
            facts = {'uids': [1000] * 4, 'no_new_privileges': 1, 'cgroup': cgroup}
            self.assertEqual(om_context.classify(cgroup, 1, 1000), instance.context)
            self.assertEqual(peers.principal_of(facts, uids, instance), 'native_host')
            facts['no_new_privileges'] = 0
            with self.assertRaises(om_peer.Refusal):
                peers.principal_of(facts, uids, instance)
        self.assertNotIn('gateway', peers.AGENTS)

    def test_facts_rechecks_with_its_explicit_instance(self):
        import om_peer
        from om_browser_ctl import peers
        facts = {'uids': [1000] * 4, 'no_new_privileges': 1,
                 'cgroup': '0::/om.slice/om-browser.slice/om-browser.service'}
        with patch.object(om_peer, 'proc_facts', return_value=facts.copy()):
            self.assertEqual(peers.Facts({om_core.OWNER: 1000}, instance=I.MAIN)(123, 1000)['principal'], 'native_host')
        with patch.object(om_peer, 'proc_facts', return_value=dict(facts, no_new_privileges=0)):
            with self.assertRaises(om_peer.Refusal):
                peers.Facts({om_core.OWNER: 1000})(123, 1000)

    def test_vault_label_helpers_are_anchored_and_certificate_windows_are_main_only(self):
        import om_pm_api as api
        for instance in (I.MAIN,):
            cgroup = '0::/om.slice/' + instance.slice + '/' + instance.unit('-controller')
            self.assertEqual(api.principal(instance.controller_context, cgroup), api.CONTROLLER)
            self.assertEqual(api.principal(instance.controller_context, cgroup, 'owner_ui'), api.OWNER_UI)
            self.assertIs(api.controller_instance(instance.controller_context, cgroup), instance)
            self.assertEqual(api.certificate_window_allowed(instance.controller_context, cgroup), instance.cert_window)
            self.assertIsNone(api.controller_instance(instance.controller_context, '/other.service' + cgroup))

    def test_native_host_finds_only_its_own_anchored_browser_cgroup(self):
        import om_browser_native as N
        with tempfile.TemporaryDirectory() as d:
            proc = pathlib.Path(d)
            (proc / 'self').mkdir()
            for instance in (I.MAIN,):
                (proc / 'self/cgroup').write_text('0::/om.slice/' + instance.slice + '/' + instance.unit() + '/child')
                self.assertIs(N.instance_from_self(proc), instance)
            for cgroup in ('0::/user.slice/om-browser.service', '0::/other.service/om.slice/om-browser.slice/om-browser.service',
                           '0::/om.slice/om-browser.slice/om-browser-controller.service'):
                (proc / 'self/cgroup').write_text(cgroup)
                with self.assertRaises(ValueError):
                    N.instance_from_self(proc)

    def test_native_entry_ignores_the_socket_environment_and_refuses_an_unknown_cgroup(self):
        import om_browser_native as N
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
        import om_browser_launch as L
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
        program = '/usr/local/lib/om/bin/om-browser-launch'
        self.assertEqual(I.prose(program), program)

    def test_main_backup_branch_and_foreign_manifest_refusal(self):
        import om_browser_preserve as P
        self.assertEqual(P.paths().BRANCH, 'om-browser')
        self.assertIn('another', P.manifest_problem({'kind': P.KIND, 'schema': 1, 'instance': 'other'}))


class RegistryTests(unittest.TestCase):
    def test_main_keeps_todays_names(self):
        m = I.MAIN
        self.assertEqual(
            (m.unit_prefix, m.slice, m.group, str(m.runtime), str(m.api), m.display, str(m.data), str(m.state),
             str(m.downloads), m.mcp_name, m.hermes_name, str(m.settings), str(m.ui_settings), str(m.policies),
             str(m.credential), m.context, m.controller_context, m.tls_port, m.cookie_suffix, m.argv),
            ('om-browser', 'om-browser.slice', 'om-browser', '/run/om-browser', '/run/om-browser-api', ':47',
             f'{om_core.HOME}/.local/share/om-browser', f'{om_core.HOME}/.local/state/om-browser',
             f'{om_core.HOME}/Downloads/om-browser',
             'om-browser', 'om-browser', '/etc/om/browser.json', '/etc/om/browser-ui.json',
             '/etc/om/browser-policies', '/etc/om/browser/keyring.cred', 'CE BROWSER',
             'CE BROWSER CONTROLLER', 443, '', ''))
        self.assertEqual(str(m.control_socket), '/run/om-browser-api/control.sock')
        self.assertEqual((m.unit(), m.unit('-display'), m.file_name('om-browser-controller.socket')),
                         ('om-browser.service', 'om-browser-display.service', 'om-browser-controller.socket'))

    def test_main_matches_the_modules_that_still_spell_it_out(self):
        import om_browser_launch as launch
        import om_browser_agents as agents
        from om_browser_ctl import Config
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
            I.MAIN.file_name('chromium-policy-om-browser.json')

    def test_context_labels_name_one_instance(self):
        self.assertIs(I.of_context('CE BROWSER'), I.MAIN)
        self.assertIsNone(I.of_context('CE BROWSER — ISOLATION MISMATCH'))
        self.assertIsNone(I.of_context('ORCA TRUSTED OWNER'))

# Frozen main template text from e96a344c9c8c21c8bd88338f1a3eb80ca8877323, before placeholder conversion.
# Inline compressed JSON keeps every expected byte available in shallow CI checkouts and source archives.
FROZEN_MAIN_TEXT = json.loads(zlib.decompress(base64.b85decode(
    'c-rk;3v=5>lKv~R_ElNj5?`_{dudU(df8@050)Mqr&e1k2pExwK!A&fB;M8CZ@;g*X9fTtlAKkt+1g7g5%HSo>FMeIx~F^o`&BY&'
    'UZ=@@rqkwik+u9JzIoMCueScMf3kP})9^syF5L`AYIw1GIM`E{ubS=lO{#UEv)eqGw%hyX`)a?rTV#s<+vB&3)XT#pR^3*o-99+J'
    'e03S)%W<Ahd+ql9{e7#_LMur}?JW1=z)ORy9iYoLedoGv1$l7!YWp(Y`a`p+PL9;Bko+c7(=@#Ea;-9*Wz-+OQEL+~_C`8T*E8ko'
    'W}xq`lZQr24f0H7iGQne6=o`oRXZ)>cFBQtbw3XMF({>fk~o^Fe5@<|sUi;1hVR8Hnd*35fn<5_=ePG=HSy42635!lTk3qQQ%(KE'
    '35ZMYLSHM-&xu;l*)yG#4}%c>X9@1)<1ij6@FPWE7*e1o)DQhf<eX_g#R$$!o9Kb=j^bpZo40zF(#LeiaKv;(luMgBSa+T1DAO&~'
    'Y!Yi7x3}q&t$a4s+op}JHed1mD9mylZ==13-qg#-{W&JmtZlW;Tl|Gr<m2swZ|4W6$2*5xZNB6O(<BOgW?8Nu^8V$kK;L*pl=D;*'
    '(OX^=CHELf99%(G@-SxR;mto@zEaw|(^-%vQ(Wh1p)X&x>)$>3LUM1~lKWe2p@_KAuCn9Rx~eV|U#EHVK8%CpzGY^Q*34foz~jGN'
    '#``++({Rd^R%D013U5N6q*XpvqXGioQ+||y(L8C@mkfK%yB>rV^03)a86?6BqA=E%@oP0aI8(2?@BXAtyBo@1SHn}at5SUz>U*`j'
    '*)yU*B9kc$;1-mS>}JY?Z0Y7W$#T;LwYJvQx!-n+rfrAJw1hgNiLMU+=PZdEv}__R^kXj5B#O|BH=RcK0&)wv_w^Klr}P8;0Apn7'
    '$iS)JkVmJZn@?y4B5ha#3RR?Uawb`=dDZswF<26WB+j0^FSlZSN4=*|3_567zFC%GjfeRd3xIkx{7CiR3rH8fghmQlYFFPRsf@>I'
    '2CPhv)=%Un&r%6BBk%8x(_|7B6SH(%m$5X|FGa_S%O#fOU(E`J#GGSw^|Np?jqv0G@AT6o$uHxB2koCxWBqoKVP%DJdpgU<N&Hqd'
    '2a4}SiSI>NZr9aG3wc4BS#O$A3fWDTxy$%eGnIWWy7y+8yM}V<Z(PP_Mi~#{X_5EiB8tj;Cq=$^^B_%=wEuHbq_KzFhso#=(-0kb'
    '4}Itw9`TW$B<YOqY`#0fn7!;aqbqcG7*4``@8tBL-?@zUys38`MqxhNO^P^xnmW@^4)JkvtnY`IRmj>%XZ;yT&M-}KsN1s{)Xk)y'
    '<!R{W?(SEpMEe?BiSx;{cD=7@0<zk@W1Zh8>8;!&u27RZL6AZfe)c9I$#j3`^VP-i;9L2^*~MW0?8{)kM%52GjdgTh#NKr@N3c9P'
    'N`hkk$(~5~mozD+S)GbwZ=$oQ=O{jeEgR|-OVA^B$<0Abs|{)!eGZ|Yvwo8`G+9+8KQrc5(6+Wy?iQq^@RKF)HQ6sK={K~x$;_=g'
    'BP22f`wOW-3lMW&W%p@_E6C)nd($fdEN)tQD!CzLpdY4TI&0Ceyx>Rrz>@j6>cPr5g3R<goev*a@GyU23XVal`U~Pd{{~pC`<)M+'
    '4llhyOiMY!()-ba@d<Wk{Rs?D*d!*jun<N%UsU@}_k54mcOUhj$vh}EFma^gJbR;#_J$QU<;g@Kla5Ekt>q|&*!K4Vqssa#NMnFQ'
    'Gsv2wn5szu-FBm6fQ2LqY9_{LzD!}U#)LIItMROwRK9_8AY|xe8P-Oij+nBvrA`b+qV8^4q?=xVwM@DmBx=#AjDhaRvb)xJq@NTT'
    'gH2Co<|(wiJju|So+?ZcwH~Grnvl%@NR2=?saBe|Y;oEv!#_y_O;md~Ia`a0G8Ypug$AQ0$@ajwfJSL_T{#wmK(&iSkew&}MsME2'
    'g%(aWsXqhm$R3fgh#eNBIlWH`upX#Or}rT&6)W2cx2a{I5&X&kh^K7S2=loYQqj*cnXxQUd#_HGL9uvh`p=AMWlZWCH24zc@fs^$'
    '-N1J75(X8@tq(#DOh1UB9$6@|B1lS!RE!{Mt+MH-6~05Pe^gFY<zW#nz1hs8Z1I6zf@-x0*jYS+8OgKHuuttVECOqWG-sPLz~WEu'
    'yok)+Tha~XqunCS^8Wi}mYOWu&5SG({oP@8+n;!0Y>YQK1D7#taP#|hg>n(2z5Su}MXU<=#;yR#)q-czs<MOtv^0|H$eX>%O71)1'
    'U$YJ58rCxPCT+(zywe~V(di;&gGsK4B5C!F&pUV{U>q0F#HI=OMJw>Ez%1(tR2deqF;^v(^9194sPQ@$iWnFC2y2UFSnBdNfKPlE'
    'rb$eV_YZfDzx4N77w4awAJuT@{Hp^)>g&nTflO+f9kBhu+3;}Zr+)9<2lZ{|;{5B$>EQgQ1rOzc2vWx<`v+Gi!}Gz(@mb$myb3dT'
    'GP3!ZXnNDIZQf#Dsx@9Zj|q8$d53lc(29Pi9(~|u;C~11Vles<SZBzW@68_|aQJT%0TR?^$&Pj_o=%#hD7i*c75dEgevzi&FL!!n'
    '8ZhXXtaLd8@TtSdXb9stwy388L^sM3%P1!|6|ekaKt^R53(aCzYs(ZsgWInx{khjFDxslr?-soePfx!6r0zC^OkNzM*3J*l6qfje'
    'JjVpf=!`#tVvh++k%6I}q$$9cF?kVzvE)fgnv?XX4rzdEIhjwOQ)oEY<j+7w`|ef3W__7xvMbDv39V#is2CQ0Dmsys=@>Rw+%xCO'
    '8xI|R4Xp+!QI<-u5zi6^7hcp;HTk2jXa)lADk;d{ai68YSRxk7!4+6eE}UAU7n>Z)pf{;e9Vf+TOsaw~TBeF=l%O$;DNmSeK*LyW'
    '-GDJzG1r9G;SIsHUT2Glt0)<P7xIB|5AZvsrsuQ|gGn@#l5R26^m3--A9bb{$tZoOByQe#VFZj+^P}Dp4>meIH>qC6LitH;bbADe'
    'BuK)+9wDA(*P!#3GELEQ--}~1(&2;BA%TdN>uH!0cFPYQ!kiFqk@Yt^=zsy>;LG{J=@AKmKehpeinfoSjd~>FPVXD&iTMh`%)kf8'
    'eFZiUF3U)l5#6*-e+Z+9!Sy73&;SYN;Y33S&j4e@s@8FP&D9f~TVJCbT^rL%>vlHYkqnnGDr>1j3hEFWCv2Vs9scEb&#vKh3rERj'
    '(-K&>LsnA_U&&fqd^HV&n?OD=179~&V&7xDR%ID^LS*}R6vro@2Zsm!cbz|N{$lSmpG<F-_@}Sc0f4~FMJsbvP&g!{s15v$2lqe}'
    '2s>yZH!@oeO2~LPj0l1Au0aEEsw&m&GOza^abM*L{QoDtTKj~&#oC>(0F<Pj>&|c8!?t(fL&9yFfA?9A@~Sw)&g448f^v_^--kwG'
    '?(V^0?4&T;L}x)B0!1Y6^plYSg};O2gLC_LlYZdu;o$fOnr=WzMeY*jX<DRHn4z9B?7$ztAHp27ORv^wF|#a71PVSGyg6tWhv4DY'
    'Cw_Z4*l+tI;`h3kX%=R2RD4FnZ)8P4!%JvpU&k}{$4OHbx$cWB8J)oJ<roXSA+E_OngHW#F1S?^Yet8$m1EB*01O2lSPZz6b!6ng'
    'OO4~}Z_2goOk@?8L9=9y#rVNo+m|spZc87vzjeF4HkMwyg<nkyWm{cD;E9(R5YS|r&s1p_d8zi687)FO7Q~lE(F49F)9LZ7;Vtsz'
    'jS;2pMr;&QUB%*-fusYeXGRf?Py7tC`ZIZRcpob@PqlW+%*@dn3Uf|%9KhG-$ZM*(6{5fyWb#c-Z~88zS3!YCGJR)80cEWKYrGtC'
    'CYC)jAq(E&kRh<RwbcK%TUj=iZH`>V)2ed5S%srwUYTE&*-+JY_AUDsW|C%`!VQb<!cf=RDB06|E*O5Q3(Kimi<W7%UVJjO75G5h'
    'd|p(p;Gw=maEe#Ycg3dE&Tz0Y;6x5EH~BY`p;Lm@@V6-rBk0wcq9r)r1|vd&K9JD0&WHE!8;pO%%Oq_D&KQ}WMjj#I+(sNo6%ufo'
    'Qv$%^7MNFD)DruXW4z7?K|gpDS8ufD{kxIo$Ow(L^qb2aI$jGBD6*sV>{xTz+momYp#d_oXOKB>(tpZdgn{ARkiKj|%n=25J>qzc'
    '^GTe)K_;;$yCdX9nteY^-1>4PEIPybVIXsf!(w_SLU!UAHCx%k?A2U4vlS>h=Opz#wMG&TYXFJ*3iw7I5(pXd&xTV?JQe)Jh9bnf'
    'TkdVUO;=D3B{ub#8>N}6%(289K^bp#B{!-xjB95nSHpvY)4kJ!{dL)1$^`B)S-gkKrqOuj`i9|^X3Qm)$VjF0MJl^8azny9)jJYm'
    '-rNKloDVy{f4^#Fn`vIPtO3KZB4*zaa5i7`)Ok44DIw!;cd<{vf}$dfYGEQMaQ9Sz`F9aFn_Es+k@PCJHa>iSlf{xF`|}1=;8mVv'
    'YfVWFRTq{EyZK3S8|o)RS}zmAqCxSD&~&VQqlqD^j0<hOSl(<Ax;RLWmV-~~^z-hLcuE_s@uH`FeRaM!Y*^*#X4-8{PP_+9(tlBW'
    'IS4&=&W#j6L6Q#%udCVpD4qtd3yL?SOFhvrZ@rXP9eG8J=`phV9M5{C_uK8LZdY|TRQIjwzEj=zs=KMWA5{0_Kjy2xtb?~~1CqP|'
    'SR8i5C@v38(Svj{*v7;YYODBu%M)0D?szN5BRO#1EF_6QI8EHOHsOHaap$k@b^K0!!g)XMdwj*;yHEI(cOw?`n+qMW{^+S}?4>3Y'
    'So0`2-J&$Nq9|=3Zhp7ndwr+J@jg*hZNVibJqC(@ITAKXuk|pAIFs!^@k7C~XOcP8ZFMMjC<bE0^x}qS<yZf?G`-C1fQybySD4Hm'
    '12U7$#!8rD&rtn^pvVMZWo8nwp!uldj5Zu42@6ox=s$;TOj`g~R&zUAvQme;fN!AvL^e)MCu{8S%g(3A07<qG@s+?vqiGwZ86ZMA'
    'j^vLMU~c$)J|v!GDY?@&&}OoJOvaeu^p(jE1fOFp3!CI;=Yf*@-nQPgQ{UuuZ4n`q?&oWpj)ipsM=T$2cRO2ccVQm_f9v>42P1vu'
    'o^8;J%N|G~*IXA{H;G?lwn4stHs8jY-)g%n_mpzO0DdyP9Vhg>yq3nx#<tj9AscVMHW_4R6BwsTJ{dnFhU!#$HNVZ1NrLs5q}x!)'
    '_;9w>wl_>#TCJBY3JN&Z<zXJ_LvIE-*go9bYFDq#D-^TcO=vq@`mS6{`(=Y$M)Dl5;$m`*_qtnc^UHE6OetEQ-O{7-!f|0*Ov$=#'
    'cZdo0LVBxp0pe!YiI)cEVf}LAxK5;{-spUcnWgCP_D3{SyJ6o-3aFDk@cowieBS{H^Ed5;Nai8CRuJ6Ja89&KKD6D_f>qZ=p0oPc'
    'X&&mE92&&)O)BC(sK7^Ca>KTDgjGX%g*26>5!-9qbi0CzbDF?wFMWcLc`}A%VixK6OtQ*^)bF2qVYY(6=k@o}!^Y%5z<+0hJ_>^X'
    '=;t@=@iZKbf2AQlJp)OmzjFe3Ni9-mntGZF^V}o~Q^u$-2|zAUx4b7&0BYUXL=ZxG$+#0I>BNhww6jTM{Vl)BL0Ri5y0E--Z-{y?'
    'ZG$7cLd!Dp3@u_%7ir-J=ZIO+6>HEe<W_Hz)Td?%pMuX1+hRGk+7H`XGj}oDCOs>ktfaSgC*v&Vx(Q!Qbv9V-JK_)Kiym-?jXp_j'
    'Ks7_(`rh@d^|{RUe}VYKZxt{&=XlqQ_CDYRPE8(O&qOAv1_At{K&GaIKfC?X#N&WA^8Iu+&DSMU3(Wxa5kPH@HJm~k-Kz9}mfegd'
    'gh_2=k}Svj`C-OhL?zpUx&!r)f8&nG#)W`e@ma>0d2R$v)F!_fcp9Jw$g+qze-yugDZ-e2+K?+YBpM617r_6{?%S4WDhXj-EIo?I'
    'CSI`Ts5uY@=%8;p>n$H{+dOX3KseS7A8aO(CFZa|bFNXC7gnGAD$#+=7#ahGY`p3d&QAv{on=a%b8NB_YEf&NV=(V+vSG<l$`?rD'
    'kxSnX^L67~h!+t`{L+TdgO`rYIIr#BGB)%7k&?Mc$%-xG-#&`++(?O8+gN$DX9OkkZU4*F{?7T%6=f09{=r<Wml1d_ma>T!b~A*M'
    'WUbW_RoD8RMM3f?Yr-SePgW?M(o4&0>P+0Ak}#gFG|I2lj+%rSmBUOa)<S_t%AG^wP+m66ShB&1lP=E5JI-O0fk~9aK%S&a?=~;d'
    '{yU{Q+M!Ac-O`7ZwjQgsNn&yu^IEY@ZA0f}b5%tIpjUfV5icm`Rf>2;p0x|<(ByHtHBG_(@maIerM;`EH!_&ni#bD5aaL84((EYq'
    '{XbDX!dxyDvk#1|6$!`|nHOAp{w-~YIn8YAg~r{^ghA3O{k&2(Ny(%yB$)w7pFOsTO?0QchrM&}%_P`{S15eM(X}Y>y)>xGZ0B9C'
    ')A_{vGnAypxFpMAsA#(qMw!EDvTF#|OQIwgbOH?+X{w9r|FMaGVeZgQk8tQIn3=G@u}}M=#J=try4x+8J{Kz1m;GyHe#@|2wl{&j'
    'bwD7pFs2R_j}33+HYqN$25JJ++Nx*}=6v>u_V^CSKQ}9L`F!6~$5PGLTqqu>KK!+z{;#eQSO+XgbA9=YRkSEgoodRg>GShj65{69'
    'i=q0Dqn*L=aIpXUbXKy5wLDgEKMY(ogUg^;mca^i>QOmQXfrDVc3Gd1&N{Dk2oTO;#P0h?b4@v)w319pIh6`Fq?Yi_+r(>umU?Yy'
    'zKcO)siw4hYn)%eG($g7_#X}!oEuGX9OlVY5PBo^_W~NjWNcNHD@}<c)IT$)^!vcoi`GZ}J7k4EhHIZfs^#;~VMNO7&*DBe9THjX'
    'GWci3H57V(8V1kWIIQH34u<Bv9ond96YVNUw4~%g-YMtT;8#<w=1SF^6t`40iOIm-vNS@D50KpNkh4@t)(H?maO?f|StSuzsXQT?'
    '`d&P931nQCp!POlcsrY&PQC6O8iHJC%7<v*c`2*6x<a$tnNr?n$_uJlnOq)6F%C%!DJuc!6o|4Y(XXr)Zqw8{;E|+ys~@NiG3U%s'
    't`Ha08e37Ken=y5T`Of)n|Zl9JK6i;YJafvMKY2A$&#B-)UIUb#;hqh?+srQ&KV5L%#>8yTJ&dU4nA7i>p(HCEkmpKC>la(oaWcq'
    '<I@0^VS?wT7FzLOFyOYRfel=*lAr&)oWpaI%Eo#yC>x(9DF=p<$(5g^y7iaA!H);0SLpL<XMg|n;OxwlsM;_V#i2=pdwePZ<+K{Z'
    '#DSQ}RJ1`Zk)8^M;XGssLQ#UR<PzGl9e=F-TbH58*2R@{yva<S8f1{8J?5+cl7HU&b?(ZWN)6K(PieO~Nc^n5dwTNY*}-Y^V$hld'
    'jrnxL?#72!2mf|^@7}$w<rW?%3^7G@Ey?|3T=1*o%qQ~OYBf6F0W~iMRjJAst4MxPGAqXzA2>K^@+dzoEAtYf!IwzX4|;b~2VEOy'
    'BA4@->(9v)t?;8ZnFhZ0A1y~;I?d7|7ew3K$|aR?PMNyOG0q?`qFqg=tPFRW>Ko6%B=LewJ^3%lnk3}@Vp)?e3HBFD)GyOhFOwU+'
    '?u4+KH@uiJ%@w2zNz=8AX$;C3M;o~kWSc#m4P629>vR`RFm=d_d~K<mnZl4tIcU8M6s<o;qdihB`eIAMO%^G$UNr!<HaGK)6)U5j'
    'Gt4$#sz;&cZ8=1T7fWnb5%pP}iL#?88PPrmC#Tw=BiD$Zoqopr-RjtFm?de5cmK)j>-nL9UU?`^BI=Oqv?0I*uhzK=o==^iqlkRY'
    '0I=fsJz;~nENQiR19M4O;rSn{74gVNgO&fLyOnm+&n*;>!^3EX%QD~|lf=gq!zKhwsA`k~^#oQp%=s6xPgdFd<Q+0`=bPP+_AC#R'
    'p{#?3S#w;jCLt0Eju<I)KNN2@rf~LhlCA4vG@?z&X*kstC1#f_-(He<?FUn-!G@Bh6hI@vl)J0Q|7?}wU)o46`d9WewoD4Ml=zTM'
    'xD}a4q=>%}#(q=;e56S3%>+`E`>s;M@X{N7m3@;P7&8xk!5U`BjfD751e(NkOkBgVpDYM%c?KFC(NQj%tMy86bgjA{%q_wHYqXw>'
    'J-z>hn~KY8pdA5o70_;oWP15PF`N3x62Lprm6P?j^4_~+FKy-Sr5QkXV=-Ly?!E9hrHZ|jYO6zr-h@9U9EOm+VV(m`+a%Yr8AaR0'
    '9#!pwPUdeV(U-!{Cr3lhJLK}7Fs69&Z?<*%FB&8I{Z|N6<`ouxy-1ivvXUZ9`;r+{4eb|^G0J*sN%TvtLE<NTY(~LV1H-|-Eg4ye'
    'a8P~lLSTzq2n9D}?%1GA`+hQ+Hg|`gP4ygwSxDt30!=|aZG$#g=dCO{{>w*2%~1S>>-s>zTs)E+Gxr9=J$z%*-p#V%>~|`%`RA4i'
    'JD6h?29dqIKzO}Y;%jSl%Su*T#;ewf7_)NAXDL!;zXY;5Ru<5Sd&!hca-*IbLdSg44mZJoH`%(W+U1ysGcZz5_>A)1xsB{!uY8w%'
    '*6Qw`MTAaIOM3OXi2;OJ6>VZF9B8Hs`>{DyGc+;Cp7UJ!bT$roQmMAdbW%?oO4p*Aoy%9vOJHG}jn7#=rk=~0>(U0Y8FMG;QHKjy'
    '$z%a-HlXVF4$7J4SRtzufd@7$Rkp1)<@@t~j2UQUPU~~<#K=sJlm$-i08qonUny@vAm=mO_Uj@TJ>n%0T#f`RlZhoF8ME9FyeA1`'
    'DV5%&DAHE0ntQUOl8IdQYPB>j70n;hATW<y%4>>XO*~5KOLz&xu9)N8FoQ+jOm3P+QSmlh7&Ca3el468wBp5yIqk)uYBJrV6`_7y'
    'u?UF*m%+*b5vJ+2WO8MhDz~nLXN{h6M{!ymMw?Zv55OQ!EX(<@!d$)kB80<Ukic~}zsN|Wg|GOIn&^I!Q-4_WTWWKo^-+BZcP&Xh'
    'wJFVf_|mdFEIV=t1(o2it>xoD=Wp%}FMed&0P;HaOX{@$=c9w8lhdEBz7D>8{qvXV;iC4*(atw|;Eoyn*!|PSqO{F262^=K?)CCi'
    'gH+DBkW$j}#KUE$LZ>O~m9@wHti~s{vxz;2LqHy;=-L$UNsxzw0+1UjwO+TfWsL%t=g5vKpNzX$!1dZ3(pX;^cra2`-MzpOGGAnQ'
    '=Q(0ef@rO3w~W$Pxn|4K%#nBNRLQt*iW-eoq;tnt7v)m)c@)Z-iuaH%>yjCsbF9tO<C6%+<!MtqVYKCPodh#6forQ-+u%@IgiZ<9'
    'gdD^U7OIb_)L6o&btbxEJU(^jO;)eUTQ?_TC6qW@2NbmUdCPfDoR;-Ycm$5kDheo{?eyaKd~kGdwLdsrozd1a<@21rMsB1zA4zCl'
    '+OwTbIzUxIIQ+lnVj(}RoC3<$=OZO-8n8u(^Rrg1WnDgK3jZkzRmq_Fe@z>{Ynt#KCjy%s-%6;U%$}8&ml`}7Q?2n=|MP#7qiFO'
)))



#: What #335 adds to main's frozen om-browser.tmpfiles, rendered for main.
X11_CLEANUP_RULES_MAIN = (
    '# systemd-tmpfiles-clean empties each unit\'s private /tmp after 10 days (systemd\'s own tmp.conf), and an\n'
    '# empty folder there that a bind is mounted on goes too: with /tmp/.X11-unix gone, no new X client of that\n'
    '# unit (xclip, xdotool) reaches the display (#335). Excluded for every OM Browser unit that binds it; %b is the\n'
    '# boot ID in the private folder\'s name.\n'
    'x /tmp/systemd-private-%b-om-browser.service-*/tmp/.X11-unix\n'
    'x /tmp/systemd-private-%b-om-browser-display.service-*/tmp/.X11-unix\n'
    'x /tmp/systemd-private-%b-om-browser-controller.service-*/tmp/.X11-unix\n')

#: The audit (#335): every CE unit with PrivateTmp=yes that binds something into its private /tmp.
TMP_BIND_UNITS = {'om-browser.service', 'om-browser-display.service', 'om-browser-controller.service'}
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
    import om_browser
    from support import ROOT
    docs = {}
    for inst in I.INSTANCES.values():
        docs.update(om_browser.documents(ROOT / 'kit/templates', 62.8, instance=inst))
    for path in sorted((ROOT / 'kit/templates').iterdir()):
        if path.is_file() and not path.name.startswith('om-browser'):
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
        import om_browser
        main = om_browser.documents(visible_gib=62.8)['/etc/tmpfiles.d/om-browser.conf']
        self.assertTrue(main.endswith(X11_CLEANUP_RULES_MAIN))
        for line in main.splitlines():
            self.assertNotIn('om-browser*', line, 'one exact rule per unit, never a prefix glob')

    def test_the_check_fails_for_an_uncovered_bind_and_for_each_removed_rule(self):
        docs = every_unit_document()
        extra = dict(docs, **{'/etc/systemd/system/om-new.service':
                              '[Service]\nPrivateTmp=yes\nBindPaths=-/run/x:/tmp/.new-sock\n'})
        self.assertEqual(uncovered_tmp_binds(extra), {'om-new.service': ['/tmp/.new-sock']})
        for dest, text in docs.items():
            if not dest.startswith('/etc/tmpfiles.d/'):
                continue
            for line in [line for line in text.splitlines() if line.startswith('x ')]:
                with self.subTest(rule=line):
                    unit = line.split('%b-', 1)[1].split('-*/', 1)[0]
                    cut = dict(docs, **{dest: text.replace(line + '\n', '')})
                    self.assertIn(unit, uncovered_tmp_binds(cut))

    def test_the_glob_matches_as_tmpfiles_does(self):
        rule = ['x /tmp/systemd-private-%b-om-browser.service-*/tmp/.X11-unix'.split()[1]]
        base = '/tmp/systemd-private-' + BOOT_ID + '-'
        self.assertTrue(tmpfiles_ignores(rule, base + 'om-browser.service-Ab3xYz/tmp/.X11-unix'))
        self.assertTrue(tmpfiles_ignores(rule, base + 'om-browser.service-Ab3xYz/tmp/.X11-unix/X47'), 'contents too')
        for other in ('om-browser-controller.service-Ab3xYz/tmp/.X11-unix',     # another unit
                      'om-browser.service-Ab3xYz/tmp/other',
                      'om-browser.service-Ab/c/tmp/.X11-unix'):                    # * never crosses a slash
            self.assertFalse(tmpfiles_ignores(rule, base + other), other)
        self.assertFalse(tmpfiles_ignores(rule, '/tmp/systemd-private-' + 'f' * 32 + '-om-browser.service-A/tmp/.X11-unix'),
                         '%b is this boot only')


class StagedDocumentTests(unittest.TestCase):
    def test_every_staged_document_is_fully_rendered(self):
        import re
        import om_browser
        for inst in I.INSTANCES.values():
            docs = om_browser.documents(visible_gib=62.8, instance=inst)
            self.assertTrue(docs)
            for dest, text in docs.items():
                with self.subTest(instance=inst.name, dest=dest):
                    self.assertIsNone(re.search(r'@(?:I|MEMORY)_[A-Z_]*@', text))


class ControllerEntryBindingTests(unittest.TestCase):
    # The account that owns this test's own hold and records folders (tests/support), never root: 1000 here, 1001 on a
    # hosted runner.
    OWNER_UID = os.getuid() or 1000

    def test_entrypoint_binds_config_from_argv_only(self):
        from om_browser_ctl import server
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
        from om_browser_ctl import server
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
        from om_browser_ctl import server, Config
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
        template = (ROOT / 'kit/templates/om-browser-controller.socket').read_text()
        main = I.render(template, I.MAIN)
        self.assertNotIn('om-hold', main)
        self.assertNotIn('ConditionPath', main)

    def test_main_controller_service_preserves_restart_policy(self):
        from support import ROOT
        from om_browser_ctl import server as ctl_server
        template = (ROOT / 'kit/templates/om-browser-controller.service').read_text()
        main = I.render(template, I.MAIN)
        self.assertIn(f'RestartPreventExitStatus={ctl_server.EXIT_ROOT} {ctl_server.EXIT_NO_SOCKET}\n', main)
        self.assertNotIn(' 23\n', main)

    def test_download_cap_mount_on_main(self):
        import om_browser as B
        import om_browser_download_cap as cap
        from support import ROOT
        templates = ROOT / 'kit/templates'
        main_docs = B.documents(templates, 62.8, instance=I.MAIN)
        self.assertIn(str(cap.MOUNT_UNIT_PATH), main_docs)
        self.assertIn(str(cap.UDEV_RULE_PATH), main_docs)
        self.assertNotIn(cap.MOUNT_UNIT, main_docs['/etc/systemd/system/om-browser.service'])
        self.assertNotIn(cap.MOUNT_UNIT, main_docs['/etc/systemd/system/om-browser-controller.service'])
        self.assertIn('download-mount-check', main_docs['/etc/systemd/system/om-browser.service'])
        self.assertIn('download-mount-check', main_docs['/etc/systemd/system/om-browser-controller.service'])
        self.assertNotIn(str(cap.BROWSER_DROPIN_PATH), main_docs)
        self.assertNotIn(str(cap.CONTROLLER_DROPIN_PATH), main_docs)
        dp = cap.dropin_text()
        self.assertIn('Requires=' + cap.MOUNT_UNIT + '\n', dp)
        self.assertIn('After=' + cap.MOUNT_UNIT + '\n', dp)
        self.assertIn(f'RequiresMountsFor={om_core.HOME}/Downloads/om-browser\n', dp)

    def test_stage_d_hold_blocks_release_apply(self):
        import om_hold
        import om_release

        with (patch.object(om_release, 'require_host'),
              patch.object(om_hold, 'probe',
                           return_value=om_hold.HoldState(False, 'hold-present'))):
            with self.assertRaises(om_hold.StageDHoldError) as rel_ctx:
                om_release.apply('dev')
            self.assertEqual('hold-present', rel_ctx.exception.reason)
            self.assertEqual('release.apply', rel_ctx.exception.boundary)

    def test_release_2_records_endpoint_symlink_and_custody_guards(self):
        import stat
        import om_hold
        expected_conditions = (
            f'ConditionPathIsSymbolicLink=!{om_core.HOME}',
            f'ConditionPathIsSymbolicLink=!{om_core.HOME}/.local',
            f'ConditionPathIsSymbolicLink=!{om_core.HOME}/.local/state',
        )
        ctl_tpl = (support.ROOT / 'kit/templates/om-browser-controller.service').read_text()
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
            om_hold.assert_records_endpoints_custody(
                records_root, records_state, boundary='test', owner_uid=uid, home_root=home,
            )

            # Valid owner-owned 0700 endpoints admitted.
            records_root.mkdir(mode=0o700)
            (home / '.local').mkdir(mode=0o700)
            (home / '.local' / 'state').mkdir(mode=0o700)
            records_state.mkdir(mode=0o700)
            om_hold.assert_records_endpoints_custody(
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

            with patch.object(om_hold.os, 'fstat', side_effect=spoof_ino(dot_local_ino, spoof_uid=0, mode_bits=0o755)):
                om_hold.assert_records_endpoints_custody(
                    records_root, records_state, boundary='test', owner_uid=uid, home_root=home,
                )
            with patch.object(om_hold.os, 'fstat', side_effect=spoof_ino(dot_local_ino, spoof_uid=uid + 1, mode_bits=0o755)):
                with self.assertRaises(om_hold.StageDHoldError) as local_foreign_ctx:
                    om_hold.assert_records_endpoints_custody(
                        records_root, records_state, boundary='test', owner_uid=uid, home_root=home,
                    )
            self.assertEqual('records-endpoint-foreign-custody', local_foreign_ctx.exception.reason)
            with patch.object(om_hold.os, 'fstat', side_effect=spoof_ino(dot_local_ino, spoof_uid=0, mode_bits=0o775)):
                with self.assertRaises(om_hold.StageDHoldError) as local_write_ctx:
                    om_hold.assert_records_endpoints_custody(
                        records_root, records_state, boundary='test', owner_uid=uid, home_root=home,
                    )
            self.assertEqual('records-endpoint-writable-custody', local_write_ctx.exception.reason)

            # Foreign owner on final endpoint refused (while home ancestor stays admissible).
            with patch.object(om_hold.os, 'fstat', side_effect=spoof_ino(records_ino, spoof_uid=uid + 1)):
                with self.assertRaises(om_hold.StageDHoldError) as foreign_ctx:
                    om_hold.assert_records_endpoints_custody(
                        records_root, records_state, boundary='test', owner_uid=uid, home_root=home,
                    )
            self.assertEqual('records-endpoint-foreign-custody', foreign_ctx.exception.reason)

            # Group-writable endpoint refused.
            os.chmod(records_root, 0o770)
            try:
                with self.assertRaises(om_hold.StageDHoldError) as write_ctx:
                    om_hold.assert_records_endpoints_custody(
                        records_root, records_state, boundary='test', owner_uid=uid, home_root=home,
                    )
                self.assertEqual('records-endpoint-writable-custody', write_ctx.exception.reason)
            finally:
                os.chmod(records_root, 0o700)

            # Regular file at endpoint refused.
            records_root.rmdir()
            records_root.write_text('not-a-dir')
            with self.assertRaises(om_hold.StageDHoldError) as file_ctx:
                om_hold.assert_records_endpoints_custody(
                    records_root, records_state, boundary='test', owner_uid=uid, home_root=home,
                )
            self.assertEqual('records-endpoint-non-directory', file_ctx.exception.reason)

            # Symlink at the records root refused.
            outside = pathlib.Path(tmp).resolve() / 'outside'
            outside.mkdir(mode=0o700)
            records_root.unlink()
            records_root.symlink_to(outside)
            with self.assertRaises(om_hold.StageDHoldError) as link_ctx:
                om_hold.assert_records_endpoints_custody(
                    records_root, records_state, boundary='test', owner_uid=uid, home_root=home,
                )
            self.assertEqual('records-endpoint-symlink', link_ctx.exception.reason)

            # Symlink at ~/.local/state ancestor refused.
            records_root.unlink()
            records_root.mkdir(mode=0o700)
            records_state.rmdir()
            (home / '.local' / 'state').rmdir()
            (home / '.local' / 'state').symlink_to(outside)
            with self.assertRaises(om_hold.StageDHoldError) as anc_ctx:
                om_hold.assert_records_endpoints_custody(
                    records_root, records_state, boundary='test', owner_uid=uid, home_root=home,
                )
            self.assertEqual('records-endpoint-symlink', anc_ctx.exception.reason)


if __name__ == '__main__':
    unittest.main()
