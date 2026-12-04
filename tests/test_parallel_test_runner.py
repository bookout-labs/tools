import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import dedent

from scripts.run_tests import balanced_shards, case_ids, load_suite, suite_paths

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
        cases.mkdir(exist_ok=True)
        return subprocess.run(
            [sys.executable, "-m", *command, "-s", str(self.root)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            env={**os.environ, "RUNNER_CASES": str(cases)},
        )

    def run_parallel(self, *args):
        return self.run_discovery("scripts.run_tests", "-j", "2", *args)

    def test_shards_preserve_every_repository_suite_and_case(self):
        root = ROOT / "tests"
        pattern = "test*.py"
        expected = list(case_ids(unittest.TestLoader().discover(str(root))))
        suites = suite_paths(root, pattern)
        shards = balanced_shards(root, suites, {}, 8)
        assigned = [path for shard in shards for path in shard]
        self.assertTrue(expected)
        self.assertEqual(len(expected), len(set(expected)))
        self.assertCountEqual(suites, assigned)
        self.assertCountEqual(
            expected,
            (
                case
                for path in assigned
                for case in case_ids(load_suite(root, path, pattern))
            ),
        )

    def test_long_suites_land_in_separate_balanced_shards(self):
        durations = {
            f"test_{i}.py": duration for i, duration in enumerate([8, 7, 6, 5, 3, 2, 1])
        }
        paths = [Path(name) for name in durations]
        shards = balanced_shards(self.root, paths, durations, 4)
        for shard, heavy in zip(shards, paths[:4], strict=True):
            self.assertIn(heavy, shard)
            self.assertEqual(8, sum(durations[path.name] for path in shard))

    def test_worker_discovers_only_the_assigned_module(self):
        self.write(
            "test_other.py", 'raise AssertionError("unassigned module imported")'
        )
        self.write(
            "test_selected.py",
            """
            import unittest

            class Selected(unittest.TestCase):
                def test_one(self):
                    pass
            """,
        )
        self.write("timings.json", '{"test_selected.py": 3, "test_other.py": 1}')
        result = self.run_parallel(
            "--shard", "1/2", "--timings", str(self.root / "timings.json")
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OK: ran 1 of 1 discovered tests", result.stdout)

        timings = self.root / "measured.json"
        for argument in ("test_selected", str(self.root / "test_selected.py")):
            with self.subTest(argument=argument):
                result = self.run_parallel("--write-timings", str(timings), argument)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("OK: ran 1 of 1 discovered tests", result.stdout)
                measured = json.loads(timings.read_text())
                self.assertEqual(list(measured), ["test_selected.py"])
                self.assertGreaterEqual(measured["test_selected.py"], 0)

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
        self.assertIn("FAILED: ran 0 of", result.stdout)

    def test_empty_discovery_fails_the_run(self):
        result = self.run_parallel()
        self.assertEqual(result.returncode, 1)
        self.assertIn("Discovered 0 tests", result.stdout)
