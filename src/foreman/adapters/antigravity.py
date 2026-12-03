"""Run one Antigravity CLI turn inside a Seatbelt sandbox and read its stream-json result."""

import json
import os
import platform
import re
import shutil
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

import foreman
from foreman._raw import is_dict
from foreman.adapters import (
    SESSION_ID_PATTERN,
    Call,
    CapabilityUnavailable,
    NativeUsage,
    NativeUsageTokens,
    Outcome,
    OutcomeKind,
    Usage,
    build_outcome,
    less,
)
from foreman.config import ModelSpec
from foreman.redaction import redact

EVENT = TypeAdapter(dict[str, object])
QUOTA_CODES = ("QUOTA_EXHAUSTED", "MODEL_CAPACITY_EXHAUSTED")
EXEC_PERMISSION = "mcp(foreman/exec)"
DENY_BASE = ("command(*)", "read_url(*)", "execute_url(*)")
TOKEN_RELATIVE_PATH = Path(".gemini") / "antigravity-cli" / "antigravity-oauth-token"
ISOLATED_HOME_NAME = "antigravity-home"
SETTINGS_NAME = "antigravity-settings.json"
PROFILE_NAME = "antigravity-sandbox.sb"
DENIED_ROOTS = (
    "/Users",
    "/tmp",
    "/private/tmp",
    "/var/folders",
    "/private/var/folders",
)
MAX_SYMLINK_HOPS = 40


class DeniedAction(BaseModel):
    model_config = ConfigDict(strict=True)
    action: str
    display_name: str = ""


DENIED_ACTIONS = TypeAdapter(list[DeniedAction])


def _both(paths: Iterable[Path]) -> list[str]:
    """Each path as given and as resolved, so allow and deny rules hold across symlinks."""
    return list(
        dict.fromkeys(
            str(form) for path in paths for form in (path.absolute(), path.resolve())
        )
    )


def _symlink_chain(paths: Iterable[Path]) -> list[str]:
    """Each path as given, every intermediate symlink hop (directory or leaf), and its resolved target."""
    collected: list[str] = []
    for path in paths:
        absolute = path.absolute()
        collected.append(str(absolute))
        current = Path(absolute.anchor or "/")
        pending = list(absolute.parts[1:])
        seen: set[tuple[Path, tuple[str, ...]]] = set()
        hops = 0
        while pending:
            part = pending.pop(0)
            if part in ("", "."):
                continue
            if part == "..":
                current = current.parent
                continue
            candidate = current / part
            if candidate.is_symlink():
                collected.append(str(candidate))
                state = (candidate, tuple(pending))
                if state in seen or hops >= MAX_SYMLINK_HOPS:
                    break
                seen.add(state)
                hops += 1
                try:
                    target = Path(os.readlink(candidate))
                except OSError:
                    break
                if target.is_absolute():
                    current = Path(target.anchor or "/")
                    pending = [*target.parts[1:], *pending]
                else:
                    pending = [*target.parts, *pending]
            else:
                current = candidate
        else:
            collected.append(str(current))
    return list(dict.fromkeys(collected))


def _sbpl_quote(path: str) -> str:
    if any(ch in path for ch in ("\x00", "\n", "\r")):
        raise CapabilityUnavailable(
            f"Antigravity: unsupported control character in sandbox path: {path!r}"
        )
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def resolve_sandbox_exec() -> Path:
    if platform.system() != "Darwin":
        raise CapabilityUnavailable(
            f"Antigravity on {platform.system()}: macOS sandbox-exec is required to isolate host config and workspace boundaries"
        )
    found = shutil.which("sandbox-exec")
    if found is None:
        raise CapabilityUnavailable(
            "Antigravity: sandbox-exec executable is unavailable"
        )
    return Path(found)


def resolve_binary() -> Path:
    configured = os.environ.get("FOREMAN_ANTIGRAVITY_BIN")
    if configured:
        resolved = shutil.which(configured)
        if resolved is None:
            raise CapabilityUnavailable(
                f"Antigravity: FOREMAN_ANTIGRAVITY_BIN is not an executable: {configured}"
            )
        return Path(resolved)
    found = shutil.which("antigravity") or shutil.which("agy")
    if found is None:
        raise CapabilityUnavailable(
            "Antigravity CLI executable is unavailable (set FOREMAN_ANTIGRAVITY_BIN or install antigravity/agy)"
        )
    return Path(found)


def resolve_token_file() -> Path:
    configured = os.environ.get("FOREMAN_ANTIGRAVITY_TOKEN_FILE")
    path = (
        Path(configured).expanduser()
        if configured
        else Path.home() / TOKEN_RELATIVE_PATH
    )
    try:
        info = path.stat()
    except OSError as exc:
        raise CapabilityUnavailable(
            "Antigravity OAuth token file is unavailable "
            "(set FOREMAN_ANTIGRAVITY_TOKEN_FILE or log in to create ~/.gemini/antigravity-cli/antigravity-oauth-token)"
        ) from exc
    if not path.is_file() or info.st_size <= 0 or not os.access(path, os.R_OK):
        raise CapabilityUnavailable(
            "Antigravity OAuth token file is empty or unreadable"
        )
    return path


def _docker_endpoint(real_home: Path) -> tuple[str | None, Path | None]:
    """Resolve the Docker daemon endpoint before switching HOME to the isolated temp dir."""
    env_host = os.environ.get("DOCKER_HOST")
    if env_host:
        sock = (
            Path(env_host.removeprefix("unix://"))
            if env_host.startswith("unix://")
            else None
        )
        return env_host, sock
    config_file = real_home / ".docker" / "config.json"
    try:
        config = EVENT.validate_json(config_file.read_text(encoding="utf-8"))
        context = config.get("currentContext")
    except (OSError, ValidationError):
        context = None
    if isinstance(context, str) and context and context != "default":
        meta_dir = real_home / ".docker" / "contexts" / "meta"
        if meta_dir.is_dir():
            for meta in meta_dir.glob("*/meta.json"):
                try:
                    data = EVENT.validate_json(meta.read_text(encoding="utf-8"))
                except (OSError, ValidationError):
                    continue
                if data.get("Name") != context:
                    continue
                endpoints = data.get("Endpoints")
                if is_dict(endpoints) and is_dict(docker := endpoints.get("docker")):
                    host = docker.get("Host")
                    if isinstance(host, str) and host:
                        sock = (
                            Path(host.removeprefix("unix://"))
                            if host.startswith("unix://")
                            else None
                        )
                        return host, sock
    for candidate in (
        Path("/var/run/docker.sock"),
        real_home / ".docker" / "run" / "docker.sock",
        real_home / ".orbstack" / "run" / "docker.sock",
        real_home / ".colima" / "default" / "docker.sock",
    ):
        if candidate.exists():
            return f"unix://{candidate}", candidate
    return None, None


def _python_exec_roots() -> list[Path]:
    executable = Path(sys.executable)
    foreman_file = Path(foreman.__file__)
    return [
        executable.parent,
        executable.resolve().parent,
        Path(sys.prefix),
        Path(sys.base_prefix),
        foreman_file.parent.parent,
        foreman_file.resolve().parent.parent,
    ]


def _session_store(root: Path | None, session_id: str | None) -> Path | None:
    if (
        root is None
        or session_id is None
        or not re.fullmatch(SESSION_ID_PATTERN, session_id)
    ):
        return None
    store = root / session_id
    if root.is_symlink() or store.is_symlink():
        return None
    return store


def _conversation_db(root: Path, session_id: str) -> Path | None:
    db = root / "conversations" / f"{session_id}.db"
    if any(path.is_symlink() for path in (root, db.parent, db)) or not db.is_file():
        return None
    return db


def _resume_db(call: Call) -> Path | None:
    store = _session_store(call.session_dir, call.resume["id"] if call.resume else None)
    return _conversation_db(store, store.name) if store is not None else None


def _workdir(call: Call) -> Path:
    return call.workdir or (
        call.route.workdir if call.route is not None else Path.cwd().absolute()
    )


def _turn_directory(call: Call) -> Path:
    if call.host_temp_dir is not None:
        return call.host_temp_dir
    # A direct caller's attempt directory can be under the mounted scratch root. Start beside the checkout.
    workdir = _workdir(call)
    checkout = call.route.workdir if call.route is not None else workdir
    parent = checkout.resolve().parent
    for path in (workdir, call.scratch, *call.git_dirs, *call.read_roots):
        root = path.resolve()
        if parent.is_relative_to(root):
            parent = root.parent
    return (
        parent
        / f"foreman-antigravity-{sha256(os.fsencode(call.temp_dir.absolute())).hexdigest()}"
    )


def _ignore_brain_entries(folder: str, names: list[str]) -> list[str]:
    ignored: list[str] = []
    for name in names:
        path = Path(folder) / name
        if (
            name in {TOKEN_RELATIVE_PATH.name, "builtin", "log", "presence"}
            or path.is_symlink()
            or not (path.is_file() or path.is_dir())
        ):
            ignored.append(name)
    return ignored


def _copy_conversation(db: Path, dest: Path) -> None:
    source = db.parent.parent
    (dest / "conversations").mkdir(parents=True, exist_ok=True)
    for database in (db, source / "conversation_summaries.db"):
        for name in (database.name, f"{database.name}-wal", f"{database.name}-journal"):
            path = database.with_name(name)
            if not path.is_symlink() and path.is_file():
                shutil.copyfile(path, dest / path.relative_to(source))
    brain = source / "brain" / db.stem
    if not brain.parent.is_symlink() and not brain.is_symlink() and brain.is_dir():
        shutil.copytree(brain, dest / "brain" / db.stem, ignore=_ignore_brain_entries)


def _save_conversation(
    home: Path, session_dir: Path | None, session_id: str | None
) -> None:
    store = _session_store(session_dir, session_id)
    cli_dir = home / TOKEN_RELATIVE_PATH.parent
    if store is None or home.is_symlink() or cli_dir.parent.is_symlink():
        return
    if (db := _conversation_db(cli_dir, store.name)) is None:
        return
    store.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with TemporaryDirectory(dir=store.parent) as pending:
        snapshot = Path(pending) / "conversation"
        _copy_conversation(db, snapshot)
        if store.exists():
            shutil.rmtree(store)
        snapshot.replace(store)


def _stage_home(
    call: Call, isolated_home: Path, token_source: Path, docker_host: str | None
) -> None:
    config_dir = isolated_home / ".gemini" / "config"
    cli_dir = isolated_home / ".gemini" / "antigravity-cli"
    config_dir.mkdir(parents=True, exist_ok=True)
    cli_dir.mkdir(parents=True, exist_ok=True)
    try:
        token_bytes = token_source.read_bytes()
    except OSError as exc:
        raise CapabilityUnavailable(
            "Antigravity OAuth token file is unreadable"
        ) from exc
    if not token_bytes:
        raise CapabilityUnavailable("Antigravity OAuth token file is empty")
    token_dest = cli_dir / "antigravity-oauth-token"
    fd = os.open(token_dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, token_bytes)
    finally:
        os.close(fd)
    os.chmod(token_dest, 0o600)
    (config_dir / "hooks.json").write_text("{}", encoding="utf-8")
    if call.shell:
        assert call.route is not None
        server = dict(call.route.server())
        if docker_host is not None:
            server["env"] = {"DOCKER_HOST": docker_host}
        mcp_config: dict[str, object] = {"mcpServers": {"foreman": server}}
    else:
        mcp_config = {"mcpServers": {}}
    (config_dir / "mcp_config.json").write_text(
        json.dumps(mcp_config), encoding="utf-8"
    )


def _build_settings(
    call: Call, workdir: Path, isolated_home: Path
) -> dict[str, object]:
    allow: list[str] = [
        f"read_file({path})"
        for path in _both((workdir, call.scratch, *call.read_roots, *call.git_dirs))
    ]
    isolated_state = _both(
        (
            isolated_home / ".gemini" / "antigravity-cli",
            isolated_home / ".gemini" / "config",
        )
    )
    deny: list[str] = [
        *(f"read_file({path})" for path in isolated_state),
        *(f"write_file({path})" for path in isolated_state),
    ]
    if call.shell:
        allow.append(EXEC_PERMISSION)
    if call.edit:
        allow.extend(f"write_file({path})" for path in _both((workdir, call.scratch)))
        git_deny = (*call.git_dirs, workdir / ".git")
        deny.extend(
            f"write_file({path})" for path in _both((*git_deny, *call.read_roots))
        )
    else:
        deny.append("write_file(*)")
    deny.extend(DENY_BASE)
    if not call.shell:
        deny.append("mcp(*)")
    return {
        "agentMode": "",
        "toolPermission": "request-review",
        "allowNonWorkspaceAccess": True,
        "enableTerminalSandbox": True,
        "permissions": {
            "allow": allow,
            "ask": [],
            "deny": deny,
        },
    }


def _ancestors(paths: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    for raw in paths:
        cur = Path(raw).parent
        while cur != cur.parent:
            seen.add(str(cur))
            cur = cur.parent
    return sorted(seen)


def _build_seatbelt_profile(
    *,
    real_home: Path,
    isolated_home: Path,
    workdir: Path,
    call: Call,
    binary: Path,
    settings_path: Path,
    docker_sock: Path | None,
) -> str:
    rw_paths: list[Path] = [
        isolated_home,
        call.scratch,
        *((workdir,) if call.edit else ()),
    ]
    rw_subpaths = _both(rw_paths)
    ro_paths: list[Path] = [
        *([] if call.edit else [workdir]),
        *call.read_roots,
        *call.git_dirs,
    ]
    if call.shell:
        ro_paths.extend(_python_exec_roots())
    ro_subpaths = _both(ro_paths)
    subpaths = set(rw_subpaths) | set(ro_subpaths)
    docker_chain = _symlink_chain((docker_sock,)) if docker_sock is not None else []
    literal_paths: list[Path] = [settings_path]
    if call.shell:
        literal_paths.extend((Path(sys.executable), Path(foreman.__file__)))
    ro_literals = list(
        dict.fromkeys(
            (
                *_symlink_chain(literal_paths),
                *docker_chain,
                *(
                    path
                    for path in _symlink_chain((*rw_paths, *ro_paths))
                    if path not in subpaths
                ),
            )
        )
    )
    rw_literals = (
        list(dict.fromkeys((docker_chain[0], docker_chain[-1]))) if docker_chain else []
    )
    ancestors = _ancestors((*rw_subpaths, *ro_subpaths, *ro_literals))
    binary_literals = _symlink_chain((binary,))
    binary_ancestors = _ancestors(binary_literals)

    denied_write_subpaths = _both(
        (*call.git_dirs, workdir / ".git", *call.read_roots, settings_path)
    )
    repo_roots = (workdir, *call.read_roots)
    denied_both_subpaths = _both(
        (
            real_home / ".gemini",
            real_home / ".t3" / "userdata",
            *((call.session_dir,) if call.session_dir is not None else ()),
            *(
                root / ".agents" / name
                for root in repo_roots
                for name in ("hooks.json", "mcp_config.json")
            ),
        )
    )

    def block(action: str, entries: list[str]) -> str:
        if not entries:
            return ""
        joined = "\n".join(f"      {entry}" for entry in entries)
        return f"({action}\n{joined})"

    sections = [
        "(version 1)",
        "(allow default)",
        # Keep OAuth refresh on the staged token file without a Keychain dialog.
        *(
            f"(deny process-exec (literal {_sbpl_quote(path)}))"
            for path in _both((Path("/usr/bin/security"),))
        ),
        block(
            "deny file-read* file-write*",
            [f"(subpath {_sbpl_quote(root)})" for root in DENIED_ROOTS],
        ),
        block(
            "allow file-read-metadata",
            [f"(literal {_sbpl_quote(path)})" for path in ancestors],
        ),
        block(
            "allow file-read*",
            [
                *(f"(subpath {_sbpl_quote(path)})" for path in ro_subpaths),
                *(f"(literal {_sbpl_quote(path)})" for path in ro_literals),
            ],
        ),
        block(
            "allow file-read* file-write*",
            [f"(subpath {_sbpl_quote(path)})" for path in rw_subpaths],
        ),
        block(
            "allow file-write-data",
            [f"(literal {_sbpl_quote(path)})" for path in rw_literals],
        ),
        # Final denies always override earlier allows for git dirs, read roots, host state, and repo hook/MCP configs.
        block(
            "deny file-write*",
            [f"(subpath {_sbpl_quote(path)})" for path in denied_write_subpaths],
        ),
        block(
            "deny file-read* file-write*",
            [f"(subpath {_sbpl_quote(path)})" for path in denied_both_subpaths],
        ),
        # Re-allow only the literal CLI binary and ancestor metadata traversal when it lives under a denied host tree.
        block(
            "allow file-read-metadata",
            [f"(literal {_sbpl_quote(path)})" for path in binary_ancestors],
        ),
        block(
            "allow file-read*",
            [f"(literal {_sbpl_quote(path)})" for path in binary_literals],
        ),
    ]
    return "\n".join(section for section in sections if section) + "\n"


def read_usage(report: object) -> Usage | None:
    if not is_dict(report):
        return None
    cache_read = report.get("cache_read_tokens")
    cache_creation = report.get("cache_creation_tokens", 0)
    try:
        usage = Usage.model_validate(
            {
                "input_tokens": report.get("input_tokens"),
                "output_tokens": report.get("output_tokens"),
                "cache_read_input_tokens": cache_read,
                "cache_creation_input_tokens": cache_creation,
            }
        )
    except ValidationError:
        return None
    if usage.cache_read_input_tokens is None:
        return None
    return usage


def _extract_error(value: object) -> tuple[str, list[str]]:
    codes: list[str] = []
    if isinstance(value, str):
        return value, codes
    if is_dict(value):
        code = value.get("code")
        message = value.get("message")
        if isinstance(code, str) and code:
            codes.append(code)
        parts = [part for part in (code, message) if isinstance(part, str) and part]
        return ": ".join(parts), codes
    return "", codes


def _has_quota_code(text: str, codes: Iterable[str]) -> bool:
    return any(code in QUOTA_CODES for code in codes) or any(
        code in text for code in QUOTA_CODES
    )


def _is_exec_denial(denial: DeniedAction) -> bool:
    action = denial.action.lower()
    display = denial.display_name.lower()
    return (
        action in {"call_mcp_tool", "mcp", EXEC_PERMISSION}
        or action.startswith("mcp(")
        or "foreman" in action
        or "foreman" in display
    )


@dataclass
class AntigravityTurn:
    session_id: str | None = None
    model: str | None = None
    has_result: bool = False
    status: str | None = None
    finished_reason: str | None = None
    response: str = ""
    raw_structured_output: object = None
    has_structured_output: bool = False
    raw_denied_actions: object = None
    has_denied_actions: bool = False
    usage: Usage | None = None
    result_error: str = ""
    stream_error: str = ""
    error_codes: list[str] = field(default_factory=list[str])
    worked: bool = False

    def record(self, event: dict[str, object]) -> None:
        if isinstance(cid := event.get("conversation_id"), str) and cid:
            self.session_id = cid
        kind = event.get("event")
        if kind == "init" and is_dict(init := event.get("init")):
            if isinstance(model := init.get("model"), str) and model:
                self.model = model
        elif kind == "step_update" and is_dict(step := event.get("step_update")):
            if isinstance(cid := step.get("conversation_id"), str) and cid:
                self.session_id = cid
            if step.get("step_type") in {"agent_response", "tool"}:
                self.worked = True
        elif kind == "error":
            text, codes = _extract_error(event.get("error"))
            if not text and isinstance(msg := event.get("message"), str):
                text = msg
            if isinstance(code := event.get("error_code"), str) and code:
                codes.append(code)
            if text:
                self.stream_error = text
            self.error_codes.extend(codes)
        elif kind == "result" and is_dict(result := event.get("result")):
            self.has_result = True
            if isinstance(cid := result.get("conversation_id"), str) and cid:
                self.session_id = cid
            self.status = (
                status if isinstance(status := result.get("status"), str) else None
            )
            self.finished_reason = (
                reason
                if isinstance(reason := result.get("finished_reason"), str) and reason
                else None
            )
            self.response = (
                response if isinstance(response := result.get("response"), str) else ""
            )
            self.has_structured_output = (
                "structured_output" in result
                and result["structured_output"] is not None
            )
            self.raw_structured_output = result.get("structured_output")
            self.has_denied_actions = (
                "denied_actions" in result and result["denied_actions"] is not None
            )
            self.raw_denied_actions = result.get("denied_actions")
            self.usage = read_usage(result.get("usage"))
            text, codes = _extract_error(result.get("error"))
            if isinstance(code := result.get("error_code"), str) and code:
                codes.append(code)
            if text:
                self.result_error = text
            self.error_codes.extend(codes)


@dataclass(frozen=True)
class AntigravityAdapter:
    model: ModelSpec
    env: ClassVar[Mapping[str, str]] = {"AGY_CLI_DISABLE_AUTO_UPDATE": "true"}

    @staticmethod
    def available() -> bool:
        try:
            resolve_sandbox_exec()
            resolve_binary()
            resolve_token_file()
        except CapabilityUnavailable:
            return False
        return True

    def command(self, call: Call) -> list[str]:
        sandbox_exec = resolve_sandbox_exec()
        binary = resolve_binary()
        token_source = resolve_token_file()
        if call.shell and call.route is None:
            raise CapabilityUnavailable(
                "Antigravity: the call has no attempt container to run its commands in"
            )
        workdir = _workdir(call)
        real_home = Path.home()
        docker_host, docker_sock = (
            _docker_endpoint(real_home) if call.shell else (None, None)
        )
        directory = _turn_directory(call)
        if call.host_temp_dir is None:
            directory.mkdir(mode=0o700)
        isolated_home = directory / ISOLATED_HOME_NAME
        settings_path = directory / SETTINGS_NAME
        profile_path = directory / PROFILE_NAME
        conversation: tuple[str, ...] = ()
        try:
            if (db := _resume_db(call)) is not None:
                _copy_conversation(db, isolated_home / TOKEN_RELATIVE_PATH.parent)
                conversation = ("--conversation", db.stem)
            _stage_home(call, isolated_home, token_source, docker_host)
            settings_path.write_text(
                json.dumps(_build_settings(call, workdir, isolated_home)),
                encoding="utf-8",
            )
            profile_path.write_text(
                _build_seatbelt_profile(
                    real_home=real_home,
                    isolated_home=isolated_home,
                    workdir=workdir,
                    call=call,
                    binary=binary,
                    settings_path=settings_path,
                    docker_sock=docker_sock,
                ),
                encoding="utf-8",
            )
        except BaseException:
            shutil.rmtree(directory)
            raise
        directories = [str(root) for root in call.read_roots]
        if call.shell:
            directories.append(str(call.scratch))
        scope = [arg for directory in directories for arg in ("--add-dir", directory)]
        return [
            str(sandbox_exec),
            "-f",
            str(profile_path),
            "/usr/bin/env",
            f"HOME={isolated_home}",
            "AGY_CLI_DISABLE_AUTO_UPDATE=true",
            str(binary),
            "--model",
            self.model.name,
            "--disable-slash-commands",
            "--settings",
            str(settings_path),
            *scope,
            *conversation,
            "--output-format",
            "stream-json",
            "--json-schema",
            call.schema,
            "-p",
            call.prompt,
        ]

    def read(self, process: CompletedProcess[str], call: Call) -> Outcome:
        directory = _turn_directory(call)
        isolated_home = directory / ISOLATED_HOME_NAME
        turn = AntigravityTurn()
        previous = None
        try:
            for line in process.stdout.splitlines():
                if line.strip():
                    turn.record(EVENT.validate_json(line))
        except ValidationError:
            stderr = process.stderr.strip()
            detail = redact(
                stderr or "Antigravity emitted invalid stream-json",
                credentials_only=True,
            )
            if process.returncode and _has_quota_code(stderr, ()):
                return Outcome("quota", session_id=turn.session_id, detail=detail)
            return Outcome("failed", session_id=turn.session_id, detail=detail)
        finally:
            try:
                if (
                    (resume := call.resume)
                    and turn.session_id == resume["id"]
                    and _resume_db(call) is not None
                ):
                    previous = resume["totals"]
                _save_conversation(isolated_home, call.session_dir, turn.session_id)
            finally:
                shutil.rmtree(directory, ignore_errors=True)

        kind, output, detail = self._result(process, turn, call)
        outcome = build_outcome(
            kind,
            output=output,
            usage=turn.usage,
            session_id=turn.session_id,
            detail=redact(detail, credentials_only=True),
        )
        usage = outcome.usage
        if usage is None and kind == "quota" and not turn.worked:
            usage = Usage(
                input_tokens=0,
                output_tokens=0,
                cache_read_input_tokens=0,
                cache_creation_input_tokens=0,
            )
        if usage is None:
            return outcome
        counts = NativeUsageTokens(
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_input_tokens=usage.cache_read_input_tokens,
            cache_creation_input_tokens=usage.cache_creation_input_tokens,
            total_cost_usd=usage.total_cost_usd,
        )
        report = NativeUsage(
            family=self.model.family, aggregation="turn_total", entries={"turn": counts}
        )
        if previous is None:
            return replace(outcome, usage=usage, native_usage=report, totals=report)
        if outcome.usage is None:
            return replace(outcome, usage=usage, native_usage=report, totals=previous)
        baseline = previous["entries"].get("turn")
        delta = less(counts, baseline) if baseline is not None else None
        return replace(
            outcome,
            usage=Usage.model_validate(delta) if delta is not None else None,
            native_usage=report,
            totals=report,
        )

    def _result(
        self, process: CompletedProcess[str], turn: AntigravityTurn, call: Call
    ) -> tuple[OutcomeKind, dict[str, object] | None, str]:
        stderr = process.stderr.strip()
        structured_error = turn.result_error or turn.stream_error
        failed_run = (
            bool(process.returncode)
            or not turn.has_result
            or turn.status != "SUCCESS"
            or bool(turn.finished_reason)
        )
        if failed_run:
            if _has_quota_code(structured_error, turn.error_codes) or _has_quota_code(
                stderr, ()
            ):
                return (
                    "quota",
                    None,
                    structured_error or stderr or "Antigravity quota exhausted",
                )
            if process.returncode:
                return (
                    "failed",
                    None,
                    structured_error
                    or stderr
                    or f"Antigravity exited {process.returncode}",
                )
            if not turn.has_result:
                return (
                    "failed",
                    None,
                    structured_error
                    or stderr
                    or "Antigravity did not emit a result event",
                )
            if turn.status != "SUCCESS":
                return (
                    "failed",
                    None,
                    structured_error
                    or stderr
                    or f"Antigravity status: {turn.status or 'missing'}",
                )
            return (
                "failed",
                None,
                structured_error
                or stderr
                or f"Antigravity ended early: {turn.finished_reason}",
            )

        if turn.model is None:
            return (
                "failed",
                None,
                f"Antigravity init event missing model; cannot confirm {self.model.name}",
            )
        if turn.model != self.model.name:
            return (
                "failed",
                None,
                f"requested {self.model.name}, Antigravity reported {turn.model}",
            )

        denied_list: list[DeniedAction] = []
        if turn.has_denied_actions:
            try:
                denied_list = DENIED_ACTIONS.validate_python(turn.raw_denied_actions)
            except ValidationError:
                return (
                    "failed",
                    None,
                    f"Antigravity denial evidence malformed: {turn.raw_denied_actions!r}",
                )
            if call.shell:
                if exec_denials := [
                    denial for denial in denied_list if _is_exec_denial(denial)
                ]:
                    return (
                        "failed",
                        None,
                        f"Antigravity denied Foreman's granted exec tool: {exec_denials[0].action!r}",
                    )

        if not turn.has_structured_output:
            if denied_list:
                names = ", ".join(denial.action for denial in denied_list)
                suffix = f": {stderr}" if stderr else ""
                return (
                    "failed",
                    None,
                    f"missing structured output; denied actions: {names}{suffix}",
                )
            return "failed", None, stderr or "missing structured output"

        try:
            output = EVENT.validate_python(turn.raw_structured_output)
        except ValidationError:
            return "failed", None, "Antigravity did not return a JSON object"
        return "ran", output, ""
