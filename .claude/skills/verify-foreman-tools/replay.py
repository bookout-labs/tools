"""Replay a signed drawing reply and its duplicate against candidate Foreman code."""

from importlib.util import find_spec
import hmac
import json
import os
from pathlib import Path
import sys


BOUNDARIES = {
    "intake.issue_comment": (set(), {"wake"}),
    "implement.lane_wave": ({"human_qa", "cursors"}, set()),
}
INTAKE = "intake.issue_comment"
WAVE = "implement.lane_wave"


def wave(fixture, saved, prompt, comment):
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import Command

    from foreman.github import IssueComment
    from foreman.stage_output import PlanState, ReviewState
    from foreman.state import (
        ChecksState,
        LaneBuild,
        RunState,
        StartSettings,
        WorkState,
        checkpoint_serializer,
    )
    from foreman.steps import StageRun, StepResume, implement

    delivery = saved["delivery"]
    repo, issue = fixture["issue"].split("#")
    target = RunState(
        repo=repo,
        issue=int(issue),
        base_sha=delivery["base"],
        request=f"Replay drawing reply\n\nlarge plan {delivery['drawing']} index.json",
    )
    plan = PlanState.model_validate(delivery["plan"]).model_copy(
        update={"human_qa": saved["human_qa"]}
    )
    step = "implement.lane_wave"
    steps = (step,)
    state = {
        "run": target,
        "plan": plan,
        "checks": ChecksState(),
        "work": WorkState(branch="replay"),
        "review": ReviewState(review_run_id=delivery["admission"]),
        "attempts": delivery["attempts"],
        "steps": list(steps),
        "lane_build": LaneBuild.model_validate({"cursors": saved["cursors"]}),
    }

    class Pins:
        files = {
            "index.json": json.dumps(delivery["index"]).encode(),
            "proof.json": b"{}",
        }

        def tracked_file(self, revision, path):
            return self.files.get(path) if revision == delivery["drawing"] else None

        def filesystem_path_key(self):
            return lambda path: path

        def tracked_entries(self, revision):
            return {}

    class Comments:
        def issue_comment_records(self, repository, number):
            return [IssueComment(body=comment, user={"login": saved["login"]})]

    def worker(*args):
        raise AssertionError(
            "The pinned reply checkpoint has no scheduled worker calls."
        )

    start = StartSettings(human_login=saved["login"], max_tokens=1, max_budget_usd="1")
    run = StageRun(
        Pins(),
        Comments(),
        None,
        3,
        worker,
        worker,
        start=start,
        resumed_step=StepResume(step, steps, len(delivery["attempts"]), {}),
        for_lane=lambda *_: run,
    )
    stage = implement.compile_stage(run)
    graph = stage.builder.compile(
        checkpointer=InMemorySaver(serde=checkpoint_serializer()),
        interrupt_after=["lane_wave"],
    )
    config = {"configurable": {"thread_id": fixture["issue"]}}
    graph.invoke(state, config)
    snapshot = graph.get_state(config)
    if snapshot.interrupts:
        (paused,) = snapshot.interrupts
        graph.invoke(
            Command(
                resume={
                    "interrupt": paused.id,
                    "revision": prompt.revision,
                    "answer": prompt.answer_in(comment),
                }
            ),
            config,
        )
        snapshot = graph.get_state(config)
    values = snapshot.values
    fields = {
        "human_qa": values["plan"].model_dump(mode="json")["human_qa"],
        "cursors": {
            key: {"question": cursor.question}
            for key, cursor in values["lane_build"].cursors.items()
        },
    }
    successor = f"implement.{snapshot.next[0]}" if snapshot.next else None
    result = str(
        values.get("halt")
        or values.get("stop")
        or ("lanes_advanced" if successor == "implement.prepare" else "waiting")
    )
    return result, fields, successor


def observe(fixture, saved):
    from foreman.accept import OpenRun
    from foreman.receiver import answered, receive
    from foreman.stage_output import HumanPrompt

    index, step = saved["event"], saved["next"]
    if step is None:
        if index == len(fixture["events"]):
            return {"final_result": saved["result"]}
        step, index = INTAKE, index + 1
    event = fixture["events"][index - 1]
    prompt = HumanPrompt(
        stage="implement",
        revision=saved["revision"],
        question=saved["cursors"]["alpha"]["question"],
    )
    prompts = [prompt] if prompt.question else []
    if step == INTAKE:
        saved["effects"].pop("wake", None)
        saved["causes"].pop("wake", None)

        class Runs:
            def open(self, repo, issue):
                return OpenRun(saved["login"], None, tuple(prompts))

        body = json.dumps(event["payload"]).encode()
        secret = b"local replay fixture"
        signature = "sha256=" + hmac.new(secret, body, "sha256").hexdigest()
        inputs = {"open_revisions": [item.revision for item in prompts], "event": event}
        fields, effects, successor = {}, {}, None
        try:
            wakes = receive(
                event["name"], signature, body, secret, Runs(), lambda _: None
            )
            effects = {"wake": [list(wake) for wake in wakes]}
            result, successor = answered(wakes), WAVE if wakes else None
        except Exception as exc:
            result = f"raised {type(exc).__name__}"
    else:
        inputs = {
            "wake": saved["effects"]["wake"],
            "comment": event["payload"]["comment"]["body"],
        }
        fields, effects, successor = {}, {}, None
        try:
            result, fields, successor = wave(fixture, saved, prompt, inputs["comment"])
        except Exception as exc:
            result = f"raised {type(exc).__name__}"
    stage, name = step.split(".")
    row = [stage, name, index if step == INTAKE else saved["waves"] + 1]
    causes = {key: saved["causes"][key] for key in inputs if key in saved["causes"]}
    saved.update(fields)
    saved["effects"].update(effects)
    saved["causes"] = {
        key: source
        for key, source in saved["causes"].items()
        if key not in effects and not ("cursors" in fields and key == "open_revisions")
    }
    saved.update(
        event=index,
        next=successor if step == INTAKE else None,
        result=result,
        waves=saved["waves"] + (step == WAVE),
        last=row,
    )
    return dict(
        row=row,
        inputs=inputs,
        result=result,
        saved_fields=fields,
        effects=effects,
        next_step=successor,
        causes=causes,
    )


def main():
    operation, root = sys.argv[1], Path(sys.argv[2])
    fixture = json.loads((root / "fixture.json").read_bytes())
    path = Path("state.json")
    saved = json.loads(
        (path if path.exists() else root / "starting-state.json").read_bytes()
    )
    request = json.load(sys.stdin)
    if operation == "preflight":
        assert set(fixture["observations"]) == BOUNDARIES.keys()
        assert (
            len(fixture["events"]) == 2
            and saved["event"] == 0
            and saved["next"] is None
        )
        for event in fixture["events"]:
            payload = event["payload"]
            assert (
                f"{payload['repository']['full_name']}#{payload['issue']['number']}"
                == fixture["issue"]
            )
        assert all(
            find_spec(name) for name in ("langgraph", "jwt", "watchfiles", "pydantic")
        )
        assert all(
            not os.access(root / name, os.W_OK)
            for name in (
                "candidate",
                "replay.py",
                "starting-state.json",
                "fixture.json",
            )
        )
        assert (
            not (root / "candidate/.git").exists()
            and not os.access("/", os.W_OK)
            and os.access(".", os.W_OK)
        )
        assert os.listdir("/sys/class/net") == ["lo"] and not any(
            key.startswith(("FOREMAN_APP_", "GH_TOKEN", "GITHUB_TOKEN"))
            for key in os.environ
        )
        for item in request["replacements"]:
            boundary = ".".join(item["row"][:2])
            fields, effects = BOUNDARIES[boundary]
            outcome = item["outcome"]
            assert (
                fields >= outcome["saved_fields"].keys()
                and effects >= outcome["effects"].keys()
            )
            assert item["next_step"] in (
                (None, WAVE) if boundary == INTAKE else (None, "implement.prepare")
            )
        return
    if operation == "replace":
        assert request["row"] == saved["last"]
        outcome = request["outcome"]
        step = ".".join(request["row"][:2])
        fields, effects = BOUNDARIES[step]
        saved.update(outcome["saved_fields"])
        saved["effects"].update(outcome["effects"])
        for key in effects:
            saved["causes"][key] = request["row"]
        if "cursors" in fields:
            saved["causes"]["open_revisions"] = request["row"]
        successor = request["next_step"]
        if successor != WAVE or saved["effects"].get("wake"):
            saved["next"] = successor if step == INTAKE else None
        saved["result"] = outcome["result"]
        reply = {
            "next_step": saved["next"] if step == INTAKE else successor,
            "residual_effects": {
                key: saved["effects"][key]
                for key in effects - outcome["effects"].keys()
                if key in saved["effects"]
            },
        }
    else:
        sys.path.insert(0, str(root / "candidate/src"))
        reply = observe(fixture, saved)
    path.write_text(json.dumps(saved))
    print(json.dumps(reply))


if __name__ == "__main__":
    main()
