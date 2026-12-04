"""Run unittest discovery suites in parallel processes."""

import argparse
import io
import json
import multiprocessing
import os
import re
import traceback
import unittest
from collections.abc import Callable, Iterator
from concurrent.futures import ProcessPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from statistics import median
from time import perf_counter

from scripts.select_tests import diff_suites

REPOSITORY_TESTS = Path(__file__).resolve().parents[1] / "tests"


def case_ids(suite: unittest.TestSuite | unittest.TestCase) -> Iterator[str]:
    if isinstance(suite, unittest.TestCase):
        yield suite.id()
    else:
        for child in suite:
            yield from case_ids(child)


def suite_paths(root: Path, pattern: str) -> list[Path]:
    return [
        path.relative_to(root)
        for path in sorted(root.iterdir())
        if (
            path.is_file()
            and re.fullmatch(r"[a-z_]\w*\.py", path.name, re.IGNORECASE)
            and fnmatch(path.name, pattern)
        )
        # A package's load_tests can own discovery of all its descendants.
        or (path.is_dir() and (path / "__init__.py").is_file())
    ]


def balanced_shards(
    root: Path, suites: list[Path], timings: dict[str, float], count: int
) -> list[list[Path]]:
    typical = median(timings.values()) if timings else 1.0
    rates = [
        timings[path.as_posix()] / max(1, (root / path).stat().st_size)
        for path in suites
        if path.as_posix() in timings and (root / path).is_file()
    ]
    typical_rate = median(rates) if rates else None

    def weight(path: Path) -> float:
        if (measured := timings.get(path.as_posix())) is not None:
            return max(0.01, measured)
        if typical_rate and (root / path).is_file():
            return max(0.01, typical_rate * (root / path).stat().st_size)
        return max(0.01, typical)

    shards: list[list[Path]] = [[] for _ in range(count)]
    totals = [0.0] * count
    for path, seconds in sorted(
        ((path, weight(path)) for path in suites), key=lambda item: (-item[1], item[0])
    ):
        index = min(range(count), key=totals.__getitem__)
        shards[index].append(path)
        totals[index] += seconds
    return shards


class FileLoader(unittest.TestLoader):
    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = path

    def _find_tests(self, start_dir: str, pattern: str) -> Iterator[unittest.TestSuite]:
        if Path(start_dir) != self.path.parent:
            yield from super()._find_tests(start_dir, pattern)  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
            return
        # Reuse unittest's file discovery, including load_tests, skips and import errors.
        find_path: Callable[[str, str], tuple[unittest.TestSuite | None, bool]]
        find_path = self._find_test_path  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType, reportAttributeAccessIssue]
        suite, _ = find_path(str(self.path), pattern)  # pyright: ignore[reportUnknownVariableType]
        if suite is not None:
            yield suite


def load_suite(root: Path, path: Path, pattern: str) -> unittest.TestSuite:
    target = root / path
    if target.is_dir():
        return unittest.TestLoader().discover(str(target), pattern, str(root))
    return FileLoader(target).discover(str(target.parent), pattern, str(root))


def _init_worker(root: Path) -> None:
    if root == REPOSITORY_TESTS:
        # Install the repository's offline policy before any test module runs.
        __import__("tests")


@dataclass(frozen=True)
class SuiteResult:
    discovered: int
    ran: int
    passed: bool
    output: str
    seconds: float


def _run_suite(root: Path, path: Path, pattern: str) -> SuiteResult:
    started = perf_counter()
    suite = load_suite(root, path, pattern)
    discovered = suite.countTestCases()
    output = io.StringIO()
    result = unittest.TextTestRunner(stream=output, verbosity=0, buffer=True).run(suite)
    return SuiteResult(
        discovered,
        result.testsRun,
        result.wasSuccessful(),
        output.getvalue(),
        perf_counter() - started,
    )


def _shard(value: str) -> tuple[int, int]:
    try:
        index, count = map(int, value.split("/"))
        if 1 <= index <= count:
            return index, count
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("expected I/N with 1 <= I <= N")


def _explicit_suites(root: Path, arguments: list[str]) -> list[Path]:
    paths: list[Path] = []
    for argument in arguments:
        path = Path(argument)
        if path.suffix != ".py":
            parts = argument.split(".")
            if parts[0] == root.name:
                parts = parts[1:]
            path = Path(*parts).with_suffix(".py")
        target = path.resolve() if path.is_file() else (root / path).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise ValueError(f"test file or module not found under {root}: {argument}")
        paths.append(target.relative_to(root))
    return list(dict.fromkeys(paths))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-s", "--start-directory", type=Path, default=Path("tests"))
    parser.add_argument("-p", "--pattern", default="test*.py")
    parser.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 1)
    parser.add_argument("--shard", type=_shard)
    parser.add_argument("--timings", type=Path)
    parser.add_argument("--write-timings", type=Path)
    parser.add_argument(
        "--changed-from", help="scope suites to changes since this Git ref"
    )
    parser.add_argument("files", nargs="*", help="test files or dotted test modules")
    args = parser.parse_intermixed_args()
    if args.jobs < 1:
        parser.error("--jobs must be positive")

    started = perf_counter()
    root = args.start_directory.resolve()
    try:
        suites = (
            _explicit_suites(root, args.files)
            if args.files
            else suite_paths(root, args.pattern)
        )
        timings: dict[str, float] = (
            json.loads(args.timings.read_text(encoding="utf-8")) if args.timings else {}
        )
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if not suites:
        print("Discovered 0 tests")
        return 1

    if args.changed_from:
        if root.name == "tests":
            suites = diff_suites(root.parent, suites, args.changed_from)
        else:
            print("Full suite fallback: diff selection requires a tests/ directory")

    index, count = args.shard or (1, 1)
    assigned = balanced_shards(root, suites, timings, count)[index - 1]
    if args.shard:
        print(f"Shard {index}/{count}: {len(assigned)} suites assigned", flush=True)
    if not assigned:
        return 0

    discovered = ran = completed = 0
    failed = False
    measured: dict[str, float] = {}
    try:
        with ProcessPoolExecutor(
            max_workers=min(args.jobs, len(assigned)),
            mp_context=multiprocessing.get_context("spawn"),
            initializer=_init_worker,
            initargs=(root,),
        ) as pool:
            pending = {
                pool.submit(
                    _run_suite, root, path, path.name if args.files else args.pattern
                ): path
                for path in assigned
            }
            for future in as_completed(pending):
                path = pending[future]
                print(f"[{path.as_posix()}]", flush=True)
                try:
                    result = future.result()
                except BrokenProcessPool:
                    raise
                except (Exception, SystemExit):
                    traceback.print_exc()
                    failed = True
                else:
                    print(result.output, end="", flush=True)
                    discovered += result.discovered
                    ran += result.ran
                    completed += bool(result.discovered)
                    failed |= not result.passed
                    measured[path.as_posix()] = round(result.seconds, 2)
    except BrokenProcessPool:
        traceback.print_exc()
        failed = True

    print(f"Discovered {discovered} tests in {completed} suites")
    status = "FAILED" if failed or not discovered else "OK"
    print(
        f"{status}: ran {ran} of {discovered} discovered tests in {perf_counter() - started:.2f}s"
    )
    if status == "OK" and args.write_timings:
        args.write_timings.write_text(
            json.dumps(measured, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    return int(status == "FAILED")


if __name__ == "__main__":
    raise SystemExit(main())
