import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory


class RuffFormatTests(unittest.TestCase):
    def test_format_check_requires_formatted_python(self):
        config = Path(__file__).resolve().parents[1] / "pyproject.toml"
        with TemporaryDirectory() as directory:
            probe = Path(directory) / "probe.py"
            command = [
                sys.executable,
                "-m",
                "ruff",
                "format",
                "--check",
                "--config",
                str(config),
                str(probe),
            ]
            for source, exit_code in [("value=1\n", 1), ("value = 1\n", 0)]:
                with self.subTest(source=source):
                    probe.write_text(source, encoding="utf-8")
                    result = subprocess.run(command, capture_output=True, text=True)
                    self.assertEqual(
                        result.returncode, exit_code, result.stdout + result.stderr
                    )
