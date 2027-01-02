"""The bundled Pod skill and references name only CLI commands that exist."""

import re
import unittest

from tests.support import POD_PACKAGE_ROOT


class DocumentTests(unittest.TestCase):
    def test_the_skill_and_references_name_only_commands_that_exist(self):
        from pod import cli
        known = set(cli.parser()._subparsers._group_actions[0].choices)
        targets = [POD_PACKAGE_ROOT / "SKILL.md", *sorted((POD_PACKAGE_ROOT / "references").glob("*.md"))]
        self.assertGreaterEqual(len(targets), 4)
        for path in targets:
            used = set(re.findall(r"`pod ([a-z]+)\b", path.read_text(encoding="utf-8")))
            self.assertLessEqual(used, known, f"{path.name}: {sorted(used - known)}")
