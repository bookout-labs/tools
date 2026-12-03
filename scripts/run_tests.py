"""Run unittest discovery suites in parallel processes."""

import argparse
import io
import multiprocessing
import os
import traceback
import unittest
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from time import perf_counter

_suites: list[unittest.TestSuite | unittest.TestCase] = []


def case_ids(suite: unittest.TestSuite | unittest.TestCase) -> Iterator[str]:
    if isinstance(suite, unittest.TestCase):
        yield suite.id()
    else:
        for child in suite:
            yield from case_ids(child)


def shard_plan(
    suites: list[unittest.TestSuite | unittest.TestCase],
) -> list[tuple[int, tuple[str, ...]]]:
    # Discovery groups modules and package load_tests suites, including their fixtures.
    return [
        (index, tuple(case_ids(suite)))
        for index, suite in enumerate(suites)
        if suite.countTestCases()
    ]


def _discover(start_dir: str, pattern: str) -> None:
    global _suites
    _suites = list(unittest.TestLoader().discover(start_dir, pattern))


def _plan() -> list[tuple[int, tuple[str, ...]]]:
    return shard_plan(_suites)


def _run_shard(index: int, expected_ids: tuple[str, ...]) -> tuple[int, bool, str]:
    suite = _suites[index]
    if tuple(case_ids(suite)) != expected_ids:
        raise RuntimeError(f"Worker discovery differs for {expected_ids[0]}")
    output = io.StringIO()
    result = unittest.TextTestRunner(stream=output, verbosity=0, buffer=True).run(suite)
    return result.testsRun, result.wasSuccessful(), output.getvalue()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-s", "--start-directory", default="tests")
    parser.add_argument("-p", "--pattern", default="test*.py")
    parser.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 1)
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be positive")

    started = perf_counter()
    discovered = ran = failed = 0
    try:
        # Importing tests configures their environment. Spawn before discovery so
        # each worker gets its own offline policy and runtime directory.
        with ProcessPoolExecutor(
            max_workers=args.jobs,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=_discover,
            initargs=(args.start_directory, args.pattern),
        ) as pool:
            shards = pool.submit(_plan).result()
            if not shards:
                print("Discovered 0 tests")
                return 1

            discovered = sum(len(ids) for _, ids in shards)
            print(f"Discovered {discovered} tests in {len(shards)} suites", flush=True)
            pending = {
                pool.submit(_run_shard, index, ids): ids[0].rsplit(".", 2)[0]
                for index, ids in sorted(shards, key=lambda shard: -len(shard[1]))
            }
            for future in as_completed(pending):
                print(f"[{pending[future]}]", flush=True)
                try:
                    count, passed, output = future.result()
                except BrokenProcessPool:
                    raise
                except (Exception, SystemExit):
                    traceback.print_exc()
                    failed += 1
                else:
                    print(output, end="", flush=True)
                    ran += count
                    failed += not passed
    except BrokenProcessPool:
        traceback.print_exc()
        failed += 1

    status = "FAILED" if failed else "OK"
    print(
        f"{status}: ran {ran} of {discovered} discovered tests in {perf_counter() - started:.2f}s"
    )
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
