"""Fresh Claude subscription quota: one reading, and its verdict (PES #216).

read() runs owner_main() as the owner in one bounded observation unit: the Claude Code OAuth token is read in
memory only and never refreshed, one TLS-verified GET is made, and only projected windows and the receipt time
are printed. verdict() judges the present applicable windows; everything unproved stays unknown.
tick() takes one reading per monitor sweep and judges the weekly window only.
OS never moves or returns a provider: the lead quota fallback (dev.quota.continue) is removed (#403).
route_enabled() is Pod's word on a lead's own Codex route (#402).
"""
from __future__ import annotations

import datetime
import json
import math
import os
import stat
import time


SCHEMA, SOURCE = 'ce-claude-usage/v1', 'claude-oauth-usage'
ENDPOINT = 'https://api.anthropic.com/api/oauth/usage'
#: The OAuth beta Claude Code 2.1.303 sends on its account requests (read from its binary as data).
BETA = 'oauth-2025-04-20'
WINDOWS = ('five_hour', 'seven_day', 'seven_day_opus', 'seven_day_sonnet')
FAMILY_WINDOWS = {'opus': 'seven_day_opus', 'sonnet': 'seven_day_sonnet'}
CODES = {'auth': {'credential_unavailable', 'credential_expired', 'rejected'},
         'unknown': {'rate_limited', 'timeout', 'transport', 'oversize', 'malformed', 'contradictory', 'unit_failed'}}
LIMIT, FRESH = 65536, 600
BOOT = ("import sys;sys.path.insert(0,'/usr/local/lib/ce-dev/lib');import ce_claude_usage;"
        "ce_claude_usage.owner_main()")


class Coded(Exception):
    pass


def _reading(state, code=None, received_at=None, windows=None):
    return {'schema': SCHEMA, 'state': state, 'code': code, 'source': SOURCE, 'received_at': received_at,
            'windows': windows or {}}


def _unique(pairs):
    if len({key for key, _ in pairs}) != len(pairs):
        raise ValueError('duplicate key')
    return dict(pairs)


def _number(value, low=-math.inf, high=math.inf):
    return type(value) in (int, float) and math.isfinite(value) and low <= value <= high


def _credential(clock):
    """The access token, in memory only. Any doubt about the file or its value is unavailable, never a guess."""
    from ce_browser_agents import CLAUDE_HOME
    try:
        fd = os.open(CLAUDE_HOME / '.credentials.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError:
        raise Coded('credential_unavailable') from None
    try:
        info = os.fstat(fd)
        safe = stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077
        raw = os.read(fd, LIMIT + 1) if safe and info.st_size <= LIMIT else b''
    finally:
        os.close(fd)
    try:
        oauth = json.loads(raw, object_pairs_hook=_unique)['claudeAiOauth']
        token, expires = oauth['accessToken'], oauth['expiresAt']
    except (ValueError, TypeError, KeyError, RecursionError):
        raise Coded('credential_unavailable') from None
    if (len(raw) > LIMIT or not isinstance(token, str) or not 0 < len(token) <= 4096 or not token.isascii()
            or not token.isprintable() or ' ' in token or not _number(expires)):
        raise Coded('credential_unavailable')
    if expires / 1000 <= clock():
        raise Coded('credential_expired')
    return token


def _windows(value):
    """Endpoint windows as percent used and epoch reset; JSON null is not applicable, anything else invalid."""
    out = {}
    for name in WINDOWS if isinstance(value, dict) else ():
        if value.get(name) is None:
            continue
        try:
            percent, reset = value[name]['utilization'], datetime.datetime.fromisoformat(value[name]['resets_at'])
        except (TypeError, KeyError, ValueError):
            raise Coded('malformed') from None
        if not _number(percent, 0, 100) or reset.tzinfo is None:
            raise Coded('malformed')
        out[name] = {'used_percentage': float(percent), 'resets_at': reset.timestamp()}
    if not isinstance(value, dict):
        raise Coded('malformed')
    return out


def _open(request):
    import ssl
    import urllib.request

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None    # the bearer never follows a redirect
    https = urllib.request.HTTPSHandler(context=ssl.create_default_context())
    return urllib.request.build_opener(NoRedirect, https).open(request, timeout=10)


def owner_main(*, opener=None, clock=time.time, out=print):
    """Print exactly one JSON line: the projected reading, never a token, header or raw body."""
    import urllib.error
    import urllib.request
    try:
        request = urllib.request.Request(ENDPOINT, headers={'Authorization': 'Bearer ' + _credential(clock),
                                                            'anthropic-beta': BETA, 'Accept': 'application/json'})
        try:
            with (opener or _open)(request) as response:
                status, body, received = response.status, response.read(LIMIT + 1), clock()
        except urllib.error.HTTPError as error:
            status, body, received = error.code, b'', None
            error.close()
        if status != 200:
            raise Coded('rejected' if status in (401, 403) else 'rate_limited' if status == 429 else 'transport')
        if len(body) > LIMIT:
            raise Coded('oversize')
        try:
            value = json.loads(body, object_pairs_hook=_unique)
        except (ValueError, RecursionError):
            raise Coded('malformed') from None
        reading = _reading('observed', None, received, _windows(value))
    except Coded as coded:
        reading = _reading('auth' if coded.args[0] in CODES['auth'] else 'unknown', coded.args[0])
    except OSError as error:
        timeout = isinstance(getattr(error, 'reason', error), TimeoutError)
        reading = _reading('unknown', 'timeout' if timeout else 'transport')
    except Exception:
        reading = _reading('unknown', 'transport')    # never an exception text: it could carry the request
    from ce_redact import credential_literals
    text = json.dumps(reading, sort_keys=True, separators=(',', ':'))
    out(json.dumps(_reading('unknown', 'malformed')) if credential_literals(text) else text)


def _owner_run(argv, timeout):
    import ce_hermes_broker as hb
    return hb.owner_unit(argv, hb.observe_props(), dict(hb.env_values(), PATH=hb.ROOT_PATH), timeout=timeout,
                         kind='observe', bounded_read=True)


def validate(raw):
    """The unit's line, trusted only when every key, type and bound holds; windows reuse ce_roles' checks."""
    import ce_roles_thin as ce_roles
    try:
        value = json.loads(raw.decode('ascii'), object_pairs_hook=_unique)
        state, code, received, windows = value['state'], value['code'], value['received_at'], value['windows']
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return _reading('unknown', 'malformed')
    if (set(value) != {'schema', 'state', 'code', 'source', 'received_at', 'windows'} or value['schema'] != SCHEMA
            or value['source'] != SOURCE or not isinstance(windows, dict)):
        return _reading('unknown', 'malformed')
    if state != 'observed':
        known = state in ('auth', 'unknown') and isinstance(code, str) and code in CODES[state]
        return _reading(state, code) if known and received is None and not windows else _reading('unknown', 'malformed')
    if code is not None or not _number(received) or set(windows) - set(WINDOWS):
        return _reading('unknown', 'malformed')
    checked = {}
    for name, window in windows.items():
        if (not isinstance(window, dict) or set(window) != {'used_percentage', 'resets_at'}
                or not _number(window['used_percentage'], 0, 100) or not _number(window['resets_at'])):
            return _reading('unknown', 'malformed')
        # The existing status-line projection's exact checks, under its weekly key; a past reset contradicts.
        checked[name] = ce_roles.status_rate_limits({'seven_day': window}).get('seven_day')
        if checked[name] is None:
            return _reading('unknown', 'contradictory')
    return _reading('observed', None, received, checked)


def read(*, timeout=20.0, runner=None, clock=time.time):
    import subprocess
    try:
        rc, out, _ = (runner or _owner_run)(['/usr/bin/python3', '-I', '-c', BOOT], timeout)
    except subprocess.TimeoutExpired:
        return _reading('unknown', 'timeout')
    except Exception:
        return _reading('unknown', 'unit_failed')
    if rc != 0 or not isinstance(out, bytes) or len(out) > 4096 or len(out.splitlines()) != 1:
        return _reading('unknown', 'unit_failed')
    return validate(out)


def observation(reading):
    """The reading in ce_roles.usage_observation's shape; a status-line time is never a quota-fetch time."""
    windows = reading['windows'] if reading.get('state') == 'observed' else {}
    state = 'window_exhausted' if any(w['used_percentage'] >= 100 for w in windows.values()) else 'observed'
    return {'state': state if windows else 'unknown', 'source': SOURCE if windows else None, 'windows': windows,
            'observed_at': reading['received_at'] if windows else None}


def verdict(reading, route, *, now):
    if not isinstance(reading, dict):
        reading = _reading('unknown', 'malformed')
    received, windows = reading.get('received_at'), reading.get('windows') or {}
    family = next((f for f in FAMILY_WINDOWS if f in str((route or {}).get('model', '')).split('-')), None)
    malformed_windows = not isinstance(windows, dict)
    windows = {} if malformed_windows else windows
    applicable = [w for w in ('five_hour', 'seven_day', FAMILY_WINDOWS.get(family)) if w in windows]

    def out(state, code=None):
        return {'state': state, 'code': code, 'applicable': applicable if state != 'unknown' else [],
                'received_at': received, 'simulated': False,
                'resets_at': {n: windows[n]['resets_at'] for n in applicable} if state != 'unknown' else {},
                'valid_until': min(received + FRESH, *(windows[n]['resets_at'] for n in applicable))
                    if state != 'unknown' else None}
    if reading.get('state') != 'observed':
        return out('unknown', 'auth' if reading.get('state') == 'auth' else reading.get('code') or 'malformed')
    if (route or {}).get('agent') != 'claude':
        return out('unknown', 'route_unknown')
    if not _number(received) or not 0 <= now - received <= FRESH:
        return out('unknown', 'future_reading' if _number(received) and received > now else 'stale')
    if malformed_windows:
        return out('unknown', 'malformed')
    if not applicable:
        return out('unknown', 'window_missing')
    for name in applicable:
        window = windows[name]
        if (not isinstance(window, dict) or not _number(window.get('used_percentage'), 0, 100)
                or not _number(window.get('resets_at'))):
            return out('unknown', 'malformed')
        if window['resets_at'] <= now:
            return out('unknown', 'window_expired')
    return out('exhausted' if min(100 - windows[n]['used_percentage'] for n in applicable) <= 0 else 'healthy')


def route_enabled(route, eligible):
    """Whether Pod's route read (`pod config --json`, status ok) lists this exact agent/model/effort as enabled."""
    import ce_pod_reads
    keys = ('agent', 'model', 'effort')
    if not isinstance(route, dict) or any(not isinstance(route.get(k), str) or not route[k] for k in keys):
        return False
    routes = ce_pod_reads.routes(eligible)
    return routes is not None and routes.has(*(route[k] for k in keys))


def tick(*, reader=None, clock=time.time):
    """One fresh reading per monitor sweep and the weekly verdict. Nothing is admitted, moved or returned.

    Only the `seven_day` window can say exhausted (nothing left); everything unproved stays unknown."""
    reading, now = (reader or read)(), clock()
    received = reading.get('received_at')
    window = (reading.get('windows') or {}).get('seven_day') if reading.get('state') == 'observed' else None
    known = (isinstance(window, dict) and _number(received) and 0 <= now - received <= FRESH
             and _number(window.get('used_percentage'), 0, 100) and _number(window.get('resets_at'))
             and window['resets_at'] > now)
    return {'status': reading['state'], 'reading': observation(reading), 'code': reading['code'],
            'verdict': ('exhausted' if window['used_percentage'] >= 100 else 'healthy') if known else 'unknown'}
