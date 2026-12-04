import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import dedent

from scripts.run_tests import balanced_shards, case_ids, load_suite, suite_paths
from scripts.select_tests import affected_suites, diff_suites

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

    def test_antigravity_diff_includes_importers_and_skips_unrelated_suites(self):
        suites = suite_paths(ROOT / "tests", "test*.py")
        selected = affected_suites(
            ROOT, suites, {Path("src/foreman/adapters/antigravity.py")}
        )
        self.assertIn(Path("test_antigravity.py"), selected)
        self.assertIn(Path("test_runner.py"), selected)
        self.assertNotIn(Path("test_ruff.py"), selected)

    def test_a_test_diff_reaches_other_suites_through_a_helper(self):
        self.write("tests/test_leaf.py")
        self.write("tests/helper.py", "from tests import test_leaf\n")
        self.write("tests/test_consumer.py", "from tests import helper\n")
        self.write("tests/test_other.py")
        suites = suite_paths(self.root / "tests", "test*.py")
        self.assertEqual(
            affected_suites(self.root, suites, {Path("tests/test_leaf.py")}),
            [Path("test_consumer.py"), Path("test_leaf.py")],
        )

    def git(self, *args):
        return subprocess.check_output(
            [
                "git",
                "-c",
                "user.name=Runner",
                "-c",
                "user.email=runner@example.com",
                *args,
            ],
            cwd=self.root,
            text=True,
        ).strip()

    def revision(self):
        self.git("init", "-q")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        return self.git("rev-parse", "HEAD")

    def test_out_of_scope_diffs_keep_the_full_suite(self):
        self.write("tests/test_one.py")
        self.write("tests/test_two.py")
        base = self.revision()
        suites = [Path("test_one.py"), Path("test_two.py")]
        for name in (
            "pyproject.toml",
            "uv.lock",
            "scripts/run_tests.py",
            ".github/workflows/ci.yml",
            "tests/container_double.py",
            "tests/__init__.py",
            "docs/graph/blueprint/target.yaml",
            "src/foreman/models.toml",
        ):
            with self.subTest(name=name):
                self.write(name)
                with redirect_stdout(StringIO()) as output:
                    self.assertEqual(diff_suites(self.root, suites, base), suites)
                self.assertIn(f"Full suite fallback: {name}", output.getvalue())
                (self.root / name).unlink()
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(diff_suites(self.root, suites, "invalid-base"), suites)
        self.assertIn("Full suite fallback:", output.getvalue())

    def test_an_empty_shard_from_a_committed_diff_exits_successfully(self):
        self.write(
            "tests/test_other.py", 'raise AssertionError("unrelated test imported")'
        )
        self.write(
            "tests/test_selected.py",
            """
            import unittest

            class Selected(unittest.TestCase):
                def test_one(self):
                    pass
            """,
        )
        base = self.revision()
        self.write("tests/test_selected.py", "# changed\n")
        self.git("add", ".")
        self.git("commit", "-qm", "change one suite")
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "scripts.run_tests",
                "-s",
                str(self.root / "tests"),
                "--changed-from",
                base,
                "--shard",
                "2/8",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(
            f"Diff-scoped: selected 1 of 2 suites (base {base})", result.stdout
        )
        self.assertIn("Shard 2/8: 0 suites assigned", result.stdout)
