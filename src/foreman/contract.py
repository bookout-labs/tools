"""The target repository's contract file, parsed strictly (target.yaml target_contract)."""

import os
import re
import subprocess
from collections.abc import Hashable
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal, Protocol

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
)
from typing_extensions import override

from foreman.check_output import CheckEvidence, check_reports
from foreman.process_group import owned_group

if TYPE_CHECKING:
    from foreman.container import CheckLog
    from foreman.workspace import Workspace

FOREMAN_DIRECTORY = ".foreman"
CONTRACT_PATH = f"{FOREMAN_DIRECTORY}/contract.yaml"
# GitHub runs a PR's own workflow version, so a change under this directory is never built by Foreman (protected_rule).
WORKFLOWS_PATH = ".github/workflows"


def under_directory(path: str, directory: str) -> bool:
    return path == directory or path.startswith(f"{directory}/")


def verify_directory(verify_skill: str) -> str:
    return verify_skill.rpartition("/")[0]


def protected(path: str, verify_skill: str) -> bool:
    """Whether a path is protected by the contract (accepted tests are tracked separately)."""
    directory = verify_directory(verify_skill)
    return (
        under_directory(path, FOREMAN_DIRECTORY)
        or under_directory(path, WORKFLOWS_PATH)
        or path == verify_skill
        or bool(directory and under_directory(path, directory))
    )


class ContractError(ValueError):
    """The contract file does not parse or validate. The message names each problem."""


def _command(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be empty")
    return value


def _relative_path(value: str) -> str:
    # rules.paths: a relative path inside the checkout, with no traversal.
    if (
        not value.strip()
        or value.startswith("/")
        or "\\" in value
        or "\0" in value
        or any(part in {"", ".", ".."} for part in value.split("/"))
    ):
        raise ValueError(
            "must be a relative path inside the checkout, with no blank, '.', '..' or empty parts"
        )
    return value


def _repository(value: str) -> str:
    # OWNER/NAME in GitHub's ASCII name characters. A '.' or '..' segment would leave the checkout it names.
    if not re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", value) or any(
        part in {".", ".."} for part in value.split("/")
    ):
        raise ValueError(
            "must be OWNER/NAME in letters, digits, '.', '_' and '-', with no '.' or '..' part"
        )
    return value


Command = Annotated[str, AfterValidator(_command)]
RelativePath = Annotated[str, AfterValidator(_relative_path)]
Seconds = Annotated[int, Field(gt=0)]


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class Start(_Strict):
    command: Command
    health: Command
    timeout_seconds: Seconds


class RelatedRepository(_Strict):
    # The contract pins no commit: admission pins each one, so a commit or sha key is an unknown key.
    repository: Annotated[str, AfterValidator(_repository)]
    start: Command
    health: Command
    timeout_seconds: Seconds


class Mutation(_Strict):
    """The pinned mutation tool (item 15). Foreman gives the command the sampled changed lines on standard input, one
    path:line per line. For each mutation it makes, the command prints one JSON line {"line": "path:line", "id": ..., "result":
    "killed" or "survived"}, with an id the tool keeps the same across runs."""

    command: Command
    sample_cap: Annotated[int, Field(gt=0)]


class ProductionCheck(_Strict):
    command: Command
    not_deployed_exit: Annotated[int, Field(ge=1, le=255)]
    timeout_seconds: Seconds


class Contract(_Strict):
    """A field without a default becomes required in the slice that first uses it. A field with one stays optional."""

    check: Command
    check_uses_git_history: bool = False
    red_check: Command | None = None
    check_timeout_seconds: Seconds = 1800
    verify_skill: RelativePath
    test_report: RelativePath | Annotated[list[RelativePath], Field(min_length=1)]
    image: Command
    setup: list[Command]
    network: Literal["setup", "run"] = "setup"
    # A repository with no app names no start.
    start: Start | None = None
    related_repositories: list[RelatedRepository] = []
    secrets: list[Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9_]*$")]]
    mutation: Mutation
    production_check: ProductionCheck

    @property
    def reports(self) -> list[str]:
        """The JUnit XML reports the check writes, as a list."""
        return (
            [self.test_report]
            if isinstance(self.test_report, str)
            else self.test_report
        )


class _Constructor(Protocol):
    # PyYAML's stubs leave construct_object's node untyped, so the loader names the signature it calls.
    def construct_object(self, node: yaml.Node, deep: bool = False) -> object: ...


def _construct(constructor: _Constructor, node: yaml.Node, deep: bool) -> object:
    return constructor.construct_object(node, deep)


class _ContractLoader(yaml.SafeLoader):
    """Loads each mapping key as written. YAML keeps the last of two equal keys and folds a merge key's mapping in,
    so the load names a repeated key and refuses a merge key, and every key reaches the strict model."""

    @override
    def construct_mapping(
        self, node: yaml.Node, deep: bool = False
    ) -> dict[Hashable, object]:
        # A !!map tag on a scalar or sequence reaches here too, so the node's kind is checked first.
        if not isinstance(node, yaml.MappingNode):
            raise ContractError(
                f"a {node.tag} value at line {node.start_mark.line + 1} is not a mapping"
            )
        mapping: dict[Hashable, object] = {}
        for key_node, value_node in node.value:
            line = key_node.start_mark.line + 1
            if key_node.tag == "tag:yaml.org,2002:merge":
                raise ContractError(f"merge key '<<' at line {line} is not allowed")
            key = _construct(self, key_node, deep)
            if not isinstance(key, Hashable):
                raise ContractError(f"key at line {line} is not a scalar")
            if key in mapping:
                raise ContractError(f"duplicate key {key!r} at line {line}")
            mapping[key] = _construct(self, value_node, deep)
        return mapping


def parse_contract(text: bytes) -> Contract:
    try:
        raw: object = yaml.load(text.decode("utf-8"), Loader=_ContractLoader)
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ContractError(f"is not valid UTF-8 YAML: {exc}") from exc
    try:
        return Contract.model_validate(raw)
    except ValidationError as exc:
        raise ContractError(
            "; ".join(
                f"{'.'.join(map(str, error['loc'])) or 'the file'}: {error['msg']}"
                for error in exc.errors()
            )
        ) from exc


def check_red(
    workspace: "Workspace", *, base: str, log: "CheckLog | None"
) -> tuple[str | None, CheckEvidence]:
    text = workspace.tracked_file(base, CONTRACT_PATH)
    contract = parse_contract(text) if text is not None else None
    if contract is None or contract.red_check is None:
        return None, workspace.check(base=base, log=log)
    command = contract.red_check
    workspace.prepare_container(base=base, log=log)
    return command, check_reports(
        workspace.root,
        contract.reports,
        lambda: workspace.run(command, base=base, log=log),
    )


def run_production_check(
    check: ProductionCheck, commit: str, cwd: Path
) -> tuple[int | None, str]:
    """The production check's exit for the commit, None when it did not end within timeout_seconds, and its output. It runs
    on the Foreman host with the commit as its argument and no environment but PATH, so no credential reaches it."""
    with owned_group(
        ["sh", "-c", check.command, "production_check", commit],
        cwd=cwd,
        env={"PATH": os.environ.get("PATH", os.defpath)},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    ) as process:
        try:
            output, _ = process.communicate(timeout=check.timeout_seconds)
        except subprocess.TimeoutExpired:
            return None, f"did not end within {check.timeout_seconds} seconds"
    return process.returncode, output
