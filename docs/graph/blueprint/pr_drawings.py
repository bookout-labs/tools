"""Render affected Foreman stages from the checked checkout for publication."""

from collections import defaultdict
import json
import sys

import yaml

if __package__:
    from .gen import (
        BLUEPRINT,
        ROOT,
        UniqueLoader,
        baseline_file,
        label,
        load_target,
        mermaid,
        stage_sources,
    )
    from .project_actual import SENTINELS, project
else:
    from gen import (
        BLUEPRINT,
        ROOT,
        UniqueLoader,
        baseline_file,
        label,
        load_target,
        mermaid,
        stage_sources,
    )
    from project_actual import SENTINELS, project


def render_affected(approved, checked, paths, project_graph):
    owners = defaultdict(set)
    contracts = {}
    for target in (approved, checked):
        stages = {**target["stages"], "dispatch": target["dispatch"]}
        contracts.update(stages)
        inventory, _, _, _, _ = stage_sources(target)
        for stage in stages:
            for path in inventory[stage]:
                owners[path].add(stage)
        for caller in target["dispatch"]["callers"]:
            for path in inventory["dispatch"]:
                owners[path].add(caller.split(".")[0])
    blueprint = BLUEPRINT.relative_to(ROOT).as_posix()
    for stage in contracts:
        drawing = "dispatch" if stage == "dispatch" else f"stages/{stage}"
        for extension in ("mmd", "svg"):
            owners[f"{blueprint}/views/{drawing}.{extension}"].add(stage)
    for path in ("target.yaml", "gen.py", "project_actual.py", "pr_drawings.py"):
        owners[f"{blueprint}/{path}"].update(contracts)
    affected = set().union(*(owners.get(path, ()) for path in paths))
    unknown = [
        path
        for path in paths
        if path.startswith(("src/foreman/", f"{blueprint}/prompts/"))
        and path not in owners
    ]
    drawings = {}
    if affected:
        snapshots = project_graph()["graph"]["subgraphs"]
        dispatch = next(
            (
                child
                for snapshot in snapshots.values()
                for child in snapshot["subgraphs"].values()
                if child["contract_id"] == "dispatch"
            ),
            None,
        )
        for stage in sorted(affected):
            snapshot = dispatch if stage == "dispatch" else snapshots.get(stage)
            if snapshot is None:
                drawings[stage] = ""
                continue
            steps = contracts[stage]["steps"]
            nodes = {
                name: (
                    {"__start__": "Enter stage", "__end__": "Leave stage"}.get(name)
                    or steps.get(name, {}).get("action", label(name)),
                    "terminal" if name in SENTINELS else "step",
                )
                for name in snapshot["nodes"]
            }
            edges = [
                (source, destination, label(route or ""))
                for origin, destination, route, _ in snapshot["edges"]
                + snapshot["inferred_edges"]
                for source in (origin if isinstance(origin, list) else [origin])
            ]
            drawings[stage] = mermaid(nodes, edges)
    return {"stages": drawings, "unknown": unknown}


def main(base, paths):
    source = baseline_file(
        ROOT, base, (BLUEPRINT / "target.yaml").relative_to(ROOT).as_posix()
    )
    if source is None:
        return 1
    approved = yaml.load(source, Loader=UniqueLoader)
    print(
        json.dumps(render_affected(approved, load_target(), json.loads(paths), project))
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
