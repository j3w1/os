"""The controller's client of the root vault broker (/run/om-secrets/broker.sock): pm.* requests as the
CE BROWSER CONTROLLER context, the one shared interface for the login flows, the extension's native host
and the owner's private UI.

Every request names whom the controller acts for (`on_behalf`, om_pm_api.principal): the login's requester
principal for a login (the broker serves it as `controller`: reads, pm.fill, pm.totp, pm.login_result), and
`owner_ui` for the owner's private UI and its panel (everything the owner may). The broker classifies the
controller from the kernel; on_behalf only says which of its two principals it is, and labels the audit.

One request per connection, through om_pm_api.call in a worker thread, so the event loop never waits on the
vault. A refusal comes back as the broker sent it (om_secrets.Coded with its code). A request that never
reached the broker is `unavailable` (no socket, nobody listening, not allowed to connect) or, when it cannot
even be encoded, `refused`; one that may have reached it without an answer is `unknown_outcome` for a write
(never replayed) and `unavailable` for a read. Values pass through and are never logged or kept here, and a
failure is raised outside the except block that saw it: the client's error (a UnicodeEncodeError holds the
whole request, a value included) never rides along as its __context__.
"""
from __future__ import annotations

import asyncio
import re

import om_pm_api
import om_secrets as s

#: Errors that can only happen before anything was sent: no socket, nobody listening, not allowed to connect.
NOT_SENT = (FileNotFoundError, ConnectionRefusedError, PermissionError)
#: Writes: an answer lost after sending may have been applied.
WRITES = frozenset({'pm.write', 'pm.propose', 'pm.confirm', 'pm.import', 'pm.sync', 'pm.login_result', 'pm.cert',
                    'pm.cert_window'})
#: on_behalf is a principal word: the requester's kind for a login, om_pm_api.OWNER_UI for the owner's UI.
WORD = re.compile(r'[a-z][a-z_]{0,31}\Z')


class NotSent(s.Coded):
    """A local failure proving that this request never reached the broker, unlike a broker's `unavailable`."""


class Broker:
    def __init__(self, call=None):
        """call(request) -> result: om_pm_api.call by default; tests pass a fake."""
        self._call = call or om_pm_api.call

    async def call(self, request: dict, *, on_behalf: str) -> dict:
        if not isinstance(request, dict) or not isinstance(on_behalf, str) or not WORD.fullmatch(on_behalf):
            raise NotSent('refused', 'A Password Manager request names whom the controller acts for; it was not sent.')
        request = {**request, 'on_behalf': on_behalf}
        failure = None
        not_sent = False
        try:
            result = await asyncio.to_thread(self._call, request)
        except s.Coded:
            raise
        except UnicodeEncodeError:
            # The request is encoded before the connection opens: this one was never sent.
            failure = ('refused', 'The request cannot be encoded; it was not sent to the vault broker.')
            not_sent = True
        except Exception as e:
            not_sent = isinstance(e, NOT_SENT)
            lost = request.get('operation') in WRITES and not isinstance(e, NOT_SENT)
            failure = ('unknown_outcome' if lost else 'unavailable',
                       'The vault broker ' + ('took the write but gave no answer' if lost else 'is not available')
                       + ' (' + type(e).__name__ + ').')
        request = None
        if failure is not None:
            raise (NotSent if not_sent else s.Coded)(*failure)
        if not isinstance(result, dict):
            raise s.Coded('unavailable', 'The vault broker gave no result.')
        return result
