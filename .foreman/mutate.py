"""Try one Python mutation per sampled source line and restore the source after each."""

import ast
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory


def replacement(node: ast.AST, text: str) -> tuple[str, str] | None:
    if isinstance(node, ast.If) and node.test.end_lineno == node.lineno:
        if match := re.fullmatch(r"(el)?if (.+):", text):
            return "negate", f"{match[1] or ''}if not ({match[2]}):"
    if isinstance(node, ast.Return) and node.value is not None:
        if not isinstance(node.value, ast.Constant) or node.value.value is not None:
            return "return-none", "return None"
    if isinstance(node, (ast.Assign, ast.AugAssign, ast.Assert, ast.Raise)):
        return "pass", "pass"
    return None


def mutate(entry: str) -> None:
    path, _, number = entry.rpartition(":")
    file = Path(path)
    if (
        not path.startswith("src/")
        or file.suffix != ".py"
        or not number.isdecimal()
        or not file.resolve().is_relative_to(Path("src").resolve())
        or not file.is_file()
    ):
        return
    original = file.read_bytes()
    lines = original.decode("utf-8").splitlines(keepends=True)
    line = int(number)
    if not 1 <= line <= len(lines):
        return
    text = lines[line - 1].strip()
    for node in ast.walk(ast.parse(original)):
        if not isinstance(node, ast.stmt) or node.lineno != line:
            continue
        # An if header spans one line even when its body does not.
        if node.end_lineno != line and not isinstance(node, ast.If):
            continue
        change = replacement(node, text)
        if change is None:
            continue
        kind, statement = change
        mutant = "".join(
            [
                *lines[: line - 1],
                lines[line - 1].replace(text, statement, 1),
                *lines[line:],
            ]
        )
        try:
            compile(mutant, path, "exec")
        except SyntaxError:
            continue
        try:
            file.write_bytes(mutant.encode("utf-8"))
            with TemporaryDirectory() as scratch:
                # A restored source file and its mutant can have the same cache timestamp and size.
                result = subprocess.run(
                    [sys.executable, ".foreman/check.py", "--unit-only"],
                    env={**os.environ, "PYTHONPYCACHEPREFIX": scratch},
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
        finally:
            file.write_bytes(original)
        identity = f"{entry}:{kind}:{sha256(text.encode()).hexdigest()[:12]}"
        print(
            json.dumps(
                {
                    "line": entry,
                    "id": identity,
                    "result": "survived" if result.returncode == 0 else "killed",
                }
            ),
            flush=True,
        )
        return


def terminate(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, terminate)
    for sample in sys.stdin:
        mutate(sample.rstrip("\r\n"))
