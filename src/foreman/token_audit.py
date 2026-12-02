"""Measure Foreman prompt text and a saved issue ledger offline."""

import argparse
from collections import defaultdict
from collections.abc import Sequence
import json
from pathlib import Path
import sqlite3
from typing import NotRequired

from pydantic import TypeAdapter, ValidationError
from typing_extensions import TypedDict

from foreman.budget import token_summary
from foreman.runner import issue_thread, saved_run
from foreman.stage_output import AttemptRecord
from foreman.stages import STAGES
from foreman.state import checkpoint_store
from foreman.worker import PromptTestSelection, assignment


class PromptSample(TypedDict):
    stage: str
    state: dict[str, object]
    instruction: str
    kept: NotRequired[str | None]


_SAMPLES = TypeAdapter(list[PromptSample])
_REVIEW_SELECTION = TypeAdapter(PromptTestSelection)
_BYTES_PER_TEXT_TOKEN = 4


def _prompt_size(sizes: Sequence[int]) -> dict[str, object]:
    count = sum(sizes)
    return {
        "prompt_bytes": count,
        "estimated_text_tokens": count / _BYTES_PER_TEXT_TOKEN,
        "prompts_measured": len(sizes),
    }


def measure_prompts(samples: Sequence[PromptSample]) -> dict[str, object]:
    sizes: dict[str, list[int]] = defaultdict(list)
    for sample in samples:
        stage = sample["stage"]
        if stage not in STAGES:
            raise ValueError(f"Unknown prompt stage {stage!r}.")
        kept = sample.get("kept")
        state = sample["state"]
        if "review_test_selection" in state:
            state = {
                **state,
                "review_test_selection": _REVIEW_SELECTION.validate_python(
                    state["review_test_selection"]
                ),
            }
        prompt = assignment(
            stage,
            state,
            sample["instruction"],
            Path(kept) if kept is not None else None,
        )
        sizes[stage].append(len(prompt.encode("utf-8")))
    return {
        "bytes_per_estimated_text_token": _BYTES_PER_TEXT_TOKEN,
        "stages": {
            stage: _prompt_size(counts) for stage, counts in sorted(sizes.items())
        },
        "total": _prompt_size([size for counts in sizes.values() for size in counts]),
    }


def _usage_summary(attempts: Sequence[AttemptRecord]) -> dict[str, object]:
    summary = token_summary(attempts)
    sizes = [size for row in attempts if (size := row.get("prompt_bytes")) is not None]
    raw_complete = sum(
        row["outcome"] != "cli_missing"
        and (usage := row["usage"]) is not None
        and usage["cache_creation"] is not None
        and usage["cache_read"] is not None
        for row in attempts
    )
    return {
        **_prompt_size(sizes),
        "attempts": len(attempts),
        "paid_attempts": summary.charged,
        "known_work_tokens": summary.known,
        "unknown_work_attempts": summary.unknown,
        "known_raw_tokens": sum(total for total, _ in summary.buckets.values()),
        "unknown_raw_attempts": summary.charged - raw_complete,
        "usage": {
            bucket: {"known_tokens": total, "attempts_measured": available}
            for bucket, (total, available) in summary.buckets.items()
        },
    }


def measure_attempts(attempts: Sequence[AttemptRecord]) -> dict[str, object]:
    # Resume snapshots can repeat a row. Its latest copy can carry added provenance.
    unique: dict[str | int, AttemptRecord] = {}
    for index, row in enumerate(attempts):
        unique[row.get("attempt_id", "") or index] = row
    by_stage: dict[str, list[AttemptRecord]] = defaultdict(list)
    for row in unique.values():
        by_stage[row["stage"]].append(row)
    stages: dict[str, object] = {}
    for stage, rows in sorted(by_stage.items()):
        by_model: dict[str | None, list[AttemptRecord]] = defaultdict(list)
        for row in rows:
            by_model[row["model"]].append(row)
        stages[stage] = {
            **_usage_summary(rows),
            "models": [
                {"model": model, **_usage_summary(group)}
                for model, group in sorted(
                    by_model.items(), key=lambda pair: pair[0] or ""
                )
            ],
        }
    return {
        "bytes_per_estimated_text_token": _BYTES_PER_TEXT_TOKEN,
        "stages": stages,
        "total": _usage_summary(list(unique.values())),
        "attempts": [
            {
                key: value
                for key, value in row.items()
                if key
                in (
                    "attempt_id",
                    "stage",
                    "model",
                    "outcome",
                    "prompt_bytes",
                    "usage",
                    "native_usage",
                    "methods",
                    "provenance",
                )
            }
            for row in unique.values()
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    replay = commands.add_parser(
        "prompts", help="measure rendered assignments from a JSON fixture"
    )
    replay.add_argument(
        "fixture",
        type=Path,
        help="array of stage, state, instruction and optional kept (scratch parent)",
    )
    ledger = commands.add_parser(
        "saved",
        help="read the latest saved snapshot using the matching Foreman release",
    )
    ledger.add_argument("--checkpoint", type=Path, default=checkpoint_store())
    ledger.add_argument("--repo", required=True)
    ledger.add_argument("--issue", type=int, required=True)
    args = parser.parse_args(argv)
    report: dict[str, object]
    try:
        if args.command == "prompts":
            fixture: Path = args.fixture
            report = measure_prompts(
                _SAMPLES.validate_json(fixture.read_bytes(), strict=True)
            )
        else:
            checkpoint: Path = args.checkpoint
            thread = issue_thread(args.repo, args.issue)
            saved = saved_run(checkpoint, thread)
            if saved is None:
                raise ValueError(f"No saved run for {thread}.")
            result = saved.result
            report = measure_attempts(result.get("attempts", []))
            report.update(
                issue=thread,
                release=result["run"].release,
                stop=result["stop"],
                checked_head=result["checks"].verified_head,
            )
    except ValidationError:
        # The validation error may contain the private fixture's state or instructions.
        parser.error("Invalid prompt fixture or saved run data.")
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
