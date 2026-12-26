"""Local live fixture: the real controller certificate guard with an empty synthetic ledger.

The Node harness supplies one engine event, executes the guard's CDP request in its scratch Chromium, and answers it.
No broker socket, live store, owner profile or network is opened here.
"""
import asyncio
import json
import pathlib
import sys
from types import SimpleNamespace

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[4] / 'lib'))
from ce_browser_ctl.certs import Certs  # noqa: E402


class Engine:
    async def call(self, method, params, **kw):
        assert method == 'cdp.send' and params['method'] == 'Target.closeTarget'
        print(json.dumps({'method': method, 'params': params}), flush=True)
        return json.loads(await asyncio.to_thread(sys.stdin.readline))


class Broker:
    async def call(self, request, **kw):
        assert request['operation'] == 'pm.cert_check'
        return {'accepted': False}          # a revoked or unrecorded decision, synthetic only


async def main():
    event = json.loads(sys.stdin.readline())
    ctl = SimpleNamespace(engine=Engine(), broker=Broker(),
        control=SimpleNamespace(lease=None, events=SimpleNamespace(add=lambda *a, **kw: None)),
        journal=lambda **kw: None, log=lambda *a: None)
    certs = Certs(ctl)
    await certs.guard(event)
    print(json.dumps({'guard': list(certs.closed)}), flush=True)


if __name__ == '__main__':
    asyncio.run(main())
