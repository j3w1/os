"""The capability families' own code, gathered for the admission core and the executor.

The table (`om_admin_capabilities`) says what a capability is; a family module says how it runs.
Each module in MODULES may define any of these tables, keyed by capability id:

- STEPS:    {id: (function, credential or None)}. Runs inside the executor unit (om-govx as a
            dynamic uid, om-govr as root): function(step, credential_bytes_or_None, open_=None)
            returns {'verdict', 'native', 'data'} or raises om_admin_exec.StepError. It reads back
            the native effect; it never returns a credential. A key '<id>:<kind>' is an intermediate
            step of that capability (Admin.launch_step kind=): it runs only as that kind, waits, and
            its settle leaves the operation running for the launcher that started it.
- PLANNERS: {id: function(args, ctx) -> dict}. Root side, at request time: the material facts the
            plan binds besides the inputs (an exact commit, a head sha, a bundle digest). They are
            re-derived and compared before consumption, so a planner must be deterministic for an
            unchanged world, and raise PlanError when the world does not allow the plan at all.
            ctx holds repos, projects, policy and store (read only).
- NETWORK:  {id: (address, ...) or function() -> (address, ...)}. Addresses a om-govx unit of that
            capability may reach in addition to the resolver; everything local stays denied. A function
            is called at launch, as root, and reads only root-owned configuration.
- LAUNCH:   {id: function(admin, op, cap) -> dict}. A capability that does not run as one executor
            step (owner.exec, git.push). Replaces admission's own start.
- FRONT:    {id: function(op, args, who) -> dict}. Owner-confined work the Hermes broker front runs
            itself, as it runs task work. The function settles its own operation. A
            start nobody waits on runs it in its own root unit (om-govf-…); the broker also calls it
            when the same request for an open change (never class O) arrives again, so the change
            resumes from its record.
- READBACK: {id: function(op) -> str|None}. Native readback for reconcile: 'succeeded', 'failed' or
            None (still unknown). Never guesses success. A family whose settled history is read against
            the native proof that settled it answers ('succeeded', function(record)) instead; the root
            reconcile keeps that proof in the same update that settles the operation, or settles nothing.

Module code runs as root (planners, launchers, readback) and inside executor units (steps), so it
imports nothing heavy at module level and never reads a file a worker can write.
"""
from __future__ import annotations

import importlib

MODULES = ('om_admin_fam_github', 'om_admin_fam_git', 'om_admin_fam_edge', 'om_admin_fam_dev',
           'om_admin_fam_owner', 'om_roles_thin', 'om_telegram_results')
TABLES = ('STEPS', 'PLANNERS', 'NETWORK', 'LAUNCH', 'FRONT', 'READBACK')


class PlanError(Exception):
    def __init__(self, code, message, *, reason=None):
        super().__init__(message)
        self.code = code
        self.reason = reason


def _load():
    return [importlib.import_module(name) for name in MODULES]


def table(name) -> dict:
    """One table merged across the families; a capability defined twice is a programming error."""
    if name not in TABLES:
        raise KeyError(name)
    merged = {}
    for module in _load():
        for key, value in getattr(module, name, {}).items():
            if key in merged:
                raise RuntimeError(key + ' is defined twice in ' + name)
            merged[key] = value
    return merged


def steps() -> dict:
    return table('STEPS')


def planner(cap_id):
    return table('PLANNERS').get(cap_id)


def network_allow(cap_id) -> tuple:
    allowed = table('NETWORK').get(cap_id, ())
    return tuple(allowed() if callable(allowed) else allowed)


def launcher(cap_id):
    return table('LAUNCH').get(cap_id)


def front(cap_id):
    return table('FRONT').get(cap_id)


def readback(cap_id):
    return table('READBACK').get(cap_id)
