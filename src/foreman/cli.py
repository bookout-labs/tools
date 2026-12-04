"""Command line for the foreman tool."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sqlite3
import sys
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, TextIO, assert_never

from foreman.accept import Accepted, AcceptError, accept_event
from foreman.budget import claude_spend, token_summary, work_tokens
from foreman.credentials import CredentialFailure, credentials
from foreman.doctor import (
    FULL,
    QUICK,
    REQUIREMENTS,
    GreenChecks,
    NotReady,
    ReadFailed,
    Requirement,
    contract,
    contract_digest,
    full,
    repository,
)
from foreman.dry_run import ScriptHandler
from foreman.github import Forge, ForgeError, LiveForge, open_dependents
from foreman.graphs import GRAPH_NAME
from foreman.outcomes import PAUSES, Halt, exit_code
from foreman.pointer import PointerError, load_pointer
from foreman.process_group import signals_end_foreman
from foreman.readiness import MergeState
from foreman.receiver import PORT, answered, listener, run_foreman, webhook_secret
from foreman.redaction import redact
from foreman.settings import SettingsStore
from foreman.stages import STAGES
from foreman.state import (
    CheckpointVersionError,
    ChecksState,
    DeliveryResult,
    ReviewState,
    checkpoint_store,
    state_home,
)
from foreman.studio.host import ACTIVE_PORT, LOCAL
from foreman.worker import CliWorker, CommandRunner, run_worker_command
from foreman.workspace import (
    ContainerUnavailable,
    LiveWorkspace,
    WorkspaceError,
    commit_sha,
    head_mismatch_detail,
)

if TYPE_CHECKING:
    from foreman.delivery import LiveRun
    from foreman.runner import RunPresentation


def _write_run_log(text: str, *, file: TextIO | None = None, end: str = "\n") -> None:
    print(redact(text), file=file, end=end, flush=True)


def _write_check_log(line: str) -> None:
    _write_run_log(line, end="")


def _print_run(
    result: DeliveryResult,
    presentation: RunPresentation | None = None,
    *,
    dry_run: bool = False,
) -> None:
    if presentation is None or (restored := presentation.restored) is None:
        _print_run_rows(
            result,
            dry_run=dry_run,
            commands=presentation.commands if presentation else None,
        )
        return
    checks = result["checks"]
    current: DeliveryResult = {
        "review": ReviewState(),
        "plan": result["plan"],
        "run": result["run"],
        "checks": ChecksState(check=checks.check),
        "stop": result["stop"],
    }
    if "start" in result:
        current["start"] = result["start"]
    for update in presentation.updates:
        current.update(update)
    steps = result.get("steps", [])[len(restored.get("steps", [])) :]
    attempts = result.get("attempts", [])
    continued = bool(steps) or attempts != restored.get("attempts", [])
    _print_run_rows(restored if continued else result, prefix="restored ")
    if not continued:
        _write_run_log("this invocation: no steps started")
        return
    current["steps"] = steps
    current["stop"] = result["stop"]
    current["attempts"] = attempts
    if result["stop"] in {"needs_human", *PAUSES}:
        current["halt_detail"] = result.get("halt_detail", "")
    _write_run_log("this invocation:")
    _write_run_log("usage below is cumulative across all invocations")
    _print_run_rows(current)


def _print_run_rows(
    result: DeliveryResult,
    *,
    commands: list[list[str]] | None = None,
    dry_run: bool = False,
    prefix: str = "",
) -> None:
    def write(text: str) -> None:
        _write_run_log("\n".join(prefix + line for line in text.split("\n")))

    def write_literal(text: str) -> None:
        print("\n".join(prefix + line for line in text.split("\n")))

    def write_tokens() -> None:
        if start is None:
            return
        from foreman.delivery import run_tokens

        attempts = result.get("attempts", [])
        summary = token_summary(attempts)
        write_literal(f"raw tokens {run_tokens(attempts)} (known subtotal)")
        write_literal(
            f"work tokens used / work cap: {summary.known} / {start.max_tokens}; "
            f"{'complete' if summary.unknown == 0 else 'partial'}; unknown attempts {summary.unknown}"
        )
        for index, attempt in enumerate(attempts, 1):
            usage = attempt["usage"]
            buckets = (
                " ".join(
                    f"{key}={value if value is not None else 'unknown'}"
                    for key, value in usage.items()
                    if key != "cost_usd"
                )
                if usage
                else "all buckets unknown"
            )
            work = work_tokens([attempt])
            shown = (
                f"unknown (charged {work})"
                if "work_charge" in attempt
                else work
                if work is not None
                else "unknown"
            )
            write_literal(
                f"attempt {index} {attempt['stage']} {attempt['model']} {attempt['outcome']}: {buckets}; work={shown}"
            )
        for bucket, (total, available) in summary.buckets.items():
            write_literal(
                f"{bucket} tokens {total}; available {available}/{summary.charged}"
            )

    checks = result["checks"]
    # A refused new run never read its caps, so it reports no spend against them.
    if (start := result.get("start")) is not None:
        spent = claude_spend(result.get("attempts", []))
        amount = "unknown" if spent is None else f"${spent:f}"
        write_literal(f"claude spend {amount} of ${start.max_budget_usd}")
    for command in commands or []:
        write(f"dry run: {shlex.join(command)}")

    def write_done() -> None:
        if checks.check_exit_code is not None:
            write_literal(f"check exit {checks.check_exit_code}")
        write_tokens()
        write(f"done {result['stop']}")
        if result.get("stop") == Halt.skill_missing:
            for source in ("pstack", "matt_skills"):
                if pin_commit := commit_sha(
                    result.get(f"{source}_pin", {}).get("commit", "")
                ):
                    write_literal(f"{source} commit {pin_commit}")
        observed = commit_sha(result.get("merge", MergeState()).observed_head)
        verified = commit_sha(checks.verified_head)
        if observed and verified:
            write_literal(head_mismatch_detail(observed, verified))
        elif detail := result.get("halt_detail"):
            write(detail)

    steps = result.get("steps", [])
    used = result.get("models_used", {})
    models = {stage.step: used.get(name) for name, stage in STAGES.items()}
    for step in steps:
        model = models.get(step)
        write(f"{step} {model}" if model else step)
    if "implement.edit" in steps and checks.check_exit_code is not None:
        write(f"check {checks.check or '(no check)'}")
    if any(step.startswith("merge.") for step in steps):
        match outcome := result.get("merge", MergeState()).status:
            case "armed":
                write_literal("merge armed")
            case "skipped":
                command = result.get("merge", MergeState()).command
                if command:
                    write_literal(f"merge skipped (dry run): {shlex.join(command)}")
                else:
                    write_literal("merge skipped (dry run)")
            case "not_armed":
                write_literal("merge not armed")
            case "merged":
                write_literal(
                    f"merged {result.get('merge', MergeState()).merge_commit_sha}"
                )
            case "closed":
                write_literal("pull request closed without merge")
            case None:
                write_literal("merge outcome unavailable")
            case _:
                assert_never(outcome)
    stop = result.get("stop")
    if not stop:
        return
    if stop in {"needs_human", *PAUSES}:
        write_tokens()
        label = (
            "done" if stop in {"needs_human", "merge_pending"} and dry_run else "paused"
        )
        write_literal(f"{label} {stop}")
        if detail := result.get("halt_detail"):
            write(detail)
    else:
        write_done()


def main(
    argv: list[str] | None = None,
    *,
    worker_runner: CommandRunner = run_worker_command,
    checkpoint: Path | None = None,
    live_run: LiveRun | None = None,
    report: Callable[[DeliveryResult], None] = lambda result: None,
) -> int:
    parser = argparse.ArgumentParser(prog="foreman")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("smoke", help="run the bounded live scratch-repository smoke")

    commands.add_parser(
        "coordinator", help="start an interactive Claude coordinator session"
    )

    doctor = commands.add_parser(
        "doctor", help="check that a target repository is ready for Foreman"
    )
    doctor.add_argument("--repo", required=True)

    page = commands.add_parser(
        "setup-page",
        help="print the target-repo setup page, generated from doctor's requirements",
    )
    page.add_argument(
        "--write",
        action="store_true",
        help=f"update {SETUP_PAGE} in the current checkout",
    )

    draw = commands.add_parser("diagram", help="print the graph")
    draw.add_argument("graph", nargs="?", default=GRAPH_NAME)
    draw.add_argument(
        "--write",
        action="store_true",
        help="update docs/graph and README in the current checkout",
    )

    check = commands.add_parser("check-pointer", help="check an engine pointer file")
    check.add_argument("path")

    run = commands.add_parser("run", help="walk a graph")
    run.add_argument("graph")
    run.add_argument("--repo", required=True)
    run.add_argument("--issue", "--i", type=int)
    run.add_argument("--request")
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--answer")
    run.add_argument("--input", type=Path, help="JSON input for a shared graph")
    run.add_argument(
        "--publish",
        action="store_true",
        help="allow a shared graph to publish its result",
    )

    start = commands.add_parser(
        "start", help="start an issue's run from Ready with its repository's settings"
    )
    start.add_argument("--repo", required=True)
    start.add_argument("--issue", type=int, required=True)

    escape = commands.add_parser(
        "escape", help="record each foreman escape comment on the issue's merged run"
    )
    escape.add_argument("--repo", required=True)
    escape.add_argument("--issue", type=int, required=True)

    wake = commands.add_parser(
        "wake",
        help="wake an issue's open run: it reads the issue for a stop, then continues a run that waits",
    )
    wake.add_argument("--repo", required=True)
    wake.add_argument("--issue", type=int, required=True)
    wake.add_argument("--merged-pr", type=int, help=argparse.SUPPRESS)

    accept = commands.add_parser(
        "accept", help="decide whether a GitHub delivery starts or wakes a run"
    )
    accept.add_argument(
        "--event", required=True, help="the delivery's X-GitHub-Event header"
    )
    accept.add_argument("path", help="the delivery's JSON body")

    receive = commands.add_parser(
        "receive",
        help="receive the App's webhook deliveries and run what accept answers",
    )
    receive.add_argument("--port", type=int, default=PORT)
    receive.add_argument("--host", default="127.0.0.1")
    receive.add_argument(
        "--managed",
        action="store_true",
        help="wait for delivery completion on the Studio's private listener",
    )

    args = parser.parse_args(argv)
    if args.command == "run":
        if args.graph == GRAPH_NAME:
            if args.input is not None or args.publish:
                run.error("delivery does not accept --input or --publish")
        else:
            if any(
                value is not None for value in (args.issue, args.request, args.answer)
            ):
                run.error("shared graphs do not accept --issue, --request or --answer")
            if args.publish and "--publish" not in (
                sys.argv[1:] if argv is None else argv
            ):
                run.error("spell out --publish to allow publication")
            from foreman.graphs.runtime import run_shared

            return run_shared(
                args.graph,
                args.repo,
                input_path=args.input,
                publish=args.publish,
                dry_run=args.dry_run,
                worker_runner=worker_runner,
            )
    store = checkpoint or checkpoint_store()
    if args.command == "smoke":
        from foreman.smoke_command import smoke_command

        return smoke_command()
    if args.command == "coordinator":
        try:
            instruction = (
                files("foreman")
                .joinpath("roles/coordinator.md")
                .read_text(encoding="utf-8")
            )
            if not instruction.strip():
                raise ValueError("empty role")
        except (OSError, UnicodeError, ValueError):
            print(
                "cannot start coordinator: installed roles/coordinator.md is missing, unreadable, or empty; "
                "reinstall the selected bookout-tools revision",
                file=sys.stderr,
            )
            return 1
        try:
            os.execvp("claude", ["claude", "--append-system-prompt", instruction])
        except OSError as exc:
            detail = exc.strerror or str(exc)
            print(
                f"cannot start coordinator: failed to run claude: {detail}",
                file=sys.stderr,
            )
            return 1
    if args.command == "doctor":
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", args.repo):
            doctor.error("--repo must be OWNER/NAME")
        return doctor_command(
            args.repo, live_run.forge if live_run is not None else LiveForge(), store
        )
    if args.command == "setup-page":
        if args.write:
            (Path.cwd() / SETUP_PAGE).write_text(setup_page(QUICK, FULL))
        else:
            print(setup_page(QUICK, FULL), end="")
        return 0
    if args.command == "diagram":
        if args.graph != GRAPH_NAME:
            print(f"unknown graph {args.graph}", file=sys.stderr)
            return 2
        from foreman.delivery import diagram
        from foreman.diagrams import write_diagrams

        if args.write:
            try:
                write_diagrams(Path.cwd())
            except (OSError, ValueError) as exc:
                print(f"cannot write diagrams: {exc}", file=sys.stderr)
                return 2
        else:
            print(diagram(), end="")
        return 0
    if args.command == "check-pointer":
        try:
            pointer = load_pointer(Path(args.path))
        except (OSError, PointerError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        for key in ("source", "ref", "graph"):
            print(f"{key} {pointer[key]}")
        if "check" in pointer:
            print(f"check {pointer['check']}")
        return 0
    from foreman import runner

    runs = runner.CheckpointRuns(store)

    if args.command == "accept":
        try:
            decisions = accept_event(
                args.event, json.loads(Path(args.path).read_text()), runs
            )
        except (
            OSError,
            json.JSONDecodeError,
            AcceptError,
            CheckpointVersionError,
        ) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(answered(decisions))
        return 0
    if args.command == "receive":
        try:
            address = (args.host, args.port)
            settings = None
            if (
                args.managed
                and address == (LOCAL, ACTIVE_PORT)
                and os.environ.get("FOREMAN_SETTINGS_UI")
                == os.environ.get("FOREMAN_USE_SETTINGS")
                == "1"
            ):
                settings = SettingsStore()
            secret = webhook_secret()
            runs.fill()
            forge = live_run.forge if live_run is not None else LiveForge()

            def released(answer: Accepted) -> list[str]:
                return started_by(answer, forge, store)

            server = (
                listener(
                    address,
                    secret,
                    runs,
                    run_foreman,
                    released,
                    forge,
                    managed=True,
                    settings=settings,
                )
                if args.managed
                else listener(address, secret, runs, run_foreman, released, forge)
            )
        except (OSError, ValueError) as exc:
            print(f"cannot receive deliveries: {exc}", file=sys.stderr)
            return 1
        with server:
            print(f"receiving on {args.host}:{server.server_address[1]}", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                return 0
    from foreman.delivery import LiveRun, run_delivery

    presentation = runner.RunPresentation()

    def live(
        repo: str,
        issue: int,
        workspace: LiveWorkspace,
        *,
        answer: str | None = None,
        request: str | None = None,
        wake: bool = False,
        merged_pr: int | None = None,
    ) -> int:
        target = replace(
            live_run or LiveRun(LiveForge(), workspace), check_log=_write_check_log
        )

        def reported(result: DeliveryResult) -> None:
            _print_run(result, presentation)
            report(result)

        try:
            # Each worker call keeps its attempt scratch in the run's scratch directory, which the attempt container mounts.
            scratch = target.workspace.scratch or store.parent / "scratch"
            dispatcher = CliWorker(
                target.workspace.root,
                worker_runner,
                scratch_root=scratch,
                containers=target.workspace.container_route,
            )
            with signals_end_foreman():
                try:
                    result = runner.run_live_delivery(
                        repo=repo,
                        issue=issue,
                        checkpoint=store,
                        dispatcher=dispatcher,
                        request=request,
                        run=target,
                        answer=answer,
                        presentation=presentation,
                        score=dispatcher.ask,
                        wake=wake,
                        merged_pr=merged_pr,
                        report=reported,
                        log=lambda message: _write_run_log(message, file=sys.stderr),
                    )
                finally:
                    # The run's container lives for this process: it ends with the run, a pause, a halt or an interruption.
                    # A call sent with no result can outlive the process, so its container stays for the start that finds
                    # the run interrupted.
                    target.workspace.remove_container(
                        unless=lambda: runner.call_left_running(
                            store, runner.issue_thread(repo, issue)
                        )
                    )
        except (
            runner.AnswerError,
            ContainerUnavailable,
            CredentialFailure,
            ForgeError,
            OSError,
            ValueError,
        ) as exc:
            _write_run_log(str(exc), file=sys.stderr)
            return 1
        if result is None:
            print(f"not requested {runner.issue_thread(repo, issue)}")
            return 0
        return run_exit_code(result)

    if args.command == "escape":
        try:
            store.parent.mkdir(parents=True, exist_ok=True)
            # The run's checkout may be released, so a rescore's session reads only the recorded work, from an empty directory.
            with TemporaryDirectory(prefix="foreman-score-", dir=store.parent) as empty:
                scorer = CliWorker(
                    Path(empty), worker_runner, scratch_root=store.parent
                )
                for recorded in runner.record_escapes(
                    store,
                    args.repo,
                    args.issue,
                    live_run.forge if live_run is not None else LiveForge(),
                    scorer.ask,
                ):
                    print(f"escape {args.repo}#{args.issue} {recorded.key}")
        except (ForgeError, OSError, ValueError) as exc:
            _write_run_log(str(exc), file=sys.stderr)
            return 1
        return 0
    if args.command in ("start", "wake"):
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", args.repo) or args.issue < 1:
            parser.error(
                f"{args.command} requires --repo OWNER/NAME and a positive --issue"
            )
        thread = runner.issue_thread(args.repo, args.issue)
        try:
            # Unattended runs act only as the App installed on the repository, never as a personal gh login.
            if not credentials.configured:
                raise CredentialFailure(
                    f"Configure FOREMAN_APP_ID before foreman {args.command}."
                )
            if args.command == "wake":
                credentials.take_wake_token(args.repo)
            # A held lock may be a blocked admission about to delete its checkpoint, or a run a wake continues, so both wait for it.
            with runner.issue_lock(thread, wait=True):
                if args.command == "wake" and runner.open_run(store, thread) is None:
                    # A wake never starts or resumes a run (glossary Start), and one that finds the run ended with a result
                    # other than a halt reads nothing and writes nothing.
                    print(f"not waiting {thread}")
                    return 0
                saved = runner.saved_workspace(store, thread)
                if args.command == "start" and saved is not None:
                    action = runner.ready_action_for(store, thread)
                    if action is None:
                        print(f"already started {thread}")
                        return 0
                    if action == "fresh":
                        saved = None
                # Ready added again resumes a halted or interrupted run in its saved checkout. The runner reads the repository's settings.
                workspace = LiveWorkspace.for_run(
                    state_home(), args.repo, args.issue, saved=saved
                )
                if args.command == "wake":
                    return live(
                        args.repo,
                        args.issue,
                        workspace,
                        wake=True,
                        merged_pr=args.merged_pr,
                    )
                return live(args.repo, args.issue, workspace)
        except (CredentialFailure, ForgeError, OSError, ValueError) as exc:
            _write_run_log(str(exc), file=sys.stderr)
            return 1
    if args.dry_run:
        if args.answer is not None:
            run.error("--answer requires a live run")
        if args.request is None and args.issue is None:
            run.error("a dry run requires --request or --issue")
        result = run_delivery(
            ScriptHandler(),
            repo=args.repo,
            request=args.request or f"Issue #{args.issue}",
            commands=presentation.commands,
        )
        print("pstack pin not checked (dry run)")
        _print_run(result, presentation, dry_run=True)
        if result["stop"] == "merge_pending":
            # A dry run ends where a live run waits for GitHub to merge the queued pull request.
            return 0
        return run_exit_code(result)
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", args.repo):
        run.error("--repo must be OWNER/NAME")
    if args.issue is None or args.issue < 1:
        run.error("a live run requires a positive --issue")
    thread = runner.issue_thread(args.repo, args.issue)
    try:
        with runner.issue_lock(thread, wait=True):
            # A resume uses its checkout from start, even before admission created it.
            saved = (
                None
                if args.answer is None and runner.ended_cancelled(store, thread)
                else runner.saved_workspace(store, thread)
            )
            workspace = LiveWorkspace.for_run(
                state_home(), args.repo, args.issue, saved=saved, source=Path.cwd()
            )
            return live(
                args.repo,
                args.issue,
                workspace,
                answer=args.answer,
                request=args.request,
            )
    except (runner.IssueLocked, CheckpointVersionError) as exc:
        _write_run_log(str(exc), file=sys.stderr)
        return 1


SETUP_PAGE = "docs/target-repo-setup.md"


def setup_page(quick: tuple[Requirement, ...], full: tuple[Requirement, ...]) -> str:
    """The target-repo setup page: each requirement doctor checks, why Foreman needs it and how to supply it (doctor.setup_page)."""

    def section(title: str, when: str, requirements: tuple[Requirement, ...]) -> str:
        return f"## {title}\n\n{when}\n\n" + "".join(
            f"### {requirement.text[0].upper()}{requirement.text[1:]}\n\n**Why:** {requirement.why}\n\n**How:** {requirement.how}\n\n"
            for requirement in requirements
        )

    return (
        "# Target repository setup\n\n"
        "This page is generated from doctor's requirement list by `foreman setup-page --write`. Do not edit it by hand.\n"
        "Run `foreman doctor --repo OWNER/NAME` to check a repository against every requirement below.\n\n"
        + section(
            "Quick check",
            "Doctor reads GitHub and the contract file at every admission, before any paid call.",
            quick,
        )
        + section(
            "Full check",
            "Doctor runs it from the command, and at admission whenever the contract file's digest has no "
            "green record. It builds the contract's container at the default branch's head.",
            full,
        )
    ).rstrip("\n") + "\n"


def doctor_command(repo: str, forge: Forge, store: Path) -> int:
    """Print each quick and full requirement in order: ok, or the one missing requirement and its exact fix. Exit 1 when not
    ready. A pass records green for the repository and its contract file digest in the host's run store."""
    failed: NotReady | None = None
    try:
        repository(forge, repo)
        with TemporaryDirectory(prefix="foreman-doctor-") as scratch:
            # The contract is read and checked at the default branch's head, fetched into a scratch clone.
            workspace = LiveWorkspace(
                Path(scratch) / "checkout",
                repo,
                clone=Path(scratch) / "clone",
                clones=Path(scratch) / "clones",
                related=Path(scratch) / "related",
            )
            workspace.validate_origin(repo)
            base = workspace.pin_base(forge.default_branch(repo))
            full(
                workspace,
                forge,
                repo,
                base,
                contract(workspace, base),
                _write_check_log,
            )
            store.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(store)) as connection:
                GreenChecks(connection).record(repo, contract_digest(workspace, base))
    except NotReady as exc:
        failed = exc
    except (CredentialFailure, ForgeError, ReadFailed, WorkspaceError) as exc:
        _write_run_log(f"cannot check {repo}: {exc}", file=sys.stderr)
        return 1
    for requirement in REQUIREMENTS[
        : REQUIREMENTS.index(failed.requirement) if failed else None
    ]:
        _write_run_log(f"ok {requirement}")
    if failed is not None:
        _write_run_log(str(failed))
        return 1
    _write_run_log(f"{repo} is ready")
    return 0


def started_by(answer: Accepted, forge: Forge, store: Path) -> list[str]:
    """The issues the receiver starts after an answer: each open dependent of a closed unowned issue, read from
    GitHub once, or else each issue the run's checkpoint saves as released. A failed read starts nothing (intake.policy)."""
    if answer.action == "escape":
        return []
    from foreman import runner

    if answer.action != "recheck":
        return runner.released_issues(
            store, runner.issue_thread(answer.repo, answer.issue)
        )
    if (
        runner.production_confirmation(store, answer.repo, answer.issue, None)
        is not None
    ):
        return []
    try:
        return open_dependents(forge, answer.repo, answer.issue)
    except ForgeError as exc:
        print(
            f"recheck {answer.repo}#{answer.issue} could not read its dependents: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return []


def run_exit_code(result: DeliveryResult) -> int:
    stop = result.get("stop")
    if stop == "needs_human":
        return 3
    if stop in PAUSES:
        return 75
    # A queued pull request is pending. Only GitHub's confirmed merge of the reviewed head completes delivery.
    if stop in ("answered", "children_filed", "merged"):
        return 0
    return exit_code(result.get("halt"))
