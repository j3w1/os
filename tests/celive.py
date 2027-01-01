"""Marks tests that touch the real machine, per AGENTS.md ("Mark mocked and
real-machine tests separately").

The suite is mocked by default: `bash tests/run.sh` must stay safe to run on a
build machine, in CI, and inside a coding sandbox. Two test classes instead
drive the live probe stack — SSH to edge, tailscale, systemd, the doctor — and
prove nothing about the source while costing minutes and depending on whatever
the network is doing. They run only when asked:

    OM_LIVE_TESTS=1 bash tests/run.sh

Not named test_*.py on purpose: this is the gate, not a test.
"""
import os
import unittest

ENV = 'OM_LIVE_TESTS'
LIVE = os.environ.get(ENV) == '1'
REASON = 'real-machine test; set ' + ENV + '=1 to run it'

#: Decorator for a TestCase class or method that inspects the live machine.
requires_live = unittest.skipUnless(LIVE, REASON)
