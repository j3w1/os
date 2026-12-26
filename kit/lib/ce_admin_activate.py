"""Bring the CE administrator up (and down): one journaled sequence, run by `host admin setup apply`.

Install writes the administrator's code, units and accounts and enables none of it. Setup brings it
up, in this order, each phase recorded in the store before the next starts:

1. gateway-stop      the Hermes gateway stops (a planned stop under the Hermes lifecycle lock);
2. token-move        the bot token moves from Hermes's EnvironmentFile to the relay's root-only
                     custody; Hermes gets a client token only the relay accepts;
3. hermes-mode       the Hermes admin state (protected environment, relay mode), its managed files,
                     the rendered gateway unit and the env path unit;
4. relay-start       ce-telegram-relay starts and must answer: token accepted, bot identity known;
5. executor-sockets  the admission and credential sockets, and reconcile at boot;
6. gateway-start     Hermes starts in relay mode through its guarded lifecycle;
7. boundary-probe    the executor boundary probe passes in full, and the gateway's environment holds
                     the client token, never the bot token;
8. record            the store records setup (mode normal, a new epoch);
9. monitoring        the monitoring sweep turns on (ce-monitor.timer).

Every phase is idempotent, so an interrupted activation is finished by running it again. A
failure rolls back the completed phases in reverse and leaves the journal saying which phase
failed and why. Deactivation is the same rollback from a completed activation.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pathlib
import secrets
import stat
import time

import ce_admin_store as st
import ce_core as c

TELEGRAM_DIR = pathlib.Path('/etc/ce-dev/telegram')
BOT_TOKEN = TELEGRAM_DIR / 'bot-token'
CLIENT_TOKEN = TELEGRAM_DIR / 'client-token'
EXPOSED = TELEGRAM_DIR / 'exposed-sha256'
RELAY_UNIT = 'ce-telegram-relay.service'
SOCKETS = ('ce-gov-admission.socket', 'ce-gov-credential.socket', 'ce-owner-requests.socket')
RECONCILE = 'ce-gov-reconcile.service'
JOURNAL = 'activation.json'
PHASES = ('gateway-stop', 'token-move', 'hermes-mode', 'relay-start', 'executor-sockets', 'gateway-start',
          'boundary-probe', 'record', 'monitoring')
MONITOR_TIMER = 'ce-monitor.timer'
RELAY_WAIT_S = 45


class ActivationError(Exception):
    pass


def relay_mode_state() -> dict:
    url = 'http://127.0.0.1:' + str(c.RELAY_PORT)
    return {'schema': 1, 'env_protection': True, 'relay': {'base_url': url + '/bot', 'base_file_url': url + '/file/bot'}}


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def client_token_for(bot_token: str) -> str:
    """A token-shaped secret for the same bot id, that Telegram has never seen (43 url-safe chars)."""
    return bot_token.split(':', 1)[0] + ':' + secrets.token_urlsafe(32)


# ---------- the relay's custody (root-only files) ----------

def _private_dir(path: pathlib.Path):
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ActivationError(str(path) + ' must be a folder only root can open; inspect it.')


def read_private(path: pathlib.Path) -> str | None:
    """A root-only file's text, None when absent; a link, another owner or a group bit refuses."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise ActivationError(str(path) + ' cannot be read safely (' + type(e).__name__ + ').') from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_size > 65536:
            raise ActivationError(str(path) + ' must be a small file only root can read; inspect it.')
        return os.read(fd, 65537).decode()
    finally:
        os.close(fd)


def write_private(path: pathlib.Path, text: str):
    _private_dir(path.parent)
    c.atomic(path, text, 0o600)


def hermes_token() -> str | None:
    """The token in Hermes's EnvironmentFile (TELEGRAM_BOT_TOKEN=…), or None."""
    import ce_hermes_paths as hp
    text = read_private(hp.TELEGRAM_ENV)
    if text is None:
        return None
    for line in text.splitlines():
        if line.startswith('TELEGRAM_BOT_TOKEN='):
            return line.split('=', 1)[1].strip() or None
    return None


def exposed_digests() -> set:
    text = read_private(EXPOSED) or ''
    return {line.strip() for line in text.splitlines() if line.strip() and not line.startswith('#')}


def mark_exposed(token: str):
    digests = exposed_digests()
    if sha256(token) not in digests:
        lines = ['# sha256 of every bot token that was ever in Hermes\'s environment (managed by omctl)']
        lines += sorted(digests | {sha256(token)})
        write_private(EXPOSED, '\n'.join(lines) + '\n')


# ---------- the sequence ----------

class Activation:
    """The phases with their undo. Every effect goes through a seam, so tests run none of them."""

    def __init__(self, store=None, *, systemctl=None, hermes=None, relay_status=None, probe=None, gateway_env=None,
                 notice=None, sleep=time.sleep, unit_dir=pathlib.Path('/etc/systemd/system'), is_root=None):
        self.store = store or st.Store()
        self.unit_dir = unit_dir
        self.is_root = is_root or (lambda: os.geteuid() == 0)
        self.systemctl = systemctl or (lambda *args: c.run(['systemctl', *args]))
        self.hermes = hermes or HermesSide()
        self.relay_status = relay_status or _relay_status
        self.probe = probe or _probe
        self.gateway_env = gateway_env or _gateway_token
        self.notice = notice or _notice
        self.sleep = sleep

    # ---- the journal ----

    def journal(self) -> dict | None:
        try:
            return st.read_json(self.store.root / JOURNAL)
        except FileNotFoundError:
            return None

    def _save(self, j):
        j['updated_at'] = c.iso_now().isoformat()
        st.write_atomic(self.store.root / JOURNAL, st.canonical(j))

    # ---- what activation needs ----

    def missing(self) -> list[str]:
        """Named prerequisites that do not hold; empty when the bring-up may run."""
        import ce_hermes_paths as hp
        out = []
        if not self.is_root():
            out.append('root: run it with sudo from your SSH session')
            return out
        try:
            meta = self.store.meta()
        except (OSError, ValueError):
            meta = None
        if not meta:
            out.append('the administrator store: sudo omctl host update apply creates it')
        elif self.store.foreign():
            out.append('the administrator store matches its anchor (it was restored or copied)')
        settings = self.hermes.settings()
        if not settings.get('telegram_enabled') or not settings.get('telegram_user_id'):
            out.append('Telegram in ' + str(hp.SETTINGS) + ': telegram_enabled and telegram_user_id')
        if not (hermes_token() or read_private(BOT_TOKEN)):
            out.append('a stored bot token: sudo omctl host hermes telegram apply')
        if not self.hermes.installed():
            out.append('an installed Hermes release')
        for unit in (RELAY_UNIT, *SOCKETS, RECONCILE, hp.ENV_PATH_UNIT):
            if not (self.unit_dir / unit).is_file():
                out.append('the unit ' + unit + ' (install this release first)')
        try:
            if self.hermes.chats():
                out.append('no open Hermes chat (end it first)')
        except ValueError as e:
            out.append('the Hermes chat list (' + str(e)[:80] + ')')
        return out

    # ---- activate ----

    def activate(self, *, by, new_token=None) -> dict:
        """`new_token` is an optional fresh token from BotFather /revoke: the relay starts with it, so the
        token Hermes held before is dead before the relay polls. Without it the relay keeps the current one."""
        self.new_token = new_token
        state = self.store.state()
        if state.get('setup'):
            return {'already': True, 'setup': state['setup']}
        missing = self.missing()
        if missing:
            raise ActivationError('Setup needs: ' + '; '.join(missing) + '.')
        j = self.journal()
        if not j or j.get('state') not in ('running', 'failed'):
            j = {'schema': 1, 'id': secrets.token_hex(6), 'kind': 'activate', 'started_at': c.iso_now().isoformat(),
                 'by': by, 'gateway_was': self.hermes.gateway_state(), 'phases': {}}
        j.update(state='running', error=None)
        self._save(j)
        done = []
        try:
            for name in PHASES:
                getattr(self, '_do_' + name.replace('-', '_'))(j)
                j['phases'][name] = {'state': 'done', 'at': c.iso_now().isoformat()}
                self._save(j)
                done.append(name)
        except (Exception, KeyboardInterrupt) as e:
            failed = next((p for p in PHASES if p not in done), '?')
            j['phases'][failed] = {'state': 'failed', 'at': c.iso_now().isoformat(), 'error': _detail(e)}
            j.update(state='failed', error=failed + ': ' + _detail(e))
            self._save(j)
            undone = self._roll_back(j, [p for p in PHASES if p in j['phases']])
            j.update(state='rolled-back', rolled_back=undone)
            self._save(j)
            raise ActivationError('Setup stopped at ' + failed + ': ' + _detail(e) + ' Rolled back: '
                                  + (', '.join(undone) or 'nothing') + '. The journal is ' + str(self.store.root / JOURNAL)
                                  + '.') from None
        j.update(state='done', finished_at=c.iso_now().isoformat())
        self._save(j)
        with contextlib.suppress(Exception):
            self.notice('<b>OM Hermes is your administrator now.</b> Ask for what you need here; '
                        '/ce_stop stops all administration. From your SSH session, run '
                        'sudo omctl host admin resume apply to resume.')
        return {'set_up': True, 'journal': j['id'], 'setup': self.store.state()['setup']}

    def deactivate(self, *, by) -> dict:
        state = self.store.state()
        j = self.journal() or {}
        if not state.get('setup') and j.get('state') not in ('running', 'failed', 'done'):
            return {'already': True}

        def off(s):
            s['setup'] = None
            s['mode'] = 'stopped'
            s['epoch'] += 1
            s['history'].append({'at': c.iso_now().isoformat(), 'field': 'setup', 'to': None, 'by': by,
                                 'reason': 'taken down'})
        self.store.update_state(off)
        import ce_admin
        ce_admin.stop_admitted(self.store, 'setup was taken down')
        j = j or {'schema': 1, 'id': secrets.token_hex(6), 'phases': {p: {'state': 'done'} for p in PHASES},
                  'gateway_was': 'active'}
        j.update(kind='deactivate', state='running', by=by)
        self._save(j)
        undone = self._roll_back(j, list(PHASES))
        j.update(state='deactivated', rolled_back=undone, finished_at=c.iso_now().isoformat())
        self._save(j)
        return {'deactivated': True, 'undone': undone}

    def _roll_back(self, j, phases) -> list[str]:
        undone = []
        for name in reversed(phases):
            undo = getattr(self, '_undo_' + name.replace('-', '_'), None)
            if undo is None:
                continue
            try:
                undo(j)
                j['phases'][name] = {'state': 'undone', 'at': c.iso_now().isoformat()}
                undone.append(name)
            except Exception as e:      # keep going: every later undo still runs; the journal says what stayed
                j['phases'][name] = {'state': 'undo-failed', 'at': c.iso_now().isoformat(), 'error': _detail(e)}
            self._save(j)
        return undone

    # ---- phases ----

    def _do_gateway_stop(self, j):
        self.hermes.stop_gateway()

    def _undo_gateway_stop(self, j):
        # Undoing the stop is starting Hermes again in whatever mode the later undos left.
        if j.get('gateway_was') == 'active':
            self.hermes.start_gateway('admin-rollback')

    def _do_token_move(self, j):
        bot = read_private(BOT_TOKEN)
        bot = bot.strip() if bot else None
        current = hermes_token()
        fresh = getattr(self, 'new_token', None)
        if bot is None and fresh:
            if not current or fresh.split(':', 1)[0] != current.split(':', 1)[0]:
                raise ActivationError('The new token belongs to another bot than the one Hermes uses; a new bot is a '
                                      'trust change.')
            if fresh == current or sha256(fresh) in exposed_digests():
                raise ActivationError('That token was in Hermes\'s environment; revoke it with @BotFather and paste '
                                      'the new one.')
            mark_exposed(current)              # Hermes held it; it is revoked now
            write_private(BOT_TOKEN, fresh + '\n')
            j['rotated_at_activation'] = True
            bot = fresh
        if bot is None:
            if not current:
                raise ActivationError('No bot token is stored for Hermes.')
            bot = current
            write_private(BOT_TOKEN, bot + '\n')
        if not j.get('rotated_at_activation'):
            mark_exposed(bot)                   # the model could read it until now
        client = (read_private(CLIENT_TOKEN) or '').strip()
        if current and current not in (bot, client):
            mark_exposed(current)               # an interrupted run left another real token in Hermes's hands
        if not client or client.split(':', 1)[0] != bot.split(':', 1)[0] or client == bot:
            client = client_token_for(bot)
            write_private(CLIENT_TOKEN, client + '\n')
        if current != client:
            self.hermes.store_token(client)
        j['client_sha256'] = sha256(client)

    def _undo_token_move(self, j):
        bot = read_private(BOT_TOKEN)
        if bot:
            self.hermes.store_token(bot.strip())       # Hermes holds the (current) bot token again
        for path in (CLIENT_TOKEN, BOT_TOKEN):         # one custody at a time; the exposed list stays
            with contextlib.suppress(FileNotFoundError):
                path.unlink()

    def _do_hermes_mode(self, j):
        self.hermes.set_mode(relay_mode_state())

    def _undo_hermes_mode(self, j):
        self.hermes.set_mode(None)

    def _do_relay_start(self, j):
        self.systemctl('enable', '--now', RELAY_UNIT)
        last = None
        for _ in range(RELAY_WAIT_S):             # one status a second
            try:
                last = self.relay_status()
            except (OSError, ValueError) as e:
                last = {'ok': False, 'error': type(e).__name__}
            if last.get('ok') and last.get('token') == 'rejected':
                raise ActivationError('Telegram rejected the bot token; store a valid one and activate again.')
            if last.get('ok') and last.get('identity') == 'mismatch':
                raise ActivationError('The bot is not the one the relay accepted before; that is a trust change.')
            if last.get('ok') and last.get('identity') == 'ok' and last.get('upstream') != 'failing':
                j['relay'] = {k: last.get(k) for k in ('custody', 'identity', 'upstream')}
                return
            self.sleep(1)
        raise ActivationError('The relay did not confirm the bot within ' + str(RELAY_WAIT_S) + ' s (last: '
                              + json.dumps({k: last.get(k) for k in ('ok', 'upstream', 'token', 'identity', 'error')}
                                           if isinstance(last, dict) else None) + ').')

    def _undo_relay_start(self, j):
        self.systemctl('disable', '--now', RELAY_UNIT)

    def _do_executor_sockets(self, j):
        self.systemctl('enable', '--now', *SOCKETS)
        self.systemctl('enable', RECONCILE)

    def _undo_executor_sockets(self, j):
        self.systemctl('disable', '--now', *SOCKETS)
        self.systemctl('disable', RECONCILE)

    def _do_gateway_start(self, j):
        self.hermes.start_gateway('admin-activate')

    def _undo_gateway_start(self, j):
        self.hermes.stop_gateway()

    def _do_boundary_probe(self, j):
        result = self.probe()
        j['probe'] = {'verdict': result.get('verdict'),
                      'failed': [x['check'] for x in result.get('checks', []) if x.get('level') != 'PASS']}
        if result.get('verdict') != 'PASS':
            raise ActivationError('The executor boundary probe did not pass: ' + ', '.join(j['probe']['failed'])[:300])
        seen = self.gateway_env()
        if seen != j.get('client_sha256'):
            raise ActivationError('The gateway\'s environment does not hold the client token alone.')

    def _do_record(self, j):
        release = _installed_release()

        def on(s):
            s['setup'] = {'at': c.iso_now().isoformat(), 'by': j['by'], 'journal': j['id'], 'release': release}
            s['mode'] = 'normal'
            s['epoch'] += 1
            s['history'].append({'at': c.iso_now().isoformat(), 'field': 'setup', 'to': 'done', 'by': j['by'],
                                 'reason': 'set up'})
        self.store.update_state(on)

    def _do_monitoring(self, j):
        # Idempotent: setting up again neither duplicates the timer nor overrides a later deliberate stop.
        import ce_monitor
        ce_monitor.enable(self.store, by='setup ' + j['id'])
        self.systemctl('enable', '--now', MONITOR_TIMER)

    def _undo_monitoring(self, j):
        import ce_monitor
        self.systemctl('disable', '--now', MONITOR_TIMER)
        ce_monitor.disable(self.store, by='setup ' + j['id'], reason=str(j.get('kind') or 'rollback'))

    def _undo_record(self, j):
        def off(s):
            if s.get('setup'):
                s['setup'] = None
                s['mode'] = 'stopped'
                s['epoch'] += 1
        self.store.update_state(off)
        import ce_admin
        ce_admin.stop_admitted(self.store, 'setup was rolled back')     # anything admitted since the record ran


# ---------- the real effects (tests replace them) ----------

class HermesSide:
    """Hermes's lifecycle as CE already runs it: the management lock, the guarded start."""

    def settings(self) -> dict:
        import ce_hermes
        return ce_hermes.ensure_settings()

    def installed(self) -> bool:
        import ce_hermes_update as upd
        return upd.installed() is not None

    def chats(self) -> list:
        import ce_hermes_update as upd
        return upd.chats()

    def gateway_state(self) -> str:
        rc, out = c.capture(['systemctl', 'is-active', 'ce-hermes.service'])
        return out.strip() or 'unknown'

    def stop_gateway(self):
        import ce_hermes_update as upd
        with upd.management():
            upd._refuse_busy()
            upd._stop()

    def start_gateway(self, reason):
        import ce_hermes_update as upd
        upd.activate(reason=reason)

    def store_token(self, token):
        import ce_hermes
        ce_hermes.store_token(token)

    def set_mode(self, admin):
        """Write or remove the admin state, then everything rendered from it, as an update would."""
        import ce_hermes
        import ce_hermes_paths as hp
        import ce_hermes_update as upd
        import ce_install
        from ce_manage import managed_write
        with upd.management():
            if admin is None:
                with contextlib.suppress(FileNotFoundError):
                    hp.ADMIN_STATE.unlink()
                c.run(['systemctl', 'disable', '--now', hp.ENV_PATH_UNIT], check=False)
            else:
                hp.validate_admin_state(admin)
                c.atomic(hp.ADMIN_STATE, json.dumps(admin, sort_keys=True) + '\n', 0o600)
                rc, out, err = upd.as_hermes(['/usr/bin/python3', '-I', str(c.INSTALLED / 'bin/ce-assist-state'), 'migrate-env'],
                                             props=hp.service_props() + ['PrivateNetwork=yes'], timeout=60)
                if rc:
                    raise ActivationError('Splitting Hermes\'s .env into user.env failed: ' + (out or err).strip()[-200:])
            unit = '/etc/systemd/system/' + hp.UNIT
            managed_write(unit, ce_install.hermes_documents(c.INSTALLED / 'templates')[unit])
            ce_hermes.write_managed(ce_hermes.ensure_settings(), admin)
            c.run(['systemctl', 'daemon-reload'])
            if admin is not None:
                ce_hermes.prepare_protection(admin)
                c.run(['systemctl', 'enable', '--now', hp.ENV_PATH_UNIT])


def _relay_status() -> dict:
    import ce_telegram_relay
    return ce_telegram_relay.control({'v': 1, 'op': 'status'})


def _notice(text_html):
    import ce_telegram_relay
    return ce_telegram_relay.control({'v': 1, 'op': 'notice.send', 'text_html': text_html, 'dedupe_key': 'activation'})


def _probe() -> dict:
    import ce_admin_probe
    return ce_admin_probe.probe()


def _gateway_token() -> str | None:
    """sha256 of TELEGRAM_BOT_TOKEN in the running gateway's environment (root reads /proc)."""
    rc, out = c.capture(['systemctl', 'show', 'ce-hermes.service', '-p', 'MainPID', '--value'])
    pid = out.strip()
    if rc or not pid.isdigit() or pid == '0':
        return None
    try:
        raw = pathlib.Path('/proc/' + pid + '/environ').read_bytes()
    except OSError:
        return None
    for item in raw.split(b'\0'):
        if item.startswith(b'TELEGRAM_BOT_TOKEN='):
            return hashlib.sha256(item.split(b'=', 1)[1]).hexdigest()
    return None


def _installed_release() -> dict:
    try:
        data = json.loads((c.INSTALLED / c.RELEASE_FILE).read_text())
    except (OSError, ValueError):
        return {}
    return {k: data.get(k) for k in ('version', 'source_commit')}


def _detail(e) -> str:
    return (str(e) or type(e).__name__)[:300]


# ---------- rotation (after activation) ----------

def rotate(token: str, *, systemctl=None, relay_status=None, sleep=time.sleep) -> dict:
    """The owner's new bot token after BotFather /revoke: into the relay's custody alone. Hermes keeps
    its client token; the new token was never in Hermes's environment, so it is not listed as exposed."""
    systemctl = systemctl or (lambda *args: c.run(['systemctl', *args]))
    relay_status = relay_status or _relay_status
    current = (read_private(BOT_TOKEN) or '').strip()
    if not current:
        raise ActivationError('The relay holds no bot token; the administrator is not active.')
    if token.split(':', 1)[0] != current.split(':', 1)[0]:
        raise ActivationError('That token belongs to another bot. A new bot is a trust change; it is not accepted here.')
    if token == current:
        raise ActivationError('That is the token the relay already holds; revoke it in @BotFather first.')
    if sha256(token) in exposed_digests():
        raise ActivationError('That token was in Hermes\'s environment before; revoke it and use the new one.')
    write_private(BOT_TOKEN, token + '\n')
    systemctl('restart', RELAY_UNIT)
    last = {}
    for _ in range(RELAY_WAIT_S):
        with contextlib.suppress(OSError, ValueError):
            last = relay_status()
        if last.get('ok') and last.get('token') == 'rejected':
            raise ActivationError('Telegram rejected the new token; the relay keeps no working token until a valid one '
                                  'is stored.')
        if last.get('ok') and last.get('identity') == 'ok' and last.get('custody') == 'relay-only-unexposed':
            return {'custody': last['custody']}
        sleep(1)
    raise ActivationError('The relay did not confirm the new token (custody ' + str(last.get('custody')) + ').')
