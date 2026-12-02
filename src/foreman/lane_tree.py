"""Assemble checked Git trees by path ownership."""

import os
from collections.abc import Mapping, Sequence

from foreman.lane_workspace import confirmed_heads, lane_start
from foreman.lanes import BuildLane, LanePlan
from foreman.state import LaneBuild
from foreman.workspace import ImplementationRejected, LiveWorkspace, WorkspaceError


def assemble_tree(
    workspace: LiveWorkspace, base: str, sources: Sequence[tuple[BuildLane, str]]
) -> str:
    baseline = workspace.tree_entries(base)
    expected = baseline.copy()
    owners: dict[bytes, tuple[str, str]] = {}
    updates: dict[bytes, bytes | None] = {}
    for lane, head in sources:
        tip = workspace.tree_entries(head)
        for path in sorted(
            {os.fsencode(path) for item in lane.slices for path in item.files}
        ):
            if (owner := owners.setdefault(path, (lane.id, head))) != (lane.id, head):
                raise ImplementationRejected(
                    f"{os.fsdecode(path)} has conflicting owners {owner[0]} at {owner[1]} and {lane.id} at {head}."
                )
            updates[path] = tip.get(path)
    for path, entry in updates.items():
        if entry is None:
            expected.pop(path, None)
        else:
            expected[path] = entry

    for path in sorted(expected):
        parts = path.split(b"/")
        for end in range(1, len(parts)):
            ancestor = b"/".join(parts[:end])
            if ancestor in expected:
                first, second = (
                    owners.get(item, ("base", base))[1] for item in (ancestor, path)
                )
                raise ImplementationRejected(
                    f"{os.fsdecode(ancestor)} at {first} conflicts with {os.fsdecode(path)} at {second}."
                )

    delta = [
        b"0 " + b"0" * 40 + b"\t" + path + b"\0"
        for path in sorted(baseline.keys() - expected.keys())
    ]
    delta.extend(
        entry + b"\t" + path + b"\0"
        for path, entry in expected.items()
        if baseline.get(path) != entry
    )
    try:
        tree = workspace.write_tree(base, b"".join(delta))
    except WorkspaceError as exc:
        raise ImplementationRejected(
            f"Could not assemble base {base} with {', '.join(head for _, head in sources)}: {exc}"
        ) from exc
    actual = workspace.tree_entries(tree)
    if actual != expected:
        paths = sorted(
            path
            for path in actual.keys() | expected.keys()
            if actual.get(path) != expected.get(path)
        )
        changes = ", ".join(
            f"{os.fsdecode(path)} from {owners.get(path, ('base', base))[1]}"
            for path in paths
        )
        raise ImplementationRejected(
            f"The assembled tree differs from its inputs: {changes}."
        )
    return tree


def prerequisite_start(
    workspace: LiveWorkspace,
    base: str,
    plan: LanePlan,
    lane: BuildLane,
    confirmed: Mapping[int, str],
) -> str:
    pins = tuple(
        confirmed[item.issue] for item in lane.prerequisites if item.issue is not None
    )

    def assemble(parents: tuple[str, ...]) -> str:
        sources: list[tuple[BuildLane, str]] = []
        for owner in plan.lanes:
            visible = tuple(
                item
                for item in owner.slices
                if item.issue is not None
                and item.issue in confirmed
                and any(
                    workspace.contains_commit(pin, confirmed[item.issue])
                    for pin in parents
                )
            )
            if visible and (child := visible[-1].issue) is not None:
                sources.append((owner, confirmed[child]))
        tree = assemble_tree(workspace, base, sources)
        return workspace.commit_tree(
            tree, parents, "Foreman prerequisite merge", stable=True
        )

    return lane_start(workspace, base, pins, assemble=assemble)


def integration_sources(
    workspace: LiveWorkspace, base: str, plan: LanePlan, build: LaneBuild
) -> tuple[list[tuple[BuildLane, str]], dict[int, str]]:
    sources: list[tuple[BuildLane, str]] = []
    confirmed: dict[int, str] = {}
    for lane in plan.lanes:
        cursor = build.cursors[lane.id]
        head = cursor.work.published_head
        remote = workspace.remote_head(cursor.work.branch)
        if not head or remote != head:
            raise ImplementationRejected(
                f"Lane {lane.id} is at {remote}, expected confirmed tip {head}."
            )
        confirmed.update(confirmed_heads(workspace, base, lane, len(lane.slices), head))
        sources.append((lane, head))
    for lane, head in sources:
        initial = prerequisite_start(workspace, base, plan, lane, confirmed)
        parent = initial
        expected: list[tuple[str, str, str]] = []
        for item in lane.slices:
            assert item.issue is not None
            sha = confirmed[item.issue]
            if outside := workspace.changed_files(parent, sha).difference(item.files):
                raise ImplementationRejected(
                    f"Slice #{item.issue} at {sha} changed unowned paths from {parent}: {', '.join(sorted(outside))}."
                )
            expected.append((sha, parent, f"#{item.issue}"))
            parent = sha
        if workspace.slice_history(initial, head) != expected:
            raise ImplementationRejected(
                f"Lane {lane.id} at {head} differs from its confirmed slice prefix starting at {initial}."
            )
    return sources, confirmed
