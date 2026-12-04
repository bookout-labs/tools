"""Select unittest suites reachable from a PR's changed Python files."""

import ast
import os
import subprocess
import tokenize
from collections import defaultdict
from collections.abc import Iterator
from importlib.util import resolve_name
from itertools import pairwise
from pathlib import Path

TESTS = Path("tests")
SOURCE = Path("src")
DATA_DIRS = tuple(SOURCE / "foreman" / name for name in ("stages", "skills", "roles"))


def _git(root: Path, *args: str) -> str:
    return os.fsdecode(
        subprocess.run(("git", *args), cwd=root, check=True, capture_output=True).stdout
    )


def _changes(root: Path, base: str) -> set[Path]:
    options = ("--name-only", "-z", "--no-renames")
    outputs = (
        _git(root, "diff", *options, f"{base}...HEAD", "--"),
        _git(root, "diff", *options, "HEAD", "--"),
        _git(root, "ls-files", "-z", "--others", "--exclude-standard"),
    )
    return {Path(name) for output in outputs for name in output.split("\0") if name}


def _scopable(path: Path) -> bool:
    return path.suffix == ".py" and (
        (path.parent == TESTS and path.name.startswith("test_"))
        or (
            path.is_relative_to(SOURCE)
            and not any(path.is_relative_to(data) for data in DATA_DIRS)
        )
    )


def _module(path: Path) -> str:
    parts = path.with_suffix("").parts
    if path.is_relative_to(SOURCE):
        parts = parts[1:]
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _references(tree: ast.AST, module: str, package: str) -> Iterator[str | Path]:
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple)):
            for flag, value in pairwise(node.elts):
                if (
                    isinstance(flag, ast.Constant)
                    and flag.value == "-m"
                    and isinstance(value, ast.Constant)
                    and value.value == "foreman"
                ):
                    yield "foreman.__main__"

        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported = node.module or ""
            if node.level:
                imported = resolve_name("." * node.level + imported, package)
            yield imported
            yield from (f"{imported}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            value = node.value
            if value.startswith(("docs/graph/blueprint/", "src/foreman/")):
                yield Path(value)
            if value in {"foreman", "tests"} or value.startswith(
                ("foreman.", "tests.")
            ):
                if module != "tests":
                    yield value
            elif module == package and value.isidentifier():
                # Package catalogs can build lazy import names from sibling module names.
                yield f"{package}.{value}"


def affected_suites(root: Path, suites: list[Path], changes: set[Path]) -> list[Path]:
    paths = sorted(
        path.relative_to(root)
        for directory in (SOURCE, TESTS)
        for path in (root / directory).rglob("*.py")
    )
    if all(path.parent == TESTS and path.stem.isascii() for path in changes):
        names = tuple(path.stem.encode() for path in changes)
        sources = ((root / path).read_bytes() for path in paths if path not in changes)
        # With no incoming references, the changed test files are the entire selection.
        if not any(name in source for source in sources for name in names):
            return [path for path in suites if TESTS / path in changes]

    modules = {_module(path): path for path in paths}
    modules.update(
        (path.stem, path)
        for path in paths
        if path.parent == TESTS and path.stem != "__init__"
    )
    dependents: dict[Path, set[Path]] = defaultdict(set)
    for path in paths:
        module = _module(path)
        package = module if path.name == "__init__.py" else module.rpartition(".")[0]
        with tokenize.open(root / path) as stream:
            tree = ast.parse(stream.read(), filename=str(path))
        for reference in _references(tree, module, package):
            if isinstance(reference, Path):
                dependents[reference].add(path)
                continue
            name = reference
            while name:
                if dependency := modules.get(name):
                    dependents[dependency].add(path)
                name = name.rpartition(".")[0]

    for suite in suites:
        dependents[TESTS / "__init__.py"].add(TESTS / suite)
    reachable = set(changes)
    pending = list(changes)
    while pending:
        unseen = dependents[pending.pop()] - reachable
        reachable.update(unseen)
        pending.extend(unseen)
    return [path for path in suites if TESTS / path in reachable]


def diff_suites(root: Path, suites: list[Path], base: str) -> list[Path]:
    try:
        revision = _git(
            root, "rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}"
        ).strip()
        changes = _changes(root, revision)
        outside = sorted(
            path
            for path in changes
            if not _scopable(path) or not (root / path).is_file()
        )
        if outside:
            print(
                f"Full suite fallback: {outside[0]} is outside supported Python changes"
            )
            return suites
        selected = affected_suites(root, suites, changes) if changes else []
    except (
        OSError,
        subprocess.CalledProcessError,
        SyntaxError,
        UnicodeError,
        ImportError,
    ) as error:
        print(f"Full suite fallback: {error}")
        return suites

    print(
        f"Diff-scoped: selected {len(selected)} of {len(suites)} suites (base {revision})"
    )
    return selected
