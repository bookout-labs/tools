import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import dedent

from scripts.run_tests import shard_plan

ROOT = Path(__file__).resolve().parents[1]


class ParallelTestRunnerTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def write(self, path, source=""):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(dedent(source), encoding="utf-8")

    def run_discovery(self, *command):
        cases = self.root / command[0]
        cases.mkdir()
        return subprocess.run(
            [sys.executable, "-m", *command, "-s", str(self.root)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            env={**os.environ, "RUNNER_CASES": str(cases)},
        )

    def run_parallel(self):
        return self.run_discovery("scripts.run_tests", "-j", "2")

    def test_plan_preserves_every_repository_case(self):
        discovered = unittest.TestLoader().discover(str(ROOT / "tests"))
        queue = [discovered]
        expected = []
        while queue:
            item = queue.pop()
            if isinstance(item, unittest.TestSuite):
                queue.extend(item)
            else:
                expected.append(item.id())
        self.assertTrue(expected)
        self.assertCountEqual(
            expected, (case for _, ids in shard_plan(list(discovered)) for case in ids)
        )

    def test_cli_runs_the_same_cases_as_serial_discovery(self):
        self.write(
            "record.py",
            """
            import os
            from pathlib import Path

            def record(case):
                Path(os.environ["RUNNER_CASES"], case.id()).touch(exist_ok=False)
            """,
        )
        self.write(
            "test_regular.py",
            """
            import unittest
            from record import record

            class Regular(unittest.TestCase):
                def test_one(self):
                    record(self)

                def test_two(self):
                    record(self)
            """,
        )
        self.write("nested/__init__.py")
        self.write(
            "nested/test_custom.py",
            """
            import unittest
            from record import record

            class Custom(unittest.TestCase):
                def test_excluded(self):
                    self.fail("load_tests excluded this")

                def check_selected(self):
                    record(self)

            def load_tests(loader, suite, pattern):
                return unittest.TestSuite([Custom("check_selected")])
            """,
        )
        serial = self.run_discovery("unittest", "discover", "-v")
        parallel = self.run_parallel()
        self.assertEqual(serial.returncode, 0, serial.stderr)
        self.assertEqual(parallel.returncode, 0, parallel.stdout + parallel.stderr)
        self.assertIn("Ran 3 tests", serial.stderr)
        self.assertIn("OK: ran 3 of 3 discovered tests", parallel.stdout)
        self.assertCountEqual(
            (path.name for path in (self.root / "unittest").iterdir()),
            (path.name for path in (self.root / "scripts.run_tests").iterdir()),
        )

    def test_failure_traceback_and_total_include_other_suites(self):
        self.write(
            "test_assertion.py",
            """
            import unittest

            class Broken(unittest.TestCase):
                def test_assertion(self):
                    self.assertEqual("actual", "expected")
            """,
        )
        self.write("test_import.py", 'raise ValueError("broken import")')
        result = self.run_parallel()
        self.assertEqual(result.returncode, 1)
        self.assertIn("Traceback (most recent call last)", result.stdout)
        self.assertIn('self.assertEqual("actual", "expected")', result.stdout)
        self.assertIn("ValueError: broken import", result.stdout)
        self.assertIn("FAILED: ran 2 of 2 discovered tests", result.stdout)

    def test_abrupt_worker_exit_fails_the_run(self):
        self.write(
            "test_crash.py",
            """
            import os
            import unittest

            class Broken(unittest.TestCase):
                def test_exit(self):
                    os._exit(7)
            """,
        )
        result = self.run_parallel()
        self.assertEqual(result.returncode, 1)
        self.assertIn("BrokenProcessPool", result.stderr)
        self.assertIn("FAILED: ran 0 of 1 discovered tests", result.stdout)

    def test_empty_discovery_fails_the_run(self):
        result = self.run_parallel()
        self.assertEqual(result.returncode, 1)
        self.assertIn("Discovered 0 tests", result.stdout)
