"""Neutral shared workspace path constants."""
from __future__ import annotations

import ce_core as c

PLATFORM = 'os'
GENERAL_DIR = 'general'
GENERAL_PATH = str(c.HOME / '.cache/ce-dev/tasks' / PLATFORM / GENERAL_DIR)
