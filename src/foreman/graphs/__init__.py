"""The fixed catalog of Foreman run commands."""

from __future__ import annotations

from importlib import import_module
from importlib.util import find_spec
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from foreman.graphs.runtime import GraphCommand


_GRAPH_MODULES: dict[str, str | None] = {
    "delivery": None,
    "pr-review": "pr_review",
    "janitor": "janitor",
    "migration-guard": "migration_guard",
    "bug-repro": "bug_repro",
    "doc-sync": "doc_sync",
    "dep-upgrade": "dep_upgrade",
}


class GraphLookupError(ValueError):
    pass


class GraphLoadError(RuntimeError):
    pass


def load_graph(name: str) -> GraphCommand | None:
    """Resolve a shared command on demand. Delivery has its own runner."""
    if name not in _GRAPH_MODULES:
        names = ", ".join(sorted(_GRAPH_MODULES))
        raise GraphLookupError(f"unknown graph {name!r}. Available graphs: {names}")
    if (module_name := _GRAPH_MODULES[name]) is None:
        return None

    from foreman.graphs.runtime import GraphCommand

    qualified = f"{__name__}.{module_name}"
    try:
        module = import_module(qualified) if find_spec(qualified) is not None else None
    except Exception as exc:
        raise GraphLoadError(
            f"cannot load graph {name!r} ({type(exc).__name__})"
        ) from exc
    if module is None:
        raise GraphLookupError(
            f"the installed Foreman release does not include graph {name!r}"
        )
    command: object = getattr(module, "command", None)
    if not isinstance(command, GraphCommand) or not callable(command.run):
        raise GraphLoadError(f"graph {name!r} must export a command with a run method")
    return command
