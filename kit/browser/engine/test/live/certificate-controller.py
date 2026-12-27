"""LIVE synthetic fixture: source controller, engine and desktop on the harness's private Chromium/display.

Only the fixture broker writes the scratch policy file. No installed socket, vault, profile or owner display is used.
OM_CERT_CONTROLLER_LIB can select a retained source baseline to demonstrate that the same R1 regression fails there.
"""
import asyncio
import dataclasses
import hashlib
import json
import os
import pathlib
import ssl
import sys
import threading
import time
import uuid

LIB = pathlib.Path(__file__).resolve().parents[4] / 'lib'
sys.path.insert(0, str(LIB))
if os.environ.get('OM_CERT_CONTROLLER_LIB'):
    sys.path.insert(0, os.environ['OM_CERT_CONTROLLER_LIB'])

from om_browser_ctl import Config, certs, tools  # noqa: E402
from om_browser_ctl.desktop import Desktop  # noqa: E402
from om_browser_ctl.control import Refused, Session  # noqa: E402
from om_browser_ctl.peers import Principal  # noqa: E402
from om_browser_ctl.server import Controller  # noqa: E402
from om_browser_ctl.broker import Broker as ThreadBroker  # noqa: E402


async def until(fn, timeout=20):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if fn():
            return
        await asyncio.sleep(0.025)
    raise AssertionError('fixture condition did not arrive')


async def main():
    spec = json.loads(sys.stdin.readline())
    root = pathlib.Path(spec['dir'])
    leaf = hashlib.sha256(ssl.PEM_cert_to_DER_cert((root / 'cert.pem').read_text())).hexdigest()
    windows, logs = [], []
    typing = None
    open_entered, open_release, open_landed = threading.Event(), threading.Event(), threading.Event()

    # Actual source broker/store seam in private scratch, including durable fence and atomic policy writes.
    import om_password_manager as pm
    import om_pm_store as pms
    import om_pm_api as api
    import om_secrets as secrets
    state = root / 'broker-state'
    state.mkdir(mode=0o700)
    pm.STATE, pm.CERT_WINDOW = state, root / 'policy/om-cert-window.json'
    account = pms.new_account(account_id=str(uuid.uuid4()), path='/lan/nas/fixture/', label='Synthetic device',
                              service='nas', now=time.time(), origins=['https://nas.lan'])
    pms.cert_accept(account, 'nas.lan', leaf, None, by={'principal': 'owner'}, now=time.time())
    with pms.Store(state).writing(create=True) as tx:
        tx.partition('prod')['accounts'][account['id']] = account
        tx.commit(force=True)
    resolution = api.socket.getaddrinfo
    def fixture_resolution(host, port, *args, **kw):
        if host == 'nas.lan':
            import socket
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('192.0.2.60', port))]
        return resolution(host, port, *args, **kw)
    api.socket.getaddrinfo = fixture_resolution
    late_codes = []
    def late_window(request):
        """Delay before handler entry, as a connected request waiting for an Accept=yes service slot would wait."""
        state = request.get('state')
        if state == 'open':
            open_entered.set()
            assert open_release.wait(45), 'late open was not released'
        if state == 'close' and spec['mode'] == 'q2':
            raise ConnectionResetError('synthetic old controller died before close dispatch')
        try:
            result = pm.serve(request, {}, {'principal': 'controller', 'mode': 'synthetic'}, lambda: None,
                              lambda: (_ for _ in ()).throw(AssertionError('no vault IO')))
            if state:
                windows.append(state)
            return result
        except secrets.Coded as e:
            if state == 'open':
                late_codes.append(e.code)
            raise
        finally:
            if state == 'open':
                open_landed.set()

    class Broker:
        async def call(self, request, **kw):
            op = request['operation']
            if op == 'pm.cert_check':
                return {'accepted': spec['mode'] == 'r1' and request['host'] == 'nas.lan' and request['sha256'] == leaf}
            assert op == 'pm.cert_window', op
            if request['state'] == 'reset':
                return {'state': 'reset'}  # R2 deliberately leaves the independently supplied prior policy file
            if request['state'] == 'prepare':
                return {'state': 'prepare', 'permit': 'a' * 32}
            windows.append({'state': request['state'], 'typing_running': typing is not None and not typing.done()})
            path = root / 'policy/om-cert-window.json'
            temporary = path.with_suffix('.tmp')
            temporary.write_text(json.dumps({'SSLErrorOverrideAllowedForOrigins': ['nas.lan'] if request['state'] == 'open' else []}))
            temporary.chmod(0o644)
            temporary.replace(path)
            return {'state': request['state']}

    kwargs = dict(state=root / 'controller', downloads=root / 'downloads', home=root / 'home',
                  cdp_endpoint=spec['endpoint'], engine_modules=pathlib.Path(spec['modules']),
                  engine=LIB.parent / 'browser/engine/engine.js', display=spec['display'], xauthority=root / 'no-xauth')
    if 'cert_window_reader' in {f.name for f in dataclasses.fields(Config)}:
        kwargs['cert_window_reader'] = (lambda: certs.read_window(root / 'policy/om-cert-window.json')) if spec['mode'] in ('r2', 'f1', 'q2') \
            else lambda: ([], 0.0)  # fake old closed state for r1/r3, never the host policy file
    config = Config(**kwargs)
    class LocalDesktop(Desktop):
        @property
        def vnc_socket(self):
            return root / 'vnc.sock'          # never the real browser's desktop in /run/om-browser
    class HeadlessDesktop(LocalDesktop):
        async def clipboard_clear(self):
            return {}                         # r3 has no X display; its assertions use page/CDP input only
    ctl = Controller(config, broker=ThreadBroker(late_window) if spec['mode'] in ('f1', 'q2') else Broker(), log_fn=logs.append,
                     desktop=(HeadlessDesktop if spec['mode'] in ('r2', 'r3') else LocalDesktop)(config))
    task = asyncio.create_task(ctl.run([], signals=False))
    try:
        await until(lambda: ctl.engine_tools and not ctl.certs.scanning, 45)
        async def cdp(target, method, params=None):
            return await ctl.engine.call('cdp.send', {'target': target, 'method': method, 'params': params or {}}, timeout=10)
        async def blank():
            target = (await cdp('browser', 'Target.createTarget', {'url': 'about:blank'}))['result']['targetId']
            await ctl.engine.call('page.certificate_documents', {'target_id': target})
            return target
        agent = Session('synthetic-agent', Principal('orca_agent', 'ORCA AGENT', os.getuid(), os.getpid()))
        if spec['mode'] in ('f1', 'q2'):
            tick = [time.monotonic()]
            ctl.certs.clock = lambda: tick[0]
            flow = asyncio.create_task(ctl.certs.apply('late-open-fixture', 'nas.lan', leaf, on_behalf='orca_agent'))
            await until(open_entered.is_set)
            flow.cancel()
            try:
                await flow
            except asyncio.CancelledError:
                pass
            if spec['mode'] == 'q2':
                # Retain only the independently running old broker request; the old controller has stopped.
                ctl.stop()
                await asyncio.wait_for(task, 15)
                ctl = Controller(config, broker=ThreadBroker(late_window), log_fn=logs.append,
                                 desktop=LocalDesktop(config))
                task = asyncio.create_task(ctl.run([], signals=False))
                await until(lambda: ctl.engine.state == 'connected' and not ctl.certs.scanning, 45)
                ctl.certs.clock = lambda: tick[0]
            target = await blank()
            await cdp(target, 'Page.navigate', {'url': 'data:text/html,<title>Fenced input</title><input autofocus>'})
            await cdp('browser', 'Target.activateTarget', {'targetId': target})
            ctl.control.observed(agent, 'desktop', ctl.control.epoch)
            sizes = []
            runner = ctl.desktop.runner
            async def observed(argv, **kw):
                if argv[1:2] == ['type']:
                    sizes.append(len(kw['stdin']))
                return await runner(argv, **kw)
            ctl.desktop.runner = observed
            try:
                await tools.desktop(ctl, agent, {'action': 'type', 'text': 'synthetic input'})
            except Refused as e:
                assert e.code == 'certificate_interstitial'
            else:
                raise AssertionError('input released during effective policy/reload margin')
            assert not sizes
            # Both real Chromium reload time and a controller clock past the old 171 s bound are exercised.
            await asyncio.sleep(22)
            tick[0] += 300
            before_late = ctl.certs.blocked()
            open_release.set()
            await until(open_landed.is_set)
            await asyncio.sleep(12)
            await cdp(target, 'Page.navigate', {'url': spec['changed_url']})
            await until(lambda: target in ctl.certs.tabs)
            current = await ctl.certs.look(target)
            print(json.dumps({'scenario': spec['mode'], 'old_request_refused': late_codes == ['refused'],
                              'policy_closed': not json.loads((root / 'policy/om-cert-window.json').read_text())[
                                  'SSLErrorOverrideAllowedForOrigins'], 'before_late_blocked': before_late,
                              'changed_leaf_overridable': current.get('overridable'),
                              'characters_during_margin': sum(sizes), 'new_controller': spec['mode'] == 'q2'}), flush=True)
            assert late_codes == ['refused'], 'a queued old open must fail its broker fence'
            assert spec['mode'] != 'f1' or before_late is False, 'only the fence may refuse the late open, no other hold'
            assert current['interstitial'] is True and current['overridable'] is False
            return
        if spec['mode'] == 'r2':
            async def refused_input():
                assert not ctl.certs.scanning and not ctl.certs.tabs and not ctl.certs.pending
                try:
                    await tools.cdp(ctl, agent, {'target': 'browser', 'method': 'Target.getTargets'})
                except Refused as e:
                    assert e.code == 'certificate_interstitial', e.code
                else:
                    raise AssertionError('a fresh controller admitted input before its recovered window settled')
            await refused_input()
            ctl.stop()
            await asyncio.wait_for(task, 15)
            ctl = Controller(config, broker=Broker(), log_fn=logs.append, desktop=HeadlessDesktop(config))
            task = asyncio.create_task(ctl.run([], signals=False))
            await until(lambda: ctl.engine.state == 'connected' and not ctl.certs.scanning, 45)
            await refused_input()
            print(json.dumps({'restart_open_window': 'held', 'root_policy_validation': True}), flush=True)
            policy = root / 'policy/om-cert-window.json'
            temporary = policy.with_suffix('.tmp')
            temporary.write_text(json.dumps({'SSLErrorOverrideAllowedForOrigins': []}))
            temporary.chmod(0o644)
            temporary.replace(policy)
            ctl.stop()
            await asyncio.wait_for(task, 15)
            ctl = Controller(config, broker=Broker(), log_fn=logs.append, desktop=HeadlessDesktop(config))
            task = asyncio.create_task(ctl.run([], signals=False))
            await until(lambda: ctl.engine.state == 'connected' and not ctl.certs.scanning, 45)
            await refused_input()
            await asyncio.sleep(22)            # real elapsed reload margin, no fake clock
            await refused_input()
            print(json.dumps({'restart_closed_window_after_22s': 'held',
                              'remaining_startup_allowance_s': round(ctl.certs.hold_until - time.monotonic(), 1)}), flush=True)
            return
        if spec['mode'] == 'r3':
            for url, error in ((spec['dns_url'], 'ERR_NAME_NOT_RESOLVED'), (spec['refused_url'], 'ERR_CONNECTION_REFUSED')):
                target = await blank()
                result = await cdp(target, 'Page.navigate', {'url': url})
                assert error in result['result'].get('errorText', ''), result
                await until(lambda: target in ctl.certs.documents and not ctl.certs.pending and not ctl.certs.tabs)
                state = await ctl.certs.look(target)
                assert state['interstitial'] is False and state['document_verified'] is True, state
                assert ctl.certs.status()['interstitials'] == []
                await tools.cdp(ctl, agent, {'target': 'browser', 'method': 'Target.getTargets'})
                print(json.dumps({'network_error': error, 'controller_pending': False, 'agent_cdp': 'allowed'}), flush=True)
                await cdp('browser', 'Target.closeTarget', {'targetId': target})
            target = await blank()
            await cdp(target, 'Page.navigate', {'url': spec['url']})
            await until(lambda: target in ctl.certs.tabs)
            try:
                await tools.cdp(ctl, agent, {'target': 'browser', 'method': 'Target.getTargets'})
            except Refused as e:
                assert e.code == 'certificate_interstitial', e.code
            else:
                raise AssertionError('a real certificate warning must still hold agent input')
            assert ctl.certs.status()['interstitials'][0]['error'].endswith('ERR_CERT_AUTHORITY_INVALID')
            print(json.dumps({'certificate_warning': True, 'agent_cdp': 'refused'}), flush=True)
            return

        focused, automatic = await blank(), await blank()
        # The focused page moves to unaccepted leaf B after the window for accepted leaf A becomes effective.
        html = ('<title>Typing fixture</title><input autofocus><script>setTimeout(()=>location.href='
                + json.dumps(spec['changed_url']) + ',14000)</script>')
        import urllib.parse
        await cdp(focused, 'Page.navigate', {'url': 'data:text/html,' + urllib.parse.quote(html)})
        await cdp('browser', 'Target.activateTarget', {'targetId': focused})
        await cdp(focused, 'Runtime.evaluate', {'expression': 'document.querySelector("input").focus()'})
        proc = await asyncio.create_subprocess_exec('/usr/bin/xdotool', 'search', '--onlyvisible', '--name', 'Typing fixture',
            env=ctl.desktop.env(), stdout=asyncio.subprocess.PIPE)
        output, _ = await proc.communicate()
        assert proc.returncode == 0 and output.strip(), 'private Chromium window must be visible'
        window = output.splitlines()[0].decode()
        proc = await asyncio.create_subprocess_exec('/usr/bin/xdotool', 'windowfocus', '--sync', window,
            env=ctl.desktop.env())
        assert await proc.wait() == 0
        entered = asyncio.Event()
        sizes = []
        runner = ctl.desktop.runner
        async def observed(argv, **kw):
            if argv[1:2] == ['type']:
                sizes.append(len(kw['stdin']))
                entered.set()
            return await runner(argv, **kw)
        ctl.desktop.runner = observed
        ctl.control.observed(agent, 'desktop', ctl.control.epoch)
        started = time.monotonic()
        typing = asyncio.create_task(tools.desktop(ctl, agent, {'action': 'type', 'text': ('thisisunsafe' * 364)[:4000]}))
        await entered.wait()
        await asyncio.sleep(1)
        await cdp(automatic, 'Page.navigate', {'url': spec['url']})
        result = await asyncio.gather(typing, return_exceptions=True)
        elapsed = time.monotonic() - started
        await until(lambda: windows and windows[-1]['state'] == 'close', 30)
        await asyncio.sleep(max(0, 23 - (time.monotonic() - started)))
        interrupted = isinstance(result[0], Refused) and result[0].code == 'certificate_interstitial'
        observation = {'typing_interrupted': interrupted, 'typing_seconds': round(elapsed, 2),
                       'characters_dispatched': sum(sizes), 'windows': windows,
                       'changed_tab_guarded_after_load': any(e['target'] == focused for e in ctl.certs.closed)}
        print(json.dumps(observation), flush=True)
        assert all(not w['typing_running'] for w in windows), 'a policy window opened while agent typing was running'
        assert interrupted and sum(sizes) < 4000, 'typing must stop and discard the remainder'
        state = await ctl.certs.look(focused)
        assert state['interstitial'] is True and state['leaf_sha256'] != leaf, state
    finally:
        open_release.set()
        if typing is not None and not typing.done():
            typing.cancel()
            await asyncio.gather(typing, return_exceptions=True)
        ctl.stop()
        await asyncio.wait_for(task, 15)
        (root / 'controller.log').write_text('\n'.join(logs))


if __name__ == '__main__':
    asyncio.run(main())
