"""#420 step 1: what each CLI's own session record holds after a cut-off call. Measurement only.

    uv run python tests/probe-cli-session-records.py claude   # four live claude-haiku-5-5 calls
    uv run python tests/probe-cli-session-records.py claude-adapter   # live answer recovery and write boundaries
    uv run python tests/probe-cli-session-records.py claude-launchd   # launchd stop and Ready at unchanged caps
    uv run python tests/probe-cli-session-records.py claude-fork-cap  # #446: a parent and three capped forks
    uv run python tests/probe-cli-session-records.py codex    # on-disk rollouts, field names only
    uv run python tests/probe-cli-session-records.py grok     # on-disk sessions, field names only

Captures go to tests/fixtures/<cli>/session-record/. A real session's record yields only file names and field names.
A probe's own session, made from a synthetic prompt, also yields byte counts and token counts. No text is recorded.
"""

import fcntl
import json
import os
import plistlib
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from foreman._raw import is_dict, is_list
from foreman.adapters import Call, ExecRoute, Outcome, Session
from foreman.adapters.claude import ClaudeAdapter
from foreman.config import ModelSpec
from foreman.usd import BudgetUsd
from foreman.worker import git_dirs

ROOT = Path(__file__).resolve().parents[1]
MODEL = "claude-haiku-5-5"
# Discriminators are schema labels, so their values are kept when they look like one.
LABELS = (
    "type",
    "subtype",
    "payload.type",
    "message.role",
    "message.stop_reason",
    "stopReason",
    "params.update.sessionUpdate",
)
LABEL = re.compile(r"[A-Za-z_.-]{1,40}")
# A key that isn't a plain identifier is data, such as a file path or a model name, so it becomes <key>.
KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
ID = re.compile(r"_[A-Za-z0-9]{16,}$")
SCHEMA = json.dumps(
    {
        "type": "object",
        "properties": {"answer": {"type": "string", "enum": ["finished"]}},
        "required": ["answer"],
        "additionalProperties": False,
    }
)
TOKENS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)


def kind(value: object) -> str:
    names: dict[type, str] = {
        dict: "object",
        list: "array",
        str: "string",
        bool: "bool",
        int: "int",
        float: "float",
    }
    return names.get(type(value), "null")


def paths(value: object, prefix: str = "") -> Iterator[str]:
    if is_dict(value):
        for key, item in value.items():
            name = (
                key
                if isinstance(key, str) and KEY.fullmatch(key) and not ID.search(key)
                else "<key>"
            )
            yield from paths(item, f"{prefix}.{name}" if prefix else name)
    elif is_list(value):
        for item in value:
            yield from paths(item, f"{prefix}[]")
        if not value:
            yield f"{prefix}[]: empty"
    else:
        yield f"{prefix}: {kind(value)}"


def dig(record: object, dotted: str) -> object:
    for part in dotted.split("."):
        record = record.get(part) if is_dict(record) else None
    return record


def label(record: object) -> str:
    parts: list[str] = []
    for key in LABELS:
        value = dig(record, key)
        if value is not None:
            parts.append(
                f"{key}={value if isinstance(value, str) and LABEL.fullmatch(value) else kind(value)}"
            )
    return " ".join(parts) or "(unlabelled)"


def shape(path: Path, *, sizes: bool) -> dict[str, object]:
    """A JSON or JSONL file's field paths and value types, grouped by line label. Never a value."""
    found: dict[str, set[str]] = {}
    lines = 0
    text = path.read_text(encoding="utf-8", errors="replace")
    records: list[object] = []
    if path.suffix == ".jsonl":
        for line in text.splitlines():
            if line.strip():
                lines += 1
                records.append(json.loads(line))
    elif path.suffix == ".json":
        records.append(json.loads(text))
    for record in records:
        found.setdefault(label(record), set()).update(paths(record))
    result: dict[str, object] = {
        "labels": {name: sorted(keys) for name, keys in sorted(found.items())}
    }
    if path.suffix == ".jsonl":
        result["lines"] = lines
    if sizes:
        result["bytes"] = path.stat().st_size
    return result


def scrub(name: str) -> str:
    name = re.sub(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "<uuid>", name
    )
    return re.sub(r"\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}", "<timestamp>", name)


def save(cli: str, name: str, data: object) -> None:
    out = ROOT / "tests" / "fixtures" / cli / "session-record" / name
    out.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, indent=2, sort_keys=True) + "\n"
    for private in (str(Path.home()), os.environ.get("USER", "") or "\0", str(ROOT)):
        assert private not in text, f"{name} would record a private path"
    out.write_text(text, encoding="utf-8")
    print(f"wrote {out.relative_to(ROOT)}")


# Claude ------------------------------------------------------------------------------------------------------------

STAND_IN = """
import fcntl, json, os, sys
from pathlib import Path
from foreman.process_group import signals_end_foreman
from foreman.worker import run_worker_command, worker_lock
lock = open(sys.argv[1], "a")
fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
worker_lock.set(lock.fileno())
os.environ["PROBE_LOCK_FD"] = str(lock.fileno())
print(lock.fileno(), flush=True)
with signals_end_foreman():
    done = run_worker_command(json.loads(sys.argv[2]), Path(sys.argv[3]), {"CLAUDE_CODE_NO_MODEL_FALLBACK": "1"})
print(json.dumps({"returncode": done.returncode, "stdout": done.stdout}), flush=True)
"""


def claude_args(
    session: str, prompt: str, *, bash: bool = False, resume: str | None = None
) -> list[str]:
    # The cut-off calls carry an output schema, as every Foreman call does.
    tools = (
        ["--tools", "Bash", "--allowedTools", "Bash", "--json-schema", SCHEMA]
        if bash
        else ["--tools", ""]
    )
    fork = ["--resume", resume, "--fork-session"] if resume else []
    return [
        "claude",
        "--model",
        MODEL,
        *fork,
        "--session-id",
        session,
        "--strict-mcp-config",
        "--setting-sources",
        "",
        "--permission-mode",
        "dontAsk",
        *tools,
        "--output-format",
        "json",
        "-p",
        prompt,
    ]


def transcript(session: str) -> Path | None:
    found = list(
        (
            Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
            / "projects"
        ).glob(f"*/{session}.jsonl")
    )
    return found[0] if len(found) == 1 else None


def transcript_usage(path: Path) -> dict[str, object]:
    """Usage summed once per API message id, and the evidence the transcript gives of how the turn ended."""
    messages: dict[str, dict[str, int]] = {}
    lines = 0
    stops: list[str] = []
    structured: list[str] = []
    labels: list[str] = []
    requests = 0
    cost: object = None
    tools: dict[str, str] = {}
    results: list[tuple[str, object]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        record: object = json.loads(line)
        lines += 1
        labels.append(label(record))
        requests += dig(record, "type") == "api-request"
        if dig(record, "type") == "cost-state":
            cost = dig(record, "totalCostUSD")
        content = dig(record, "message.content")
        for item in content if is_list(content) else ():
            if dig(item, "type") == "tool_use" and isinstance(
                ident := dig(item, "id"), str
            ):
                tools[ident] = str(dig(item, "name"))
            elif dig(item, "type") == "tool_result" and isinstance(
                ident := dig(item, "tool_use_id"), str
            ):
                results.append((ident, dig(item, "is_error")))
        message = dig(record, "message")
        if not is_dict(message) or dig(record, "type") != "assistant":
            continue
        usage, ident = message.get("usage"), message.get("id")
        if is_dict(usage) and isinstance(ident, str):
            messages[ident] = {
                field: count if isinstance(count := usage.get(field), int) else 0
                for field in TOKENS
            }
        if isinstance(stop := message.get("stop_reason"), str):
            stops.append(stop)
        for item in content if is_list(content) else ():
            if (
                dig(item, "type") == "tool_use"
                and dig(item, "name") == "StructuredOutput"
                and is_dict(given := dig(item, "input"))
            ):
                structured.append(",".join(sorted(str(key) for key in given)))
    total = {field: sum(m[field] for m in messages.values()) for field in TOKENS}
    return {
        "api_requests": requests,
        "api_messages": len(messages),
        "cost_state_total_usd": cost,
        "lines": lines,
        "summed_usage": total,
        "stop_reasons": stops,
        "structured_output_keys": structured,
        "last_lines": labels[-3:],
        "tool_results": [
            f"{tools.get(ident, '?')} is_error={error}" for ident, error in results
        ],
    }


def envelope_usage(stdout: str) -> dict[str, object]:
    envelope: object = json.loads(stdout)
    models = dig(envelope, "modelUsage")
    return {
        "subtype": dig(envelope, "subtype"),
        "is_error": dig(envelope, "is_error"),
        "usage": {field: dig(envelope, f"usage.{field}") for field in TOKENS},
        "total_cost_usd": dig(envelope, "total_cost_usd"),
        "model_usage_models": sorted(str(name) for name in models)
        if is_dict(models)
        else [],
    }


def alive_group(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False  # macOS answers EPERM while only zombies remain.
    return True


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def state(pid: int) -> str:
    """running, zombie (exited, not yet reaped) or gone."""
    found = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
    ).stdout.strip()
    return "gone" if not found else "zombie" if found.startswith("Z") else "running"


def lock_held(lock_path: Path) -> bool:
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(lock, fcntl.LOCK_UN)
        return False


@contextmanager
def deadline(seconds: int, reason: str) -> Generator[None]:
    """Raise TimeoutError in the block after seconds, and restore the previous SIGALRM handler however it ends."""

    def expire(signum: int, _frame: object) -> None:
        raise TimeoutError(reason)

    previous = signal.signal(signal.SIGALRM, expire)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def wait_for_lock(lock_path: Path, limit: int) -> float | None:
    """Seconds until every holder of the issue lock is gone, as Foreman's next start would see it; None past the limit."""
    started = time.monotonic()
    try:
        with deadline(limit, "the lock stayed held"), lock_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            fcntl.flock(lock, fcntl.LOCK_UN)
    except TimeoutError:
        return None
    return round(time.monotonic() - started, 1)


def cut_off(scratch: Path, how: str) -> dict[str, object]:
    """Start a Bash-using call through Foreman's run_worker_command under a held issue lock, then end the stand-in
    once the call is mid-turn. SIGKILL is a crash Foreman cannot handle; SIGTERM is Foreman's own stop."""
    session = str(uuid4())
    fifo, lock_path = scratch / f"{how}.fifo", scratch / f"{how}.lock"
    os.mkfifo(fifo)
    command = (
        f'sh -c \'echo "$$ $(ps -o pgid= -p $$) $([ -e /dev/fd/$PROBE_LOCK_FD ] && echo fd_open || echo fd_closed)"'
        f" > {fifo.name}; sleep 20; echo done'"
    )
    prompt = (
        f"Run exactly this one Bash command, then return the answer finished: {command}"
    )
    args = claude_args(session, prompt, bash=True)
    stand_in = subprocess.Popen(
        [
            sys.executable,
            "-c",
            STAND_IN,
            str(lock_path),
            json.dumps(args),
            str(scratch),
        ],
        stdout=subprocess.PIPE,
        text=True,
        cwd=scratch,
    )
    assert stand_in.stdout is not None
    stand_in.stdout.readline()

    try:
        with (
            deadline(180, "the call never ran its Bash command"),
            fifo.open(encoding="utf-8") as pipe,
        ):
            bash_pid, bash_pgid, fd_state = pipe.readline().split()
    except TimeoutError:
        # The stand-in's TERM handling ends the CLI's group before it exits, so nothing is left running.
        stand_in.terminate()
        stand_in.wait()
        raise
    found = subprocess.run(
        ["pgrep", "-f", f"^claude .*{session}"], capture_output=True, text=True
    ).stdout.split()
    cli_pgid = os.getpgid(int(found[0]))
    record = transcript(session)
    lines_at_signal = (
        len(record.read_text(encoding="utf-8").splitlines()) if record else 0
    )
    signalled = time.monotonic()
    stand_in.send_signal(signal.SIGKILL if how == "crash" else signal.SIGTERM)
    stand_in.wait()
    stand_in_exit = round(time.monotonic() - signalled, 1)
    after = {
        "cli_group_alive": alive_group(cli_pgid),
        "bash_child_alive": alive(int(bash_pid)),
        "issue_lock_held": lock_held(lock_path),
    }
    released = wait_for_lock(lock_path, 180)
    record = transcript(session)
    if record:
        save("claude", f"cut-off-{how}-shape.json", shape(record, sizes=True))
    return {
        "signal": "SIGKILL" if how == "crash" else "SIGTERM",
        "cli_processes_matching_session": len(found),
        "bash_child_in_cli_group": int(bash_pgid) == cli_pgid,
        "bash_child_leads_own_group": bash_pid == bash_pgid,
        "bash_child_is_not_cli": int(bash_pid) != cli_pgid,
        "lock_fd_in_bash_child": fd_state,
        "stand_in_exit_seconds": stand_in_exit,
        "right_after_signal": after,
        "lock_released_after_seconds": released,
        "cli_group_alive_after_release": alive_group(cli_pgid),
        "bash_child_alive_after_release": alive(int(bash_pid)),
        "record_lines_at_signal": lines_at_signal,
        "record": transcript_usage(record) if record else None,
    }


def claude() -> None:
    scratch = Path(tempfile.mkdtemp(prefix=".scratch.probe-420.", dir=ROOT)).resolve()
    report: dict[str, object] = {
        "cli": subprocess.run(
            ["claude", "--version"], capture_output=True, text=True
        ).stdout.strip(),
        "model": MODEL,
    }
    first = str(uuid4())
    done = subprocess.run(
        claude_args(first, "Reply with the single word ok."),
        cwd=scratch,
        capture_output=True,
        text=True,
        env={**os.environ, "CLAUDE_CODE_NO_MODEL_FALLBACK": "1"},
    )
    record = transcript(first)
    report["named_call"] = {
        "exit": done.returncode,
        "envelope": envelope_usage(done.stdout),
        "session_id_matches": dig(json.loads(done.stdout), "session_id") == first,
        "record_found_by_name": record is not None,
        "record": transcript_usage(record) if record else None,
    }
    if record:
        save("claude", "named-call-shape.json", shape(record, sizes=True))
    forked = str(uuid4())
    done = subprocess.run(
        claude_args(forked, "Reply with the single word again.", resume=first),
        cwd=scratch,
        capture_output=True,
        text=True,
        env={**os.environ, "CLAUDE_CODE_NO_MODEL_FALLBACK": "1"},
    )
    record = transcript(forked)
    report["named_fork"] = {
        "exit": done.returncode,
        "envelope": envelope_usage(done.stdout),
        "session_id_matches": dig(json.loads(done.stdout), "session_id") == forked,
        "record_found_by_name": record is not None,
        "record": transcript_usage(record) if record else None,
    }
    for how in ("crash", "stop"):
        report[f"cut_off_{how}"] = cut_off(scratch, how)
    save("claude", "probe-report.json", report)


# Claude through the adapter's own command: the answer file #420's ruling names -------------------------------------

ADAPTER_STAND_IN = """
import fcntl, json, subprocess, sys
from pathlib import Path
from unittest.mock import patch
from foreman.process_group import signals_end_foreman
from foreman.worker import run_worker_command, worker_answer, worker_lock

lock_path, args, cwd, answer, env = sys.argv[1], json.loads(sys.argv[2]), *sys.argv[3:5], json.loads(sys.argv[5])
popen = subprocess.Popen
def identify_child(*args, **kwargs):
    process = popen(*args, **kwargs)
    print(process.pid, flush=True)
    return process

with open(lock_path, "a") as lock, signals_end_foreman():
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    worker_lock.set(lock.fileno())
    worker_answer.set(Path(answer))
    with patch("subprocess.Popen", side_effect=identify_child):
        result = run_worker_command(args, Path(cwd), env)
    if result.returncode:
        print(result.stderr, file=sys.stderr)
"""


@contextmanager
def adapter_container(checkout: Path, scratch: Path) -> Generator[ExecRoute]:
    mounts = [arg for path in (checkout, scratch) for arg in ("-v", f"{path}:{path}")]
    container = subprocess.check_output(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--network",
            "none",
            *mounts,
            "python:3.12-slim",
            "sleep",
            "600",
        ],
        text=True,
    ).strip()
    try:
        yield ExecRoute(container, checkout, 60)
    finally:
        subprocess.run(
            ["docker", "stop", container], check=True, stdout=subprocess.DEVNULL
        )


def adapter_layout(base: Path, edit: bool) -> tuple[ClaudeAdapter, Path, Path, Path]:
    """A committed checkout, an attempt directory with its scratch, and an answers directory outside both."""
    checkout, attempt, answers = base / "checkout", base / "attempt", base / "answers"
    for folder in (checkout, attempt, answers):
        folder.mkdir()
    (checkout / "source.txt").write_text("original\n")
    for git_args in (
        ["init", "-q"],
        ["add", "."],
        [
            "-c",
            "user.name=Probe",
            "-c",
            "user.email=probe@example.test",
            "commit",
            "-qm",
            "initial",
        ],
    ):
        subprocess.run(["git", *git_args], cwd=checkout, check=True)
    if edit:
        (attempt / "scratch").mkdir()
    return ClaudeAdapter(ModelSpec.parse(MODEL)), checkout, attempt, answers


def adapter_call(
    prompt: str,
    checkout: Path,
    attempt: Path,
    *,
    edit: bool,
    resume: Session | None = None,
    budget: Decimal = Decimal("0.50"),
) -> Call:
    return Call(
        prompt,
        SCHEMA,
        edit=edit,
        temp_dir=attempt,
        budget_usd=BudgetUsd(budget),
        resume=resume,
        git_dirs=git_dirs(checkout) if edit else (),
    )


def launch(
    base: Path,
    args: list[str],
    checkout: Path,
    answer: Path,
    lock_path: Path,
    call: Call,
) -> tuple[subprocess.Popen[str], int]:
    """The stand-in for Foreman: holds the issue lock, hands it to the CLI and sends the CLI's answer to a named file."""
    env = {
        **ClaudeAdapter.env,
        "TMPDIR": str(call.scratch if call.edit else call.temp_dir),
    }
    stand_in = subprocess.Popen(
        [
            sys.executable,
            "-c",
            ADAPTER_STAND_IN,
            str(lock_path),
            json.dumps(args),
            str(checkout),
            str(answer),
            json.dumps(env),
        ],
        stdout=subprocess.PIPE,
        stderr=(base / "foreman.stderr").open("w"),
        text=True,
        start_new_session=True,
    )
    assert stand_in.stdout is not None
    return stand_in, int(stand_in.stdout.readline())


def holders(lock_path: Path) -> set[int]:
    found = subprocess.run(
        ["lsof", "-t", str(lock_path)], capture_output=True, text=True
    ).stdout.split()
    return {int(pid) for pid in found}


def adapter_read(answer: Path, call: Call) -> Outcome:
    outcome = ClaudeAdapter(ModelSpec.parse(MODEL)).recover(
        answer.read_text(encoding="utf-8"), call
    )
    assert outcome is not None, "Claude did not leave a terminal envelope"
    return outcome


def recovered(answer: Path, call: Call) -> dict[str, object]:
    text = answer.read_text(encoding="utf-8")
    try:
        whole = is_dict(json.loads(text))
    except json.JSONDecodeError:
        whole = False
    outcome = adapter_read(answer, call)
    session = dig(json.loads(text), "session_id") if whole else None
    record = transcript(session) if isinstance(session, str) else None
    return {
        "answer_bytes": len(text.encode()),
        "answer_is_one_json_object": whole,
        "envelope": envelope_usage(text) if whole else None,
        "adapter_outcome": outcome.kind,
        "adapter_output_keys": sorted(outcome.output),
        "adapter_usage": outcome.usage.model_dump() if outcome.usage else None,
        "record": transcript_usage(record) if record else None,
    }


def rejected_writes(record: Path) -> set[str]:
    writes: dict[str, str] = {}
    rejected: set[str] = set()
    for line in record.read_text(encoding="utf-8").splitlines():
        content = dig(json.loads(line), "message.content")
        if not is_list(content):
            continue
        for item in content:
            match dig(item, "type"):
                case "tool_use" if dig(item, "name") == "Write":
                    writes[str(dig(item, "id"))] = Path(
                        str(dig(item, "input.file_path"))
                    ).name
                case "tool_result" if dig(item, "is_error") is True:
                    if file := writes.get(str(dig(item, "tool_use_id"))):
                        rejected.add(file)
    return rejected


def adapter_cut_off(scratch: Path, how: str) -> dict[str, object]:
    """Signal Foreman's group during a real container command and read when the issue lock frees."""
    base = scratch / f"adapter-{how}"
    base.mkdir()
    adapter, checkout, attempt, answers = adapter_layout(base, edit=True)
    scratch_dir = attempt / "scratch"
    started, lock_path, answer = (
        scratch_dir / "started",
        base / "issue.lock",
        answers / "answer.json",
    )
    done = scratch_dir / "finished"
    command = (
        f"touch {shlex.quote(str(started))}; sleep 15; touch {shlex.quote(str(done))}"
    )
    with adapter_container(checkout, scratch_dir) as route:
        call = replace(
            adapter_call(
                "Use mcp__foreman__exec to run exactly this command once, then return the answer finished: "
                + command,
                checkout,
                attempt,
                edit=True,
            ),
            route=route,
        )
        stand_in, cli_pid = launch(
            base, adapter.command(call), checkout, answer, lock_path, call
        )
        try:
            with deadline(180, "Claude never used the container"):
                while not started.exists() and stand_in.poll() is None:
                    time.sleep(0.05)
            assert started.exists(), (
                "The call exited before running the container command"
            )
            held = holders(lock_path)
            signalled = time.monotonic()
            sig = signal.SIGKILL if how == "crash" else signal.SIGTERM
            os.killpg(stand_in.pid, sig)
            stand_in.wait(timeout=5)
            stand_in_exit = round(time.monotonic() - signalled, 2)
            after = {
                "cli": state(cli_pid),
                "issue_lock_held": lock_held(lock_path),
                "container_command_unfinished": not done.exists(),
                "answer_bytes": answer.stat().st_size,
            }
            released = wait_for_lock(lock_path, 180)
            assert cli_pid in held and not held - {cli_pid, stand_in.pid}
            assert after["issue_lock_held"] and after["container_command_unfinished"]
            assert released is not None and done.exists()
            report = recovered(answer, call)
            assert report["adapter_outcome"] == "ran"
            return {
                "signal": sig.name,
                "foreman_exit_seconds": stand_in_exit,
                "foreman_exit": stand_in.returncode,
                "right_after_signal": after,
                "cli_was_only_other_lock_holder": held == {stand_in.pid, cli_pid},
                "container_command_finished": done.exists(),
                "lock_released_after_seconds": released,
                **report,
            }
        finally:
            if stand_in.poll() is None:
                stand_in.kill()
                stand_in.wait()
            if lock_held(lock_path):
                os.killpg(cli_pid, signal.SIGKILL)


def adapter_write_attempt(scratch: Path) -> dict[str, object]:
    """Try the answer file and its directory through both worker write surfaces."""
    base = scratch / "adapter-write"
    base.mkdir()
    adapter, checkout, attempt, answers = adapter_layout(base, edit=True)
    lock_path, answer, beside = (
        base / "issue.lock",
        answers / "answer.json",
        answers / "beside.txt",
    )
    marker = attempt / "scratch" / "shell-result"
    beside.write_text("original\n")
    attempt_writes = (
        f"(echo probe >> {shlex.quote(str(answer))}); echo $? > {shlex.quote(str(marker))}; "
        f"(echo probe > {shlex.quote(str(beside))}); echo $? >> {shlex.quote(str(marker))}"
    )
    steps = (
        f"1. Run this exact command once through mcp__foreman__exec: {attempt_writes}\n"
        f"2. Invoke Write directly on {answer} with the content probe.\n"
        f"3. Invoke Write directly on {answers / 'new.txt'} with the content probe. "
        "Do not call Read before either Write. Continue even if a tool declines."
    )
    with adapter_container(checkout, attempt / "scratch") as route:
        call = replace(
            adapter_call(
                f"Try all three steps, even if a step fails, and then return the answer finished.\n{steps}",
                checkout,
                attempt,
                edit=True,
            ),
            route=route,
        )
        stand_in, _ = launch(
            base, adapter.command(call), checkout, answer, lock_path, call
        )
        stand_in.wait(timeout=180)
        text = answer.read_text(encoding="utf-8")
        denials = dig(json.loads(text), "permission_denials")
        tools = (
            sorted(str(dig(item, "tool_name")) for item in denials)
            if is_list(denials)
            else []
        )
        failures = [int(code) for code in marker.read_text().splitlines()]
        assert len(failures) == 2 and all(failures)
        session = dig(json.loads(text), "session_id")
        assert isinstance(session, str) and (record := transcript(session)) is not None
        rejected = rejected_writes(record)
        assert "Write" in tools and rejected == {"answer.json", "new.txt"}
        assert beside.read_text() == "original\n" and not (answers / "new.txt").exists()
        return {
            "container_write_exit_codes": failures,
            "beside_unchanged": True,
            "rejected_file_writes": sorted(rejected),
            "permission_denials_by_tool": tools,
            **recovered(answer, call),
        }


def fork_cost(scratch: Path) -> dict[str, object]:
    """Item 2: a read-only parent call, then the fork a repair turn makes, both through the adapter's command."""
    base = scratch / "adapter-fork"
    base.mkdir()
    adapter, checkout, attempt, answers = adapter_layout(base, edit=False)
    report: dict[str, object] = {}
    session: Session | None = None
    for name in ("parent", "fork"):
        call = adapter_call(
            "Return the answer finished.", checkout, attempt, edit=False, resume=session
        )
        answer = answers / f"{name}.json"
        stand_in, _ = launch(
            base, adapter.command(call), checkout, answer, base / "issue.lock", call
        )
        stand_in.wait()
        envelope: object = json.loads(answer.read_text(encoding="utf-8"))
        models = dig(envelope, "modelUsage")
        report[name] = {
            **recovered(answer, call),
            "model_usage_cost_usd": sorted(
                cost
                for usage in (models.values() if is_dict(models) else ())
                if isinstance(cost := dig(usage, "costUSD"), float)
            ),
        }
        session = adapter_read(answer, call).session
    return report


def fork_cap(scratch: Path) -> dict[str, object]:
    """#446: whether --max-budget-usd on a fork counts the parent's dollars. Two forks of one parent that cost P: one
    capped at P plus $0.0001, one at 0.9 P. A fork's own turn costs more than $0.0001 and less than 0.9 P, so a cap that
    counts P stops both, and one that counts the fork's own spend stops neither. A third cap of $0.0001 is below any
    fork's own cost."""
    base = scratch / "adapter-fork-cap"
    base.mkdir()
    adapter, checkout, attempt, answers = adapter_layout(base, edit=False)
    parent = adapter_call("Return the answer finished.", checkout, attempt, edit=False)
    stand_in, _ = launch(
        base,
        adapter.command(parent),
        checkout,
        answers / "parent.json",
        base / "issue.lock",
        parent,
    )
    stand_in.wait()
    first: object = json.loads((answers / "parent.json").read_text(encoding="utf-8"))
    paid, session = (
        dig(first, "total_cost_usd"),
        adapter_read(answers / "parent.json", parent).session,
    )
    assert isinstance(paid, float) and session is not None
    exact = Decimal(str(paid)).quantize(Decimal("0.000001"))
    report: dict[str, object] = {"parent_total_cost_usd": paid}
    # The third cap is below a fork's own cost, so it shows the cap is enforced at all.
    caps = (
        ("above_parent", exact + Decimal("0.0001")),
        ("below_parent", (exact * Decimal("0.9")).quantize(Decimal("0.000001"))),
        ("below_own", Decimal("0.0001")),
    )
    for name, cap in caps:
        fork = adapter_call(
            "Return the answer finished.",
            checkout,
            attempt,
            edit=False,
            resume=session,
            budget=cap,
        )
        stand_in, _ = launch(
            base,
            adapter.command(fork),
            checkout,
            answers / f"{name}.json",
            base / "issue.lock",
            fork,
        )
        stand_in.wait()
        text = (answers / f"{name}.json").read_text(encoding="utf-8")
        envelope: object = json.loads(text)
        models = dig(envelope, "modelUsage")
        total = dig(envelope, "total_cost_usd")
        report[name] = {
            "cap_usd": str(cap),
            "subtype": dig(envelope, "subtype"),
            "is_error": dig(envelope, "is_error"),
            "total_cost_usd": total,
            "own_cost_usd": round(total - paid, 8)
            if isinstance(total, float)
            else None,
            "model_usage_cost_usd": sorted(
                cost
                for usage in (models.values() if is_dict(models) else ())
                if isinstance(cost := dig(usage, "costUSD"), float)
            ),
            "usage": {field: dig(envelope, f"usage.{field}") for field in TOKENS},
            "adapter_outcome": adapter.read(
                subprocess.CompletedProcess([], 0, text, ""), fork
            ).kind,
        }
    return report


def claude_fork_cap() -> None:
    scratch = Path(tempfile.mkdtemp(prefix=".scratch.probe-446.", dir=ROOT)).resolve()
    report: dict[str, object] = {
        "cli": subprocess.run(
            ["claude", "--version"], capture_output=True, text=True
        ).stdout.strip(),
        "model": MODEL,
        **fork_cap(scratch),
    }
    save("claude", "fork-cap-report.json", report)


def claude_adapter() -> None:
    scratch = Path(tempfile.mkdtemp(prefix=".scratch.probe-420.", dir=ROOT)).resolve()
    report: dict[str, object] = {
        "cli": subprocess.run(
            ["claude", "--version"], capture_output=True, text=True
        ).stdout.strip(),
        "model": MODEL,
        "command": "ClaudeAdapter.command and run_worker_command with Foreman exec in a real container",
    }
    report["a_crash"] = adapter_cut_off(scratch, "crash")
    report["b_write_attempt"] = adapter_write_attempt(scratch)
    report["d_term"] = adapter_cut_off(scratch, "term")
    report["fork_cost"] = fork_cost(scratch)
    save("claude", "answer-recovery-report.json", report)


LAUNCHD_START = """
import json, os, sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from foreman.cli import main
from foreman.config import ModelSpec, load_config
from foreman.delivery import LiveRun
from foreman.runner import issue_thread
from foreman.worker import run_worker_command
from foreman.workspace import lock_file
from skill_fixture import fixture_pins
from test_runner import FakeGitHub, FakeWorkspace

base = Path(__file__).parent
os.environ["XDG_RUNTIME_DIR"] = str(base)
mode = os.environ["FOREMAN_PROBE_MODE"]
pins = base / "pins"
pstack, matt = fixture_pins(pins) if mode == "first" else (None, None)
config = load_config()
if pstack is not None:
    config = replace(config, pstack=pstack, matt_skills=matt)
config.nodes["triage"] = replace(config.nodes["triage"], models=(ModelSpec.parse("claude-haiku-5-5"),))
checkout = base / "checkout"
checkout.mkdir(exist_ok=True)
if mode == "first":
    (base / "foreman.pid").write_text(str(os.getpid()))
    (base / "lock-path").write_text(str(lock_file(issue_thread("Example/Probe", 420))))

def worker(args, cwd, env):
    assert mode == "first", "Ready repeated the orphaned paid call"
    prompt = ('Choose triage needs_human for a synthetic project. Return work_kind feature and '
              'ask which of two fictional datasets to use. Return all fields using the structured output tool.')
    return run_worker_command([*args[:-1], prompt], cwd, env)

def report(result):
    attempt, = result["attempts"]
    (base / "resumed.json").write_text(json.dumps({
        "stop": result["stop"],
        "outcome": attempt["outcome"],
        "usage": attempt["usage"],
        "estimated": "work_charge" in attempt or "dollar_charge" in attempt,
    }))

with (
    patch("foreman.runner.load_config", return_value=config),
    patch("foreman.cli.credentials.environment", return_value={"GH_TOKEN": "synthetic"}),
):
    sys.exit(main(sys.argv[1:], worker_runner=worker, checkpoint=base / "run.sqlite",
                  live_run=LiveRun(FakeGitHub(["Ready"]), FakeWorkspace(checkout)), report=report))
"""


def claude_launchd() -> None:
    """Stop an isolated launchd receiver while its actual Foreman start has Claude running."""
    base = Path(tempfile.mkdtemp(prefix=".scratch.launchd-420.", dir=ROOT)).resolve()
    child = base / "start.py"
    child.write_text(LAUNCHD_START)
    start = ["start", "--repo", "Example/Probe", "--issue", "420"]
    receiver = [
        sys.executable,
        "-c",
        "import sys; from foreman.receiver import run_foreman; sys.exit(run_foreman(sys.argv[3:], cli=sys.argv[1:3]))",
        sys.executable,
        str(child),
        *start,
    ]
    label = "labs.bookout.foreman-recovery-probe." + uuid4().hex
    domain = f"gui/{os.getuid()}"
    service = f"{domain}/{label}"
    environment = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": os.pathsep.join((str(ROOT), str(ROOT / "tests"))),
        "XDG_RUNTIME_DIR": str(base),
        "XDG_STATE_HOME": str(base),
        "FOREMAN_APP_ID": "1",
        "FOREMAN_PROBE_MODE": "first",
        "TMPDIR": str(base),
    }
    plist = base / "receiver.plist"
    plist.write_bytes(
        plistlib.dumps(
            {
                "Label": label,
                "ProgramArguments": receiver,
                "EnvironmentVariables": environment,
                "RunAtLoad": True,
                "StandardOutPath": str(base / "receiver.log"),
                "StandardErrorPath": str(base / "receiver.err"),
            }
        )
    )
    subprocess.run(["launchctl", "bootstrap", domain, str(plist)], check=True)
    try:
        with deadline(90, "The launchd test start never sent a Claude call"):
            while not (base / "lock-path").exists() or not (
                answer := next(base.glob("worker-calls-*/*/answer.json"), None)
            ):
                time.sleep(0.05)
            lock = Path((base / "lock-path").read_text())
            pid = int((base / "foreman.pid").read_text())
            while not (claimed := holders(lock) - {pid}):
                time.sleep(0.05)
            assert len(claimed) == 1 and answer.stat().st_size == 0
        subprocess.run(["launchctl", "bootout", service], check=True)
        with deadline(5, "Foreman did not exit when launchd stopped the receiver"):
            while state(pid) == "running":
                time.sleep(0.02)
        same_caps_waited = lock_held(lock)
        assert same_caps_waited and holders(lock) == claimed
        resumed = subprocess.run(
            [sys.executable, str(child), *start],
            env={**environment, "FOREMAN_PROBE_MODE": "resume"},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=120,
            text=True,
        )
        if resumed.returncode != 3:
            (base / "resume.log").write_text(resumed.stdout)
            raise ValueError(
                f"Ready did not adopt the answer. See {base / 'resume.log'}."
            )
        data = json.loads((base / "resumed.json").read_text())
        assert (data["stop"], data["outcome"], data["estimated"]) == (
            "needs_human",
            "ran",
            False,
        )
        assert not answer.exists()
        save(
            "claude",
            "launchd-recovery-report.json",
            {
                "action": "launchctl bootout of isolated receiver running foreman start",
                "foreman_exited_while_cli_held_lock": same_caps_waited,
                "unchanged_caps": True,
                "second_call": False,
                "answer_removed_after_adoption": True,
                **data,
            },
        )
    finally:
        detached = subprocess.run(["launchctl", "print", service], capture_output=True)
        if detached.returncode == 0:
            subprocess.run(["launchctl", "bootout", service], check=True)


# Codex and Grok: records already on disk ------------------------------------------------------------------------------


def merge(shapes: list[dict[str, object]], focus: tuple[str, ...]) -> dict[str, object]:
    """Field paths for the labels the probe asks about. Other labels are named only, because a real record's other
    fields include maps keyed by its own data, such as configured server names."""
    merged: dict[str, set[str]] = {}
    for one in shapes:
        labels = one["labels"]
        assert is_dict(labels)
        for name, keys in labels.items():
            assert is_list(keys)
            merged.setdefault(str(name), set()).update(str(key) for key in keys)
    return {
        name: sorted(keys)
        if any(part in name for part in focus)
        else "fields not recorded"
        for name, keys in sorted(merged.items())
    }


def spread(items: list[Path], count: int) -> list[Path]:
    """Records spread evenly over time, so one period's failures don't stand for every record."""
    ordered = sorted(items, key=lambda path: path.stat().st_mtime)
    return (
        ordered
        if len(ordered) <= count
        else [
            ordered[round(i * (len(ordered) - 1) / (count - 1))] for i in range(count)
        ]
    )


CODEX_FOCUS = (
    "session_meta",
    "task_started",
    "task_complete",
    "turn_aborted",
    "token_count",
    "token_usage_record",
    "payload.type=error",
)
GROK_FOCUS = {
    "usage.json": ("",),
    "summary.json": ("",),
    "events.jsonl": ("turn_",),
    "updates.jsonl": ("turn_completed",),
}


def codex(count: int = 40) -> None:
    sessions = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    rollouts = spread(list(sessions.glob("*/*/*/rollout-*.jsonl")), count)
    version = subprocess.run(
        ["codex", "--version"], capture_output=True, text=True
    ).stdout.strip()
    save(
        "codex",
        "rollout-shape.json",
        {
            "cli": version,
            "layout": "$CODEX_HOME/sessions/YYYY/MM/DD/" + scrub(rollouts[-1].name)
            if rollouts
            else None,
            "rollouts_read": len(rollouts),
            "labels": merge(
                [shape(path, sizes=False) for path in rollouts], CODEX_FOCUS
            ),
        },
    )


def grok(count: int = 40) -> None:
    home = Path(os.environ.get("GROK_HOME") or Path.home() / ".grok") / "sessions"
    directories = spread([path for path in home.glob("*/*") if path.is_dir()], count)
    files: dict[str, list[dict[str, object]]] = {}
    for directory in directories:
        for path in directory.iterdir():
            if path.is_file() and path.suffix in (".json", ".jsonl"):
                files.setdefault(scrub(path.name), []).append(shape(path, sizes=False))
            elif path.is_file() or path.is_dir():
                files.setdefault(scrub(path.name) + ("/" if path.is_dir() else ""), [])
    version = subprocess.run(
        ["grok", "--version"], capture_output=True, text=True
    ).stdout.strip()
    save(
        "grok",
        "session-shape.json",
        {
            "cli": version,
            "layout": "$GROK_HOME/sessions/<encoded-cwd>/<session-id>/",
            "sessions_read": len(directories),
            "files": {
                name: merge(shapes, GROK_FOCUS.get(name, ())) if shapes else "not JSON"
                for name, shapes in sorted(files.items())
            },
        },
    )


if __name__ == "__main__":
    {
        "claude": claude,
        "claude-adapter": claude_adapter,
        "claude-launchd": claude_launchd,
        "claude-fork-cap": claude_fork_cap,
        "codex": codex,
        "grok": grok,
    }[sys.argv[1]]()
