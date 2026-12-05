"""The section Foreman owns in a pull request body."""

import json
import re
import shlex
from collections.abc import Callable, Iterable
from functools import partial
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
HEADINGS = (
    "What changed and why",
    "Where it changes the drawing",
    "How you can check it",
    "How to stop or reverse it",
)
HEADING = re.compile(
    r" {0,3}#{1,6}[ \t]+(" + "|".join(HEADINGS) + r")(?:[ \t]+#+)?[ \t]*"
)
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


_OPEN_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_CLOSE_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*$")
_LIST_ITEM = re.compile(r" {0,3}(?:[-+*]|[0-9]{1,9}[.)])( +|$)")
_BLANK_LINE = re.compile(r"(\n(?:[ \t]*\n)+)")
_BACKTICKS = re.compile(r"`+")
_PROSE_TOKEN = re.compile(
    r"(?:https?://|\]\()[^\s<>()]*(?:\([^\s<>()]*\)[^\s<>()]*)*|#(?=\d)|[<>]"
)
_PROSE_ESCAPES = {"#": "&#35;", "<": "&lt;", ">": "&gt;"}
_ESCAPED_START = START.replace("<", "&lt;").replace(">", "&gt;")
_ESCAPED_END = END.replace("<", "&lt;").replace(">", "&gt;")


class _FenceTracker:
    def __init__(self) -> None:
        self._indents = [0]
        self._marker: str | None = None

    @property
    def closing_line(self) -> str | None:
        return (
            " " * self._indents[-1] + self._marker if self._marker is not None else None
        )

    def consume(self, line: str) -> bool:
        expanded = line.expandtabs(4)
        content = expanded.lstrip(" ")
        if content:
            indent = len(expanded) - len(content)
            while indent < self._indents[-1]:
                self._indents.pop()
                self._marker = None
        if self._marker is not None:
            close = _CLOSE_FENCE.match(expanded[self._indents[-1] :])
            if close and close[1].startswith(self._marker):
                self._marker = None
            return True

        while item := _LIST_ITEM.match(expanded, self._indents[-1]):
            # Five or more spaces after a marker begin indented code within the item.
            padding = item.end() - item.start(1)
            self._indents.append(item.end() if 1 <= padding <= 4 else item.start(1) + 1)
        opening = _OPEN_FENCE.match(expanded[self._indents[-1] :])
        if opening and not (opening[1][0] == "`" and "`" in opening[2]):
            self._marker = opening[1]
        return self._marker is not None


def _escape_prose_text(text: str) -> str:
    return _PROSE_TOKEN.sub(
        lambda match: _PROSE_ESCAPES.get(match.group(), match.group()), text
    )


def _format_prose(block: str, transform: Callable[[str], str]) -> str:
    out: list[str] = []
    for index, part in enumerate(_BLANK_LINE.split(block)):
        if index % 2:
            out.append(part)
            continue
        cursor = pos = 0
        while pos < len(part):
            if part[pos] == "\\" and pos + 1 < len(part) and part[pos + 1] in "\\`":
                pos += 2
                continue
            if part[pos] != "`":
                pos += 1
                continue
            opened = _BACKTICKS.match(part, pos)
            assert opened is not None
            close = next(
                (
                    m.end()
                    for m in _BACKTICKS.finditer(part, opened.end())
                    if m.end() - m.start() == opened.end() - pos
                ),
                -1,
            )
            if close == -1:
                pos = opened.end()
                continue
            out.extend((transform(part[cursor:pos]), part[pos:close]))
            cursor = pos = close
        out.append(transform(part[cursor:]))
    return "".join(out)


def _rewrite_prose(text: str, transform: Callable[[str], str]) -> str:
    output: list[str] = []
    prose_lines: list[str] = []
    fences = _FenceTracker()
    for line in text.split("\n"):
        if fences.consume(line):
            if prose_lines:
                output.append(_format_prose("\n".join(prose_lines), transform))
                prose_lines.clear()
            output.append(line)
        else:
            prose_lines.append(line)
    if prose_lines:
        output.append(_format_prose("\n".join(prose_lines), transform))
    return "\n".join(output)


def prose(text: str, *, allow_shas: Iterable[str] = ()) -> str:
    # Closing references and the managed markers belong to Foreman.
    redacted = redact(text.strip(), allow_shas=allow_shas).replace("\r\n", "\n")
    return (
        _rewrite_prose(redacted, _escape_prose_text)
        .replace(START, _ESCAPED_START)
        .replace(END, _ESCAPED_END)
    )


def _implementation_sections(text: str) -> dict[str, str]:
    preamble: list[str] = []
    sections: dict[str, list[str]] = {}
    lines = preamble
    fences = _FenceTracker()
    for line in text.replace("\r\n", "\n").split("\n"):
        match = None if fences.consume(line) else HEADING.fullmatch(line)
        if match:
            lines = sections.setdefault(match[1], [])
            lines.append("")
        else:
            lines.append(line)
    if closing := fences.closing_line:
        lines.append(closing)
    parsed = {heading: "\n".join(body).strip() for heading, body in sections.items()}
    if not parsed.get(HEADINGS[0]):
        parsed[HEADINGS[0]] = "\n".join(preamble).strip()
    return parsed


_CLOSES_ISSUE = re.compile(
    r"\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)"
    r"(?=:?\s+(?:(?:[\w.-]+/[\w.-]+)?#|https://github\.com/[\w.-]+/[\w.-]+/issues/)\d+\b)",
    re.IGNORECASE,
)


def _neutralize_closures(text: str) -> str:
    def address(match: re.Match[str]) -> str:
        verb = match.group()
        replacement = {"s": "addresses", "d": "addressed"}.get(
            verb[-1].lower(), "address"
        )
        return replacement.capitalize() if verb[0].isupper() else replacement

    return _CLOSES_ISSUE.sub(address, text)


def combine_implementations(texts: Iterable[str]) -> str:
    sections = [_implementation_sections(text) for text in texts]
    combined: list[str] = []
    for heading in HEADINGS[:-1]:
        reports = [
            f"#### Slice report {number}\n\n{_rewrite_prose(section[heading], _neutralize_closures)}"
            for number, section in enumerate(sections, 1)
            if section.get(heading)
        ]
        if reports:
            combined.append(f"### {heading}")
            if heading == HEADINGS[2]:
                combined.append("These results describe individual slice revisions.")
            combined.extend(reports)
    return "\n\n".join(combined)


def drawings(
    workspace: Workspace, repo: str, base: str, head: str, *, setup_base: str
) -> str:
    if repo.casefold() != "bookout-labs/tools":
        return "This pull request changes no Foreman stage."
    allow_shas = (setup_base, base, head)
    try:
        paths = sorted(workspace.changed_files(base, head))
        output: list[str] = []
        invoke = shlex.join((f"{BLUEPRINT}/pr_drawings.py", base, json.dumps(paths)))
        command = (
            "python=python3; if [ -x .venv/bin/python ]; then python=.venv/bin/python; fi; "
            f'PYTHONPATH=src "$python" {invoke}'
        )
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
                (
                    "Approved drawing",
                    base,
                    approved.decode() if approved is not None else "",
                ),
                ("Drawing from checked code", head, native),
            ):
                source = (
                    redact(drawing, allow_shas=allow_shas).replace("`", "#96;").rstrip()
                )
                block = (
                    f"```mermaid\n{source}\n```" if source else "Drawing unavailable."
                )
                rendered.append(
                    f"**{stage.title()} · {label} · `{redact(revision, allow_shas=allow_shas)}`**\n\n{block}"
                )
    except (WorkspaceError, ValidationError, UnicodeError):
        return UNAVAILABLE
    if result["unknown"]:
        paths = ", ".join(
            prose(path, allow_shas=allow_shas) for path in result["unknown"]
        )
        rendered.append(f"Foreman could not determine which stages own {paths}.")
    return "\n\n".join(rendered) or "This pull request changes no Foreman stage."


def explanation(state: "DeliveryState", workspace: Workspace) -> str:
    assert "work" in state
    work, target = state["work"], state["run"]
    head = work.head_sha
    assert head
    base = state["checks"].candidate_base(target.base_sha)
    try:
        lines = f"The change adds or deletes {workspace.line_change_count(base, head)} text lines."
    except WorkspaceError:
        lines = "The changed line count is unavailable."
    allow_shas = (target.base_sha, base, head)
    render_prose = partial(prose, allow_shas=allow_shas)
    sections = _implementation_sections(state.get("implementation", ""))
    why, where, proof, reverse = (
        render_prose(sections.get(name, "")) for name in HEADINGS
    )
    issue = (
        f"[the cleared issue](https://github.com/{target.repo}/issues/{target.issue})"
        if target.issue
        else "the cleared issue"
    )
    reason = render_prose(state["plan"].build_title(target.request))
    why = "\n\n".join(
        filter(None, (why, f"This work addresses {issue}. {reason}".rstrip()))
    )
    where = "\n\n".join(
        filter(
            None,
            (
                where,
                drawings(
                    workspace, target.repo, base, head, setup_base=target.base_sha
                ),
            ),
        )
    )
    proof = (
        proof
        or "Foreman verified the repository checks at this revision. The builder supplied no success or failure example."
    )
    reverse = reverse or (
        "Before merge, post a comment on the issue with `foreman stop` on its first line. "
        "After merge, request a revert of this pull request."
    )
    return "\n\n".join(
        (
            START,
            redact(
                f"Foreman checked revision `{head}` against base `{base}`. {lines}",
                allow_shas=allow_shas,
            ),
            *(
                f"### {heading}\n\n{paragraph}"
                for heading, paragraph in zip(
                    HEADINGS, (why, where, proof, reverse), strict=True
                )
            ),
            END,
        )
    )
