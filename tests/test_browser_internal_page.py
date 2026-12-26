"""Mocked check of the browser engine command line."""
import unittest
from unittest.mock import AsyncMock, Mock

import support  # noqa: F401
import ce_browser_instances as instances
from ce_browser_ctl import Config
from ce_browser_ctl.engine import Engine


class ControllerSeamTests(unittest.IsolatedAsyncioTestCase):
    def engine(self):
        return Engine(Config.for_instance(instances.MAIN), [], on_event=Mock(), on_connected=AsyncMock(),
                      on_disconnected=AsyncMock(), log=Mock())

    async def test_main_argv_is_unchanged(self):
        main = self.engine()
        expected = [str(main.config.node), str(main.config.engine), '--modules', str(main.config.engine_modules)]
        self.assertEqual(main.argv(), expected)

if __name__ == '__main__':
    unittest.main()
