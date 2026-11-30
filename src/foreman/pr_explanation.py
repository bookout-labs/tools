"""The section Foreman owns in a pull request body."""

from collections.abc import Iterable
from functools import partial
from html import escape
import json
import re
import shlex
from typing import TYPE_CHECKING

from pydantic import TypeAdapter, ValidationError
from typing_extensions import TypedDict

from foreman.redaction import redact
from foreman.workspace import Workspace, WorkspaceError

if TYPE_CHECKING:
    from foreman.state import DeliveryState

START = "<!-- foreman:pr-explanation -->"
END = "<!-- /foreman:pr-explanation -->"
SECTION = re.compile(rf"(?m)^{START}\n.*?^{END}$", re.DOTALL)
HEADINGS = ("What changed and why", "Where it changes the drawing", "How you can check it", "How to stop or reverse it")
HEADING = re.compile(r"^#{1,6} (" + "|".join(HEADINGS) + r")\s*$", re.MULTILINE)
BLUEPRINT = "docs/graph/blueprint"


class DrawingResult(TypedDict):
    stages: dict[str, str]
    unknown: list[str]


DRAWINGS = TypeAdapter(DrawingResult)
UNAVAILABLE = "Foreman could not determine stage ownership or generate the stage drawings for this revision."


def managed_section(body: str) -> str:
    sections = SECTION.findall(body.replace("\r\n", "\n"))
    return sections[0] if len(sections) == 1 else ""


def replace_section(body: str, section: str) -> str:
    body = body.replace("\r\n", "\n")
    if SECTION.search(body):
        before, after = SECTION.split(body, maxsplit=1)
        return before + section + SECTION.sub("", after)
    return f"{body.rstrip()}\n\n{section}"


def prose(text: str, *, allow_shas: Iterable[str] = ()) -> str:
    # Closing references and the managed markers belong to Foreman.
    return escape(redact(text.strip(), allow_shas=allow_shas), quote=False).replace("#", "&#35;")


def _implementation_sections(text: str) -> dict[str, str]:
    parts = HEADING.split(text.strip())
    sections = {name: body.strip() for name, body in zip(parts[1::2], parts[2::2], strict=True)}
    if not sections.get(HEADINGS[0]):
        sections[HEADINGS[0]] = parts[0].strip()
    return sections


def combine_implementations(texts: Iterable[str]) -> str:
    sections = [_implementation_sections(text) for text in texts]
    combined: list[str] = []
    for heading in HEADINGS:
        paragraphs = [section[heading] for section in sections if section.get(heading)]
        if paragraphs:
            combined.extend((f"### {heading}", *paragraphs))
    return "\n\n".join(combined)


def drawings(workspace: Workspace, repo: str, base: str, head: str, *, setup_base: str) -> str:
    if repo.casefold() != "bookout-labs/tools":
        return "This pull request changes no Foreman stage."
    allow_shas = (setup_base, base, head)
    try:
        paths = sorted(workspace.changed_files(base, head))
        output: list[str] = []
        invoke = shlex.join((f"{BLUEPRINT}/pr_drawings.py", base, json.dumps(paths)))
        command = ('python=python3; if [ -x .venv/bin/python ]; then python=.venv/bin/python; fi; '
                   f'PYTHONPATH=src "$python" {invoke}')
        exit_code = workspace.run(command, base=setup_base, log=output.append)
        if exit_code != 0:
            return UNAVAILABLE
        result = DRAWINGS.validate_json("".join(output))
        rendered: list[str] = []
        for stage, native in result["stages"].items():
            if not re.fullmatch(r"[a-z_]+", stage):
                continue
            path = "dispatch" if stage == "dispatch" else f"stages/{stage}"
            approved = workspace.tracked_file(base, f"{BLUEPRINT}/views/{path}.mmd")
            for label, revision, drawing in (
                ("Approved drawing", base, approved.decode() if approved is not None else ""),
                ("Drawing from checked code", head, native),
            ):
                source = redact(drawing, allow_shas=allow_shas).replace("`", "#96;").rstrip()
                block = f"```mermaid\n{source}\n```" if source else "Drawing unavailable."
                rendered.append(f"**{stage.title()} · {label} · `{redact(revision, allow_shas=allow_shas)}`**\n\n{block}")
    except (WorkspaceError, ValidationError, UnicodeError):
        return UNAVAILABLE
    if result["unknown"]:
        paths = ", ".join(prose(path, allow_shas=allow_shas) for path in result["unknown"])
        rendered.append(f"Foreman could not determine which stages own {paths}.")
    return "\n\n".join(rendered) or "This pull request changes no Foreman stage."


def explanation(state: "DeliveryState", workspace: Workspace) -> str:
    assert "work" in state
    work, target = state["work"], state["run"]
    head = work.head_sha
    assert head
    base = (work.base_merge.head if work.base_merge else None) or target.base_sha
    allow_shas = (target.base_sha, base, head)
    render_prose = partial(prose, allow_shas=allow_shas)
    sections = _implementation_sections(state.get("implementation", ""))
    why, where, proof, reverse = (render_prose(sections.get(name, "")) for name in HEADINGS)
    issue = f"[the cleared issue](https://github.com/{target.repo}/issues/{target.issue})" if target.issue else "the cleared issue"
    reason = render_prose(state["plan"].build_title(target.request))
    why = "\n\n".join(filter(None, (why, f"This work addresses {issue}. {reason}".rstrip())))
    where = "\n\n".join(filter(None, (where, drawings(workspace, target.repo, base, head, setup_base=target.base_sha))))
    proof = proof or "Foreman verified the repository checks at this revision. The builder supplied no success or failure example."
    reverse = reverse or ("Before merge, post a comment on the issue with `foreman stop` on its first line. "
                          "After merge, request a revert of this pull request.")
    return "\n\n".join((
        START, redact(f"Foreman checked revision `{head}` against base `{base}`.", allow_shas=allow_shas),
        *(f"### {heading}\n\n{paragraph}" for heading, paragraph in zip(HEADINGS, (why, where, proof, reverse), strict=True)),
        END,
    ))
