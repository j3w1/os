"""Refusal wording for a retired tool, never a compatibility launcher or installer."""

#: The release that retired it. Fixed, so later releases still name the right one.
COPILOT_RETIRED_IN = '4.6.15'


def retirement_message():
    # Reviewed display wording: retired-tool-references.json pins this source line.
    return ('GitHub Copilot was retired in OS ' + COPILOT_RETIRED_IN
            + '; it cannot be installed, updated or launched.')
