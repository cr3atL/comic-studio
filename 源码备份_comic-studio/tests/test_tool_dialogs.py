"""Run the GUI probe with its own QApplication and browser profile."""
from pathlib import Path
import subprocess
import sys
import unittest


class ToolDialogIntegrationTest(unittest.TestCase):
    def test_tool_dialogs(self):
        # Qt WebEngine requires process arguments even if an earlier test created QApplication([]).
        run = subprocess.run(
            [sys.executable, "-m", "tests.tool_dialog_probe"],
            cwd=Path(__file__).resolve().parents[1],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60,
        )
        self.assertEqual(run.returncode, 0, run.stdout.decode(errors="replace"))
