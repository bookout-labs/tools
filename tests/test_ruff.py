import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from tests import unittest

CONFIG = Path(__file__).resolve().parents[1] / "pyproject.toml"


class RuffGateTest(unittest.TestCase):
    def test_lint_rejects_prohibited_source(self):
        probes = (
            ("from typing import Any\n\nvalue: Any\n", "TID251", "typing.Any"),
            (
                "from typing import cast\n\nvalue = cast(str, 0)\n",
                "TID251",
                "typing.cast",
            ),
            ("value = undefined_name\n", "F821", "undefined_name"),
        )
        for source, rule, name in probes:
            with self.subTest(rule=rule, name=name), TemporaryDirectory() as directory:
                root = Path(directory)
                path = root / "src" / "probe.py"
                path.parent.mkdir()
                path.write_text(source, encoding="utf-8")
                result = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "ruff",
                        "check",
                        "--config",
                        str(CONFIG),
                        "--no-cache",
                        "src",
                    ],
                    cwd=root,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(rule, result.stdout)
                self.assertIn(name, result.stdout)

    def test_lint_accepts_clean_source_and_allows_tid251_in_tests(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "src").mkdir()
            (root / "tests").mkdir()
            (root / "src" / "clean.py").write_text("VALUE: int = 1\n", encoding="utf-8")
            (root / "tests" / "test_sample.py").write_text(
                "from typing import Any, cast\n\nVALUE: Any = cast(int, 1)\n",
                encoding="utf-8",
            )
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "ruff",
                    "check",
                    "--config",
                    str(CONFIG),
                    "--no-cache",
                    "src",
                    "tests",
                ],
                cwd=root,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
