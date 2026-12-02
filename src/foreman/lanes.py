"""The approved large-plan assignment and its exact write sets."""

from collections.abc import Sequence
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from itertools import accumulate
import re
import shlex
from typing import TYPE_CHECKING

from pydantic import Field, TypeAdapter, ValidationError
from typing_extensions import NotRequired, TypedDict

from foreman.contract import FOREMAN_DIRECTORY, protected
from foreman.contracts import Contract, InvalidOutput, Text

if TYPE_CHECKING:
    from foreman.stage_output import SliceRecord
    from foreman.state import DeliveryResult, DeliveryState
    from foreman.workspace import LargePlanIndex, Workspace


class LaneAssignment(Contract):
    id: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    slices: list[Text] = Field(min_length=1)


class IntegrationIndex(TypedDict):
    projection_check: Text
    generated_files: NotRequired[list[Text]]
    regenerate: NotRequired[Text]


@dataclass(frozen=True)
class Integration:
    # None selects the repository check; a tuple is the pinned launcher's argv.
    projection_check: tuple[str, ...] | None
    generated_files: tuple[str, ...]
    regenerate: tuple[str, ...] | None


@dataclass(frozen=True)
class LaneSlice:
    title: str
    files: tuple[str, ...]
    issue: int | None


@dataclass(frozen=True)
class BuildLane:
    id: str
    slices: tuple[LaneSlice, ...]
    prerequisites: tuple[LaneSlice, ...]


@dataclass(frozen=True)
class LanePlan:
    lanes: tuple[BuildLane, ...]
    integration: Integration


def launcher(
    command: str, field: str, workspace: "Workspace", base: str
) -> tuple[str, ...]:
    shell = shlex.shlex(command, posix=True, punctuation_chars=True)
    shell.whitespace_split, shell.commenters = True, ""
    try:
        words = tuple(shell)
    except ValueError as exc:
        raise InvalidOutput(
            f"integration.{field}: invalid launcher command: {exc}"
        ) from exc
    if (
        not words
        or "\n" in command
        or any(word and not word.strip(shell.punctuation_chars) for word in words)
    ):
        raise InvalidOutput(
            f"integration.{field} must be a single literal launcher command."
        )
    interpreter = re.fullmatch(
        r"(?:ba|da|z)?sh|python(?:3(?:\.\d+)?)?|node|ruby|perl", words[0]
    )
    position = 1 if interpreter else 0
    path = words[position].removeprefix("./") if len(words) > position else ""
    if (
        not path.startswith(f"{FOREMAN_DIRECTORY}/")
        or workspace.tracked_path(base, path) != "file"
    ):
        raise InvalidOutput(
            f"integration.{field} must invoke a literal tracked .foreman/ launcher at {base}."
        )
    return words


def check_ownership(
    workspace: "Workspace", base: str, verify_skill: str, owners: dict[str, str]
) -> None:
    key = workspace.filesystem_path_key()
    spellings: dict[str, str] = {}
    for path in owners:
        if ".git" in path.casefold().split("/") or protected(
            key(path), key(verify_skill)
        ):
            raise InvalidOutput(f"{path} is a protected path for {owners[path]}.")
        for prefix in accumulate(path.split("/"), lambda root, part: f"{root}/{part}"):
            other = spellings.setdefault(key(prefix), prefix)
            if other != prefix:
                raise InvalidOutput(
                    f"{prefix} aliases {other} on the execution filesystem."
                )
            if prefix != path and prefix in owners:
                raise InvalidOutput(
                    f"{prefix} and {path} cannot coexist in a Git tree."
                )
    for path, kind in workspace.tracked_entries(base).items():
        if (declared := spellings.get(key(path))) is not None:
            if declared != path:
                raise InvalidOutput(f"{declared} aliases {path} at the admitted base.")
            if path not in owners and kind != "directory":
                raise InvalidOutput(
                    f"{path} at the admitted base is not a directory for declared paths beneath it."
                )


def resolve_lanes(
    index: "LargePlanIndex",
    slices: Sequence["SliceRecord"],
    workspace: "Workspace",
    base: str,
    verify_skill: str,
    *,
    batch_issues: Sequence[int] = (),
) -> LanePlan | None:
    """Resolve checked slices in index order. The filed numbers follow the candidate's dependency order."""
    if "lanes" not in index:
        return None
    assignments = index["lanes"]
    numbers = (
        dict(zip((item["title"] for item in slices), batch_issues, strict=True))
        if batch_issues
        else {}
    )
    by_title = {
        item["title"]: LaneSlice(
            item["title"], tuple(item["files"]), numbers.get(item["title"])
        )
        for item in slices
    }
    dependencies = {item["title"]: set(item.get("depends_on", [])) for item in slices}
    lane_of: dict[str, str] = {}
    ids: set[str] = set()
    for lane in assignments:
        if lane.id in ids:
            raise InvalidOutput(f"Duplicate lane ID {lane.id}.")
        ids.add(lane.id)
        for title in lane.slices:
            if title not in by_title:
                raise InvalidOutput(f"Lane {lane.id} names unknown slice {title}.")
            if title in lane_of:
                raise InvalidOutput(
                    f"Slice {title} is assigned more than once ({lane_of[title]}, {lane.id})."
                )
            lane_of[title] = lane.id
    if missing := by_title.keys() - lane_of.keys():
        raise InvalidOutput(f"Unassigned slices: {', '.join(sorted(missing))}.")

    lanes: list[BuildLane] = []
    owners: dict[str, str] = {}
    for lane in assignments:
        earlier: set[str] = set()
        upstream: set[str] = set()
        for title in lane.slices:
            intra = {
                parent for parent in dependencies[title] if lane_of[parent] == lane.id
            }
            if late := intra - earlier:
                raise InvalidOutput(
                    f"Lane {lane.id}: {title} must follow {', '.join(sorted(late))}."
                )
            upstream.update(dependencies[title] - intra)
            earlier.add(title)
            if len(assignments) > 1:
                for path in by_title[title].files:
                    if (owner := owners.setdefault(path, lane.id)) != lane.id:
                        raise InvalidOutput(
                            f"{path} is owned by both lane {owner} and lane {lane.id}."
                        )
        dependencies[lane.slices[0]].update(upstream)
        for previous, title in zip(lane.slices, lane.slices[1:]):
            dependencies[title].add(previous)
        lanes.append(
            BuildLane(
                lane.id,
                tuple(by_title[title] for title in lane.slices),
                tuple(item for title, item in by_title.items() if title in upstream),
            )
        )
    if len(lanes) == 1:
        return None
    try:
        TopologicalSorter(
            {title: sorted(parents) for title, parents in dependencies.items()}
        ).prepare()
    except CycleError as exc:
        raise InvalidOutput("Lane-start cycle: " + " -> ".join(exc.args[1])) from exc
    try:
        raw = TypeAdapter(IntegrationIndex).validate_python(
            index.get("integration", {}), strict=True
        )
    except ValidationError as exc:
        raise InvalidOutput(
            f"Correct integration in the pinned plan index: {exc}"
        ) from exc
    projection = raw["projection_check"]
    check = (
        None
        if projection == "repository_check"
        else launcher(projection, "projection_check", workspace, base)
    )
    if "generated_files" in raw and "regenerate" not in raw:
        raise InvalidOutput(
            "integration.generated_files requires integration.regenerate."
        )
    regenerate = (
        launcher(raw["regenerate"], "regenerate", workspace, base)
        if "regenerate" in raw
        else None
    )
    generated = tuple(raw.get("generated_files", []))
    for path in generated:
        if path in owners:
            raise InvalidOutput(
                f"integration.generated_files reserves {path}, owned by lane {owners[path]}."
            )
        if workspace.tracked_path(base, path) != "file":
            raise InvalidOutput(
                f"integration.generated_files path {path} must be a tracked regular file at {base}."
            )
    check_ownership(
        workspace,
        base,
        verify_skill,
        {**owners, **dict.fromkeys(generated, "integration")},
    )
    return LanePlan(tuple(lanes), Integration(check, generated, regenerate))


def pinned_lanes(
    workspace: "Workspace", state: "DeliveryState | DeliveryResult"
) -> LanePlan | None:
    from foreman.workspace import LargePlan

    plan, run = state["plan"], state["run"]
    if (
        not plan.batch_issues
        or (selection := LargePlan.from_request(run.request)) is None
    ):
        return None
    index = selection.read(workspace, run.base_sha)
    return resolve_lanes(
        index,
        plan.build_slices,
        workspace,
        run.base_sha,
        state["checks"].verify_skill,
        batch_issues=plan.batch_issues,
    )
