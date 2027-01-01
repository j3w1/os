"""Neutral shared workspace path constants."""
from __future__ import annotations

import om_core as c

PLATFORM = 'os'
GENERAL_DIR = 'general'
GENERAL_PATH = str(c.HOME / '.cache/om/tasks' / PLATFORM / GENERAL_DIR)
