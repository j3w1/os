"""Tool version publication is unavailable until the pull request workflow exists."""
from ce_dev.model import Refused
from ce_dev.registry import PINS_UNAVAILABLE

# The guide checked against the pinned release by PinCitationTests.
HERMES_CITATIONS = ('docs/agents/HERMES.md',)


def main(argv=None, *, approved=None):
    raise Refused(PINS_UNAVAILABLE)
