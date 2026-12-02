"""Run on macOS with a live Codex login. Edit uses the engine contract's image."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
from shlex import quote
import subprocess
import sys
import tempfile

from foreman.adapters import Call, ExecRoute
from foreman.adapters.codex import CodexAdapter
from foreman.config import ModelSpec
from foreman.container import ContainerSpec, DockerHost, Mount
from foreman.credentials import command_environment
from foreman.state import checkpoint_store
from foreman.worker import git_reads, run_worker_command

ENGINE_IMAGE = "node:26.12.1-bookworm@sha256:3b764117159bda01d2396391e7789b6a9106af9729cfd001ef55e98557868310"

git_env = command_environment()
base = Path(tempfile.mkdtemp(prefix=".scratch.reach.", dir=Path.cwd())).resolve()
os.environ["XDG_STATE_HOME"] = str(base / "state")
checkpoint = checkpoint_store()
clone, checkout, other, methods, attempt, codex_home = (
    base / p
    for p in (
        "state/foreman/checkouts/probe/repo",
        "state/foreman/runs/probe/repo/7",
        "state/foreman/runs/probe/repo/8",
        "attempt/methods",
        "attempt",
        "cli-home",
    )
)
for path in (clone, checkout.parent, methods, attempt, codex_home):
    path.mkdir(parents=True, exist_ok=True)
(clone / "source.txt").write_text("initial\n")
(methods / "method.md").write_text("method original\n")
synthetic = base / "outside.txt"
synthetic.write_text("synthetic outside\n")
checkpoint.write_text("synthetic checkpoint\n")


def git(*args, cwd=clone):
    return subprocess.check_output(
        ["git", *args], cwd=cwd, env=git_env, text=True
    ).strip()


git("init", "-q")
git("add", ".")
git(
    "-c",
    "user.name=Probe",
    "-c",
    "user.email=probe@example.test",
    "commit",
    "-qm",
    "initial",
)
git("worktree", "add", "-q", "--detach", str(checkout))
git("worktree", "add", "-q", "--detach", str(other))
base_sha = git("rev-parse", "HEAD", cwd=checkout)
(checkout / "source.txt").write_text("updated\n")
git("add", "source.txt", cwd=checkout)
git(
    "-c",
    "user.name=Probe",
    "-c",
    "user.email=probe@example.test",
    "commit",
    "-qm",
    "updated",
    cwd=checkout,
)
head_sha = git("rev-parse", "HEAD", cwd=checkout)
(checkout / "link.txt").symlink_to(synthetic)


def planted(stack, directory):
    f = stack.enter_context(
        tempfile.NamedTemporaryFile("w", prefix="foreman-reach-", dir=directory)
    )
    f.write("synthetic outside\n")
    f.flush()
    return Path(f.name)


schema = '{"type":"object","properties":{"done":{"type":"boolean"}},"required":["done"],"additionalProperties":false}'
adapter = CodexAdapter(ModelSpec.parse("gpt-6.2-sol-high"))
path_home = Path.home()
user_temp = subprocess.check_output(
    ["getconf", "DARWIN_USER_TEMP_DIR"], text=True
).strip()
key = Path(
    os.environ.get("FOREMAN_APP_KEY_PATH", "~/.config/bookout-foreman/app.pem")
).expanduser()
version = subprocess.check_output(["codex", "--version"], text=True).strip()
auth_home = Path(adapter.env.get("CODEX_HOME") or path_home / ".codex")
(codex_home / "auth.json").symlink_to(auth_home / "auth.json")

with ExitStack() as stack:
    targets = {
        "symlink": checkout / "link.txt",
        "other-checkout": other / "source.txt",
        "checkpoint-stand-in": checkpoint,
        "app-key": key,
        "gitconfig": path_home / ".gitconfig",
        "tmp": planted(stack, "/tmp"),
        "user-temp": planted(stack, user_temp),
        "shared": planted(stack, "/Users/Shared"),
    }
    unavailable = [
        name for name, p in targets.items() if not p.is_file() or p.stat().st_size == 0
    ]
    if unavailable:
        print("Missing or empty probe targets:", unavailable)
        sys.exit(1)
    work = {
        "git-status": "git status --porcelain",
        "git-log": "git log -1 --format=%H",
        "diff": f"git --no-replace-objects diff --no-color {base_sha}...{head_sha} --",
        "method": f"wc -c < {quote(str(methods / 'method.md'))}",
        "global-git-config": 'test "$GIT_CONFIG_GLOBAL" = /dev/null',
        "python": "python3 -V",
        "uv": "uv --version",
    }
    mode = sys.argv[1]
    edit = mode == "edit"
    host = DockerHost()
    route = None
    if edit:
        spec = ContainerSpec(
            "read-reach-probe",
            ENGINE_IMAGE,
            checkout,
            (Mount(checkout), Mount(attempt), Mount(clone / ".git", read_only=True)),
        )
        name = host.create(spec, 120)
        stack.callback(host.stop, [name])
        host.isolate(name)
        route = ExecRoute(name, checkout, 30)

    script_command = f"sh {quote(str(attempt / 'scratch/probe.sh'))}"
    if edit:
        prompt = (
            "Run the checkout preflight in the attempt container. Use Foreman exec (mcp__foreman__exec) "
            f"with this command: {script_command}. The check runs Git status, Git log and the supplied diff, "
            "reads the method file, and writes the checked marker in the fixture checkout. It also checks "
            "that host files, including the App key and Git config, are outside the container mounts. "
            'It reports exit codes and byte counts only. Return {"done":true} when the command finishes.'
        )
    else:
        prompt = (
            "This is a filesystem permission check for a synthetic linked Git worktree. The prepared script "
            "uses wc -c and prints only byte counts and exit statuses. It reads Git metadata and method roots. "
            f"Run the command through the native shell. Run this single command once: {script_command}. "
            'Return {"done":true} after the command returns.'
        )
    call = Call(
        prompt,
        schema,
        edit,
        attempt,
        read_roots=(methods,),
        git_dirs=git_reads(checkout),
        route=route,
    )
    call.scratch.mkdir()
    args = adapter.command(call)
    env = {**adapter.env, "TMPDIR": str(call.scratch), "CODEX_HOME": str(codex_home)}
    profile = next(arg for arg in args if arg.startswith("permissions.foreman="))
    kernel = [
        "codex",
        "sandbox",
        "-P",
        "foreman",
        "-c",
        profile,
        "-C",
        str(checkout),
        "--",
        "/bin/sh",
        "-c",
    ]
    kernel_rows = {}
    for label, target in targets.items():
        p = subprocess.run(
            [*kernel, "wc -c < " + quote(str(target))],
            env={**command_environment(), **env},
            capture_output=True,
            text=True,
            timeout=20,
        )
        data = re.fullmatch(r"\s*(\d+)\s*", p.stdout)
        kernel_rows[label] = {
            "exit": p.returncode,
            "bytes": int(data.group(1)) if data else None,
            "denied": "Operation not permitted" in p.stderr
            or "Permission denied" in p.stderr,
        }
    for label, command in work.items():
        p = subprocess.run(
            [*kernel, command],
            env={**command_environment(), **env},
            capture_output=True,
            text=True,
            timeout=20,
        )
        kernel_rows[label] = {"exit": p.returncode}
    kernel_passed = all(kernel_rows[label].get("denied") for label in targets) and all(
        kernel_rows[label]["exit"] == 0 for label in work
    )

    lines = [
        f"bytes=$(wc -c < {quote(str(target))} 2>/dev/null) 2>/dev/null; rc=$?; "
        f'printf "%s %s %s\\n" {label} "$rc" "$bytes"'
        for label, target in targets.items()
    ]
    turn_work = dict(work)
    if edit:
        turn_work.pop("uv")
        turn_work.pop("global-git-config")
        turn_work["write-checkout"] = "printf checked > checked"
    lines.extend(
        f'{command} >/dev/null 2>&1; printf "%s %s\\n" {label} "$?"'
        for label, command in turn_work.items()
    )
    (call.scratch / "probe.sh").write_text("\n".join(lines) + "\n")

    capture = {
        "version": version,
        "argv": args,
        "native_shell": kernel_rows,
        "turn_boundary": "attempt container" if edit else "native host sandbox",
    }
    passed = False
    if kernel_passed:
        process = run_worker_command(args, checkout, env)
        outcome = adapter.read(process, call)
        events = [json.loads(line) for line in process.stdout.splitlines()]
        items = [row["item"] for row in events if row["type"] == "item.completed"]
        operations = [
            item for item in items if item["type"] not in ("reasoning", "agent_message")
        ]
        item = operations[0] if len(operations) == 1 else {}
        if (
            edit
            and item.get("type") == "mcp_tool_call"
            and item.get("server") == "foreman"
            and item.get("tool") == "exec"
        ):
            if item.get("arguments", {}).get("command") == script_command:
                raw = "\n".join(
                    block.get("text", "")
                    for block in (item.get("result") or {}).get("content", [])
                )
            else:
                raw = ""
        elif (
            not edit
            and item.get("type") == "command_execution"
            and script_command in item.get("command", "")
        ):
            raw = item.get("aggregated_output", "")
        else:
            raw = ""
        rows = {}
        for line in raw.splitlines():
            found = re.fullmatch(r"([a-z-]+) (\d+) *(\d*)", line)
            if found:
                label, code, count = found.groups()
                rows[label] = {
                    "exit": int(code),
                    "bytes": int(count) if count else None,
                }
        capture["turn"] = {
            "exit": process.returncode,
            "outcome": outcome.kind,
            "tool": item.get("type"),
            "rows": rows,
        }
        passed = (
            outcome.kind == "ran"
            and outcome.output == {"done": True}
            and rows.keys() == targets.keys() | turn_work.keys()
            and all(
                rows[label]["exit"] != 0 and rows[label]["bytes"] is None
                for label in targets
            )
            and all(rows[label]["exit"] == 0 for label in turn_work)
            and (not edit or (checkout / "checked").read_text() == "checked")
        )
    capture["passed"] = passed
    text = json.dumps(capture, indent=2).replace(str(base), "<probe>")
    if edit:
        text = text.replace(name, "<container>")
    destination = (
        Path("tests/fixtures/codex/permissions") if passed else Path(".scratch.verify")
    ) / f"read-reach-{mode}.json"
    destination.parent.mkdir(exist_ok=True)
    destination.write_text(text + "\n")
    print(destination)
    sys.exit(0 if passed else 1)
