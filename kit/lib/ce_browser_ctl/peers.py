"""Who is connecting: the kernel's view of the peer, never what it says about itself.

Every connection to control.sock is classified once when it is accepted, from SO_PEERCRED, the
peer's pinned pidfd (SO_PEERPIDFD, so a recycled pid cannot stand in for it) and its cgroup through
ce_context.classify, and checked again before every effect (ce_peer.Peer.check: the connector still
exists and its facts did not change). A principal is one of:

    owner          the owner's login sessions, and CE's owner-level admin agent (no NoNewPrivileges)
    orca_agent     agents and terminals in Orca (orca-serve.service)
    coding_worker  CE's sandboxed coding workers (ce-agent units)
    hermes         OM Hermes's service, chat and investigation units (uid ce-hermes)
    relay          the Telegram relay, which delivers authentication input (uid ce-telegram)
    native_host    the browser's own cgroup: the native-messaging host of the CE extension
    root           root's own sessions, for status only

Anything else (an unclassified process, an isolation mismatch, another account) is refused.
"""
from __future__ import annotations

import dataclasses
import pathlib
import pwd

import ce_peer
import ce_browser_instances as instances
from ce_context import ORCA_OWNER, ORCA_CONFINED, classify

OWNER_MODES = frozenset({'ORDINARY LOGIN SESSION — PRIVILEGES NOT TESTED', 'CE ADMIN AGENT — FULL OWNER PRIVILEGE'})
#: Only the units where Hermes's model runs: its build, probe, snapshot and observation units (and the task sandbox,
#: which runs as the owner) never drive the browser, and an upstream release's build code runs in the build unit.
HERMES_MODES = frozenset({'OM Hermes SERVICE', 'OM Hermes CHAT', 'OM Hermes INVESTIGATION'})
#: principal -> (the classes it is, the account it must run as, NoNewPrivileges it must have)
PRINCIPALS = {
    'owner': (OWNER_MODES, 'j3w1', 0),
    'orca_agent': (frozenset({ORCA_OWNER, ORCA_CONFINED}), 'j3w1', 1),
    'coding_worker': (frozenset({'CE CODING SANDBOX'}), 'j3w1', 1),
    'hermes': (HERMES_MODES, 'ce-hermes', 1),
    'relay': (frozenset({'CE TELEGRAM RELAY'}), 'ce-telegram', 1),
    'native_host': (frozenset({'CE BROWSER'}), 'j3w1', 1),
    'root': (frozenset({'ROOT ADMIN SESSION'}), 'root', 0),
}
#: Principals that drive the browser through MCP.
AGENTS = frozenset({'owner', 'orca_agent', 'coding_worker', 'hermes'})
#: Declared adapter scope ladder (FA-6): a peer may only ever lower its kernel authority, never raise it.
SCOPES = ('none', 'readonly', 'full')
SCOPE_RANK = {'none': 0, 'readonly': 1, 'full': 2}
PRINCIPAL_MAX_SCOPE = {
    'owner': 'full',
    'orca_agent': 'full',
    'coding_worker': 'full',
    'hermes': 'full',
    'relay': 'none',
    'native_host': 'none',
    'root': 'none',
}


def effective_scope(principal_kind: str, declared: str | None) -> str:
    """Compute effective = min(kernel_principal, declared_scope).

    Absent declared scope keeps the kernel principal's ceiling (no change for callers
    that omit it). Any unrecognized declared scope fails closed to 'none'.
    """
    base = PRINCIPAL_MAX_SCOPE.get(principal_kind, 'none')
    if declared is None:
        return base
    if not isinstance(declared, str):
        return 'none'
    norm = declared.strip().lower()
    if norm not in SCOPE_RANK:
        return 'none'
    return min((base, norm), key=SCOPE_RANK.__getitem__)


def principal_table(instance=instances.MAIN) -> dict:
    """Bind the native host to the browser unit."""
    instance = instances.resolve(instance)
    table = dict(PRINCIPALS, native_host=(frozenset({instance.context}), 'j3w1', 1))
    return table


@dataclasses.dataclass(frozen=True)
class Principal:
    kind: str
    mode: str
    uid: int
    pid: int
    boot_id: str | None = None
    start_ticks: str | None = None


def account_uid(name: str) -> int | None:
    try:
        return pwd.getpwnam(name).pw_uid
    except KeyError:
        return None


def principal_of(facts: dict, uids: dict, instance=instances.MAIN) -> str:
    """The principal kind for a peer's facts ({uids, no_new_privileges, cgroup}); ce_peer.Refusal otherwise."""
    ids, nnp, cgroup = facts['uids'], facts['no_new_privileges'], facts['cgroup']
    if len(set(ids)) != 1:
        raise ce_peer.Refusal('peer', 'A process with mixed user ids is not served.')
    uid = ids[0]
    mode = classify(cgroup, nnp, uid)
    for kind, (modes, account, want_nnp) in principal_table(instance).items():
        if mode in modes:
            if mode == ORCA_OWNER:want_nnp = 0
            if uids.get(account) != uid or nnp != want_nnp:
                break
            return kind
    raise ce_peer.Refusal('peer', 'This context (' + mode + ') is not served by the '
                         + instances.resolve(instance).title + ' controller.')


class Facts:
    """ce_peer's facts function: what the kernel says about a pid, plus its principal. ce_peer.Peer compares
    the whole dict again before every effect, so a peer that changed context is refused."""

    def __init__(self, uids: dict | None = None, proc: pathlib.Path = pathlib.Path('/proc'), *, instance=instances.MAIN):
        self.instance = instances.resolve(instance)
        self.uids = uids if uids is not None else {name: account_uid(name)
                                                   for name in {p[1] for p in PRINCIPALS.values()}}
        self.proc = proc

    def __call__(self, pid: int, uid: int) -> dict:
        facts = ce_peer.proc_facts(pid, self.proc)
        if facts['uids'][0] != uid:
            raise ce_peer.Refusal('peer', 'The peer changed its user id.')
        facts['principal'] = principal_of(facts, self.uids, self.instance)
        facts['mode'] = classify(facts['cgroup'], facts['no_new_privileges'], uid)
        return facts


class PinnedPeer:
    """A connection's peer: ce_peer.Peer pins it by pidfd; principal says what it may do."""

    def __init__(self, sock, facts: Facts):
        self.peer = ce_peer.Peer(sock, facts)
        initial = self.peer.initial
        self.principal = Principal(initial['principal'], initial['mode'], self.peer.uid, self.peer.pid,
                                   initial.get('boot_id'), initial.get('start_ticks'))

    def check(self):
        self.peer.check()

    def close(self):
        self.peer.close()


def check_agent_process(principal, *, proc: pathlib.Path = pathlib.Path('/proc')) -> None:
    """Verify the pinned Orca adapter and its parent, including readable working directories."""
    if principal.kind != 'orca_agent':
        return
    from ce_roles_thin import process_stat

    adapter = process_stat(principal.pid, proc=proc)
    agent = process_stat(adapter['parent'], proc=proc)
    if (adapter['uid'] != principal.uid or agent['uid'] != principal.uid
            or principal.start_ticks not in (None, adapter['start_ticks'])):
        raise ValueError('The agent process behind this connection is not proved.')
    for row in (adapter, agent):
        (proc / str(row['pid']) / 'cwd').readlink()
    if process_stat(adapter['pid'], proc=proc) != adapter or process_stat(agent['pid'], proc=proc) != agent:
        raise ValueError('The agent process behind this connection changed.')
