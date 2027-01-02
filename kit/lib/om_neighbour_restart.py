"""Ask the listed login controller once, over its own local socket, for each reboot gate."""
import contextlib
import json
import socket
import time

TIMEOUT = 15
MAX_REPLY = 4096
UNCLEAR = 'Unclear neighbour answer. Restart blocked.'
PEER = 'Unclear neighbour identity. Could not verify the socket peer. Restart blocked.'
BLOCKED = 'Neighbour blocked restart.'
NO_ANSWER_CONSEQUENCE = 'The neighbour did not answer. Restarting now can cut off work that is running there.'


def is_running_blocker(reason: str | None) -> bool:
    """True only when a verified neighbour explicitly answered restart_ok=false."""
    return isinstance(reason, str) and reason.startswith(BLOCKED)


def split_no_answer_consequence(consequence: str | None) -> tuple[bool, str]:
    """Return (has_fixed_sentence, other_consequence_text)."""
    if not isinstance(consequence, str):
        return False, ''
    parts = [p.strip() for line in consequence.splitlines() for p in line.split('; ') if p.strip()]
    if NO_ANSWER_CONSEQUENCE not in parts:
        return False, consequence.strip()
    return True, '; '.join(p for p in parts if p != NO_ANSWER_CONSEQUENCE)


class _Exchange:
    """Give om_peer.receive the remaining budget even when the peer sends a byte at a time."""

    def __init__(self, conn, deadline):
        self.conn = conn
        self.deadline = deadline

    def set_timeout(self):
        seconds = self.deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError
        self.conn.settimeout(seconds)

    def recvmsg(self, size, ancillary):
        self.set_timeout()
        message = self.conn.recvmsg(size, ancillary)
        # The first newline ends the reply. Never wait for a second line or EOF.
        if b'\n' in message[0][:-1]:
            import om_peer
            raise om_peer.Refusal('request', 'Extra data after the restart answer.')
        return message


def _answer(raw):
    import om_peer
    from om_orca_maintenance import _clean

    if not raw:
        return 'No answer from the neighbour. Restart blocked.'
    if not raw.endswith(b'\n'):
        return UNCLEAR
    try:
        reply = json.loads(raw.decode('utf-8'), object_pairs_hook=om_peer.no_duplicates)
    except (ValueError, RecursionError, om_peer.Refusal):
        return UNCLEAR
    if isinstance(reply, str):
        return UNCLEAR + ' ' + _clean(reply, 180)
    if not isinstance(reply, dict):
        return UNCLEAR
    reasons = reply.get('reasons')
    if set(reply) == {'restart_ok', 'reasons'}:
        if reply['restart_ok'] is True and reasons == []:
            return None
        if isinstance(reasons, list) and all(isinstance(r, str) for r in reasons):
            message = BLOCKED if reply['restart_ok'] is False else UNCLEAR
            return message + ' ' + (_clean(' '.join(reasons), 180) or 'No reason given.')
    for key in ('error', 'message'):
        if isinstance(reply.get(key), str):
            return UNCLEAR + ' ' + _clean(reply[key], 180)
    return UNCLEAR


def restart_blocker() -> str | None:
    """Only a missing list or a verified affirmative reply permits the window to proceed."""
    import om_neighbour
    import om_peer
    deadline = time.monotonic() + TIMEOUT
    try:
        try:
            om_neighbour.LIST.lstat()
        except FileNotFoundError:
            return None
        entry = om_neighbour.neighbour()
    except (OSError, ValueError, RecursionError):
        return 'Cannot read a valid neighbour list. Restart blocked.'
    if 'restart_socket' not in entry:
        return 'Neighbour list is missing restart_socket. Restart blocked.'

    import om_secrets_broker as broker
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            exchange = _Exchange(conn, deadline)
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
            exchange.set_timeout()
            conn.connect(entry['restart_socket'])
            with contextlib.closing(om_peer.Peer(conn, broker.facts)) as peer:
                if (peer.initial['mode'] != broker.api.MODE_NEIGHBOUR
                        or peer.initial['cgroup'].removeprefix('0::') != entry['cgroup']):
                    return PEER
                exchange.set_timeout()
                conn.sendall(b'{"v":1,"op":"restart_check"}\n')
                conn.shutdown(socket.SHUT_WR)
                raw = om_peer.receive(exchange, peer, MAX_REPLY)
                exchange.set_timeout()
                return _answer(raw)
    except TimeoutError:
        return 'No answer from the neighbour within 15 seconds. Restart blocked.'
    except om_peer.Refusal as error:
        return PEER if error.code == 'caller' else UNCLEAR
    except (ValueError, KeyError, RecursionError):
        return PEER
    except OSError:
        return 'Could not connect to the neighbour or finish the restart check. Restart blocked.'
