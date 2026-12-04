"""Run unittest discovery suites and slices in parallel processes."""

import argparse
import io
import json
import multiprocessing
import os
import re
import traceback
import unittest
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import Executor, ProcessPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from fnmatch import fnmatch
from math import ceil
from pathlib import Path
from statistics import median
from time import perf_counter

from scripts.select_tests import diff_suites

REPOSITORY_TESTS = Path(__file__).resolve().parents[1] / "tests"
TARGET_SLICE_SECONDS = 30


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


def suite_weights(
    root: Path, suites: list[Path], timings: dict[str, float]
) -> dict[Path, float]:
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

    return {path: weight(path) for path in suites}


@dataclass(frozen=True)
class SuiteSlice:
    path: Path
    index: int
    count: int
    weight: float


def balanced_shards(slices: list[SuiteSlice], count: int) -> list[list[SuiteSlice]]:
    shards: list[list[SuiteSlice]] = [[] for _ in range(count)]
    totals = [0.0] * count
    for unit in sorted(slices, key=lambda unit: (-unit.weight, unit.path, unit.index)):
        index = min(range(count), key=totals.__getitem__)
        shards[index].append(unit)
        totals[index] += unit.weight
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


def _standard_suite(test: unittest.TestSuite | unittest.TestCase) -> bool:
    return isinstance(test, unittest.TestCase) or (
        type(test) is unittest.TestSuite and all(map(_standard_suite, test))
    )


def _slice_capacity(root: Path, path: Path, pattern: str) -> int:
    suite = load_suite(root, path, pattern)
    # A custom suite may run fixtures or choose tests itself.
    return max(1, suite.countTestCases()) if _standard_suite(suite) else 1


def suite_slices(
    pool: Executor, root: Path, patterns: dict[Path, str], timings: dict[str, float]
) -> list[SuiteSlice]:
    weights = suite_weights(root, list(patterns), timings)
    targets = {
        path: ceil(timings[path.as_posix()] / TARGET_SLICE_SECONDS)
        for path in patterns
        if timings.get(path.as_posix(), 0) > TARGET_SLICE_SECONDS
    }
    capacities = {
        path: pool.submit(_slice_capacity, root, path, patterns[path])
        for path in targets
    }
    counts = {
        path: min(targets[path], future.result()) for path, future in capacities.items()
    }
    slices: list[SuiteSlice] = []
    for path, weight in weights.items():
        count = counts.get(path, 1)
        slices.extend(
            SuiteSlice(path, index, count, weight / count) for index in range(count)
        )
    return slices


def _cases(test: unittest.TestSuite | unittest.TestCase) -> Iterator[unittest.TestCase]:
    if isinstance(test, unittest.TestCase):
        yield test
    else:
        for child in test:
            yield from _cases(child)


def load_slice(root: Path, unit: SuiteSlice, pattern: str) -> unittest.TestSuite:
    suite = load_suite(root, unit.path, pattern)
    if unit.count == 1:
        return suite
    cases = list(_cases(suite))
    order = sorted(range(len(cases)), key=lambda index: cases[index].id())
    selected = order[unit.index :: unit.count]
    # Keep unittest's discovery order within each slice for shared fixtures.
    return unittest.TestSuite(cases[index] for index in sorted(selected))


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


def _run_suite(root: Path, unit: SuiteSlice, pattern: str) -> SuiteResult:
    started = perf_counter()
    suite = load_slice(root, unit, pattern)
    discovered = suite.countTestCases()
    if not discovered:
        return SuiteResult(0, 0, False, "Discovered 0 tests in assigned unit\n", 0)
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
        "--changed-from",
        "--diff-base",
        help="scope suites to changes since this Git ref",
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
    patterns = {path: path.name if args.files else args.pattern for path in suites}
    discovered = ran = 0
    completed: set[Path] = set()
    failed = False
    measured: dict[str, float] = {}
    try:
        with ProcessPoolExecutor(
            max_workers=args.jobs,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=_init_worker,
            initargs=(root,),
        ) as pool:
            slices = suite_slices(pool, root, patterns, timings)
            assigned = balanced_shards(slices, count)[index - 1]
            assigned_counts = Counter(unit.path for unit in assigned)
            if args.shard:
                print(
                    f"Shard {index}/{count}: {len(assigned_counts)} suites assigned "
                    f"in {len(assigned)} work units",
                    flush=True,
                )
            if not assigned:
                return 0
            pending = {
                pool.submit(_run_suite, root, unit, patterns[unit.path]): unit
                for unit in assigned
            }
            for future in as_completed(pending):
                unit = pending[future]
                name = unit.path.as_posix()
                label = (
                    f"{name} slice {unit.index + 1}/{unit.count}"
                    if unit.count > 1
                    else name
                )
                print(f"[{label}]", flush=True)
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
                    if result.discovered:
                        completed.add(unit.path)
                    failed |= not result.passed
                    if assigned_counts[unit.path] == unit.count:
                        measured[name] = measured.get(name, 0) + result.seconds
    except BrokenProcessPool:
        traceback.print_exc()
        failed = True

    print(f"Discovered {discovered} tests in {len(completed)} suites")
    status = "FAILED" if failed or not discovered else "OK"
    print(
        f"{status}: ran {ran} of {discovered} discovered tests in {perf_counter() - started:.2f}s"
    )
    if status == "OK" and args.write_timings:
        args.write_timings.write_text(
            json.dumps(
                {name: round(seconds, 2) for name, seconds in measured.items()},
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
    return int(status == "FAILED")


if __name__ == "__main__":
    raise SystemExit(main())
