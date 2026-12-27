"""Kernel-pinned peers for CE's root socket services.

A root service answering a local socket decides authority from the connecting process, never
from what it says. Three facts make that hold across the whole request:

- SO_PEERPIDFD pins the original connector. A pid number alone can be recycled after the caller
  exits; the pidfd becomes readable the moment that process ends, so every later check notices.
- Every message carries SCM_CREDENTIALS that must equal the connector's. A descriptor passed to
  another process cannot borrow the connector's identity for later bytes.
- The caller's facts (uids, NoNewPrivileges, cgroup) are read again before each effect and must
  not have changed.

The facts themselves are the caller's to define: each service passes a function that maps
(pid, uid) to a dict or raises Refusal. Kernels without SO_PEERPIDFD fail closed.
"""
from __future__ import annotations

import json
import os
import pathlib
import select
import socket
import struct

SO_PEERPIDFD = 77  # Linux asm-generic/socket.h (6.5+); unsupported kernels raise and the request is refused.
CREDENTIALS = struct.calcsize('3i')


class Refusal(Exception):
    """A request this service will not serve; the message is safe to show the caller."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def no_duplicates(pairs):
    seen = {}
    for key, value in pairs:
        if key in seen:
            raise Refusal('request', 'Duplicate key in request: ' + str(key)[:40])
        seen[key] = value
    return seen


def proc_facts(pid, proc=pathlib.Path('/proc')) -> dict:
    """The kernel's view of a process: its four uids, NoNewPrivileges and unified cgroup path."""
    base = proc / str(pid)
    status = dict(line.split(':', 1) for line in (base / 'status').read_text().splitlines() if ':' in line)
    uids = [int(v) for v in status['Uid'].split()]
    nnp = int(status['NoNewPrivs'])
    cgroup = None
    for line in (base / 'cgroup').read_text().splitlines():
        if line.startswith('0::'):
            cgroup = line[3:]
    if cgroup is None:
        raise Refusal('caller', 'The caller has no unified cgroup.')
    return {'uids': uids, 'no_new_privileges': nnp, 'cgroup': cgroup}


class Peer:
    """The pinned connector of one accepted connection, with its classified facts."""

    def __init__(self, conn, facts):
        self.fd = -1
        self.fd = conn.getsockopt(socket.SOL_SOCKET, SO_PEERPIDFD)
        os.set_inheritable(self.fd, False)
        try:
            self.credentials = struct.unpack('3i', conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, CREDENTIALS))
            self.facts = facts
            self.initial = facts(self.credentials[0], self.credentials[1])
            self.check()
        except BaseException:
            self.close()
            raise

    @property
    def pid(self):
        return self.credentials[0]

    @property
    def uid(self):
        return self.credentials[1]

    def check(self):
        """Refuse when the connector exited or its facts changed since the connection."""
        # Parallel observations inherit the same pinned peer. poll objects reject
        # concurrent poll() calls, so each check owns its poller, not a new pidfd.
        fd = self.fd
        if fd < 0:
            raise Refusal('caller', 'The caller exited or changed context.')
        poller = select.poll()
        poller.register(fd, select.POLLIN)
        if poller.poll(0) or self.facts(self.credentials[0], self.credentials[1]) != self.initial or poller.poll(0):
            raise Refusal('caller', 'The caller exited or changed context.')

    def close(self):
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


def receive(conn, peer, limit) -> bytes:
    """All bytes of one request, each message carrying the connector's own credentials."""
    chunks, total = [], 0
    while True:
        data, ancillary, flags, _ = conn.recvmsg(min(65536, limit + 1 - total), socket.CMSG_SPACE(CREDENTIALS))
        if flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
            raise Refusal('request', 'Truncated request.')
        if not data:
            break
        if len(ancillary) != 1:
            raise Refusal('request', 'Missing or extra sender credentials.')
        level, kind, value = ancillary[0]
        if level != socket.SOL_SOCKET or kind != socket.SCM_CREDENTIALS or len(value) != CREDENTIALS:
            raise Refusal('request', 'Invalid sender credentials.')
        if struct.unpack('3i', value) != peer.credentials:
            raise Refusal('request', 'Sender differs from connector.')
        total += len(data)
        if total > limit:
            raise Refusal('request', 'Request exceeds limit.')
        chunks.append(data)
        if data.endswith(b'\n'):
            break
    peer.check()
    return b''.join(chunks)


def receive_json(conn, peer, limit) -> dict:
    raw = receive(conn, peer, limit)
    try:
        value = json.loads(raw, object_pairs_hook=no_duplicates)
    except (ValueError, RecursionError):
        raise Refusal('request', 'A request is one JSON object.')
    if not isinstance(value, dict):
        raise Refusal('request', 'A request is one JSON object.')
    return value


def accepted(fileno=0):
    """The connection systemd accepted for this instance (StandardInput=socket), with credentials on."""
    conn = socket.socket(fileno=os.dup(fileno))
    conn.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
    return conn


def send_json(conn, value, limit):
    payload = (json.dumps(value) + '\n').encode()
    if len(payload) > limit:
        payload = (json.dumps({'ok': False, 'error': 'reply', 'message': 'The reply exceeded the limit.'}) + '\n').encode()
    conn.sendall(payload)
