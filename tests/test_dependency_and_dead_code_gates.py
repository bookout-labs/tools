import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class QualityGateTest(unittest.TestCase):
    def test_deptry_rejects_an_undeclared_import(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "pyproject.toml").write_text(
                '[project]\nname = "dependency-probe"\nversion = "0.0.0"\ndependencies = []\n',
                encoding="utf-8",
            )
            (root / "probe.py").write_text(
                "import undeclared_probe_dependency\n", encoding="utf-8"
            )
            result = subprocess.run(
                [sys.executable, "-m", "deptry", "."],
                cwd=root,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                check=False,
            )

        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("DEP001", result.stdout)
        self.assertIn("undeclared_probe_dependency", result.stdout)

    def test_vulture_rejects_unreachable_code_at_full_confidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "src").mkdir()
            (root / "tests").mkdir()
            (root / "src" / "probe.py").write_text(
                "def probe():\n    return 0\n    raise RuntimeError\n",
                encoding="utf-8",
            )
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "vulture",
                    "src",
                    "tests",
                    "--min-confidence",
                    "100",
                ],
                cwd=root,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                check=False,
            )

        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("unreachable code", result.stdout)
        self.assertIn("100% confidence", result.stdout)
