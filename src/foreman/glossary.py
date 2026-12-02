"""Load the revision's glossary and check it against the declarations that own its names."""

from collections import Counter
from collections.abc import Hashable, Iterable, Mapping
from importlib.resources import files
import tomllib
from typing import Protocol, TypeGuard, get_args, get_type_hints

from langgraph.graph.state import CompiledStateGraph

from foreman._raw import is_dict, is_list
from foreman.delivery import shape
from foreman.github import RUN_LABELS, SLICE_LABEL, SMOKE_LABEL
from foreman.outcomes import HALTS
from foreman.stage_output import AttemptRecord, WorkKind
from foreman.stages import STAGES
from foreman.state import DeliveryGraphState


_DOMAINS = frozenset(
    {
        "halt",
        "stage",
        "contract",
        "node",
        "route",
        "work_kind",
        "attempt_outcome",
        "state",
        "issue_label",
    }
)


def _literals(annotation: object) -> Iterable[str]:
    args: tuple[object, ...] = get_args(annotation)
    if not args:
        raise ValueError(f"Missing glossary literal owner data for {annotation!r}")
    for arg in args:
        if isinstance(arg, str):
            yield arg
        else:
            yield from _literals(arg)


class _Branch(Protocol):
    @property
    def ends(self) -> Mapping[Hashable, str] | None: ...


class _GraphInventory(Protocol):
    @property
    def nodes(self) -> Mapping[str, object]: ...

    @property
    def branches(self) -> Mapping[str, Mapping[str, _Branch]]: ...


def _inventory() -> dict[str, set[str]]:
    delivery = shape()
    nodes, routes = set[str](), set[str]()
    for stage, child in [("", delivery), *delivery.get_subgraphs()]:
        if not issubclass(type(child), CompiledStateGraph):
            raise ValueError(f"Missing glossary graph owner data for {stage}")
        builder: _GraphInventory = getattr(child, "builder")
        if not builder.nodes:
            raise ValueError(
                f"Missing glossary graph owner data for {stage or 'delivery'}"
            )
        prefix = f"{stage}." if stage else ""
        nodes.update(f"{prefix}{name}" for name in builder.nodes)
        for source, branches in builder.branches.items():
            for branch in branches.values():
                if not branch.ends:
                    raise ValueError(
                        f"Missing glossary route owner data for {prefix}{source}"
                    )
                for label in branch.ends:
                    if not isinstance(label, str):
                        raise ValueError(
                            f"Non-string glossary route label at {prefix}{source}: {label!r}"
                        )
                    routes.add(f"{prefix}{source}.{label}")

    if not RUN_LABELS:
        raise ValueError("Missing glossary owner data for run labels")
    return {
        "halt": {halt.value for halt in HALTS},
        "stage": set(STAGES),
        "contract": {
            f"{row.output.__module__}.{row.output.__name__}"
            for row in STAGES.values()
            if row.output
        },
        "node": nodes,
        "route": routes,
        "work_kind": set(_literals(WorkKind)),
        "attempt_outcome": set(_literals(get_type_hints(AttemptRecord).get("outcome"))),
        "state": set(DeliveryGraphState.__annotations__),
        "issue_label": {*RUN_LABELS, SLICE_LABEL, SMOKE_LABEL},
    }


def _one_line(value: object) -> TypeGuard[str]:
    return (
        isinstance(value, str) and bool(value.strip()) and value.splitlines() == [value]
    )


def _qualified(value: object) -> TypeGuard[str]:
    if not _one_line(value):
        return False
    domain, _, name = value.partition(".")
    source, _, label = name.partition(".")
    return domain in _DOMAINS and (
        bool(source and label.strip())
        if domain == "route"
        else bool(name) and name == name.strip()
    )


def _validate_glossary(
    text: str, required: set[str] | None = None
) -> dict[str, object]:
    glossary: dict[str, object] = tomllib.loads(text)
    if not glossary:
        raise ValueError("The glossary has no terms.")
    owned, forbidden = Counter[str](), set[str]()
    for term, value in sorted(glossary.items()):
        if not _one_line(term) or not is_dict(value):
            raise ValueError(f"Malformed glossary row {term!r}")
        if unknown := sorted(
            str(key) for key in value.keys() - {"meaning", "code_names", "not"}
        ):
            raise ValueError(f"{term}: unknown fields {', '.join(unknown)}")
        if not _one_line(value.get("meaning")):
            raise ValueError(f"{term}: meaning must be a nonblank single line")
        for field in ("code_names", "not"):
            values = value.get(field, [] if field == "not" else None)
            if not is_list(values):
                raise ValueError(
                    f"{term}: {field} must be an array of qualified identifiers"
                )
            for name in values:
                if not _qualified(name):
                    raise ValueError(f"{term}: invalid {field} identifier {name!r}")
                if field == "not":
                    forbidden.add(name)
                else:
                    owned[name] += 1

    problems = (
        {}
        if required is None
        else {
            "missing": required - owned.keys(),
            "stale": owned.keys() - required,
        }
    )
    problems.update(
        {
            "duplicate ownership": {name for name, count in owned.items() if count > 1},
            "forbidden": forbidden & ((required or set()) | owned.keys()),
        }
    )
    if errors := [
        f"{kind}: {', '.join(sorted(names))}"
        for kind, names in problems.items()
        if names
    ]:
        raise ValueError("\n".join(errors))
    return glossary


def validate_glossary(text: str) -> dict[str, object]:
    inventory = _inventory()
    if empty := sorted(domain for domain, names in inventory.items() if not names):
        raise ValueError("Missing glossary owner data for " + ", ".join(empty))
    required = {
        f"{domain}.{name}" for domain, names in inventory.items() for name in names
    }
    return _validate_glossary(text, required)


def parse_glossary_proposal(text: str) -> dict[str, object]:
    # The candidate's owner declarations can differ from the running revision's inventory.
    return _validate_glossary(text)


def load_glossary() -> dict[str, object]:
    return _validate_glossary(
        files("foreman").joinpath("glossary.toml").read_text(encoding="utf-8")
    )
