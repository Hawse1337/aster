"""Doctor diagnostics must not abort on a missing optional parent package."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from aster.cli import _module_available


class ModuleProbeTests(unittest.TestCase):
    def test_missing_parent_package_is_reported_as_unavailable(self):
        with patch(
            "aster.cli.importlib.util.find_spec",
            side_effect=ModuleNotFoundError("No module named 'ansys'"),
        ):
            self.assertFalse(_module_available("ansys.aedt.core"))

    def test_available_module_is_true(self):
        self.assertTrue(_module_available("json"))


if __name__ == "__main__":
    unittest.main()
