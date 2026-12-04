import json
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from statistics import mean, median
from tempfile import TemporaryDirectory
from textwrap import dedent

from scripts.run_tests import balanced_shards, load_slice, suite_paths, suite_slices
from scripts.select_tests import affected_suites, diff_suites

ROOT = Path(__file__).resolve().parents[1]


def case_ids(suite):
    if isinstance(suite, unittest.TestCase):
        yield suite.id()
    else:
        for child in suite:
            yield from case_ids(child)


class ParallelTestRunnerTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def write(self, path, source=""):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(dedent(source), encoding="utf-8")

    def run_discovery(self, *command, start=None):
        cases = self.root / command[0]
        cases.mkdir(exist_ok=True)
        return subprocess.run(
            [sys.executable, "-m", *command, "-s", str(start or self.root)],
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
        timings = json.loads((ROOT / "scripts/test_timings.json").read_text())
        with ThreadPoolExecutor(max_workers=1) as discovery:
            slices = suite_slices(
                discovery, root, dict.fromkeys(suites, pattern), timings
            )
        shards = balanced_shards(slices, 8)
        assigned = [unit for shard in shards for unit in shard]
        self.assertTrue(expected)
        self.assertEqual(len(expected), len(set(expected)))
        self.assertEqual(set(suites), {unit.path for unit in assigned})
        self.assertCountEqual(
            expected,
            (
                case
                for unit in assigned
                for case in case_ids(load_slice(root, unit, pattern))
            ),
        )
        totals = [sum(unit.weight for unit in shard) for shard in shards]
        self.assertLess(max(totals), 1.1 * mean(totals))
        self.assertLess(max(totals), 1.5 * median(totals))
        for shard in shards:
            self.assertTrue(
                {Path("test_runner.py"), Path("test_publication.py")}
                <= {unit.path for unit in shard}
            )

    def test_oversized_suite_stays_whole_if_load_tests_supplies_custom_runner(self):
        self.write(
            "test_custom.py",
            """
            import unittest

            class Custom(unittest.TestSuite):
                def run(self, result, debug=False):
                    print("custom suite ran", file=result.stream)
                    return super().run(result, debug)

            class Tests(unittest.TestCase):
                def test_one(self):
                    pass

                def test_two(self):
                    pass

            def load_tests(loader, suite, pattern):
                return Custom(suite)
            """,
        )
        self.write("timings.json", '{"test_custom.py": 90}')
        result = self.run_parallel("--timings", str(self.root / "timings.json"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("custom suite ran", result.stdout)
        self.assertIn("OK: ran 2 of 2 discovered tests", result.stdout)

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

                def test_two(self):
                    pass
            """,
        )
        self.write("timings.json", '{"test_selected.py": 3, "test_other.py": 1}')
        result = self.run_parallel(
            "--shard", "1/2", "--timings", str(self.root / "timings.json")
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OK: ran 2 of 2 discovered tests", result.stdout)

        timings = self.root / "measured.json"
        self.write("explicit.json", '{"test_selected.py": 90}')
        for argument in ("test_selected", str(self.root / "test_selected.py")):
            with self.subTest(argument=argument):
                result = self.run_parallel(
                    "--timings",
                    str(self.root / "explicit.json"),
                    "--write-timings",
                    str(timings),
                    argument,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("test_selected.py slice 1/2", result.stdout)
                self.assertIn("test_selected.py slice 2/2", result.stdout)
                self.assertIn("OK: ran 2 of 2 discovered tests", result.stdout)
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
        self.write(
            "nested/__init__.py",
            """
            import unittest
            from nested.test_custom import Custom

            def load_tests(loader, suite, pattern):
                return unittest.TestSuite([
                    unittest.TestSuite([Custom("check_selected")]),
                    unittest.TestSuite([Custom("check_another"), Custom("check_skipped")]),
                ])
            """,
        )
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

                def check_another(self):
                    record(self)

                @unittest.skip("example skip")
                def check_skipped(self):
                    self.fail("skipped test ran")
            """,
        )
        self.write(
            "test_module_skip.py",
            'from unittest import SkipTest\nraise SkipTest("module unavailable")',
        )
        self.write(
            "timings.json",
            '{"nested": 120, "test_regular.py": 60, "test_module_skip.py": 90}',
        )
        serial = self.run_discovery("unittest", "discover", "-v")
        self.assertEqual(serial.returncode, 0, serial.stderr)
        self.assertIn("Ran 6 tests", serial.stderr)
        self.assertIn("skipped=2", serial.stderr)
        for index in range(1, 5):
            with self.subTest(shard=index):
                parallel = self.run_parallel(
                    "--shard",
                    f"{index}/4",
                    "--timings",
                    str(self.root / "timings.json"),
                )
                self.assertEqual(
                    parallel.returncode, 0, parallel.stdout + parallel.stderr
                )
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
        self.write("timings.json", '{"test_import.py": 120}')
        result = self.run_parallel("--timings", str(self.root / "timings.json"))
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
        self.write("test_empty.py")
        self.write(
            "test_valid.py",
            """
            import unittest

            class Tests(unittest.TestCase):
                def test_one(self):
                    pass
            """,
        )
        self.write("timings.json", '{"test_empty.py": 120}')
        result = self.run_parallel("--timings", str(self.root / "timings.json"))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Discovered 0 tests in assigned unit", result.stdout)
        self.assertIn("FAILED: ran 1 of 1 discovered tests", result.stdout)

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
            "tests/test_other.py",
            """
            import os
            from pathlib import Path

            Path(os.environ["RUNNER_CASES"], "unrelated-imported").touch()
            raise AssertionError("unrelated test imported")
            """,
        )
        self.write(
            "tests/test_selected.py",
            """
            import unittest

            class Selected(unittest.TestCase):
                def test_one(self):
                    pass

                def test_two(self):
                    pass

                def test_three(self):
                    pass
            """,
        )
        self.write("timings.json", '{"test_selected.py": 90, "test_other.py": 120}')
        self.write(".gitignore", "__pycache__/\n")
        base = self.revision()
        with (self.root / "tests/test_selected.py").open("a") as stream:
            stream.write("# changed\n")
        self.git("add", ".")
        self.git("commit", "-qm", "change one suite")
        for index in (1, 2, 3, 4):
            with self.subTest(shard=index):
                result = self.run_discovery(
                    "scripts.run_tests",
                    "--diff-base",
                    base,
                    "--shard",
                    f"{index}/8",
                    "--timings",
                    str(self.root / "timings.json"),
                    start=self.root / "tests",
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(
                    f"Diff-scoped: selected 1 of 2 suites (base {base})", result.stdout
                )
                if index <= 3:
                    self.assertIn(f"test_selected.py slice {index}/3", result.stdout)
                    self.assertIn("OK: ran 1 of 1 discovered tests", result.stdout)
                else:
                    self.assertIn("Shard 4/8: 0 suites assigned", result.stdout)
        self.assertFalse((self.root / "scripts.run_tests/unrelated-imported").exists())
