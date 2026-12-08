"""Run one delivery issue against its SQLite checkpoint."""

import fcntl
import sqlite3
from collections.abc import Callable, Generator, Mapping
from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import partial
from hashlib import sha256
from pathlib import Path
from tempfile import mkdtemp
from typing import NamedTuple, NotRequired, TypeGuard

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import CheckpointTuple
from langgraph.checkpoint.serde.jsonplus import EXT_PYDANTIC_V2, JsonPlusSerializer
from langgraph.checkpoint.serde.types import INTERRUPT, RESUME
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command, Interrupt, StateSnapshot
from pydantic import TypeAdapter
from typing_extensions import TypedDict

from foreman._raw import is_dict, is_list
from foreman.accept import MergeRun, OpenRun
from foreman.adapters import Outcome
from foreman.budget import estimate_status, reservation_with_known_charges
from foreman.config import ModelSpec, SkillPin, load_config
from foreman.contracts import InvalidOutput
from foreman.delivery import (
    LiveRun,
    compile_delivery,
    halted,
    initial_review_state,
    read_delivery_state,
    shape,
)
from foreman.dispatch import Handler
from foreman.doctor import REFUSALS, GreenChecks, NotReady, ReadFailed, repository
from foreman.github import (
    DOING_LABEL,
    DONE_LABEL,
    READY_LABEL,
    Forge,
    ForgeError,
    ReadyEvents,
    human_comment_records,
    human_comments,
    run_label,
)
from foreman.lane_questions import lane_questions, latest_replies
from foreman.lane_wave import resume_lane_build
from foreman.lane_workspace import LaneWorkspace, confirmed_heads
from foreman.lanes import LanePlan, pinned_lanes
from foreman.outcomes import (
    PAUSES,
    RELEASED_STOPS,
    RESUMABLE_HALTS,
    Halt,
    ReadyAction,
    ready_step,
)
from foreman.readiness import Escape, MergeState, MergeWait, Observation
from foreman.redaction import (
    register_public_digests,
    register_public_run_ids,
    register_public_shas,
)
from foreman.release import release
from foreman.report import Running, run_report
from foreman.scorers import Ask, score_run
from foreman.skill_rules import SkillMissing
from foreman.slices import batch, prefix
from foreman.stage_output import (
    AttemptRecord,
    DispatchPlanRecord,
    DispatchResume,
    GateReply,
    HumanAnswer,
    HumanPrompt,
    Reservation,
    SpecCandidate,
    VerifyState,
    parse_output,
)
from foreman.state import (
    SCHEMA_VERSION,
    ChecksState,
    CutOffCall,
    DeliveryGraphState,
    DeliveryGraphUpdate,
    DeliveryResult,
    DeliveryState,
    DeliveryUpdate,
    LaneBuild,
    PlanState,
    ReviewState,
    RunState,
    StartSettings,
    checkpoint_serializer,
    pull_request_number,
    readable,
    require_schema_version,
)
from foreman.status import (
    OUTCOMES,
    Status,
    not_continued,
    question_status,
    ready_action,
    refused,
    running,
    status_of,
    write_status,
)
from foreman.steps import (
    SPEC_ENTRIES,
    STAGE_ENTRIES,
    TOO_LATE,
    StepResume,
    is_escape,
    read_stop,
    resumed,
    settle_cancellation,
)
from foreman.worker import AttemptJournal, CliWorker, worker_lock
from foreman.workspace import (
    LargePlan,
    LiveWorkspace,
    Workspace,
    WorkspaceError,
    WorkState,
    commit_sha,
    lock_file,
    remove_scratch,
)


class _ReservedDispatch(TypedDict):
    caller: DeliveryState
    stage: str
    reservation: Reservation
    plan: DispatchPlanRecord
    attempts: NotRequired[list[AttemptRecord]]


_CHECKPOINT_STATE = TypeAdapter(DeliveryGraphState)
_DELIVERY_UPDATE = TypeAdapter(DeliveryGraphUpdate)
_RESERVED_DISPATCH = TypeAdapter(_ReservedDispatch)
_DISPATCH_RESUME = TypeAdapter(DispatchResume)
Graph = CompiledStateGraph[DeliveryState, LiveRun, DeliveryGraphState, DeliveryResult]


@dataclass
class RunPresentation:
    """Invocation-local console data, kept outside graph state and return values."""

    restored: DeliveryResult | None = None
    updates: list[DeliveryGraphUpdate] = field(
        default_factory=list[DeliveryGraphUpdate]
    )
    commands: list[list[str]] = field(default_factory=list[list[str]])

    def restore(self, snapshot: StateSnapshot) -> None:
        self.restored = snapshot_result(snapshot)


def paused_values(snapshot: StateSnapshot) -> dict[str, object]:
    """The run's values, including what a stage paused at its gate has reached: its steps end with the paused one, which the
    pause discarded unless a restart resumed it."""
    values: dict[str, object] = snapshot.values
    for task in snapshot.tasks:
        if task.interrupts and isinstance(nested := task.state, StateSnapshot):
            steps: list[str] = nested.values.get("steps", [])
            paused = [f"{task.name}.{step}" for step in nested.next]
            values = {
                **values,
                **nested.values,
                "steps": [
                    *steps,
                    *(step for step in paused if not resumed(step, steps)),
                ],
            }
    return values


def snapshot_result(snapshot: StateSnapshot) -> DeliveryResult:
    values = paused_values(snapshot)
    if snapshot.interrupts:
        pause: object = snapshot.interrupts[0].value
        if is_dict(pause) and pause.get("reason") == "merge_pending":
            pending = MergeWait.model_validate(pause)
            return read_delivery_state(
                {**values, "stop": pending.reason, "halt_detail": pending.detail}
            )
        prompt = parse_output(HumanPrompt, pause)
        question = prompt.question
        if prompt.revision:
            question += f"\n\n{prompt.reply}"
        result = read_delivery_state(
            {**values, "stop": "needs_human", "halt_detail": question}
        )
        result["models_used"] = {**result.get("models_used", {}), **prompt.models_used}
        result["attempts"] = [*result.get("attempts", []), *prompt.attempts]
        return result
    result = read_delivery_state({**values, "stop": values.get("stop", "")})
    if result.get("halt_detail") == "":
        result.pop("halt_detail")
    return result


class CallUnderWay(NamedTuple):
    state: DeliveryState | DeliveryResult
    running: Running
    reservation: str


def _wave_calls(
    state: DeliveryState | DeliveryResult, plan: LanePlan | None = None
) -> list[CallUnderWay]:
    if (build := state.get("lane_build")) is None:
        return []
    lanes = {lane.id: lane for lane in plan.lanes} if plan else {}
    found: list[CallUnderWay] = []
    for turn in build.wave:
        if (call := turn.call) is None:
            continue
        child = (
            lanes[turn.lane].slices[build.cursors[turn.lane].next.slice].issue
            if turn.lane in lanes
            else None
        )
        dispatch_plan = call.dispatch.get("plan")
        assert dispatch_plan is not None
        found.append(
            CallUnderWay(
                state,
                Running(
                    call.stage,
                    call.reservation["model"],
                    dispatch_plan["methods"],
                    turn.lane or None,
                    child,
                ),
                call.reservation["id"],
            )
        )
    return found


def _has_saved_wave(values: Mapping[str, object]) -> TypeGuard[DeliveryState]:
    # Only delivery state carries LaneBuild as a checkpoint channel.
    return isinstance(build := values.get("lane_build"), LaneBuild) and bool(build.wave)


def _saved_wave(snapshot: StateSnapshot) -> DeliveryState | None:
    for task in snapshot.tasks:
        if (
            isinstance(task.state, StateSnapshot)
            and (found := _saved_wave(task.state)) is not None
        ):
            return found
    values: Mapping[str, object] = snapshot.values
    return values if _has_saved_wave(values) else None


def calls_under_way(
    snapshot: StateSnapshot, plan: LanePlan | None = None
) -> list[CallUnderWay]:
    """Enumerate each saved reservation, whether active in a wave or in a serial Dispatch."""
    if (wave := _saved_wave(snapshot)) is not None:
        return _wave_calls(wave, plan)
    for task in snapshot.tasks:
        if isinstance(task.state, StateSnapshot) and (
            found := calls_under_way(task.state, plan)
        ):
            return found
    values: dict[str, object] = snapshot.values
    if values.get("reservation") is None:
        return []
    dispatch = _RESERVED_DISPATCH.validate_python(values, strict=True)
    caller, reservation = dispatch["caller"], dispatch["reservation"]
    state: DeliveryState = {
        **caller,
        "attempts": [*caller.get("attempts", []), *dispatch.get("attempts", [])],
    }
    return [
        CallUnderWay(
            state,
            Running(
                dispatch["stage"], reservation["model"], dispatch["plan"]["methods"]
            ),
            reservation["id"],
        )
    ]


def call_under_way(snapshot: StateSnapshot) -> CallUnderWay | None:
    return next(iter(calls_under_way(snapshot)), None)


def call_left_running(checkpoint: Path, thread: str) -> bool:
    """Whether the run's saved call under way was sent and has no result, so its CLI can outlive this process and still
    run commands in the run's container (dispatch's lock item)."""
    with (
        SqliteSaver.from_conn_string(str(checkpoint)) as saver,
        closing(sqlite3.connect(checkpoint)) as connection,
    ):
        saver.serde = checkpoint_serializer()
        calls = calls_under_way(
            shape(saver).get_state(
                {"configurable": {"thread_id": thread}}, subgraphs=True
            )
        )
        journal = AttemptJournal(connection)
        return any(journal.disposition(call.reservation) is False for call in calls)


def checkpoint_state(values: dict[str, object]) -> DeliveryGraphState | None:
    if not values:
        return None
    state = _CHECKPOINT_STATE.validate_python(values, strict=True)
    plan = state["plan"]
    if plan.spec_candidate is not None:
        candidate = SpecCandidate.from_record(plan.spec_candidate)
        if state["run"].base_sha and candidate.target != state["run"].target():
            raise ValueError(
                "The saved candidate targets a different repository, issue or base."
            )
        expected = candidate.update(plan, single=plan.slice is not None)
        for key in ("slice", "slices", "spec", "work_kind"):
            if getattr(plan, key) != getattr(expected, key):
                raise ValueError(f"{key} differs from candidate")
    return state


class AnswerError(RuntimeError):
    """An answer cannot be applied to this checkpoint's question."""


def halted_step(
    graph: Graph, saver: SqliteSaver, saved: StateSnapshot, stage: str, thread: str
) -> tuple[str, DispatchResume]:
    """Locate the step that halted and recover its blocked dispatch, if any."""
    before = saved
    while before.parent_config is not None:
        before = graph.get_state(before.parent_config)
        if before.next == (stage,) and isinstance(
            nested := before.tasks[0].state, dict
        ):
            require_schema_version(before.values, thread)
            earlier = before.values.get("attempts", [])
            if saved.values.get("attempts", [])[: len(earlier)] != earlier:
                raise ValueError("Cannot resume a run with non-prefix attempt history.")
            for snapshot in graph.get_state_history(nested):
                task = next(
                    (
                        task
                        for task in snapshot.tasks
                        if is_dict(task.result) and task.result.get("halt")
                    ),
                    None,
                )
                if task is not None and is_dict(result := task.result):
                    continuation: DispatchResume = {}
                    if (
                        result["halt"]
                        in {
                            Halt.budget_exceeded,
                            Halt.skill_missing,
                            Halt.dirty_worktree,
                            Halt.git_failed,
                        }
                        and task.state is not None
                    ):
                        # A step can invoke Dispatch several times. Its parent's checkpoint identifies all of those calls.
                        parents = snapshot.config.get("configurable", {})[
                            "checkpoint_map"
                        ]
                        calls = list(
                            saver.list(
                                {"configurable": {"thread_id": thread}},
                                filter={"parents": parents},
                                limit=1,
                            )
                        )
                        values = calls[0].checkpoint["channel_values"] if calls else {}
                        attempts = values.get("attempts", [])
                        if values.get("halt") == Halt.skill_missing or (
                            values.get("halt") in {Halt.dirty_worktree, Halt.git_failed}
                            and values.get("reservation") is not None
                        ):
                            continuation = _DISPATCH_RESUME.validate_python(
                                {
                                    key: values[key]
                                    for key in (
                                        "plan",
                                        "fingerprint",
                                        "index",
                                        "followup",
                                        "sessions",
                                        "reservation",
                                    )
                                    if key in values
                                }
                            )
                        elif values.get("halt") == Halt.budget_exceeded and (
                            not attempts
                            or attempts[-1]["outcome"]
                            not in {"interrupted", "budget_exhausted"}
                        ):
                            continuation = _DISPATCH_RESUME.validate_python(
                                {
                                    key: values[key]
                                    for key in (
                                        "plan",
                                        "fingerprint",
                                        "index",
                                        "followup",
                                    )
                                    if key in values
                                }
                            )
                    return f"{stage}.{task.name}", continuation
    return "", {}


class IssueLocked(ValueError):
    """Another Foreman process holds this issue's lock."""


_held_locks: ContextVar[frozenset[str]] = ContextVar(
    "held_issue_locks", default=frozenset()
)


def issue_thread(repo: str, issue: int) -> str:
    return f"{repo.lower()}#{issue}"


@contextmanager
def issue_lock(thread: str, *, wait: bool = False) -> Generator[None]:
    """Hold one writer per repository and issue for this user, whichever checkpoint it uses. The worker inherits the lock.

    A holder that enters again keeps its lock, so a start can check and run under one hold.
    """
    if thread in _held_locks.get():
        yield
        return
    with lock_file(thread).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise IssueLocked(f"Foreman is already running {thread}.") from exc
        token, held = (
            worker_lock.set(lock.fileno()),
            _held_locks.set(_held_locks.get() | {thread}),
        )
        try:
            yield
        finally:
            _held_locks.reset(held)
            worker_lock.reset(token)


def _run_record(latest: CheckpointTuple | None) -> CheckpointTuple | None:
    """A thread's latest record, unless it holds no run yet. The library saves an input record when new input starts a run, and
    it holds only that input, as a pending write of the step that starts the run, so a thread whose latest record it is holds
    no run yet."""
    return (
        None if latest is None or latest.metadata.get("source") == "input" else latest
    )


@contextmanager
def _checkpoint_reader(checkpoint: Path) -> Generator[SqliteSaver | None]:
    if not checkpoint.exists():
        yield None
        return
    with closing(
        sqlite3.connect(
            f"{checkpoint.resolve().as_uri()}?mode=ro",
            uri=True,
            check_same_thread=False,
        )
    ) as connection:
        connection.execute("BEGIN")
        if {"checkpoints", "writes"} - {
            name
            for (name,) in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }:
            yield None
            return
        saver = SqliteSaver(connection, serde=checkpoint_serializer())
        saver.is_setup = True  # The tables exist, and setup would write to the store.
        yield saver


def _saved(checkpoint: Path, thread: str) -> CheckpointTuple | None:
    """The issue's latest saved record, refused when this release cannot read it."""
    with _checkpoint_reader(checkpoint) as saver:
        saved = (
            _run_record(saver.get_tuple({"configurable": {"thread_id": thread}}))
            if saver
            else None
        )
    if saved is not None:
        require_schema_version(saved.checkpoint["channel_values"], thread)
    return saved


def _saved_values(checkpoint: Path, thread: str) -> dict[str, object] | None:
    saved = _saved(checkpoint, thread)
    return saved.checkpoint["channel_values"] if saved is not None else None


def _primitive_values(checkpoint: Path, thread: str) -> dict[str, object] | None:
    """Read the checkpoint without restoring graph models. Keep the serialized fields of a Pydantic channel."""

    def fields(code: int, data: bytes) -> object:
        if code == EXT_PYDANTIC_V2:
            payload: object = serde.loads_typed(("msgpack", data))
            if is_list(payload):
                return payload[2]
        return None

    if not checkpoint.exists():
        return None
    serde = JsonPlusSerializer(__unpack_ext_hook__=fields)
    with SqliteSaver.from_conn_string(str(checkpoint)) as saver:
        saver.serde = serde
        saved = _run_record(saver.get_tuple({"configurable": {"thread_id": thread}}))
    return saved.checkpoint["channel_values"] if saved is not None else None


def _answered(saved: CheckpointTuple | None) -> set[str]:
    """The interrupts a pending answer names: the run took that answer and was cut off before it saved its next record, so
    the question is closed and the run is interrupted at its step."""
    writes = (saved.pending_writes or []) if saved is not None else []
    return {
        str(value["interrupt"])
        for _, channel, value in writes
        if channel == RESUME and is_dict(value)
    }


def _pauses(saved: CheckpointTuple) -> list[tuple[Interrupt[object], ...]]:
    """A stage's pause at its gate or in merge's wait, which the run saves as its pending interrupt, unless it was answered."""
    answered = _answered(saved)
    pauses: list[tuple[Interrupt[object], ...]] = []
    for _, channel, value in saved.pending_writes or []:
        if channel == INTERRUPT:
            interrupts: tuple[Interrupt[object], ...] = value
            if not any(pause.id in answered for pause in interrupts):
                pauses.append(interrupts)
    return pauses


def _asked(graph: Graph, saver: SqliteSaver, config: RunnableConfig) -> StateSnapshot:
    """The saved run, read through the library, without the questions it took an answer to (_answered)."""
    saved, answered = (
        graph.get_state(config, subgraphs=True),
        _answered(saver.get_tuple(config)),
    )
    if not answered:
        return saved
    return saved._replace(
        interrupts=tuple(
            pause for pause in saved.interrupts if pause.id not in answered
        ),
        tasks=tuple(
            task._replace(
                interrupts=tuple(
                    pause for pause in task.interrupts if pause.id not in answered
                )
            )
            for task in saved.tasks
        ),
    )


def _ready_action(saved: CheckpointTuple | None) -> ReadyAction | None:
    if saved is None:
        return "fresh"
    values = saved.checkpoint["channel_values"]
    if _pauses(saved):
        return None
    if values.get("stop") == "cancelled":
        return "fresh"
    if (halt := values.get("halt")) == Halt.merged_unreviewed:
        return "readback"
    if (
        halt == Halt.skill_missing
        and not RunState.model_validate(values["run"]).base_sha
    ):
        return "fresh"
    if halt is not None:
        return "resume" if halt in RESUMABLE_HALTS else None
    return "resume" if values.get("stop") not in RELEASED_STOPS else None


def open_run(checkpoint: Path, thread: str) -> OpenRun | None:
    """The issue's run unless it has none or it ended with a result other than a halt. Only such a run takes a wake.

    A stage's pause is saved as the run's pending interrupt, which this reads from the checkpoint. The start is read through
    the compiled graph."""
    saved = _saved(checkpoint, thread)
    if saved is None:
        return None
    values = saved.checkpoint["channel_values"]
    pending = _pauses(saved)
    if not pending and values.get("stop") in RELEASED_STOPS:
        return None
    pause: object = pending[0][0].value if pending else None
    with SqliteSaver.from_conn_string(str(checkpoint)) as saver:
        saver.serde = checkpoint_serializer()
        # The start an interrupted resume's input carried is a pending write until its step finishes. The library's read applies it.
        graph = shape(saver)
        config: RunnableConfig = {"configurable": {"thread_id": thread}}
        snapshot = graph.get_state(config)
        start: StartSettings = snapshot.values["start"]
        prompts: tuple[HumanPrompt, ...] = ()
        target: RunState = snapshot.values["run"]
        if (
            "implement" in snapshot.next
            and LargePlan.from_request(target.request) is not None
        ):
            full = graph.get_state(snapshot.config, subgraphs=True)
            if (lanes := _lane_values(full)) is not None:
                prompts = tuple(
                    _open_lane_prompts(
                        LiveWorkspace(Path(target.workspace), target.repo), lanes
                    )
                )
    question = (
        None
        if pause is None or is_dict(pause) and pause.get("reason") in PAUSES
        else parse_output(HumanPrompt, pause)
    )
    return OpenRun(start.human_login, question, prompts)


def _lane_values(snapshot: StateSnapshot) -> DeliveryGraphState | None:
    for task in snapshot.tasks:
        if (
            task.name == "implement"
            and isinstance(task.state, StateSnapshot)
            and "lane_build" in task.state.values
        ):
            return checkpoint_state({**snapshot.values, **task.state.values})
    return None


def _open_lane_prompts(workspace: Workspace, state: DeliveryState) -> list[HumanPrompt]:
    build = state.get("lane_build")
    if (
        build is not None
        and (
            (build.trace and build.trace.question)
            or any(cursor.question for cursor in build.cursors.values())
        )
        and (plan := pinned_lanes(workspace, state))
    ):
        return [row.prompt for row in lane_questions(state, plan) if row.answer is None]
    return []


def saved_stage(
    graph: Graph, config: RunnableConfig, saved: StateSnapshot
) -> str | None:
    """The stage a saved run is in: the one the library's next names as under way or paused, or for a halted run the stage its
    halt came from, the next of the latest earlier record that has one, which is where Ready resumes it. A run halted at
    admission, before any record named a stage, is in triage. A run that ended with a result other than a halt is in no stage."""
    if saved.next:
        return saved.next[0]
    if saved.values.get("halt") is None:
        return None
    return next(
        (
            earlier.next[0]
            for earlier in graph.get_state_history(config)
            if earlier.next
        ),
        "triage",
    )


# A saved run with no step left, ended or halted, as the read of its latest top-graph record found it: that record's id and,
# when the run is in merge, the run. Nothing but a newer record on its thread changes where such a run is.
class UnreadableRun(NamedTuple):
    thread: str


ENDED_UNREADABLE_STOPS = frozenset(OUTCOMES) | {"blocked", "verified", "sliced"}
Settled = dict[str, tuple[str, MergeRun | UnreadableRun | None]]


def runs_in_merge(
    checkpoint: Path, settled: Settled, repo: str | None = None
) -> list[MergeRun]:
    """The saved runs of the repository, or of every repository, that are in merge, whatever their step, read without their
    locks (merge's invariants).

    A run is in merge when merge is its saved stage. The checkpointer lists no threads, so its table names the saved runs and
    each one's latest record, the largest checkpoint_id, as the library takes it. A run in settled whose latest record is the
    one read before is not read again; every other run is read, and settled keeps what was found for those with no step left.
    For an unreadable run, the scan checks whether it reached merge (via `branch:to:merge` or a saved `merge` channel) and
    whether it already ended without a halt (`ENDED_UNREADABLE_STOPS`). Repository-wide merge and check deliveries skip
    unreadable runs that ended or never reached merge, while keeping paused (`stop="none"`), interrupted, and halted merge
    runs. Settled also keeps a thread that holds no run yet (_run_record) until its run saves another record."""
    if not checkpoint.exists():
        return []
    prefix, found = "" if repo is None else f"{repo.lower()}#", list[MergeRun]()
    with SqliteSaver.from_conn_string(str(checkpoint)) as saver:
        saver.serde = checkpoint_serializer()
        latest: dict[str, str] = {
            thread: newest
            for thread, newest in saver.conn.execute(
                "SELECT thread_id, MAX(checkpoint_id) FROM checkpoints WHERE checkpoint_ns = '' GROUP BY thread_id"
            )
            if thread.startswith(prefix)
        }
        for thread in [
            thread
            for thread in settled
            if thread.startswith(prefix) and thread not in latest
        ]:
            del settled[thread]
        graph = None
        for thread, newest in latest.items():
            if (known := settled.get(thread)) is not None and known[0] == newest:
                recorded = known[1]
            else:
                config: RunnableConfig = {"configurable": {"thread_id": thread}}
                record = _run_record(saver.get_tuple(config))
                if record is None:
                    settled[thread] = (newest, None)
                    continue
                values = record.checkpoint["channel_values"]
                if not readable(values):
                    reached_merge = (
                        "branch:to:merge" in record.checkpoint["channel_versions"]
                        or values.get("merge") is not None
                    )
                    ended = (
                        values.get("stop") in ENDED_UNREADABLE_STOPS
                        and values.get("halt") is None
                    )
                    recorded = (
                        UnreadableRun(thread) if reached_merge and not ended else None
                    )
                    settled[thread] = (newest, recorded)
                    continue
                graph = graph or shape(saver)
                saved = graph.get_state(config)
                recorded = None
                if (
                    saved_stage(graph, config, saved) == "merge"
                    and (state := checkpoint_state(saved.values)) is not None
                    and state["run"].issue is not None
                ):
                    recorded = MergeRun(state["run"].issue, pull_request_number(state))
                if saved.next:
                    settled.pop(thread, None)
                else:
                    settled[thread] = (newest, recorded)
            if isinstance(recorded, MergeRun):
                found.append(recorded)
    return found


@dataclass(frozen=True)
class CheckpointRuns:
    """The runs saved in one checkpoint store, as accept reads them, with what was read of those that have no step left."""

    checkpoint: Path
    settled: Settled = field(default_factory=Settled)

    def open(self, repo: str, issue: int) -> OpenRun | None:
        return open_run(self.checkpoint, issue_thread(repo, issue))

    def in_merge(self, repo: str) -> list[MergeRun]:
        return runs_in_merge(self.checkpoint, self.settled, repo)

    def merged(self, repo: str, issue: int) -> str | None:
        return merged_login(self.checkpoint, issue_thread(repo, issue))

    def unreadable_in(self, repo: str) -> list[int]:
        """The unreadable runs from the merge scan accept just made."""
        prefix = f"{repo.lower()}#"
        return [
            int(recorded.thread.removeprefix(prefix))
            for thread, (_, recorded) in self.settled.items()
            if thread.startswith(prefix) and isinstance(recorded, UnreadableRun)
        ]

    def saving_commit(self, repo: str, issue: int) -> str | None:
        """Read an unreadable run's saved commit without constructing its RunState."""
        stored_run: object = (
            _primitive_values(self.checkpoint, issue_thread(repo, issue)) or {}
        ).get("run")
        saved = stored_run.get("release") if is_dict(stored_run) else None
        return commit_sha(saved) if isinstance(saved, str) else None

    def fill(self) -> None:
        """Read every saved run once, so that no delivery pays for the first read of the runs with no step left."""
        runs_in_merge(self.checkpoint, self.settled)


def ended_cancelled(checkpoint: Path, thread: str) -> bool:
    """Whether the issue's saved run ended cancelled, the one ended run that Ready added again replaces (intake.policy)."""
    return (_saved_values(checkpoint, thread) or {}).get("stop") == "cancelled"


def saved_workspace(checkpoint: Path, thread: str) -> str | None:
    """The checkout of the issue's saved run, or None when it has none. Blocked admission deletes its checkpoint, so a later Ready starts fresh."""
    if (values := _saved_values(checkpoint, thread)) is None:
        return None
    run = values.get("run")
    return RunState.model_validate(run).workspace if run is not None else ""


def recorded_revert(checkpoint: Path, repo: str, issue: int) -> str | None:
    """The merge commit of the repository's saved run that recorded the issue as the revert merge.revert filed, or None."""
    with SqliteSaver.from_conn_string(str(checkpoint)) as saver:
        saver.serde = checkpoint_serializer()
        threads = [
            thread
            for (thread,) in saver.conn.execute(
                "SELECT DISTINCT thread_id FROM checkpoints WHERE checkpoint_ns = ''"
            )
            if thread.startswith(f"{repo.lower()}#")
        ]
        for thread in threads:
            record = _run_record(
                saver.get_tuple({"configurable": {"thread_id": thread}})
            )
            values = record.checkpoint["channel_values"] if record is not None else None
            if (
                values
                and readable(values)
                and (
                    merge := MergeState.model_validate(values.get("merge") or {})
                ).revert_issue
                == issue
            ):
                return merge.merge_commit_sha
    return None


def production_confirmation(
    checkpoint: Path, repo: str, parent: int, child: int | None
) -> bool | None:
    """Read an issue or batch child's production receipt across schemas. None means there is no saved run."""
    if (values := _primitive_values(checkpoint, issue_thread(repo, parent))) is None:
        return None
    if child is not None:
        plan: object = values.get("plan")
        batch = plan.get("batch_issues") if is_dict(plan) else None
        if not is_list(batch) or child not in batch:
            return False
    merge: object = values.get("merge")
    if not is_dict(merge) or merge.get("status") != "merged":
        return False
    commit, receipt = merge.get("merge_commit_sha"), merge.get("production_check")
    exit_code = receipt.get("exit_code") if is_dict(receipt) else None
    return (
        isinstance(commit, str)
        and bool(commit)
        and type(exit_code) is int
        and exit_code == 0
    )


def merged_login(checkpoint: Path, thread: str) -> str | None:
    """The human login of the issue's saved run once GitHub merged its pull request, whose foreman escape comments it records."""
    values = _saved_values(checkpoint, thread)
    if (
        values is None
        or not readable(values)
        or MergeState.model_validate(values.get("merge") or {}).status != "merged"
    ):
        return None
    return StartSettings.model_validate(values["start"]).human_login


def _scored(
    graph: Graph,
    saver: SqliteSaver,
    config: RunnableConfig,
    result: DeliveryResult,
    score: Ask,
) -> tuple[StateSnapshot, DeliveryResult]:
    """Save the scores the finished run is due on the run, beside its result, which they never change."""
    run = result["run"]
    policy = load_config(model_orders=run.model_orders, review_family=run.review_family)
    if due := score_run(result, policy, score):
        stage = next(iter(result.get("steps", [])[-1:]), "triage.admit").partition(".")[
            0
        ]
        graph.update_state(
            config, {"scores": [*result.get("scores", []), *due]}, as_node=stage
        )
    saved = _asked(graph, saver, config)
    return saved, snapshot_result(saved)


def record_escapes(
    checkpoint: Path, repo: str, issue: int, forge: Forge, score: Ask | None = None
) -> list[Escape]:
    """Record each foreman escape comment the human posted on the issue after its run merged, once, on that run, with the
    comment as its evidence, then mirror the run's status (scorers.escape_input). It returns the escapes it recorded."""
    thread = issue_thread(repo, issue)
    config: RunnableConfig = {"configurable": {"thread_id": thread}}
    with (
        issue_lock(thread, wait=True),
        SqliteSaver.from_conn_string(str(checkpoint)) as saver,
    ):
        saver.serde = checkpoint_serializer()
        graph = shape(saver)
        values = graph.get_state(config).values
        merge = values.get("merge", MergeState())
        if merge.status != "merged":
            return []
        known = {escape.key for escape in merge.escapes}
        added = [
            Escape(
                kind="hand_fix",
                key=f"comment {comment.id}",
                evidence=(comment.body or "").strip(),
            )
            for comment in human_comment_records(
                forge, values["start"].human_login, repo, issue
            )
            if is_escape(comment.body or "") and f"comment {comment.id}" not in known
        ]
        if added:
            graph.update_state(
                config,
                {
                    "merge": merge.model_copy(
                        update={"escapes": [*merge.escapes, *added]}
                    )
                },
                as_node="merge",
            )
            saved = graph.get_state(config, subgraphs=True)
            if score is not None:
                # A later escape scores the run's review again (scorers.when).
                saved, _ = _scored(graph, saver, config, snapshot_result(saved), score)
            result = snapshot_result(saved)
            workspace = LiveWorkspace.for_run(
                checkpoint.parent.parent, repo, issue, saved=result["run"].workspace
            )
            if (status := _shown(result, saved, workspace)) is not None:
                write_status(forge, repo, issue, status)
        return added


def released_issues(checkpoint: Path, thread: str) -> list[str]:
    """The issues the issue's saved run returned to admission as OWNER/NAME#N, so a replayed delivery names them again."""
    released: object = (_primitive_values(checkpoint, thread) or {}).get("released")
    return (
        [issue for issue in released if isinstance(issue, str)]
        if is_list(released)
        else []
    )


def ready_resumes(checkpoint: Path, thread: str) -> bool:
    """Whether a Ready label added again resumes the issue's saved run (intake.policy)."""
    return ready_action_for(checkpoint, thread) == "resume"


def ready_action_for(checkpoint: Path, thread: str) -> ReadyAction | None:
    return _ready_action(_saved(checkpoint, thread))


class SavedRun(NamedTuple):
    """An issue's saved run as a reader outside the run finds it: its result, whether it still has a step to take or waits in
    merge, and whether a wake continued it after it waited there. Only a wake continues a run that waits in merge."""

    result: DeliveryResult
    waiting: bool
    woken: bool


def saved_run(checkpoint: Path, thread: str) -> SavedRun | None:
    """The issue's saved run, read without its lock through a read-only connection, so the read writes no file of the store."""
    config: RunnableConfig = {
        "configurable": {"thread_id": thread, "checkpoint_ns": ""}
    }
    with _checkpoint_reader(checkpoint) as saver:
        if saver is None:
            return None
        records = list(saver.list(config))
        if (latest := _run_record(next(iter(records), None))) is None:
            return None
        require_schema_version(latest.checkpoint["channel_values"], thread)
        saved = _asked(shape(saver), saver, config)
    waits = [
        any(
            is_dict(pause := value[0].value) and pause.get("reason") in PAUSES
            for value in _pauses(record)
        )
        for record in records
    ]
    question = bool(saved.interrupts) and not waits[0]
    # The library's next leaves out a step that finished before the run saved the record after it, so the record's tasks name
    # the steps it still has, that one included.
    return SavedRun(
        snapshot_result(saved), bool(saved.tasks) and not question, any(waits[1:])
    )


def _reported_heads(
    workspace: Workspace,
    state: DeliveryState | DeliveryResult,
    lanes: LanePlan | None = None,
) -> list[tuple[int, str, str]]:
    if lanes is not None and (build := state.get("lane_build")) is not None:
        found: dict[int, tuple[str, str]] = {}
        for lane in lanes.lanes:
            if (cursor := build.cursors.get(lane.id)) is not None:
                for child, sha in confirmed_heads(
                    workspace,
                    state["run"].base_sha,
                    lane,
                    cursor.next.slice,
                    cursor.work.published_head,
                ).items():
                    found[child] = cursor.work.branch, sha
        return [
            (child, *found[child])
            for child in state["plan"].batch_issues
            if child in found
        ]
    if (work := state.get("work")) is None:
        return []
    return [
        (child, work.branch, sha)
        for child, sha in prefix(workspace, state, work.published_head)
    ]


def _with_run_report(
    status: Status,
    workspace: Workspace,
    state: DeliveryState | DeliveryResult,
    start: StartSettings | None,
    call: Running | None = None,
    cut_off: CutOffCall | None = None,
    wave: DeliveryState | None = None,
) -> Status:
    current = wave if wave is not None else state
    plan = (
        pinned_lanes(workspace, current)
        if current.get("lane_build") is not None
        else None
    )
    by_child = (
        {
            item.issue: lane.id
            for lane in plan.lanes
            for item in lane.slices
            if item.issue is not None
        }
        if plan
        else {}
    )
    attempts = state.get("attempts", [])
    recorded = {attempt.get("attempt_id") for attempt in attempts}
    lane_calls = (
        [
            saved.running
            for saved in _wave_calls(current, plan)
            if saved.reservation not in recorded
        ]
        if state.get("steps", [])[-1:] == ["implement.lane_wave"]
        and status.label == DOING_LABEL
        else []
    )
    report = run_report(
        state,
        start,
        None if lane_calls else call,
        cut_off,
        lane_heads=_reported_heads(workspace, current, plan),
        lane_calls=lane_calls,
        lane_by_child=by_child,
    )
    questions = question_status(current, plan) if plan else []
    estimate = (
        estimate_status(
            start.max_tokens,
            start.max_budget_usd,
            attempts[start.budget_attempt_offset :],
        )
        if start is not None
        else ""
    )
    return replace(
        status,
        report=report,
        facts=[*status.facts, *questions, *([estimate] if estimate else [])],
    )


def _register_run_shas(state: DeliveryState | DeliveryResult) -> None:
    register_public_run_ids((state["review"].review_run_id,))
    if (verify := state.get("verify", VerifyState())).synthetic is not None:
        register_public_digests((verify.synthetic["digest"],))
    work, merge = state.get("work", WorkState()), state.get("merge", MergeState())
    run = state["run"]
    drawing = LargePlan.from_request(run.request) if run.base_sha else None
    target = (state.get("dispatch_plan") or {}).get("target")
    rounds = state["review"].review_findings
    review_base = rounds[-1].get("base") if rounds else None
    register_public_shas(
        (
            run.base_sha,
            drawing.drawing if drawing else "",
            target["baseRefOid"] if target else "",
            review_base if isinstance(review_base, str) else "",
            state.get("pstack_pin", {}).get("commit", ""),
            state.get("matt_skills_pin", {}).get("commit", ""),
            *(related.commit for related in state.get("related", [])),
            work.head_sha or "",
            state["checks"].merged_base,
            state["checks"].verified_head,
            merge.merge_commit_sha,
            merge.observed_head,
        )
    )


def _shown(
    result: DeliveryResult,
    saved: StateSnapshot | None,
    workspace: Workspace,
    *,
    entry: str = "",
) -> Status | None:
    """The status the issue shows for the run's result, with the question it is paused on and, once admitted, its report."""
    _register_run_shas(result)
    pending = saved.interrupts[0].value if saved and saved.interrupts else None
    prompt = (
        parse_output(HumanPrompt, pending)
        if result["stop"] == "needs_human" and pending is not None
        else None
    )
    last = next(iter(result.get("steps", [])[-1:]), "").partition(".")[0] or None
    status = status_of(result, last, prompt, entry=entry)
    if status is None:
        return None
    start = result.get("start")
    status = replace(status, ready_event_id=start.ready_event_id if start else None)
    if not result["run"].base_sha:
        return status
    cut_off = result.get("cut_off")
    try:
        return _with_run_report(
            status,
            workspace,
            result,
            start,
            cut_off=cut_off,
            wave=_saved_wave(saved) if saved else None,
        )
    except (WorkspaceError, InvalidOutput):
        if status.label != DONE_LABEL:
            raise
        return replace(status, report=run_report(result, start, cut_off=cut_off))


class HaltEntry(NamedTuple):
    restart: str
    dispatch: DispatchResume
    halted: str


def _halt_entry(
    graph: Graph,
    saver: SqliteSaver,
    saved: StateSnapshot,
    state: DeliveryState,
    workspace: Workspace,
    thread: str,
) -> HaltEntry:
    code = state.get("halt")
    if code is None:
        return HaltEntry("", {}, "")
    stage = saved_stage(graph, {"configurable": {"thread_id": thread}}, saved)
    assert stage is not None
    step, continuation = halted_step(graph, saver, saved, stage, thread)
    step = step or next(
        iter(state.get("steps", [])[-1:]), f"{stage}.{STAGE_ENTRIES[stage]}"
    )
    build = state.get("lane_build")
    lanes = (
        pinned_lanes(workspace, state)
        if build is not None and stage == "implement"
        else None
    )
    lane = step == "implement.lane_wave" or (
        build is not None
        and lanes is not None
        and (
            (build.trace is not None and not build.trace.digest)
            or any(
                build.cursors[lane.id].next.slice < len(lane.slices)
                for lane in lanes.lanes
            )
        )
    )
    entry = ready_step(Halt(code), step, lane=lane, detail=state.get("halt_detail", ""))
    return HaltEntry(entry, continuation if entry == step else {}, step)


def _active_stage(saved: StateSnapshot) -> StateSnapshot | None:
    return next(
        (
            task.state
            for task in saved.tasks
            if isinstance(task.state, StateSnapshot) and task.state.values
        ),
        None,
    )


def _resume_baselines(state: DeliveryGraphState, start: StartSettings) -> StartSettings:
    previous = state["start"]
    halt = state.get("halt")
    return start.model_copy(
        update={
            "budget_attempt_offset": previous.budget_attempt_offset,
            "spec_rejections_at_start": (
                state["plan"].spec_failures
                if halt == Halt.spec_cap
                else previous.spec_rejections_at_start
            ),
            "failed_checks_at_start": (
                state["checks"].verify_failures
                if halt == Halt.failed_check_cap
                else previous.failed_checks_at_start
            ),
            "review_round_offset": (
                len(state["review"].review_findings)
                if halt == Halt.review_cap
                else previous.review_round_offset
            ),
        }
    )


def _read_back_merge(client: Forge, result: DeliveryResult) -> str:
    target = result["run"]
    merge = result.get("merge", MergeState())
    assert target.issue is not None and merge.observation is not None
    observed = Observation.model_validate(merge.observation)
    number = observed.pr.number
    try:
        check = client.readiness(
            target.repo,
            target.issue,
            result.get("work", WorkState()).branch,
            merge.observed_head,
            merged_pr=number,
        )
        if (
            check.repo.lower(),
            check.pr.number,
            check.pr.merged,
            check.pr.head.sha,
        ) != (target.repo.lower(), number, True, merge.observed_head):
            raise ForgeError(
                "GitHub did not confirm the saved merged pull request and head."
            )
    except ForgeError as exc:
        return f"GitHub could not reread merged PR #{number}. {exc}"
    return ""


class Wake(NamedTuple):
    """What a wake found: the run's unchanged result and the status to write when nothing resumes, whether a stop ended the
    run cancelled, and the human's comments its stop read fetched, which also hold a gate's answer."""

    result: DeliveryResult | None
    status: Status | None = None
    stopped: bool = False
    comments: list[str] | None = None


def _discard_pending_calls(
    saved: StateSnapshot, journal: AttemptJournal, workspace: Workspace
) -> None:
    workspace.remove_leftover_containers()
    for call in calls_under_way(saved):
        local = workspace
        if call.running.lane and isinstance(workspace, LiveWorkspace):
            branch = call.state.get("work", WorkState()).branch
            local = LaneWorkspace(workspace, branch, call.running.lane)
            local.remove_leftover_containers()
        if files := journal.files(call.reservation, local.scratch):
            files.discard()


def _wake(
    graph: Graph,
    config: RunnableConfig,
    saved: StateSnapshot,
    client: Forge,
    repo: str,
    issue: int,
    journal: AttemptJournal,
    workspace: Workspace,
) -> Wake:
    """Handle a wake on the issue's saved run before anything resumes (rules.gates.continuation, merge's invariants)."""
    current = snapshot_result(saved)
    if current["stop"] in RELEASED_STOPS:
        # A wake that finds the run ended with a result other than a halt reads nothing and writes nothing.
        return Wake(current)
    pause: object = saved.interrupts[0].value if saved.interrupts else None
    if is_dict(pause) and pause.get("reason") in PAUSES:
        return Wake(
            None
        )  # The wait resumes merge, whose arm reads the PR and then the stop.
    # An interrupted run, one with no pause and no halt, is held like a halt: only a stop wakes it.
    held = "gate" if saved.interrupts else "halted"
    values = checkpoint_state(paused_values(saved))
    assert values is not None
    stage = saved_stage(graph, config, saved)
    assert stage is not None
    comments: list[str] = []

    def requested() -> bool:
        stopped, read = read_stop(client, values["start"].human_login, repo, issue)
        comments.extend(read)
        return stopped

    settled, failure = settle_cancellation(
        values, client, requested, merging=stage == "merge"
    )
    if failure is not None:
        failed, exc = failure
        shown = _shown(current, saved, workspace) or running(stage)
        return Wake(
            current,
            not_continued(
                failed,
                exc.answer,
                exc.status in REFUSALS and not exc.rate_limited,
                held,
                shown,
            ),
        )
    if not settled:
        # A gate-paused run reads its answer from these comments.
        return Wake(current if held == "halted" else None, comments=comments)
    if settled.get("stop"):
        wave = _saved_wave(saved)
        if wave is not None and saved.next:
            return Wake(None)
        cancelled: DeliveryGraphUpdate = {
            "stop": "cancelled",
            "halt": None,
            "halt_detail": "",
            "steps": values.get("steps", []),
        }
        if stage == "implement" and (lanes := _lane_values(saved)) is not None:
            cancelled.update(
                plan=lanes["plan"],
                checks=lanes["checks"],
                work=lanes.get("work", WorkState()),
                attempts=lanes.get("attempts", []),
                steps=values.get("steps", lanes.get("steps", [])),
                lane_build=lanes.get("lane_build", LaneBuild()),
            )
        if wave is not None and (build := wave.get("lane_build")) is not None:
            cancelled["lane_build"] = build.model_copy(update={"wave": []})
        elif (call := call_under_way(saved)) is not None:
            cancelled["steps"] = call.state.get("steps", [])
            if journal.read(call.reservation) is not True:
                # A call that was never sent gets no row.
                cancelled["cut_off"] = CutOffCall(
                    stage=call.running.stage,
                    model=call.running.model,
                    methods=call.running.methods,
                )
        graph.update_state(config, cancelled, as_node=stage)
        return Wake(None, stopped=True)
    if (
        is_dict(pause)
        and pause.get("stage") == "merge"
        and parse_output(HumanPrompt, pause).exact_answer
    ):
        return Wake(None, comments=comments)
    # The PR merged first, so the stop is too late: it is recorded on the run, once, and the run stays as it was.
    detail = values.get("halt_detail", "")
    if held == "halted":
        recorded = detail if detail.endswith(TOO_LATE) else f"{detail}\n\n{TOO_LATE}"
        if recorded != detail:
            graph.update_state(config, {"halt_detail": recorded}, as_node=stage)
        current = read_delivery_state({**current, "halt_detail": recorded})
        return Wake(current, _shown(current, saved, workspace))
    if detail != TOO_LATE:
        # Merge's own state records it, as merge does, so the question stays open.
        paused = next(
            task.state
            for task in saved.tasks
            if task.interrupts and isinstance(task.state, StateSnapshot)
        )
        graph.update_state(paused.config, {"halt_detail": TOO_LATE})
    shown = _shown(current, saved, workspace)
    return Wake(current, shown and replace(shown, text=f"{shown.text}\n\n{TOO_LATE}"))


def run_live_delivery(
    *,
    repo: str,
    issue: int,
    checkpoint: Path,
    run: LiveRun,
    dispatcher: Handler,
    request: str | None = None,
    answer: str | None = None,
    presentation: RunPresentation | None = None,
    wake: bool = False,
    merged_pr: int | None = None,
    report: Callable[[DeliveryResult], None] = lambda result: None,
    log: Callable[[str], None] = lambda message: None,
    score: Ask | None = None,
) -> DeliveryResult | None:
    if presentation is not None:
        presentation.restored = None
        presentation.updates.clear()
    thread = issue_thread(repo, issue)
    config: RunnableConfig = {"configurable": {"thread_id": thread}}
    workspace = str(run.workspace.root.resolve())
    client = run.forge
    with issue_lock(thread, wait=True), ExitStack() as stack:
        with _checkpoint_reader(checkpoint) as reader:
            latest = reader.get_tuple(config) if reader is not None else None
        prior = _run_record(latest)
        channels = prior.checkpoint["channel_values"] if prior else {}
        if prior is not None:
            require_schema_version(channels, thread)
        action = _ready_action(prior) if not wake else None
        if answer is not None and action != "resume":
            action = None
        loaded = client.load_issue(repo, issue, retry=False) if action else None
        if loaded is not None:
            if (loaded["repo"].lower(), loaded["number"]) != (repo.lower(), issue):
                raise ValueError(
                    "The issue does not match the requested repository and number."
                )
            if READY_LABEL not in map(run_label, loaded["labels"]):
                return None

        saved_run = (
            RunState.model_validate(channels["run"]) if prior is not None else None
        )
        if (
            action
            and saved_run is not None
            and (saved_run.repo.lower(), saved_run.issue) != (repo.lower(), issue)
        ):
            raise ValueError(
                "The issue does not match the saved repository and number."
            )

        def mirror(status: Status) -> None:
            """The issue shows the checkpoint's state. A GitHub failure here never changes the run."""
            try:
                write_status(client, repo, issue, status)
            except ForgeError as exc:
                log(f"status not written: {exc}")

        if action == "readback":
            result = read_delivery_state(channels)
            failure = _read_back_merge(client, result)
            shown = _shown(result, None, run.workspace)
            assert shown is not None
            mirror(
                replace(shown, text=f"{failure}\n\n{shown.text}") if failure else shown
            )
            report(result)
            return result

        refusal: NotReady | ReadFailed | None = None
        event_id = None
        if action and isinstance(client, ReadyEvents):
            try:
                event_id = client.ready_event_id(repo, issue)
            except ForgeError as exc:
                refusal = ReadFailed(f"The read of the Ready label event failed. {exc}")

        checkpoint.parent.mkdir(parents=True, exist_ok=True)
        saver = stack.enter_context(SqliteSaver.from_conn_string(str(checkpoint)))
        saver.serde = checkpoint_serializer()
        view = shape(saver)
        saved = _asked(view, saver, config)
        saved_values = checkpoint_state(saved.values)
        if saved_values is not None:
            _register_run_shas(saved_values)
        start = saved_values["start"] if saved_values is not None else None
        # get_state includes the Command's update when an interrupted stage is still running.
        same_start = (
            event_id is not None
            and start is not None
            and event_id == start.ready_event_id
        )
        if same_start and not saved.next:
            result = snapshot_result(saved)
            assert saved_values is not None
            entry = _halt_entry(
                view, saver, saved, saved_values, run.workspace, thread
            ).restart
            if (shown := _shown(result, saved, run.workspace, entry=entry)) is not None:
                mirror(shown)
            report(result)
            return result

        starting = action is not None and not same_start
        if starting and refusal is None:
            try:
                start = repository(client, repo).model_copy(
                    update={"ready_event_id": event_id}
                )
            except (NotReady, ReadFailed) as exc:
                refusal = exc
        if refusal is not None:
            kept: dict[str, object] = (
                dict(saved_values)
                if saved_values is not None
                else {
                    "schema_version": SCHEMA_VERSION,
                    "run": RunState(repo=repo, issue=issue, workspace=workspace),
                    "checks": ChecksState(),
                    "plan": PlanState(),
                    "review": ReviewState(),
                }
            )
            code = Halt.not_ready if isinstance(refusal, NotReady) else Halt.git_failed
            result = read_delivery_state(
                {**kept, **halted(code, refusal.halt_detail()), "stop": code}
            )
            shown = refused(
                code,
                str(refusal)
                if isinstance(refusal, NotReady)
                else refusal.halt_detail(),
                resumed=saved_values is not None,
            )
            retry = ""
            if (
                saved_values is not None
                and (saved_halt := saved_values.get("halt")) is not None
            ):
                entry = _halt_entry(
                    view, saver, saved, saved_values, run.workspace, thread
                ).restart
                previous = snapshot_result(saved)
                _register_run_shas(previous)
                if isinstance(refusal, NotReady):
                    retry = (
                        f"Fix the requirement above, then remove and add Ready. Foreman reruns doctor's checks before it "
                        f"resumes at `{entry}`. The saved halt stays in place until those checks pass. "
                        f"{ready_action(previous, Halt(saved_halt), entry)}"
                    )
                    if evidence := previous.get("halt_detail"):
                        retry += f"\n\n{evidence}"
                elif (
                    halt_status := status_of(previous, None, None, entry=entry)
                ) is not None:
                    retry = halt_status.text
            elif isinstance(refusal, NotReady):
                retry = ready_action(result, code, "triage.admit")
            if retry:
                shown = replace(shown, text=f"{shown.text}\n\n{retry}")
            report(result)
            try:
                write_status(client, repo, issue, shown)
            except ForgeError as exc:
                log(f"status not written: GitHub {exc.answer}.\n{shown.text}")
            return result

        if starting and action == "fresh":
            delivery_config = load_config(fresh_delivery=True)
            prior, channels, saved_run, saved_values = None, {}, None, None
            if latest is not None:
                saver.delete_thread(thread)
                saved = view.get_state(config)
        else:
            if starting and start is not None and saved_values is not None:
                start = _resume_baselines(saved_values, start)
            delivery_config = (
                load_config(
                    model_orders=saved_run.model_orders,
                    review_family=saved_run.review_family,
                )
                if saved_run is not None
                else load_config()
            )

        worker_root = checkpoint.parent.resolve() / (
            "worker-calls-" + sha256(thread.encode()).hexdigest()
        )
        worker_root.mkdir(mode=0o700, exist_ok=True)
        scratch = Path(mkdtemp(prefix="foreman-skills-", dir=worker_root))

        def discard_exports() -> None:
            if checkpoint.exists() and call_left_running(checkpoint, thread):
                return
            for export in worker_root.glob("foreman-skills-*"):
                remove_scratch(export)

        stack.callback(discard_exports)
        connection = stack.enter_context(
            closing(sqlite3.connect(checkpoint, check_same_thread=False))
        )

        def rewrite(
            state: DeliveryState | DeliveryResult, call: Running | None
        ) -> None:
            """Rewrite the admitted run's report at a moment inside the run, from the state its checkpoint holds then."""
            if state["run"].base_sha:
                _register_run_shas(state)
                try:
                    status = running(
                        next(iter(state.get("steps", [])[-1:]), "").partition(".")[0],
                        ready_event_id=start.ready_event_id if start else None,
                    )
                    shown = _with_run_report(status, run.workspace, state, start, call)
                except (WorkspaceError, InvalidOutput) as exc:
                    log(f"status not written: {exc}")
                else:
                    mirror(shown)

        def reporting(
            node: str,
            model: ModelSpec | None,
            state: Mapping[str, object],
            instruction: str,
            /,
        ) -> Outcome:
            """A worker call starts once dispatch has saved its reservation, so the report shows it running."""
            if (
                node != "review"
                and (found := call_under_way(graph.get_state(config, subgraphs=True)))
                is not None
                and found.running.stage == node
                and not any(
                    attempt.get("attempt_id") == found.reservation
                    for attempt in found.state.get("attempts", [])
                )
            ):
                rewrite(found.state, found.running)
            return dispatcher(node, model, state, instruction)

        journal = AttemptJournal(connection, worker_root)

        def lane_handler(workspace: LaneWorkspace) -> Handler:
            if not isinstance(dispatcher, CliWorker):
                return dispatcher
            assert workspace.scratch is not None
            return CliWorker(
                workspace.root,
                dispatcher.run,
                scratch_root=workspace.scratch,
                containers=workspace.container_route,
            )

        run = replace(
            run,
            journal=journal,
            rewrite=rewrite,
            greens=GreenChecks(connection),
            reverts=partial(recorded_revert, checkpoint),
            production_confirmation=partial(production_confirmation, checkpoint),
            lane_handler=run.lane_handler or lane_handler,
            lane_workspaces={},
        )
        run_state = saved_run or RunState(
            repo=repo,
            issue=issue,
            workspace=workspace,
            request=request or "",
            release=release(),
            model_orders={
                name: tuple(model.name for model in node.models)
                for name, node in delivery_config.nodes.items()
            },
            review_family=delivery_config.review_family,
        )
        saved_pin, saved_matt = (
            channels.get("pstack_pin"),
            channels.get("matt_skills_pin"),
        )
        if (
            prior
            and not channels.get("stop")
            and (saved_pin is None or saved_matt is None)
        ):
            raise ValueError(
                "Cannot resume a delivery checkpoint without its skill pins."
            )
        # A resumed run keeps the skills it started with.
        pin = (
            SkillPin.model_validate(saved_pin)
            if saved_pin is not None
            else delivery_config.pstack
        )
        matt = (
            SkillPin.model_validate(saved_matt)
            if saved_matt is not None
            else delivery_config.matt_skills
        )
        pinned = replace(delivery_config, pstack=pin, matt_skills=matt)
        early_result: DeliveryResult | None = None
        # The status an early result writes: the runner's refusal of a start, or what a wake's stop read found.
        early_status: Status | None = None
        # Reads, wakes and saved halts need no methods. Only a call into the graph can make a worker call.
        graph = compile_delivery(reporting, pinned, run=run, checkpointer=saver)

        def invoke(
            graph_input: DeliveryGraphState | Command[str] | None,
            *,
            resumed_step: StepResume | None = None,
            restart: tuple[
                RunnableConfig, DeliveryGraphUpdate | Command[str], str | None
            ]
            | None = None,
        ) -> None:
            # The full slice list lives inside Spec while its drawing approval is pending or resuming.
            plan = next(
                (
                    task.state.values.get("plan")
                    for task in saved.tasks
                    if task.name == "spec" and isinstance(task.state, StateSnapshot)
                ),
                saved.values.get("plan"),
            )
            slice_count = (
                len(plan.slices)
                if isinstance(plan, PlanState)
                and LargePlan.from_request(run_state.request)
                else 1
            )
            delivery = compile_delivery(
                reporting,
                pinned,
                run=run,
                checkpointer=saver,
                scratch=Path(scratch),
                resumed_step=resumed_step,
                slice_count=slice_count,
                admitting=isinstance(graph_input, dict),
            )
            invocation_config = (
                config
                if restart is None
                else delivery.update_state(restart[0], restart[1], as_node=restart[2])
            )
            for part in delivery.stream(
                graph_input,
                invocation_config,
                context=run,
                durability="sync",
                stream_mode=["updates"],
                subgraphs=True,
                version="v2",
            ):
                if presentation is not None and not part["ns"]:
                    for node, raw in part["data"].items():
                        if not node.startswith("__") and raw is not None:
                            presentation.updates.append(
                                _DELIVERY_UPDATE.validate_python(raw, strict=True)
                            )
            for lane_workspace in run.lane_workspaces.values():
                lane_workspace.remove_container()

        # Every reader inside the graph uses the same start, including a wake and an answered gate.
        run = replace(run, start=start)
        if presentation is not None and saved.values:
            presentation.restore(saved)
        saved_workspace = saved_values["run"].workspace if saved_values else None
        if saved_workspace and saved_workspace != workspace:
            raise ValueError(f"Run this issue from {saved_workspace}.")
        pause: object = saved.interrupts[0].value if saved.interrupts else None
        merge_wait = is_dict(pause) and pause.get("reason") in PAUSES
        if wake and merge_wait:
            run = replace(run, merged_pr=merged_pr)
        initial_snapshot = saved
        woken = (
            _wake(graph, config, saved, client, repo, issue, journal, run.workspace)
            if wake and saved_values is not None and early_result is None
            else Wake(None)
        )
        if woken.result is not None:
            early_result, early_status = woken.result, woken.status
        # A wake whose stop ended the run resumes nothing, as an early result does, and its cancelled run releases its checkout.
        resumes = early_result is None and not woken.stopped
        finished = bool(
            saved_values
            and (
                saved_values.get("stop") in RELEASED_STOPS
                or (
                    saved_values.get("halt") is not None
                    and saved_values.get("halt") not in RESUMABLE_HALTS
                )
            )
        )
        if (
            resumes
            and saved_values is not None
            and saved_values["run"].base_sha
            and not finished
        ):
            # A resumed run keeps the identity triage admitted, in a checkout of the same repository.
            saved_run = saved_values["run"]
            if loaded is None:
                loaded = client.load_issue(repo, issue)
            if (loaded["repo"].lower(), loaded["number"]) != (repo.lower(), issue) or (
                saved_run.repo.lower(),
                saved_run.issue,
            ) != (repo.lower(), issue):
                raise ValueError(
                    "The issue does not match the saved repository and number."
                )
            try:
                run.workspace.validate_origin(saved_run.repo)
            except WorkspaceError as exc:
                early_result = read_delivery_state(
                    {
                        **saved_values,
                        **halted(Halt.git_failed, str(exc)),
                        "stop": Halt.git_failed,
                    }
                )
                if action == "resume":
                    entry = _halt_entry(
                        graph, saver, saved, saved_values, run.workspace, thread
                    ).restart
                    if not entry and saved.next:
                        stage = saved.next[0]
                        active = _active_stage(saved)
                        first = (
                            SPEC_ENTRIES[saved_values["plan"].triage]
                            if stage == "spec"
                            else STAGE_ENTRIES[stage]
                        )
                        entry = f"{stage}.{active.next[0] if active is not None and active.next else first}"
                    early_status = _shown(
                        early_result, saved, run.workspace, entry=entry
                    )
                resumes = False
        prompt: HumanPrompt | None = None
        marker_revision: str | None = None
        merge_changed = False
        if saved.interrupts and not merge_wait and saved_values is not None and resumes:
            prompt = parse_output(HumanPrompt, saved.interrupts[0].value)
            paused = checkpoint_state(paused_values(saved))
            assert paused is not None and paused["run"].issue is not None
            if prompt.stage == "implement" and paused.get("steps", [])[-1:] == [
                "implement.lane_wave"
            ]:
                if wake or answer is not None:
                    prompts = _open_lane_prompts(run.workspace, paused)
                    read = (
                        woken.comments
                        if woken.comments is not None
                        else human_comments(
                            client, paused["start"].human_login, repo, issue
                        )
                    )
                    replies = latest_replies(prompts, read)
                    if answer is not None and answer not in replies.values():
                        raise AnswerError(
                            "This question needs a matching answer posted under the configured GitHub identity."
                        )
                    marker_revision = next(
                        (
                            revision
                            for revision, reply in replies.items()
                            if reply == "cancel"
                        ),
                        next(
                            (
                                revision
                                for revision, reply in replies.items()
                                if answer is None or reply == answer
                            ),
                            None,
                        ),
                    )
                    answer = (
                        replies[marker_revision]
                        if marker_revision is not None
                        else None
                    )
            elif prompt.revision is not None:
                used = {
                    qa["answer"]
                    for qa in paused["plan"].human_qa
                    if qa.get("revision") == prompt.revision
                }
                read = (
                    woken.comments
                    if woken.comments is not None
                    else human_comments(
                        client,
                        paused["start"].human_login,
                        paused["run"].repo,
                        paused["run"].issue,
                    )
                )
                replies = [
                    reply
                    for comment in read
                    if (reply := prompt.answer_in(comment)) and reply not in used
                ]
                if answer is not None and answer not in replies:
                    raise AnswerError(
                        "This question needs a matching answer posted under the configured GitHub identity."
                    )
                answer = answer or next(
                    (reply for reply in reversed(replies) if reply), None
                )
                if (
                    prompt.stage == "merge"
                    and prompt.exact_answer
                    and (wake or answer is not None)
                ):
                    # Read after collecting replies, so a reply found after the PR merged never grants authority.
                    try:
                        pr = client.pull_request_for(
                            repo, paused.get("work", WorkState()).branch
                        )
                    except ForgeError as exc:
                        early_result = snapshot_result(saved)
                        shown = _shown(early_result, saved, run.workspace) or running(
                            "merge"
                        )
                        early_status = not_continued(
                            "The read of the pull request",
                            exc.answer,
                            exc.status in REFUSALS and not exc.rate_limited,
                            "gate",
                            shown,
                        )
                        resumes = False
                    else:
                        reviewed = (paused.get("dispatch_plan") or {}).get("target")
                        merge_changed = (
                            pr is None
                            or reviewed is None
                            or pr.state != "OPEN"
                            or (pr.number, pr.headRefOid, pr.baseRefOid)
                            != (
                                reviewed["number"],
                                reviewed["headRefOid"],
                                reviewed["baseRefOid"],
                            )
                        )
                        if merge_changed and answer != "cancel":
                            answer = None
        if answer is not None and resumes:
            if merge_wait:
                raise AnswerError("This issue has no pending question.")
            if not answer.strip():
                raise AnswerError("The answer must contain text.")
            if not saved.interrupts:
                answers = saved_values.get("human_answers", []) if saved_values else []
                if not answers:
                    raise AnswerError("This issue has no pending question.")
                if answer != answers[-1]:
                    raise AnswerError(
                        "This question was already answered differently. Resume with the recorded answer."
                    )
        # A merge gate's answer is saved before the stage reads GitHub again, so it never depends on a replay.
        merge_gate = (
            answer is not None and prompt is not None and prompt.stage == "merge"
        )
        if not resumes:
            pass
        elif (
            answer is not None
            and saved.interrupts
            and saved_values is not None
            and not merge_gate
        ):
            reply = GateReply(interrupt=saved.interrupts[0].id, answer=answer)
            if marker_revision is not None:
                reply["revision"] = marker_revision
            invoke(Command(resume=reply))
        elif saved_values is None:
            # Triage admits the issue: its identity, slice, prerequisites and pinned base.
            assert start is not None
            initial: DeliveryGraphState = {
                "schema_version": SCHEMA_VERSION,
                "run": run_state,
                "start": start,
                "checks": ChecksState(),
                "pstack_pin": pin.model_dump(),
                "matt_skills_pin": matt.model_dump(),
                "plan": PlanState(),
                "review": initial_review_state(),
            }
            try:
                invoke(initial)
            except SkillMissing as exc:
                graph.update_state(
                    config,
                    {
                        **initial,
                        **halted(Halt.skill_missing, str(exc)),
                        "stop": exc.halt,
                        "skill_reason": exc.reason,
                        "steps": ["triage.admit"],
                    },
                    as_node="triage",
                )
        elif merge_wait or merge_gate or merge_changed:
            # A paused merge keeps its confirmed arm and any answer so GitHub can be read again.
            saved_values = checkpoint_state(paused_values(saved))
            assert saved_values is not None
            plan = saved_values["plan"]
            if merge_gate:
                assert (
                    prompt is not None
                    and answer is not None
                    and prompt.revision is not None
                )
                plan = plan.model_copy(
                    update={
                        "human_qa": [
                            *plan.human_qa,
                            HumanAnswer(
                                stage="merge",
                                question=prompt.question,
                                answer=answer,
                                revision=prompt.revision,
                            ),
                        ]
                    }
                )
            invoke(
                None,
                restart=(
                    saved.config,
                    {
                        "plan": plan,
                        "merge": saved_values.get("merge", MergeState()),
                        "steps": saved_values.get("steps", []),
                        "halt": None,
                        "halt_detail": "",
                        "stop": "none",
                    },
                    "review",
                ),
            )
        elif finished and saved_values.get("stop") != channels.get("stop"):
            # The score update routes from the committed checkpoint, so finish this superstep first.
            graph.invoke(None, config, context=run, durability="sync")
        elif wake and _saved_wave(saved) is not None:
            invoke(None)
        elif action == "resume":
            assert start is not None
            update: dict[str, object] = {"start": start}
            interrupted = bool(saved.next)
            # A scheduled halt retains its old entry until its subgraph starts.
            active = _active_stage(saved) is not None
            previous = (
                graph.get_state(saved.parent_config)
                if interrupted and not active and saved.parent_config
                else saved
            )
            restart = None
            resume_at = ""
            continuation: DispatchResume = {}
            resume_steps = tuple(saved_values.get("steps", []))
            stop: DeliveryUpdate = {}
            if previous.values.get("halt") in RESUMABLE_HALTS and (
                not interrupted or not active
            ):
                stage = saved_stage(graph, config, previous)
                assert stage is not None
                halted_values = checkpoint_state(previous.values)
                assert halted_values is not None
                resume_at, continuation, halted_at = _halt_entry(
                    graph, saver, previous, halted_values, run.workspace, thread
                )
                entry = (
                    SPEC_ENTRIES[saved_values["plan"].triage]
                    if stage == "spec"
                    else STAGE_ENTRIES[stage]
                )
                if resume_at == "merge.arm" and halted_at == "merge.observe":
                    merge = saved_values.get("merge", MergeState())
                    update["merge"] = merge.model_copy(update={"status": None})
                if resume_at != f"{stage}.{entry}":
                    login = start.human_login
                    stop, failure = settle_cancellation(
                        saved_values,
                        client,
                        lambda: read_stop(client, login, repo, issue)[0],
                        merging=stage == "merge",
                    )
                    if failure is not None:
                        _, exc = failure
                        code = (
                            Halt.readiness_unavailable
                            if stage == "merge"
                            else Halt.git_failed
                        )
                        stop = {
                            **halted(
                                code,
                                f"GitHub could not settle the cancellation ({exc}).",
                            ),
                            "stop": code,
                        }
                        early_result = read_delivery_state({**saved_values, **stop})
                        early_status = _shown(
                            early_result, saved, run.workspace, entry=resume_at
                        )
                    elif stop.get("stop"):
                        graph.update_state(
                            config,
                            {**update, "halt": None, "halt_detail": "", **stop},
                            as_node=stage,
                        )
                if not stop.get("stop"):
                    update.update(
                        halt=None, halt_detail=stop.get("halt_detail", ""), stop=""
                    )
                    if not interrupted:
                        if saved_values.get("halt") == Halt.budget_exceeded and batch(
                            saved_values
                        ):
                            caps, attempts = (
                                saved_values["start"],
                                saved_values.get("attempts", []),
                            )
                            if reservation_with_known_charges(
                                caps.max_tokens,
                                caps.max_budget_usd,
                                attempts[caps.budget_attempt_offset :],
                                saved_values.get("halt_detail", ""),
                            ):
                                start = start.model_copy(
                                    update={"budget_attempt_offset": len(attempts)}
                                )
                                run = replace(run, start=start)
                                update["start"] = start
                        scheduled: DeliveryGraphUpdate = {"start": start}
                        if (
                            lane_build := saved_values.get("lane_build")
                        ) is not None and resume_at == "implement.prepare":
                            scheduled["lane_build"] = resume_lane_build(
                                lane_build, start
                            )
                        restart = (
                            saved.config,
                            Command(goto=stage, update=scheduled),
                            stage,
                        )
                    if resume_at != f"{stage}.{entry}":
                        steps = [*resume_steps, f"{stage}.{entry}"]
                        resumed_state: DeliveryGraphState = {
                            **saved_values,
                            "steps": steps,
                        }
                        rewrite(resumed_state, None)
                        update["steps"] = steps
                        resume_steps = tuple(steps)
            if not stop.get("stop") and (restart is not None or interrupted):
                # The interrupted step and any answer it took already live on the checkpoint.
                if interrupted and _saved_wave(saved) is None:
                    run.workspace.remove_leftover_containers()
                taken = (
                    [
                        value
                        for _, channel, value in (prior.pending_writes or [])
                        if channel == RESUME
                    ]
                    if prior
                    else []
                )
                invoke(
                    Command(update=update, resume=taken[-1] if taken else None),
                    resumed_step=StepResume(
                        resume_at,
                        resume_steps,
                        len(saved_values.get("attempts", [])),
                        continuation,
                    )
                    if resume_at
                    else None,
                    restart=restart,
                )

        saved = _asked(graph, saver, config)
        result = early_result if early_result is not None else snapshot_result(saved)
        if (
            early_result is None
            and action == "resume"
            and result.get("stop") == Halt.not_ready
        ):
            # Admission refused this Ready before dispatch. Keep the prior halt and discard the refusal's graph writes.
            assert prior is not None
            cutoff = (thread, prior.checkpoint["id"])
            with saver.conn:
                saver.conn.execute(
                    "DELETE FROM writes WHERE thread_id = ? AND checkpoint_id > ?",
                    cutoff,
                )
                saver.conn.execute(
                    "DELETE FROM checkpoints WHERE thread_id = ? AND checkpoint_id > ?",
                    cutoff,
                )
            early_result = result
            detail = result.get("halt_detail", "")
            early_status = refused(
                Halt.not_ready,
                f"{detail}\n\n"
                "The saved halt stays in place. The next Ready retries `triage.admit` before any worker call.",
                resumed=True,
            )
        if (
            score is not None
            and early_result is None
            and not saved.interrupts
            and (
                result.get("stop") in RELEASED_STOPS
                or (code := result.get("halt")) is not None
                and code not in RESUMABLE_HALTS
            )
        ):
            # Each scorer grades the finished run once, in the checkout, before release removes it (scorers.when).
            saved, result = _scored(graph, saver, config, result, score)
        final_status = None
        if early_result is None:
            try:
                current = checkpoint_state(saved.values)
                entry = (
                    _halt_entry(
                        graph, saver, saved, current, run.workspace, thread
                    ).restart
                    if current
                    else ""
                )
                final_status = _shown(result, saved, run.workspace, entry=entry)
            except (WorkspaceError, InvalidOutput) as exc:
                log(f"status not written: {exc}")
        if (
            result.get("stop") == "cancelled"
            and initial_snapshot.next
            and not initial_snapshot.interrupts
        ):
            _discard_pending_calls(initial_snapshot, journal, run.workspace)
        if result.get("stop") in RELEASED_STOPS and early_result is None:
            # A finished run's clean checkout is removed. A halted run keeps its checkout as evidence.
            heads = {
                head
                for head in (
                    result["run"].base_sha,
                    result.get("work", WorkState()).published_head,
                )
                if head
            }
            try:
                if (
                    isinstance(run.workspace, LiveWorkspace)
                    and (build := result.get("lane_build")) is not None
                ):
                    for lane, cursor in build.cursors.items():
                        work = cursor.work
                        if work.branch:
                            parent_branch = work.branch.removeprefix(
                                "foreman-lanes/"
                            ).removesuffix(f"/{lane}")
                            LaneWorkspace(run.workspace, parent_branch, lane).release(
                                {
                                    head
                                    for head in (work.attempt_head, work.published_head)
                                    if head
                                }
                            )
                if run.workspace.release(heads):
                    log(f"released {run.workspace.root}")
            except WorkspaceError as exc:
                log(f"checkout kept: {exc}")
        report(result)
        if early_status is not None:
            try:
                write_status(client, repo, issue, early_status)
            except ForgeError as exc:
                # The command's error output and its exit code are then the only report.
                log(f"status not written: GitHub {exc.answer}.\n{early_status.text}")
        elif final_status is not None:
            mirror(final_status)
        if early_result is None and result.get("stop") in ("blocked", Halt.not_ready):
            # Open prerequisites or a missing requirement leave the issue unadmitted, so a later Ready starts it fresh.
            # The status comment already names a missing requirement and its fix.
            saver.delete_thread(thread)
        return result
