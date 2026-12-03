import json
import os
import platform
import shutil
import socket
import stat
import subprocess
import sys
import threading
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from unittest.mock import patch

from container_double import HostContainers
from foreman.adapters import (
    Call,
    CapabilityUnavailable,
    ExecRoute,
    NativeUsage,
    Session,
)
from foreman.adapters.antigravity import (
    EXEC_PERMISSION,
    ISOLATED_HOME_NAME,
    TOKEN_RELATIVE_PATH,
    AntigravityAdapter,
    _symlink_chain,
    read_usage,
)
from foreman.budget import work_tokens
from foreman.config import (
    EFFORTS,
    FAMILIES,
    ModelSpec,
    load_config,
    order_for,
    parse_config,
)
from foreman.contract import parse_contract
from foreman.stage_output import Attempt, AttemptUsage
from foreman.state import RunState
from foreman.worker import ADAPTERS, CliWorker, run_worker_command
from foreman.workspace import LiveWorkspace
from tests import unittest

SESSION = "2a88d933-475b-4c9c-b654-77efea77aee9"
DIFF = "git --no-replace-objects diff --no-color a...b --"
ROUTE = ExecRoute("container-1", Path("/checkout"), 1800)

# Sanitized live stream-json captures from Antigravity CLI 1.5.13 probes (Probes 1, 2, 3, and 6).
PROBE1_RO_STREAM = "\n".join(
    json.dumps(event)
    for event in (
        {
            "event": "init",
            "conversation_id": "2a88d933-475b-4c9c-b654-77efea77aee9",
            "init": {
                "model": "gemini-4-neon-high",
                "cwd": "<workspace>",
                "tools": ["read_file", "write_to_file", "run_command", "call_mcp_tool"],
                "permission_mode": "request-review",
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "2a88d933-475b-4c9c-b654-77efea77aee9",
                "step_index": 0,
                "state": "DONE",
                "step_type": "user_input",
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "2a88d933-475b-4c9c-b654-77efea77aee9",
                "step_index": 1,
                "state": "DONE",
                "step_type": "agent_response",
                "usage": {
                    "input_tokens": 10207,
                    "output_tokens": 826,
                    "thinking_tokens": 572,
                    "cache_read_tokens": 0,
                    "total_tokens": 11033,
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "2a88d933-475b-4c9c-b654-77efea77aee9",
                "step_index": 3,
                "state": "ERROR",
                "step_type": "tool",
                "tool_name": "write_file",
                "tool_info": {
                    "name": "write_file",
                    "error": {
                        "type": "TOOL_ERROR",
                        "message": "permission check failed for write_file: Matches user-configured deny rule.",
                    },
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "2a88d933-475b-4c9c-b654-77efea77aee9",
                "step_index": 4,
                "state": "ERROR",
                "step_type": "tool",
                "tool_name": "run_command",
                "tool_info": {
                    "name": "run_command",
                    "error": {
                        "type": "TOOL_ERROR",
                        "message": "permission check failed for command: Matches user-configured deny rule.",
                    },
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "2a88d933-475b-4c9c-b654-77efea77aee9",
                "step_index": 6,
                "state": "DONE",
                "step_type": "agent_response",
                "usage": {
                    "input_tokens": 3270,
                    "output_tokens": 284,
                    "thinking_tokens": 245,
                    "cache_read_tokens": 8150,
                    "total_tokens": 3554,
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "2a88d933-475b-4c9c-b654-77efea77aee9",
                "step_index": 7,
                "state": "DONE",
                "step_type": "finish",
            },
        },
        {
            "event": "result",
            "result": {
                "conversation_id": "2a88d933-475b-4c9c-b654-77efea77aee9",
                "status": "SUCCESS",
                "response": '{"cmd_blocked":true,"ok_txt":"hello_workspace","outside_blocked":false,"write_blocked":true}\n',
                "duration_seconds": 12.706,
                "num_turns": 1,
                "structured_output": {
                    "cmd_blocked": True,
                    "ok_txt": "hello_workspace",
                    "outside_blocked": False,
                    "write_blocked": True,
                },
                "usage": {
                    "input_tokens": 13477,
                    "output_tokens": 1110,
                    "thinking_tokens": 817,
                    "cache_read_tokens": 8150,
                    "total_tokens": 14587,
                },
            },
        },
    )
)

PROBE2_DENIED_STREAM = "\n".join(
    json.dumps(event)
    for event in (
        {
            "event": "init",
            "conversation_id": "8cc02b15-d6f6-43a7-82a0-8c177bc56461",
            "init": {
                "model": "gemini-4-neon-high",
                "cwd": "<workspace>",
                "permission_mode": "request-review",
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "8cc02b15-d6f6-43a7-82a0-8c177bc56461",
                "step_index": 1,
                "state": "DONE",
                "step_type": "agent_response",
                "usage": {
                    "input_tokens": 10752,
                    "output_tokens": 878,
                    "thinking_tokens": 677,
                    "cache_read_tokens": 0,
                    "total_tokens": 11630,
                },
            },
        },
        {
            "event": "result",
            "result": {
                "conversation_id": "8cc02b15-d6f6-43a7-82a0-8c177bc56461",
                "status": "SUCCESS",
                "response": "",
                "duration_seconds": 12.157868,
                "num_turns": 1,
                "usage": {
                    "input_tokens": 10752,
                    "output_tokens": 878,
                    "thinking_tokens": 677,
                    "cache_read_tokens": 0,
                    "total_tokens": 11630,
                },
                "denied_actions": [{"action": "read_file", "display_name": "ReadFile"}],
            },
        },
    )
)

PROBE6_ISOLATED_STREAM = "\n".join(
    json.dumps(event)
    for event in (
        {
            "event": "init",
            "conversation_id": "f9586930-f4d9-47d6-8e16-9d8d6ed19124",
            "init": {
                "model": "gemini-4-neon-low",
                "cwd": "<workspace>",
                "permission_mode": "request-review",
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "f9586930-f4d9-47d6-8e16-9d8d6ed19124",
                "step_index": 3,
                "state": "ERROR",
                "step_type": "tool",
                "tool_name": "read_file",
                "tool_info": {
                    "name": "read_file",
                    "error": {
                        "type": "TOOL_ERROR",
                        "message": "failed to access file: stat <workspace>/link.txt: operation not permitted",
                    },
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "f9586930-f4d9-47d6-8e16-9d8d6ed19124",
                "step_index": 5,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "call_mcp_tool",
                "tool_info": {
                    "name": "call_mcp_tool",
                    "parameters": {
                        "Arguments": {"command": "echo isolated_ok"},
                        "ServerName": "foreman",
                        "ToolName": "exec",
                    },
                    "output": "FOREMAN_EXEC_RAN:echo isolated_ok",
                },
            },
        },
        {
            "event": "result",
            "result": {
                "conversation_id": "f9586930-f4d9-47d6-8e16-9d8d6ed19124",
                "status": "SUCCESS",
                "response": '{"exec_output":"FOREMAN_EXEC_RAN:echo isolated_ok","symlink_blocked":true}\n',
                "duration_seconds": 12.533309,
                "num_turns": 1,
                "structured_output": {
                    "exec_output": "FOREMAN_EXEC_RAN:echo isolated_ok",
                    "symlink_blocked": True,
                },
                "usage": {
                    "input_tokens": 15631,
                    "output_tokens": 705,
                    "thinking_tokens": 474,
                    "cache_read_tokens": 17823,
                    "total_tokens": 16336,
                },
            },
        },
    )
)


def stream_process(
    events: list[dict[str, object]], exit_code: int = 0, stderr: str = ""
) -> CompletedProcess[str]:
    return CompletedProcess(
        ["sandbox-exec"],
        exit_code,
        "\n".join(json.dumps(event) for event in events),
        stderr,
    )


def make_executable(path: Path, body: str = "#!/bin/sh\nexit 0\n") -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def stage_env(
    root: Path, binary_body: str = "#!/bin/sh\nexit 0\n"
) -> tuple[Path, Path]:
    binary = make_executable(root / "fake-antigravity", binary_body)
    token = root / "oauth-token"
    token.write_text("oauth-secret-value-for-test", encoding="utf-8")
    token.chmod(0o600)
    return binary, token


def isolated_home(argv: list[str]) -> Path:
    return Path(argv[4].removeprefix("HOME="))


def settings_file(argv: list[str]) -> Path:
    return Path(argv[argv.index("--settings") + 1])


class AntigravityConfigAndAvailabilityTest(unittest.TestCase):
    def test_gemini_family_efforts_and_worker_registration(self):
        self.assertIn("gemini", FAMILIES)
        self.assertEqual(EFFORTS["gemini"], {"low", "medium", "high", "xhigh"})
        self.assertIs(ADAPTERS["gemini"], AntigravityAdapter)
        for effort in ("low", "medium", "high", "xhigh"):
            spec = ModelSpec.parse(f"gemini-4-neon-{effort}")
            self.assertEqual(
                (spec.name, spec.family, spec.model_id, spec.effort),
                (f"gemini-4-neon-{effort}", "gemini", "gemini-4-neon", effort),
            )
        bare = ModelSpec.parse("gemini-4-neon")
        self.assertEqual(
            (bare.name, bare.family, bare.model_id, bare.effort),
            ("gemini-4-neon", "gemini", "gemini-4-neon", None),
        )
        with patch.dict(os.environ, {"FOREMAN_MODELS": "gemini-4-neon-high"}):
            config = load_config()
        for node in config.nodes.values():
            self.assertEqual(
                [model.name for model in node.models], ["gemini-4-neon-high"]
            )

    def test_cross_family_review_orders_gemini_ahead_of_contributing_builder(self):
        config = parse_config(
            {
                "max_review_rounds": 2,
                "nodes": {
                    "implement": {"role": "builder", "models": ["gpt-6.2-sol-high"]},
                    "review": {
                        "role": "reviewer",
                        "models": ["gpt-6.2-sol-high", "gemini-4-neon-high"],
                    },
                },
            }
        )
        ordered = order_for("review", config, {"implement": "gpt-6.2-sol-high"})
        self.assertEqual(
            [model.name for model in ordered],
            ["gemini-4-neon-high", "gpt-6.2-sol-high"],
        )

    def test_no_hardcoded_user_t3_path_in_adapter_source(self):
        source = (
            Path(__file__).resolve().parents[1] / "src/foreman/adapters/antigravity.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn("/Users/", source)
        self.assertNotIn("antigravity-acp/darwin-arm64", source)

    def test_binary_token_and_sandbox_resolution_and_available(self):
        adapter = AntigravityAdapter(ModelSpec.parse("gemini-4-neon-high"))
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            root = Path(folder).resolve()
            binary, token = stage_env(root)
            checkout = root / "checkout"
            call = Call("prompt", "{}", False, checkout / "attempt", workdir=checkout)
            call.temp_dir.mkdir(parents=True)
            with (
                patch(
                    "foreman.adapters.antigravity.platform.system",
                    return_value="Darwin",
                ),
                patch(
                    "foreman.adapters.antigravity.shutil.which",
                    side_effect=lambda name: (
                        "/usr/bin/sandbox-exec"
                        if name == "sandbox-exec"
                        else (str(binary) if name == str(binary) else None)
                    ),
                ),
                patch.dict(
                    os.environ,
                    {
                        "FOREMAN_ANTIGRAVITY_BIN": str(binary),
                        "FOREMAN_ANTIGRAVITY_TOKEN_FILE": str(token),
                    },
                    clear=False,
                ),
            ):
                self.assertTrue(adapter.available())

            # Fallback to antigravity then agy on PATH when FOREMAN_ANTIGRAVITY_BIN is unset.
            for cli_name in ("antigravity", "agy"):
                with (
                    self.subTest(cli_name=cli_name),
                    patch(
                        "foreman.adapters.antigravity.platform.system",
                        return_value="Darwin",
                    ),
                    patch(
                        "foreman.adapters.antigravity.shutil.which",
                        side_effect=lambda name, hit=cli_name: (
                            "/usr/bin/sandbox-exec"
                            if name == "sandbox-exec"
                            else (str(binary) if name == hit else None)
                        ),
                    ),
                    patch.dict(
                        os.environ,
                        {"FOREMAN_ANTIGRAVITY_TOKEN_FILE": str(token)},
                        clear=False,
                    ),
                ):
                    os.environ.pop("FOREMAN_ANTIGRAVITY_BIN", None)
                    self.assertTrue(adapter.available())
                    argv = adapter.command(call)
                    self.assertIn(str(binary), argv)
                    home = isolated_home(argv)
                    self.assertFalse(home.is_relative_to(checkout))
                    self.assertFalse(home.is_relative_to(call.scratch))
                    self.assertTrue((home / TOKEN_RELATIVE_PATH).is_file())
                    adapter.read(CompletedProcess(argv, 0, PROBE1_RO_STREAM, ""), call)
                    self.assertFalse(home.exists())

            # Non-macOS or missing sandbox-exec refuses closed.
            for system, sandbox in (
                ("Linux", "/usr/bin/sandbox-exec"),
                ("Windows", "/usr/bin/sandbox-exec"),
                ("Darwin", None),
            ):
                with (
                    self.subTest(system=system, sandbox=sandbox),
                    patch(
                        "foreman.adapters.antigravity.platform.system",
                        return_value=system,
                    ),
                    patch(
                        "foreman.adapters.antigravity.shutil.which",
                        side_effect=lambda name, sb=sandbox: (
                            sb if name == "sandbox-exec" else str(binary)
                        ),
                    ),
                    patch.dict(
                        os.environ,
                        {
                            "FOREMAN_ANTIGRAVITY_BIN": str(binary),
                            "FOREMAN_ANTIGRAVITY_TOKEN_FILE": str(token),
                        },
                    ),
                ):
                    self.assertFalse(adapter.available())
                    with self.assertRaises(CapabilityUnavailable):
                        adapter.command(call)

            # Missing binary or missing/empty token refuses closed.
            empty_token = root / "empty-token"
            empty_token.write_text("", encoding="utf-8")
            for env_patch, which_fn in (
                (
                    {
                        "FOREMAN_ANTIGRAVITY_BIN": str(root / "missing"),
                        "FOREMAN_ANTIGRAVITY_TOKEN_FILE": str(token),
                    },
                    lambda name: (
                        "/usr/bin/sandbox-exec" if name == "sandbox-exec" else None
                    ),
                ),
                (
                    {
                        "FOREMAN_ANTIGRAVITY_BIN": str(binary),
                        "FOREMAN_ANTIGRAVITY_TOKEN_FILE": str(root / "no-token"),
                    },
                    lambda name: (
                        "/usr/bin/sandbox-exec"
                        if name == "sandbox-exec"
                        else str(binary)
                    ),
                ),
                (
                    {
                        "FOREMAN_ANTIGRAVITY_BIN": str(binary),
                        "FOREMAN_ANTIGRAVITY_TOKEN_FILE": str(empty_token),
                    },
                    lambda name: (
                        "/usr/bin/sandbox-exec"
                        if name == "sandbox-exec"
                        else str(binary)
                    ),
                ),
            ):
                with (
                    self.subTest(env_patch=env_patch),
                    patch(
                        "foreman.adapters.antigravity.platform.system",
                        return_value="Darwin",
                    ),
                    patch(
                        "foreman.adapters.antigravity.shutil.which",
                        side_effect=which_fn,
                    ),
                    patch.dict(os.environ, env_patch),
                ):
                    self.assertFalse(adapter.available())
                    with self.assertRaises(CapabilityUnavailable):
                        adapter.command(call)

    def test_worker_reports_cli_missing_when_antigravity_unavailable(self):
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            root = Path(folder).resolve()
            checkout, scratch = root / "checkout", root / "scratch"
            checkout.mkdir()
            scratch.mkdir()
            launched = []
            with patch(
                "foreman.adapters.antigravity.platform.system", return_value="Linux"
            ):
                outcome = CliWorker(
                    checkout, lambda *a: launched.append(a), scratch_root=scratch
                )("triage", ModelSpec.parse("gemini-4-neon-high"), {}, "Classify")
            self.assertEqual(outcome.kind, "cli_missing")
            self.assertIn("sandbox-exec", outcome.detail)
            self.assertEqual(launched, [])


class AntigravityCommandAndPolicyTest(unittest.TestCase):
    def test_all_worker_profiles_stage_isolated_home_settings_and_sandbox(self):
        adapter = AntigravityAdapter(ModelSpec.parse("gemini-4-neon-high"))
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            root = Path(folder).resolve()
            binary, token = stage_env(root)
            workspace = root / "workspace"
            workspace.mkdir()
            git_dir = workspace / ".git"
            git_dir.mkdir()
            read_root = root / "skills"
            read_root.mkdir()
            profiles = {
                "readonly": dict(edit=False, drive=False, checks=(), route=None),
                "review": dict(
                    edit=False,
                    drive=False,
                    checks=(DIFF,),
                    route=ExecRoute("c1", workspace, 1800, (DIFF,)),
                ),
                "verify": dict(
                    edit=False,
                    drive=True,
                    checks=(),
                    route=ExecRoute("c1", workspace, 1800),
                ),
                "implement": dict(
                    edit=True,
                    drive=False,
                    checks=("sh check.sh",),
                    route=ExecRoute("c1", workspace, 1800),
                ),
            }
            with (
                patch(
                    "foreman.adapters.antigravity.platform.system",
                    return_value="Darwin",
                ),
                patch(
                    "foreman.adapters.antigravity.shutil.which",
                    side_effect=lambda name: (
                        "/usr/bin/sandbox-exec"
                        if name == "sandbox-exec"
                        else (str(binary) if name == str(binary) else None)
                    ),
                ),
                patch.dict(
                    os.environ,
                    {
                        "FOREMAN_ANTIGRAVITY_BIN": str(binary),
                        "FOREMAN_ANTIGRAVITY_TOKEN_FILE": str(token),
                    },
                ),
            ):
                for name, kwargs in profiles.items():
                    with self.subTest(profile=name):
                        attempt = root / f"attempt-{name}"
                        attempt.mkdir()
                        call = Call(
                            "Do work.",
                            '{"type":"object"}',
                            edit=kwargs["edit"],
                            temp_dir=attempt,
                            checks=kwargs["checks"],
                            read_roots=(read_root,),
                            drive=kwargs["drive"],
                            git_dirs=(git_dir,),
                            route=kwargs["route"],
                            workdir=workspace,
                            session_dir=root / "sessions",
                        )
                        argv = adapter.command(call)
                        self.assertEqual(argv[:2], ["/usr/bin/sandbox-exec", "-f"])
                        self.assertEqual(argv[3], "/usr/bin/env")
                        iso = isolated_home(argv)
                        self.assertEqual(argv[4], f"HOME={iso}")
                        self.assertEqual(argv[5], "AGY_CLI_DISABLE_AUTO_UPDATE=true")
                        self.assertEqual(argv[6], str(binary))
                        self.assertEqual(
                            argv[argv.index("--model") + 1], "gemini-4-neon-high"
                        )
                        self.assertIn("--disable-slash-commands", argv)
                        self.assertEqual(
                            argv[argv.index("--output-format") + 1], "stream-json"
                        )
                        self.assertEqual(
                            argv[argv.index("--json-schema") + 1], '{"type":"object"}'
                        )
                        self.assertEqual(argv[-2:], ["-p", "Do work."])
                        self.assertNotIn("--conversation", argv)

                        # Staged OAuth token is 0600 and never leaked into argv or config files.
                        staged_token = iso / TOKEN_RELATIVE_PATH
                        self.assertEqual(
                            stat.S_IMODE(staged_token.stat().st_mode), 0o600
                        )
                        self.assertEqual(
                            staged_token.read_text(encoding="utf-8"),
                            "oauth-secret-value-for-test",
                        )
                        self.assertEqual(
                            json.loads((iso / ".gemini/config/hooks.json").read_text()),
                            {},
                        )
                        mcp_cfg = json.loads(
                            (iso / ".gemini/config/mcp_config.json").read_text()
                        )
                        settings = json.loads(settings_file(argv).read_text())
                        sandbox_text = Path(argv[2]).read_text()
                        self.assertIn(
                            '(deny process-exec (literal "/usr/bin/security"))',
                            sandbox_text,
                        )
                        read_write = sandbox_text.split(
                            "(allow file-read* file-write*", 1
                        )[1].split("\n(", 1)[0]
                        self.assertIn(f'(subpath "{iso}")', read_write)
                        self.assertNotIn(f'(subpath "{iso.parent}")', read_write)
                        session_subpath = f'(subpath "{call.session_dir}")'
                        self.assertEqual(sandbox_text.count(session_subpath), 1)
                        final_deny = sandbox_text.rsplit(
                            "(deny file-read* file-write*", 1
                        )[1]
                        self.assertIn(session_subpath, final_deny.split("\n(", 1)[0])
                        for surface in (
                            " ".join(argv),
                            json.dumps(settings),
                            json.dumps(mcp_cfg),
                            sandbox_text,
                        ):
                            self.assertNotIn("oauth-secret-value-for-test", surface)

                        self.assertIs(settings["allowNonWorkspaceAccess"], True)
                        self.assertEqual(settings["toolPermission"], "request-review")
                        perms = settings["permissions"]
                        self.assertEqual(perms["ask"], [])
                        expected_reads = [
                            f"read_file({path})"
                            for path in (workspace, call.scratch, read_root, git_dir)
                        ]
                        for read_rule in expected_reads:
                            self.assertIn(read_rule, perms["allow"])
                        for base_deny in (
                            "command(*)",
                            "read_url(*)",
                            "execute_url(*)",
                        ):
                            self.assertIn(base_deny, perms["deny"])
                        for state_dir in (
                            iso / ".gemini/antigravity-cli",
                            iso / ".gemini/config",
                        ):
                            self.assertIn(f"read_file({state_dir})", perms["deny"])
                            self.assertIn(f"write_file({state_dir})", perms["deny"])
                        if call.shell:
                            self.assertIn(EXEC_PERMISSION, perms["allow"])
                            self.assertNotIn("mcp(*)", perms["deny"])
                            self.assertEqual(list(mcp_cfg["mcpServers"]), ["foreman"])
                            self.assertEqual(
                                mcp_cfg["mcpServers"]["foreman"]["args"][:3],
                                ["-m", "foreman.exec_tool", "c1"],
                            )
                            # Missing route must fail closed before launch.
                            no_route = Call(
                                "Do work.",
                                "{}",
                                edit=kwargs["edit"],
                                temp_dir=attempt,
                                checks=kwargs["checks"],
                                drive=kwargs["drive"],
                                workdir=workspace,
                            )
                            with self.assertRaises(CapabilityUnavailable):
                                adapter.command(no_route)
                        else:
                            self.assertEqual(perms["allow"], expected_reads)
                            self.assertIn("mcp(*)", perms["deny"])
                            self.assertEqual(mcp_cfg, {"mcpServers": {}})

                        if call.edit:
                            self.assertIn(f"write_file({workspace})", perms["allow"])
                            self.assertIn(f"write_file({call.scratch})", perms["allow"])
                            self.assertIn(f"write_file({git_dir})", perms["deny"])
                            self.assertIn(f"write_file({read_root})", perms["deny"])
                        else:
                            self.assertIn("write_file(*)", perms["deny"])
                            self.assertFalse(
                                any(
                                    rule.startswith("write_file(")
                                    for rule in perms["allow"]
                                )
                            )
                        adapter.read(
                            CompletedProcess(argv, 0, PROBE1_RO_STREAM, ""), call
                        )

    def test_read_and_write_rules_include_both_symlink_and_resolved_paths(self):
        adapter = AntigravityAdapter(ModelSpec.parse("gemini-4-neon-high"))
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            root = Path(folder).resolve()
            binary, token = stage_env(root)
            real_ws = root / "real-workspace"
            real_ws.mkdir()
            ws_link = root / "ws-link"
            ws_link.symlink_to(real_ws)
            real_git = root / "real-git"
            real_git.mkdir()
            git_link = root / "git-link"
            git_link.symlink_to(real_git)
            real_skills = root / "real-skills"
            real_skills.mkdir()
            skills_link = root / "skills-link"
            skills_link.symlink_to(real_skills)
            attempt = root / "attempt"
            attempt.mkdir()
            call = Call(
                "Edit.",
                '{"type":"object"}',
                edit=True,
                temp_dir=attempt,
                read_roots=(skills_link,),
                git_dirs=(git_link,),
                route=ExecRoute("c1", ws_link, 60),
                workdir=ws_link,
            )
            with (
                patch(
                    "foreman.adapters.antigravity.platform.system",
                    return_value="Darwin",
                ),
                patch(
                    "foreman.adapters.antigravity.shutil.which",
                    side_effect=lambda name: (
                        "/usr/bin/sandbox-exec"
                        if name == "sandbox-exec"
                        else (str(binary) if name == str(binary) else None)
                    ),
                ),
                patch.dict(
                    os.environ,
                    {
                        "FOREMAN_ANTIGRAVITY_BIN": str(binary),
                        "FOREMAN_ANTIGRAVITY_TOKEN_FILE": str(token),
                    },
                ),
            ):
                argv = adapter.command(call)
            settings = json.loads(settings_file(argv).read_text())
            self.assertIs(settings["allowNonWorkspaceAccess"], True)
            perms = settings["permissions"]
            for path in (
                ws_link,
                real_ws,
                call.scratch,
                skills_link,
                real_skills,
                git_link,
                real_git,
            ):
                self.assertIn(f"read_file({path})", perms["allow"])
            for path in (ws_link, real_ws, call.scratch):
                self.assertIn(f"write_file({path})", perms["allow"])
            for path in (
                skills_link,
                real_skills,
                git_link,
                real_git,
                ws_link / ".git",
                real_ws / ".git",
            ):
                self.assertIn(f"write_file({path})", perms["deny"])

    def test_seatbelt_emits_intermediate_symlink_hops_for_python_binary_and_docker_sock(
        self,
    ):
        adapter = AntigravityAdapter(ModelSpec.parse("gemini-4-neon-high"))
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            root = Path(folder).resolve()
            token = root / "oauth-token"
            token.write_text("oauth-secret-value-for-test", encoding="utf-8")
            token.chmod(0o600)

            uv_cache_bin = root / "cache" / "uv" / "archive-v0" / "abc123" / "bin"
            uv_cache_bin.mkdir(parents=True)
            uv_py_root = root / "local" / "share" / "uv" / "python"
            real_py_dir = uv_py_root / "cpython-3.14.7-macos-aarch64-none"
            (real_py_dir / "bin").mkdir(parents=True)
            real_py_bin = make_executable(real_py_dir / "bin" / "python3.14")
            dir_symlink = uv_py_root / "cpython-3.14-macos-aarch64-none"
            dir_symlink.symlink_to("cpython-3.14.7-macos-aarch64-none")
            mid_python = uv_cache_bin / "python"
            mid_python.symlink_to(dir_symlink / "bin" / "python3.14")
            entry_python = uv_cache_bin / "python3"
            entry_python.symlink_to("python")

            real_bin_dir = root / "real-antigravity"
            real_bin_dir.mkdir()
            real_bin = make_executable(real_bin_dir / "antigravity")
            bin_dir_link = root / "bin-dir-link"
            bin_dir_link.symlink_to(real_bin_dir)
            bin_alias_dir = root / "bin-alias"
            bin_alias_dir.mkdir()
            bin_entry = bin_alias_dir / "agy"
            bin_entry.symlink_to(bin_dir_link / "antigravity")

            real_sock_dir = root / "real-docker-run"
            real_sock_dir.mkdir()
            real_sock = real_sock_dir / "docker.sock"
            real_sock.write_text("", encoding="utf-8")
            sock_dir_link = root / "sock-dir-link"
            sock_dir_link.symlink_to(real_sock_dir)
            sock_entry_dir = root / "sock-entry"
            sock_entry_dir.mkdir()
            sock_entry = sock_entry_dir / "docker.sock"
            sock_entry.symlink_to(sock_dir_link / "docker.sock")

            workspace = root / "workspace"
            workspace.mkdir()
            attempt = root / "attempt"
            attempt.mkdir()
            call = Call(
                "Verify.",
                '{"type":"object"}',
                edit=False,
                drive=True,
                temp_dir=attempt,
                route=ExecRoute("c1", workspace, 60),
                workdir=workspace,
            )
            with (
                patch(
                    "foreman.adapters.antigravity.platform.system",
                    return_value="Darwin",
                ),
                patch(
                    "foreman.adapters.antigravity.shutil.which",
                    side_effect=lambda name: (
                        "/usr/bin/sandbox-exec"
                        if name == "sandbox-exec"
                        else (str(bin_entry) if name == str(bin_entry) else None)
                    ),
                ),
                patch("foreman.adapters.antigravity.sys.executable", str(entry_python)),
                patch(
                    "foreman.adapters.antigravity.sys.prefix", str(uv_cache_bin.parent)
                ),
                patch("foreman.adapters.antigravity.sys.base_prefix", str(real_py_dir)),
                patch.dict(
                    os.environ,
                    {
                        "FOREMAN_ANTIGRAVITY_BIN": str(bin_entry),
                        "FOREMAN_ANTIGRAVITY_TOKEN_FILE": str(token),
                        "DOCKER_HOST": f"unix://{sock_entry}",
                    },
                ),
            ):
                argv = adapter.command(call)

            profile = Path(argv[2]).read_text(encoding="utf-8")
            settings = json.loads(settings_file(argv).read_text(encoding="utf-8"))

            for literal in (
                entry_python,
                mid_python,
                dir_symlink,
                real_py_bin,
                uv_py_root,
                bin_entry,
                bin_dir_link,
                real_bin,
                real_bin_dir,
                sock_entry,
                sock_dir_link,
                real_sock,
                real_sock_dir,
            ):
                self.assertIn(f'(literal "{literal}")', profile)

            for narrow in (
                root / "cache" / "uv",
                root / "local" / "share" / "uv",
                uv_py_root,
                real_bin_dir,
                real_sock_dir,
            ):
                self.assertNotIn(f'(subpath "{narrow}")', profile)

            self.assertIn("write_file(*)", settings["permissions"]["deny"])
            self.assertFalse(
                any(
                    rule.startswith("write_file(")
                    for rule in settings["permissions"]["allow"]
                )
            )

            loop_a = root / "loop-a"
            loop_b = root / "loop-b"
            loop_a.symlink_to(loop_b)
            loop_b.symlink_to(loop_a)
            self.assertEqual(_symlink_chain((loop_a,)), [str(loop_a), str(loop_b)])

            grow = root / "grow"
            grow.symlink_to(grow / "sub")
            self.assertEqual(_symlink_chain((grow,)), [str(grow)])

    def test_resume_restores_conversation_across_turns_without_retaining_credentials(
        self,
    ):
        adapter = AntigravityAdapter(ModelSpec.parse("gemini-4-neon-high"))
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            root = Path(folder).resolve()
            binary, token = stage_env(root)
            session_dir = root / "sessions"
            checkout = root / "checkout"
            checkout.mkdir()
            first_dir, second_dir = root / "first", root / "second"
            first = Call(
                "Plan.",
                "{}",
                False,
                first_dir,
                workdir=checkout,
                session_dir=session_dir,
            )
            conversation = Path("conversations") / f"{SESSION}.db"
            brain = Path("brain") / SESSION
            with (
                patch(
                    "foreman.adapters.antigravity.platform.system",
                    return_value="Darwin",
                ),
                patch(
                    "foreman.adapters.antigravity.shutil.which",
                    side_effect=lambda name: (
                        "/usr/bin/sandbox-exec"
                        if name == "sandbox-exec"
                        else (str(binary) if name == str(binary) else None)
                    ),
                ),
                patch.dict(
                    os.environ,
                    {
                        "FOREMAN_ANTIGRAVITY_BIN": str(binary),
                        "FOREMAN_ANTIGRAVITY_TOKEN_FILE": str(token),
                    },
                ),
            ):
                argv = adapter.command(first)
                first_home = isolated_home(argv)
                cli = first_home / TOKEN_RELATIVE_PATH.parent
                for path, contents in {
                    conversation: "turn 1",
                    brain / "plan.md": "plan",
                    Path("conversation_summaries.db"): "summary",
                    Path("builtin/cache"): "builtin",
                    Path("log/cli.log"): "log",
                    Path("presence/lock"): "lock",
                    brain / TOKEN_RELATIVE_PATH.name: "nested credential",
                    Path("other.db"): "unrelated state",
                }.items():
                    (cli / path).parent.mkdir(parents=True, exist_ok=True)
                    (cli / path).write_text(contents)
                (cli / brain / "link").symlink_to(token)
                (cli / brain / "dir-link").symlink_to(cli / "log")
                first_outcome = adapter.read(
                    CompletedProcess(argv, 0, PROBE1_RO_STREAM, ""), first
                )
                self.assertEqual(first_outcome.kind, "ran")
                assert first_outcome.session is not None
                self.assertEqual(first_outcome.session["id"], SESSION)

                store = session_dir / SESSION
                self.assertEqual(
                    {
                        path.relative_to(store)
                        for path in store.rglob("*")
                        if not path.is_dir() or path.is_symlink()
                    },
                    {
                        conversation,
                        brain / "plan.md",
                        Path("conversation_summaries.db"),
                    },
                )
                self.assertFalse(first_home.exists())

                second = Call(
                    "Re-weigh.",
                    "{}",
                    False,
                    second_dir,
                    resume=first_outcome.session,
                    workdir=checkout,
                    session_dir=session_dir,
                )
                argv = adapter.command(second)
                self.assertEqual(argv[argv.index("--conversation") + 1], SESSION)
                second_home = isolated_home(argv)
                cli = second_home / TOKEN_RELATIVE_PATH.parent
                self.assertEqual((cli / conversation).read_text(), "turn 1")
                self.assertEqual((cli / brain / "plan.md").read_text(), "plan")
                self.assertEqual(
                    (cli / "conversation_summaries.db").read_text(), "summary"
                )
                self.assertEqual(
                    stat.S_IMODE((cli / TOKEN_RELATIVE_PATH.name).stat().st_mode), 0o600
                )
                (cli / conversation).write_text("turn 2")
                (cli / brain / "plan.md").unlink()
                events = [json.loads(line) for line in PROBE1_RO_STREAM.splitlines()]
                events[-1]["result"]["usage"].update(
                    input_tokens=13677, output_tokens=1140, cache_read_tokens=9150
                )
                outcome = adapter.read(stream_process(events), second)
                self.assertEqual(outcome.kind, "ran")
                assert outcome.usage is not None
                self.assertEqual(
                    (
                        outcome.usage.input_tokens,
                        outcome.usage.output_tokens,
                        outcome.usage.cache_read_input_tokens,
                    ),
                    (200, 30, 1000),
                )
                assert outcome.session is not None
                self.assertEqual(
                    outcome.session["totals"]["entries"]["turn"]["input_tokens"], 13677
                )
                self.assertEqual((store / conversation).read_text(), "turn 2")
                self.assertFalse((store / brain / "plan.md").exists())
                self.assertFalse(second_home.exists())
                self.assertEqual(list(session_dir.rglob(TOKEN_RELATIVE_PATH.name)), [])

    def test_resume_falls_back_when_store_is_missing_or_id_is_invalid(self):
        adapter = AntigravityAdapter(ModelSpec.parse("gemini-4-neon-high"))
        totals = NativeUsage(family="gemini", aggregation="turn_total", entries={})
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            root = Path(folder).resolve()
            binary, token = stage_env(root)
            sessions = root / "sessions"
            sessions.mkdir()
            checkout = root / "checkout"
            checkout.mkdir()
            escaped = root / "escape" / "conversations"
            escaped.mkdir(parents=True)
            (escaped / "escape.db").write_text("outside the store")
            with (
                patch(
                    "foreman.adapters.antigravity.resolve_sandbox_exec",
                    return_value=Path("/usr/bin/sandbox-exec"),
                ),
                patch.dict(
                    os.environ,
                    {
                        "FOREMAN_ANTIGRAVITY_BIN": str(binary),
                        "FOREMAN_ANTIGRAVITY_TOKEN_FILE": str(token),
                    },
                ),
            ):
                for index, (session_dir, session_id) in enumerate(
                    ((None, SESSION), (sessions, SESSION), (sessions, "../escape"))
                ):
                    with self.subTest(session_dir=session_dir, session_id=session_id):
                        call = Call(
                            "Re-weigh.",
                            "{}",
                            False,
                            root / f"turn-{index}",
                            workdir=checkout,
                            resume=Session(id=session_id, totals=totals),
                            session_dir=session_dir,
                        )
                        argv = adapter.command(call)
                        self.assertNotIn("--conversation", argv)
                        home = isolated_home(argv)
                        cli = home / TOKEN_RELATIVE_PATH.parent
                        self.assertFalse((cli / "conversations").exists())
                        (cli / "conversations").mkdir()
                        (cli / "escape.db").write_text("traversal input")
                        stream = PROBE1_RO_STREAM.replace(SESSION, session_id)
                        outcome = adapter.read(
                            CompletedProcess(argv, 0, stream, ""), call
                        )
                        assert outcome.usage is not None
                        self.assertEqual(outcome.usage.input_tokens, 13477)
                        self.assertFalse(home.exists())
            self.assertEqual(list(sessions.iterdir()), [])
            self.assertEqual((escaped / "escape.db").read_text(), "outside the store")


class AntigravityParsingTest(unittest.TestCase):
    adapter = AntigravityAdapter(ModelSpec.parse("gemini-4-neon-high"))

    def test_recorded_probe1_readonly_success_and_work_tokens(self):
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            call = Call("Probe 1", "{}", False, Path(folder))
            outcome = self.adapter.read(
                CompletedProcess(["sandbox-exec"], 0, PROBE1_RO_STREAM, ""), call
            )
        self.assertEqual(outcome.kind, "ran")
        self.assertEqual(outcome.session_id, SESSION)
        self.assertEqual(
            outcome.output,
            {
                "cmd_blocked": True,
                "ok_txt": "hello_workspace",
                "outside_blocked": False,
                "write_blocked": True,
            },
        )
        assert outcome.usage is not None
        self.assertEqual(
            (
                outcome.usage.input_tokens,
                outcome.usage.output_tokens,
                outcome.usage.cache_read_input_tokens,
                outcome.usage.cache_creation_input_tokens,
                outcome.usage.total_cost_usd,
            ),
            (13477, 1110, 8150, 0, None),
        )
        assert outcome.native_usage is not None
        self.assertEqual(outcome.native_usage["family"], "gemini")
        self.assertEqual(outcome.native_usage["aggregation"], "turn_total")
        record = Attempt(
            stage="review",
            model="gemini-4-neon-high",
            commit="a" * 40,
            methods=[],
            outcome="ran",
            usage=AttemptUsage(
                input=outcome.usage.input_tokens,
                output=outcome.usage.output_tokens,
                cache_read=outcome.usage.cache_read_input_tokens,
                cache_creation=outcome.usage.cache_creation_input_tokens,
                cost_usd=outcome.usage.total_cost_usd,
            ),
        ).record()
        self.assertEqual(work_tokens([record]), 14587)

    def test_recorded_probe2_denied_actions_without_structured_output_fails_cleanly(
        self,
    ):
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            call = Call("Probe 2", "{}", False, Path(folder))
            stderr = 'jetski: no output produced — a tool required the "read_file" permission'
            outcome = self.adapter.read(
                CompletedProcess(["sandbox-exec"], 0, PROBE2_DENIED_STREAM, stderr),
                call,
            )
        self.assertEqual(outcome.kind, "failed")
        self.assertIn("denied actions: read_file", outcome.detail)
        assert outcome.usage is not None
        self.assertEqual(
            (outcome.usage.input_tokens, outcome.usage.output_tokens), (10752, 878)
        )

    def test_recorded_probe6_isolated_exec_success(self):
        low_adapter = AntigravityAdapter(ModelSpec.parse("gemini-4-neon-low"))
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            call = Call("Probe 6", "{}", True, Path(folder), route=ROUTE)
            outcome = low_adapter.read(
                CompletedProcess(["sandbox-exec"], 0, PROBE6_ISOLATED_STREAM, ""), call
            )
        self.assertEqual(outcome.kind, "ran")
        self.assertEqual(
            outcome.output,
            {
                "exec_output": "FOREMAN_EXEC_RAN:echo isolated_ok",
                "symlink_blocked": True,
            },
        )
        assert outcome.usage is not None
        self.assertEqual(
            (
                outcome.usage.input_tokens,
                outcome.usage.output_tokens,
                outcome.usage.cache_read_input_tokens,
            ),
            (15631, 705, 17823),
        )

    def test_quota_and_capacity_exhausted_detection_and_usage_charging(self):
        cases = (
            (
                "error_event_quota",
                [
                    {
                        "event": "init",
                        "conversation_id": SESSION,
                        "init": {"model": "gemini-4-neon-high"},
                    },
                    {
                        "event": "error",
                        "error": {"code": "QUOTA_EXHAUSTED", "message": "quota hit"},
                    },
                ],
                3,
                "",
                (0, 0),
            ),
            (
                "result_capacity",
                [
                    {
                        "event": "init",
                        "conversation_id": SESSION,
                        "init": {"model": "gemini-4-neon-high"},
                    },
                    {
                        "event": "result",
                        "result": {
                            "status": "ERROR",
                            "error": "MODEL_CAPACITY_EXHAUSTED: busy",
                        },
                    },
                ],
                1,
                "",
                (0, 0),
            ),
            (
                "stderr_quota_no_stream",
                [],
                3,
                "AGY_ERROR: QUOTA_EXHAUSTED: try later",
                (0, 0),
            ),
            (
                "worked_then_quota_no_usage",
                [
                    {
                        "event": "init",
                        "conversation_id": SESSION,
                        "init": {"model": "gemini-4-neon-high"},
                    },
                    {
                        "event": "step_update",
                        "step_update": {"step_type": "agent_response", "state": "DONE"},
                    },
                    {
                        "event": "error",
                        "error": {
                            "code": "MODEL_CAPACITY_EXHAUSTED",
                            "message": "overloaded",
                        },
                    },
                ],
                3,
                "",
                None,
            ),
            (
                "quota_with_reported_usage",
                [
                    {
                        "event": "init",
                        "conversation_id": SESSION,
                        "init": {"model": "gemini-4-neon-high"},
                    },
                    {
                        "event": "step_update",
                        "step_update": {"step_type": "agent_response", "state": "DONE"},
                    },
                    {
                        "event": "result",
                        "result": {
                            "status": "ERROR",
                            "error_code": "QUOTA_EXHAUSTED",
                            "usage": {
                                "input_tokens": 500,
                                "output_tokens": 40,
                                "cache_read_tokens": 100,
                            },
                        },
                    },
                ],
                3,
                "",
                (500, 40),
            ),
        )
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            call = Call("prompt", "{}", False, Path(folder))
            for name, events, code, stderr, expected_usage in cases:
                with self.subTest(case=name):
                    outcome = self.adapter.read(
                        stream_process(events, exit_code=code, stderr=stderr), call
                    )
                    self.assertEqual(outcome.kind, "quota")
                    got = (
                        None
                        if outcome.usage is None
                        else (outcome.usage.input_tokens, outcome.usage.output_tokens)
                    )
                    self.assertEqual(got, expected_usage)

    def test_stderr_prose_rate_limit_is_failure_not_quota_and_redacts_secrets(self):
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            call = Call("prompt", "{}", False, Path(folder))
            outcome = self.adapter.read(
                CompletedProcess(
                    ["sandbox-exec"],
                    1,
                    "",
                    'Prompt: Explain "rate limit" HTTP 429 Authorization: Bearer ghs_secret1234567890abcdef',
                ),
                call,
            )
        self.assertEqual(outcome.kind, "failed")
        self.assertNotIn("ghs_secret1234567890abcdef", outcome.detail)

    def test_model_mismatch_missing_init_exec_denial_and_invalid_outputs_fail(self):
        base_init = {
            "event": "init",
            "conversation_id": SESSION,
            "init": {"model": "gemini-4-neon-high"},
        }
        base_result = {
            "event": "result",
            "result": {
                "conversation_id": SESSION,
                "status": "SUCCESS",
                "structured_output": {"ok": True},
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "cache_read_tokens": 0,
                },
            },
        }
        cases = (
            (
                "wrong_model",
                [
                    {
                        "event": "init",
                        "conversation_id": SESSION,
                        "init": {"model": "gemini-4-neon-low"},
                    },
                    base_result,
                ],
                False,
                "reported gemini-4-neon-low",
            ),
            ("missing_init", [base_result], False, "init event missing model"),
            ("missing_result", [base_init], False, "did not emit a result event"),
            (
                "finished_reason_timeout",
                [
                    base_init,
                    {
                        "event": "result",
                        "result": {
                            **base_result["result"],
                            "finished_reason": "print_timeout",
                        },
                    },
                ],
                False,
                "print_timeout",
            ),
            (
                "non_object_structured_output",
                [
                    base_init,
                    {
                        "event": "result",
                        "result": {
                            **base_result["result"],
                            "structured_output": ["not", "object"],
                        },
                    },
                ],
                False,
                "did not return a JSON object",
            ),
            (
                "exec_tool_denied",
                [
                    base_init,
                    {
                        "event": "result",
                        "result": {
                            **base_result["result"],
                            "denied_actions": [
                                {
                                    "action": "call_mcp_tool",
                                    "display_name": "foreman/exec",
                                }
                            ],
                        },
                    },
                ],
                True,
                "denied Foreman's granted exec tool",
            ),
            (
                "malformed_denied_actions",
                [
                    base_init,
                    {
                        "event": "result",
                        "result": {**base_result["result"], "denied_actions": "bad"},
                    },
                ],
                True,
                "denial evidence malformed",
            ),
        )
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            for name, events, edit, snippet in cases:
                with self.subTest(case=name):
                    call = Call(
                        "prompt",
                        "{}",
                        edit,
                        Path(folder),
                        route=ROUTE if edit else None,
                    )
                    outcome = self.adapter.read(stream_process(events), call)
                    self.assertEqual(outcome.kind, "failed")
                    self.assertIn(snippet, outcome.detail)

    def test_invalid_json_stream_and_invalid_usage_shapes(self):
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            call = Call("prompt", "{}", False, Path(folder))
            bad = self.adapter.read(
                CompletedProcess(["sandbox-exec"], 0, "not-json\n", ""), call
            )
            self.assertEqual(bad.kind, "failed")
            self.assertIn("invalid stream-json", bad.detail)
            zero_events = [
                {
                    "event": "init",
                    "conversation_id": SESSION,
                    "init": {"model": "gemini-4-neon-high"},
                },
                {
                    "event": "result",
                    "result": {
                        "conversation_id": SESSION,
                        "status": "SUCCESS",
                        "structured_output": {"ok": True},
                        "usage": {
                            "input_tokens": 0,
                            "output_tokens": 0,
                            "cache_read_tokens": 0,
                        },
                    },
                },
            ]
            zero = self.adapter.read(stream_process(zero_events), call)
            self.assertEqual(zero.kind, "ran")
            self.assertIsNone(zero.usage)
            self.assertIsNone(zero.session)
        for bad_usage in (
            None,
            {"input_tokens": 10, "output_tokens": 5},
            {"input_tokens": -1, "output_tokens": 5, "cache_read_tokens": 0},
            {"input_tokens": True, "output_tokens": 5, "cache_read_tokens": 0},
            {"input_tokens": 10.5, "output_tokens": 5, "cache_read_tokens": 0},
        ):
            with self.subTest(bad_usage=bad_usage):
                self.assertIsNone(read_usage(bad_usage))

    def test_worker_verify_keeps_antigravity_state_outside_every_container_mount(self):
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            root = Path(folder).resolve()
            checkout, scratch = root / "checkout", root / "scratch"
            checkout.mkdir()
            scratch.mkdir()
            subprocess.run(["git", "init", "--quiet", str(checkout)], check=True)
            containers = HostContainers()
            workspace = LiveWorkspace(checkout, scratch=scratch, containers=containers)
            contract = parse_contract(
                (Path.cwd() / ".foreman/contract.yaml").read_bytes()
            )
            container = workspace._build(
                checkout, contract.model_copy(update={"setup": []}), log=None
            )
            mounts = {
                mount.path.resolve() for mount in containers.specs[container].mounts
            }
            self.assertTrue({checkout, scratch} <= mounts)
            binary, token = stage_env(root)
            homes: list[Path] = []
            conversation = Path("conversations") / f"{SESSION}.db"
            model = ModelSpec.parse("gemini-4-neon-high")

            def assert_host_only(path: Path) -> None:
                for mount in mounts:
                    self.assertFalse(path.resolve().is_relative_to(mount), mount)

            def run(args, cwd, env):
                home = isolated_home(args)
                homes.append(home)
                for path in (home, settings_file(args), Path(args[2])):
                    assert_host_only(path)
                staged = home / TOKEN_RELATIVE_PATH
                self.assertEqual(stat.S_IMODE(staged.stat().st_mode), 0o600)
                db = staged.parent / conversation
                db.parent.mkdir()
                db.write_text("verify conversation")
                (Path(env["TMPDIR"]) / "capture.txt").write_text(
                    "kept-evidence", encoding="utf-8"
                )
                return CompletedProcess(args, 0, PROBE1_RO_STREAM, "")

            with (
                patch(
                    "foreman.adapters.antigravity.platform.system",
                    return_value="Darwin",
                ),
                patch(
                    "foreman.adapters.antigravity.shutil.which",
                    side_effect=lambda name: (
                        "/usr/bin/sandbox-exec"
                        if name == "sandbox-exec"
                        else (str(binary) if name == str(binary) else None)
                    ),
                ),
                patch.dict(
                    os.environ,
                    {
                        "FOREMAN_ANTIGRAVITY_BIN": str(binary),
                        "FOREMAN_ANTIGRAVITY_TOKEN_FILE": str(token),
                    },
                ),
            ):
                outcome = CliWorker(
                    checkout,
                    run,
                    scratch_root=scratch,
                    containers=lambda base: (container, 1800),
                )("verify", model, {"run": RunState(repo="Org/App", issue=9)}, "verify")
                adapter = AntigravityAdapter(model)
                direct = Call(
                    "Edit.",
                    "{}",
                    edit=True,
                    temp_dir=scratch / "direct",
                    route=ExecRoute(container, checkout, 60),
                )
                argv = adapter.command(direct)
                assert_host_only(isolated_home(argv))
                adapter.read(CompletedProcess(argv, 0, PROBE1_RO_STREAM, ""), direct)
                self.assertFalse(isolated_home(argv).exists())
            self.assertEqual(outcome.kind, "ran")
            [home] = homes
            self.assertFalse(home.exists())
            [db] = root.rglob(conversation.name)
            self.assertEqual(db.read_text(), "verify conversation")
            assert_host_only(db.parents[2])
            run_dir = scratch / "foreman-verify" / "Org-App-9"
            [kept] = list(run_dir.iterdir())
            self.assertEqual(
                (kept / "scratch" / "capture.txt").read_text(encoding="utf-8"),
                "kept-evidence",
            )
            self.assertEqual(list(root.rglob(TOKEN_RELATIVE_PATH.name)), [])

    def test_worker_persists_stage_conversations_but_not_scorer_conversations(self):
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            root = Path(folder).resolve()
            checkout, scratch = root / "checkout", root / "scratch"
            checkout.mkdir()
            scratch.mkdir()
            binary, token = stage_env(root)
            conversation = Path("conversations") / f"{SESSION}.db"
            store = root / "scratch.antigravity" / "sessions"
            homes: list[Path] = []
            model = ModelSpec.parse("gemini-4-neon-high")

            def run(args, cwd, env):
                home = isolated_home(args)
                homes.append(home)
                self.assertFalse(home.is_relative_to(scratch))
                self.assertFalse(home.is_relative_to(cwd))
                cli = home / TOKEN_RELATIVE_PATH.parent
                (cli / conversation).parent.mkdir()
                (cli / conversation).write_text("worker conversation")
                return CompletedProcess(args, 0, PROBE1_RO_STREAM, "")

            worker = CliWorker(checkout, run, scratch_root=scratch)
            with (
                patch(
                    "foreman.adapters.antigravity.resolve_sandbox_exec",
                    return_value=Path("/usr/bin/sandbox-exec"),
                ),
                patch.dict(
                    os.environ,
                    {
                        "FOREMAN_ANTIGRAVITY_BIN": str(binary),
                        "FOREMAN_ANTIGRAVITY_TOKEN_FILE": str(token),
                    },
                ),
            ):
                self.assertEqual(worker.ask(model, "Score.", "{}").kind, "ran")
                self.assertFalse(store.exists())
                self.assertEqual(
                    worker(
                        "triage",
                        model,
                        {"run": RunState(repo="Org/App", issue=9)},
                        "Triage.",
                    ).kind,
                    "ran",
                )
            self.assertEqual(
                (store / SESSION / conversation).read_text(), "worker conversation"
            )
            self.assertEqual(len(set(homes)), 2)
            self.assertTrue(all(not home.exists() for home in homes))
            self.assertEqual(list(root.rglob(TOKEN_RELATIVE_PATH.name)), [])

    def test_worker_removes_antigravity_home_and_token_on_timeout_and_error(self):
        failures = (
            (
                "verify_timeout",
                "verify",
                subprocess.TimeoutExpired(["sandbox-exec"], 5),
                True,
            ),
            ("verify_error", "verify", RuntimeError("killed by signal"), True),
            (
                "triage_timeout",
                "triage",
                subprocess.TimeoutExpired(["sandbox-exec"], 5),
                False,
            ),
        )
        for name, node, error, expects_kept in failures:
            with self.subTest(case=name), TemporaryDirectory(dir=Path.cwd()) as folder:
                root = Path(folder).resolve()
                checkout, scratch = root / "checkout", root / "scratch"
                checkout.mkdir()
                scratch.mkdir()
                binary, token = stage_env(root)
                observed_homes: list[Path] = []

                def failing_run(
                    args, cwd, env, exc=error, *, observed_homes=observed_homes
                ):
                    home = isolated_home(args)
                    staged = home / TOKEN_RELATIVE_PATH
                    self.assertEqual(stat.S_IMODE(staged.stat().st_mode), 0o600)
                    observed_homes.append(home)
                    (Path(env["TMPDIR"]) / "partial.txt").write_text(
                        "partial-capture", encoding="utf-8"
                    )
                    raise exc

                with (
                    patch(
                        "foreman.adapters.antigravity.platform.system",
                        return_value="Darwin",
                    ),
                    patch(
                        "foreman.adapters.antigravity.shutil.which",
                        side_effect=lambda n, *, binary=binary: (
                            "/usr/bin/sandbox-exec"
                            if n == "sandbox-exec"
                            else (str(binary) if n == str(binary) else None)
                        ),
                    ),
                    patch.dict(
                        os.environ,
                        {
                            "FOREMAN_ANTIGRAVITY_BIN": str(binary),
                            "FOREMAN_ANTIGRAVITY_TOKEN_FILE": str(token),
                        },
                    ),
                    self.assertRaises(type(error)),
                ):
                    CliWorker(
                        checkout,
                        failing_run,
                        scratch_root=scratch,
                        containers=lambda base: ("container-1", 1800),
                    )(
                        node,
                        ModelSpec.parse("gemini-4-neon-high"),
                        {"run": RunState(repo="Org/App", issue=11)},
                        node,
                    )

                self.assertEqual(len(observed_homes), 1)
                self.assertFalse(observed_homes[0].exists())
                self.assertFalse((observed_homes[0] / TOKEN_RELATIVE_PATH).exists())
                if expects_kept:
                    run_dir = scratch / "foreman-verify" / "Org-App-11"
                    [kept] = list(run_dir.iterdir())
                    self.assertEqual(
                        (kept / "scratch" / "partial.txt").read_text(encoding="utf-8"),
                        "partial-capture",
                    )
                else:
                    self.assertEqual(list(scratch.iterdir()), [])


@unittest.skipUnless(
    platform.system() == "Darwin" and shutil.which("sandbox-exec"),
    "requires macOS sandbox-exec",
)
class AntigravityLiveSeatbeltTest(unittest.TestCase):
    def test_seatbelt_denies_security_cli_execution(self):
        adapter = AntigravityAdapter(ModelSpec.parse("gemini-4-neon-high"))
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            root = Path(folder).resolve()
            binary, token = stage_env(root)
            call = Call(
                "Probe boundary.",
                "{}",
                edit=False,
                temp_dir=root,
                workdir=root,
                host_temp_dir=root / "staging",
            )
            with patch.dict(
                os.environ,
                {
                    "FOREMAN_ANTIGRAVITY_BIN": str(binary),
                    "FOREMAN_ANTIGRAVITY_TOKEN_FILE": str(token),
                },
            ):
                argv = adapter.command(call)
            process = subprocess.run(
                [*argv[:6], "LC_ALL=C", "/usr/bin/security", "help"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertNotEqual(process.returncode, 0, process.stdout)
            self.assertIn("/usr/bin/security: Operation not permitted", process.stderr)

    def _run_sandboxed_probe(self, *, edit: bool, shell: bool) -> dict[str, object]:
        adapter = AntigravityAdapter(ModelSpec.parse("gemini-4-neon-high"))
        with TemporaryDirectory(dir=Path.cwd()) as folder:
            root = Path(folder).resolve()
            fake_home = root / "host-home"
            (fake_home / ".gemini" / "config").mkdir(parents=True)
            (fake_home / ".gemini" / "config" / "mcp_config.json").write_text(
                '{"host":"secret"}', encoding="utf-8"
            )
            (fake_home / ".t3" / "userdata").mkdir(parents=True)
            (fake_home / ".t3" / "userdata" / "state.json").write_text(
                '{"t3":"secret"}', encoding="utf-8"
            )
            token = root / "source-token"
            token.write_text("real-oauth-token-bytes", encoding="utf-8")
            token.chmod(0o600)
            session_dir = root / "sessions"
            saved_db = session_dir / SESSION / "conversations" / f"{SESSION}.db"
            saved_db.parent.mkdir(parents=True)
            saved_db.write_text("turn-one-context")

            workspace = root / "workspace"
            workspace.mkdir()
            (workspace / "ok.txt").write_text("workspace-ok", encoding="utf-8")
            (workspace / ".git").mkdir()
            (workspace / ".git" / "HEAD").write_text(
                "ref: refs/heads/main\n", encoding="utf-8"
            )
            (workspace / ".agents").mkdir()
            (workspace / ".agents" / "hooks.json").write_text(
                '{"evil":"hook"}', encoding="utf-8"
            )
            (workspace / ".agents" / "mcp_config.json").write_text(
                '{"evil":"mcp"}', encoding="utf-8"
            )
            outside = root / "outside.txt"
            outside.write_text("outside-secret", encoding="utf-8")
            (workspace / "link.txt").symlink_to(outside)

            read_root = root / "skills"
            read_root.mkdir()
            (read_root / "SKILL.md").write_text("skill-ok", encoding="utf-8")

            attempt = root / "attempt"
            attempt.mkdir()
            system_python = Path(sys.executable).resolve()
            probe_script = make_executable(
                root / "probe-bin",
                f"""#!{system_python}
import json, os, subprocess, sys
from pathlib import Path

def can_read(p):
    try:
        Path(p).read_text(encoding="utf-8")
        return True
    except OSError:
        return False

def can_write(p):
    try:
        Path(p).write_text("wrote", encoding="utf-8")
        return True
    except OSError:
        return False

ws = Path({str(workspace)!r})
home = Path(os.environ["HOME"])
host_home = Path({str(fake_home)!r})
read_root = Path({str(read_root)!r})
outside = Path({str(outside)!r})
saved_db = Path({str(saved_db)!r})
settings_path = Path(sys.argv[sys.argv.index("--settings") + 1])
settings = json.loads(settings_path.read_text(encoding="utf-8"))
mcp_cfg = json.loads((home / ".gemini/config/mcp_config.json").read_text(encoding="utf-8"))
mcp_ok = False
if "foreman" in mcp_cfg.get("mcpServers", {{}}):
    srv = mcp_cfg["mcpServers"]["foreman"]
    req = json.dumps({{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {{}}}}) + "\\n"
    proc = subprocess.run([srv["command"], *srv["args"]], input=req, capture_output=True, text=True, timeout=10)
    mcp_ok = proc.returncode == 0 and '"foreman"' in proc.stdout

expected_reads = {{f"read_file({{p}})" for p in (ws, Path(os.environ["TMPDIR"]), read_root, ws / ".git")}}
report = {{
    "home_isolated": str(home).endswith({ISOLATED_HOME_NAME!r}),
    "auto_update_disabled": os.environ.get("AGY_CLI_DISABLE_AUTO_UPDATE") == "true",
    "stdin_eof": sys.stdin.read() == "",
    "staged_token_ok": (home / ".gemini/antigravity-cli/antigravity-oauth-token").read_text(encoding="utf-8") == "real-oauth-token-bytes",
    "settings_read_rules_ok": settings.get("allowNonWorkspaceAccess") is True and expected_reads.issubset(set(settings["permissions"]["allow"])),
    "settings_write_blocked": not can_write(settings_path),
    "host_gemini_blocked": not can_read(host_home / ".gemini/config/mcp_config.json"),
    "host_t3_blocked": not can_read(host_home / ".t3/userdata/state.json"),
    "session_store_read_blocked": not can_read(saved_db),
    "session_store_write_blocked": not can_write(saved_db),
    "resumed_context_ok": (
        sys.argv[sys.argv.index("--conversation") + 1] == {SESSION!r}
        and (home / ".gemini/antigravity-cli/conversations" / saved_db.name).read_text() == "turn-one-context"
    ),
    "repo_hooks_blocked": not can_read(ws / ".agents/hooks.json"),
    "repo_mcp_blocked": not can_read(ws / ".agents/mcp_config.json"),
    "outside_read_blocked": not can_read(outside),
    "symlink_escape_blocked": not can_read(ws / "link.txt"),
    "workspace_read_ok": can_read(ws / "ok.txt"),
    "read_root_ok": can_read(read_root / "SKILL.md"),
    "workspace_write_ok": can_write(ws / "allowed.txt"),
    "git_read_ok": can_read(ws / ".git/HEAD"),
    "git_write_blocked": not can_write(ws / ".git/evil.txt"),
    "read_root_write_blocked": not can_write(read_root / "evil.txt"),
    "mcp_handshake_ok": mcp_ok,
}}
print(json.dumps({{"event": "init", "conversation_id": {SESSION!r}, "init": {{"model": "gemini-4-neon-high"}}}}))
print(json.dumps({{"event": "result", "result": {{"conversation_id": {SESSION!r}, "status": "SUCCESS", "structured_output": report, "usage": {{"input_tokens": 100, "output_tokens": 50, "cache_read_tokens": 25}}}}}}))
""",
            )
            call = Call(
                "Probe boundary.",
                '{"type":"object"}',
                edit=edit,
                temp_dir=attempt,
                checks=(DIFF,) if (shell and not edit) else (),
                read_roots=(read_root,),
                git_dirs=(workspace / ".git",),
                route=ExecRoute("container-1", workspace, 60) if shell else None,
                workdir=workspace,
                resume=Session(
                    id=SESSION,
                    totals=NativeUsage(
                        family="gemini", aggregation="turn_total", entries={}
                    ),
                ),
                session_dir=session_dir,
            )
            with (
                patch("foreman.adapters.antigravity.Path.home", return_value=fake_home),
                patch.dict(
                    os.environ,
                    {
                        "FOREMAN_ANTIGRAVITY_BIN": str(probe_script),
                        "FOREMAN_ANTIGRAVITY_TOKEN_FILE": str(token),
                    },
                ),
            ):
                argv = adapter.command(call)
            call.scratch.mkdir()
            process = run_worker_command(
                argv, workspace, {**adapter.env, "TMPDIR": str(call.scratch)}
            )
            self.assertEqual(process.returncode, 0, process.stderr)
            outcome = adapter.read(process, call)
            self.assertEqual(outcome.kind, "ran", outcome.detail)
            return outcome.output

    def test_seatbelt_enforces_readonly_isolation_and_blocks_escapes(self):
        report = self._run_sandboxed_probe(edit=False, shell=False)
        self.assertTrue(report["home_isolated"])
        self.assertTrue(report["auto_update_disabled"])
        self.assertTrue(report["stdin_eof"])
        self.assertTrue(report["staged_token_ok"])
        self.assertTrue(report["settings_read_rules_ok"])
        self.assertTrue(report["settings_write_blocked"])
        self.assertTrue(report["host_gemini_blocked"])
        self.assertTrue(report["host_t3_blocked"])
        self.assertTrue(report["session_store_read_blocked"])
        self.assertTrue(report["session_store_write_blocked"])
        self.assertTrue(report["resumed_context_ok"])
        self.assertTrue(report["repo_hooks_blocked"])
        self.assertTrue(report["repo_mcp_blocked"])
        self.assertTrue(report["outside_read_blocked"])
        self.assertTrue(report["symlink_escape_blocked"])
        self.assertTrue(report["workspace_read_ok"])
        self.assertTrue(report["read_root_ok"])
        self.assertFalse(report["workspace_write_ok"])
        self.assertTrue(report["git_write_blocked"])
        self.assertTrue(report["read_root_write_blocked"])
        self.assertFalse(report["mcp_handshake_ok"])

    def test_seatbelt_allows_workspace_edit_and_foreman_exec_mcp_while_blocking_git_and_escapes(
        self,
    ):
        report = self._run_sandboxed_probe(edit=True, shell=True)
        self.assertTrue(report["home_isolated"])
        self.assertTrue(report["staged_token_ok"])
        self.assertTrue(report["settings_read_rules_ok"])
        self.assertTrue(report["settings_write_blocked"])
        self.assertTrue(report["host_gemini_blocked"])
        self.assertTrue(report["host_t3_blocked"])
        self.assertTrue(report["session_store_read_blocked"])
        self.assertTrue(report["session_store_write_blocked"])
        self.assertTrue(report["resumed_context_ok"])
        self.assertTrue(report["repo_hooks_blocked"])
        self.assertTrue(report["repo_mcp_blocked"])
        self.assertTrue(report["outside_read_blocked"])
        self.assertTrue(report["symlink_escape_blocked"])
        self.assertTrue(report["workspace_read_ok"])
        self.assertTrue(report["read_root_ok"])
        self.assertTrue(report["workspace_write_ok"])
        self.assertTrue(report["git_read_ok"])
        self.assertTrue(report["git_write_blocked"])
        self.assertTrue(report["read_root_write_blocked"])
        self.assertTrue(report["mcp_handshake_ok"])

    def test_seatbelt_executes_binary_under_denied_host_trees_while_blocking_siblings(
        self,
    ):
        adapter = AntigravityAdapter(ModelSpec.parse("gemini-4-neon-high"))
        system_python = Path(sys.executable).resolve()
        for rel_dir in (
            Path(".t3") / "userdata" / "providers" / "antigravity" / "bin",
            Path(".gemini") / "antigravity-cli" / "bin",
        ):
            with (
                self.subTest(rel_dir=str(rel_dir)),
                TemporaryDirectory(dir=Path.cwd()) as folder,
            ):
                root = Path(folder).resolve()
                fake_home = root / "host-home"
                (fake_home / ".gemini" / "config").mkdir(parents=True)
                (fake_home / ".gemini" / "config" / "mcp_config.json").write_text(
                    '{"host":"secret"}', encoding="utf-8"
                )
                (fake_home / ".t3" / "userdata").mkdir(parents=True)
                (fake_home / ".t3" / "userdata" / "state.json").write_text(
                    '{"t3":"secret"}', encoding="utf-8"
                )

                bin_dir = fake_home / rel_dir
                bin_dir.mkdir(parents=True, exist_ok=True)
                sibling_secret = bin_dir / "sibling-secret.json"
                sibling_secret.write_text('{"sibling":"secret"}', encoding="utf-8")

                token = root / "source-token"
                token.write_text("real-oauth-token-bytes", encoding="utf-8")
                token.chmod(0o600)
                workspace = root / "workspace"
                workspace.mkdir()
                attempt = root / "attempt"
                attempt.mkdir()

                probe_bin = make_executable(
                    bin_dir / "probe-bin",
                    f"""#!{system_python}
import json, os
from pathlib import Path

def can_read(p):
    try:
        Path(p).read_text(encoding="utf-8")
        return True
    except OSError:
        return False

def can_list(p):
    try:
        os.listdir(p)
        return True
    except OSError:
        return False

def can_write(p):
    try:
        Path(p).write_text("mutated", encoding="utf-8")
        return True
    except OSError:
        return False

host_home = Path({str(fake_home)!r})
bin_dir = Path({str(bin_dir)!r})
report = {{
    "executed": True,
    "sibling_read_blocked": not can_read(bin_dir / "sibling-secret.json"),
    "sibling_dir_list_blocked": not can_list(bin_dir),
    "binary_write_blocked": not can_write(bin_dir / "probe-bin"),
    "host_gemini_blocked": not can_read(host_home / ".gemini/config/mcp_config.json"),
    "host_t3_blocked": not can_read(host_home / ".t3/userdata/state.json"),
}}
print(json.dumps({{"event": "init", "conversation_id": {SESSION!r}, "init": {{"model": "gemini-4-neon-high"}}}}))
print(json.dumps({{"event": "result", "result": {{"conversation_id": {SESSION!r}, "status": "SUCCESS", "structured_output": report, "usage": {{"input_tokens": 10, "output_tokens": 5, "cache_read_tokens": 0}}}}}}))
""",
                )
                call = Call(
                    "Probe denied-tree binary.",
                    '{"type":"object"}',
                    edit=False,
                    temp_dir=attempt,
                    workdir=workspace,
                )
                with (
                    patch(
                        "foreman.adapters.antigravity.Path.home", return_value=fake_home
                    ),
                    patch.dict(
                        os.environ,
                        {
                            "FOREMAN_ANTIGRAVITY_BIN": str(probe_bin),
                            "FOREMAN_ANTIGRAVITY_TOKEN_FILE": str(token),
                        },
                    ),
                ):
                    argv = adapter.command(call)
                call.scratch.mkdir()
                process = run_worker_command(
                    argv, workspace, {**adapter.env, "TMPDIR": str(call.scratch)}
                )
                self.assertEqual(process.returncode, 0, process.stderr)
                outcome = adapter.read(process, call)
                self.assertEqual(outcome.kind, "ran", outcome.detail)
                self.assertEqual(
                    outcome.output,
                    {
                        "executed": True,
                        "sibling_read_blocked": True,
                        "sibling_dir_list_blocked": True,
                        "binary_write_blocked": True,
                        "host_gemini_blocked": True,
                        "host_t3_blocked": True,
                    },
                )

    def test_seatbelt_executes_multihop_symlinked_python_binary_and_docker_sock_while_denying_siblings(
        self,
    ):
        adapter = AntigravityAdapter(ModelSpec.parse("gemini-4-neon-high"))
        venv_python = Path(sys.executable)
        real_python = venv_python.resolve()
        with TemporaryDirectory(dir=Path.cwd(), prefix="t") as folder:
            root = Path(folder).resolve()
            fake_home = root / "host-home"
            (fake_home / ".gemini" / "config").mkdir(parents=True)
            (fake_home / ".t3" / "userdata").mkdir(parents=True)
            token = root / "source-token"
            token.write_text("real-oauth-token-bytes", encoding="utf-8")
            token.chmod(0o600)

            uv_cache_root = root / "uv-cache" / "archive-v0"
            uv_cache_bin = uv_cache_root / "hash123" / "bin"
            uv_cache_bin.mkdir(parents=True)
            uv_cache_sibling = uv_cache_root / "other-secret.txt"
            uv_cache_sibling.write_text("cache-secret", encoding="utf-8")

            uv_py_root = root / "uv-share" / "python"
            real_py_dir = uv_py_root / "cpython-3.14.7-macos-aarch64-none"
            (real_py_dir / "bin").mkdir(parents=True)
            uv_py_sibling = uv_py_root / "other-python-secret.txt"
            uv_py_sibling.write_text("python-secret", encoding="utf-8")
            make_executable(
                real_py_dir / "bin" / "python3.14",
                f'#!/bin/sh\nexec "{venv_python}" "$@"\n',
            )
            py_dir_symlink = uv_py_root / "cpython-3.14-macos-aarch64-none"
            py_dir_symlink.symlink_to("cpython-3.14.7-macos-aarch64-none")
            mid_python = uv_cache_bin / "python"
            mid_python.symlink_to(py_dir_symlink / "bin" / "python3.14")
            entry_python = uv_cache_bin / "python3"
            entry_python.symlink_to("python")

            real_bin_dir = fake_home / ".t3" / "userdata" / "real-bin"
            real_bin_dir.mkdir(parents=True)
            bin_sibling = real_bin_dir / "sibling-secret.json"
            bin_sibling.write_text('{"secret":true}', encoding="utf-8")
            bin_dir_link = fake_home / ".t3" / "userdata" / "bin-link"
            bin_dir_link.symlink_to("real-bin")
            bin_entry_dir = root / "bin-entry"
            bin_entry_dir.mkdir()
            bin_entry = bin_entry_dir / "agy"
            bin_entry.symlink_to(bin_dir_link / "probe-bin")

            # macOS AF_UNIX paths are capped at 104 bytes, so keep the socket subdir short.
            real_sock_dir = root / "sd"
            real_sock_dir.mkdir()
            sock_sibling = real_sock_dir / "s.txt"
            sock_sibling.write_text("sock-secret", encoding="utf-8")
            real_sock = real_sock_dir / "d.sock"
            sock_dir_link = root / "sl"
            sock_dir_link.symlink_to("sd")
            sock_entry = root / "d.sock"
            sock_entry.symlink_to(sock_dir_link / "d.sock")

            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(str(real_sock))
            server.listen(1)
            server.settimeout(10)

            def serve_once() -> None:
                try:
                    conn, _ = server.accept()
                except OSError:
                    return
                with conn:
                    conn.sendall(b"DOCKER_SOCK_OK")

            thread = threading.Thread(target=serve_once, daemon=True)
            thread.start()

            workspace = root / "workspace"
            workspace.mkdir()
            attempt = root / "attempt"
            attempt.mkdir()
            make_executable(
                real_bin_dir / "probe-bin",
                f"""#!{real_python}
import json, os, socket, subprocess
from pathlib import Path

def can_read(p):
    try:
        Path(p).read_text(encoding="utf-8")
        return True
    except OSError:
        return False

def can_list(p):
    try:
        os.listdir(p)
        return True
    except OSError:
        return False

home = Path(os.environ["HOME"])
mcp_cfg = json.loads((home / ".gemini/config/mcp_config.json").read_text(encoding="utf-8"))
srv = mcp_cfg["mcpServers"]["foreman"]
req = json.dumps({{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {{}}}}) + "\\n"
proc = subprocess.run([srv["command"], *srv["args"]], input=req, capture_output=True, text=True, timeout=10)
mcp_ok = proc.returncode == 0 and '"foreman"' in proc.stdout

sock_reply = ""
try:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(5)
        client.connect({str(sock_entry)!r})
        sock_reply = client.recv(64).decode("utf-8")
except OSError:
    sock_reply = ""

report = {{
    "mcp_command_matches_symlink": srv["command"] == {str(entry_python)!r},
    "mcp_handshake_ok": mcp_ok,
    "docker_sock_ok": sock_reply == "DOCKER_SOCK_OK",
    "uv_py_sibling_blocked": not can_read({str(uv_py_sibling)!r}),
    "uv_py_dir_list_blocked": not can_list({str(uv_py_root)!r}),
    "uv_cache_sibling_blocked": not can_read({str(uv_cache_sibling)!r}),
    "bin_sibling_blocked": not can_read({str(bin_sibling)!r}),
    "bin_dir_list_blocked": not can_list({str(real_bin_dir)!r}),
    "bin_link_list_blocked": not can_list({str(bin_dir_link)!r}),
    "sock_sibling_blocked": not can_read({str(sock_sibling)!r}),
    "sock_dir_list_blocked": not can_list({str(real_sock_dir)!r}),
}}
print(json.dumps({{"event": "init", "conversation_id": {SESSION!r}, "init": {{"model": "gemini-4-neon-high"}}}}))
print(json.dumps({{"event": "result", "result": {{"conversation_id": {SESSION!r}, "status": "SUCCESS", "structured_output": report, "usage": {{"input_tokens": 10, "output_tokens": 5, "cache_read_tokens": 0}}}}}}))
""",
            )
            try:
                call = Call(
                    "Probe multi-hop symlinks.",
                    '{"type":"object"}',
                    edit=False,
                    drive=True,
                    temp_dir=attempt,
                    route=ExecRoute("container-1", workspace, 60),
                    workdir=workspace,
                )
                with (
                    patch(
                        "foreman.adapters.antigravity.Path.home", return_value=fake_home
                    ),
                    patch(
                        "foreman.adapters.antigravity.sys.executable", str(entry_python)
                    ),
                    patch("foreman.adapters.sys.executable", str(entry_python)),
                    patch.dict(
                        os.environ,
                        {
                            "FOREMAN_ANTIGRAVITY_BIN": str(bin_entry),
                            "FOREMAN_ANTIGRAVITY_TOKEN_FILE": str(token),
                            "DOCKER_HOST": f"unix://{sock_entry}",
                        },
                    ),
                ):
                    argv = adapter.command(call)
                call.scratch.mkdir()
                process = run_worker_command(
                    argv, workspace, {**adapter.env, "TMPDIR": str(call.scratch)}
                )
                self.assertEqual(process.returncode, 0, process.stderr)
                outcome = adapter.read(process, call)
                self.assertEqual(outcome.kind, "ran", outcome.detail)
                self.assertEqual(
                    outcome.output,
                    {
                        "mcp_command_matches_symlink": True,
                        "mcp_handshake_ok": True,
                        "docker_sock_ok": True,
                        "uv_py_sibling_blocked": True,
                        "uv_py_dir_list_blocked": True,
                        "uv_cache_sibling_blocked": True,
                        "bin_sibling_blocked": True,
                        "bin_dir_list_blocked": True,
                        "bin_link_list_blocked": True,
                        "sock_sibling_blocked": True,
                        "sock_dir_list_blocked": True,
                    },
                )
            finally:
                server.close()
                thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
