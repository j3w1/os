"""Report the reviewer standard on an already bound assignment or native Task."""
import re

CLAUDE_REVIEWER_NOT_ALLOWED = 'claude_reviewer_not_allowed'
REVIEW_ROLES = ('review', 'reviewer', 'correction review', 'security', 'security review', 'challenger')
# Direct Orca Tasks can label a Challenger or Reviewer with a colon or middle
# dot. A named review can say what it reviews with "of" or "for".
REVIEW_TITLE = re.compile(
    r'^(?:(?:challenger|review(?:er)?|follow-up reviewer)\s*[:·]\s*\S'
    r'|(?:final )?(?:independent|correction|security|code) review(?:$|\s*[:·]| (?:of|for) ))', re.I)

# Existing Pod dispatch titles from #537 and #538. Require the versioned design reference
# and the explicit check in the same title. A generic visual review does not qualify.
UI_DESIGN_CHECK_TITLES = (
    re.compile(r'pinned v\d+(?:\.\d+)* visual evidence', re.I),
    re.compile(r'final pinned v\d+(?:\.\d+)* comparison(?: on Orders)?', re.I),
    re.compile(r'visual correction review against approved v\d+(?:\.\d+)*', re.I),
)


def design_check_title(title):
    """Check a complete Pod assignment title whose role is already known to be review."""
    # Pinned Pod renders only the first 80 characters. At that length, OS
    # cannot tell a full title from a truncated one.
    if len(title) >= 80:
        return False
    label = re.sub(r'^#[1-9][0-9]*\s+', '', title.strip())
    return any(pattern.fullmatch(label) for pattern in UI_DESIGN_CHECK_TITLES)


def reviewer_route(agent, role, title, exception=None):
    """Return an observation only. The caller binds the title and any Pod receipt to this attempt."""
    if role in REVIEW_ROLES and exception == 'provider_refusal':
        return {'reviewer_exception': exception}
    if agent != 'claude' or role in ('implement', 'implementer'):
        return {}
    title = title.strip() if isinstance(title, str) else ''
    title = re.sub(r'^(?:#\d+\s+)?(?:Helper\s*[:·]\s*)?', '', title, flags=re.I)
    if role not in REVIEW_ROLES and not REVIEW_TITLE.match(title):
        return {}
    if role in REVIEW_ROLES and exception in ('ui_design_match', 'j3w1'):
        return {'reviewer_exception': exception}
    return {'reviewer_route_reason': CLAUDE_REVIEWER_NOT_ALLOWED}
