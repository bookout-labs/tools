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


def observe(fixture, saved):
    from foreman.accept import OpenRun
    from foreman.lane_questions import LaneQuestion, latest_replies, save_replies
    from foreman.receiver import answered, receive
    from foreman.stage_output import HumanPrompt, PlanState
    from foreman.state import LaneBuild

    index, step = saved["event"], saved["next"]
    if step is None:
        if index == len(fixture["events"]):
            return {"final_result": saved["result"]}
        step, index = INTAKE, index + 1
    event = fixture["events"][index - 1]
    prompt = HumanPrompt(stage="implement", revision=saved["revision"], question=saved["cursors"]["alpha"]["question"])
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
            wakes = receive(event["name"], signature, body, secret, Runs(), lambda _: None)
            effects = {"wake": [list(wake) for wake in wakes]}
            result, successor = answered(wakes), WAVE if wakes else None
        except Exception as exc:
            result = f"raised {type(exc).__name__}"
    else:
        inputs = {"wake": saved["effects"]["wake"], "comment": event["payload"]["comment"]["body"]}
        state = {"lane_build": LaneBuild.model_validate({"cursors": saved["cursors"]}),
                 "plan": PlanState(human_qa=saved["human_qa"])}
        fields, effects, successor = {}, {}, None
        try:
            replies = latest_replies(prompts, [inputs["comment"]])
            update = save_replies(state, [LaneQuestion("alpha", 8, prompt, None)], replies)
            if update:
                fields = {"human_qa": update["plan"].model_dump(mode="json")["human_qa"],
                          "cursors": {key: {"question": cursor.question} for key, cursor in update["lane_build"].cursors.items()}}
            result = "lanes_advanced" if update else "waiting"
        except Exception as exc:
            result = f"raised {type(exc).__name__}"
    stage, name = step.split(".")
    row = [stage, name, index if step == INTAKE else saved["waves"] + 1]
    causes = {key: saved["causes"][key] for key in inputs if key in saved["causes"]}
    saved.update(fields)
    saved["effects"].update(effects)
    saved["causes"] = {key: source for key, source in saved["causes"].items() if key not in effects and
                       not ("cursors" in fields and key == "open_revisions")}
    saved.update(event=index, next=successor, result=result, waves=saved["waves"] + (step == WAVE), last=row)
    return dict(row=row, inputs=inputs, result=result, saved_fields=fields, effects=effects, next_step=successor, causes=causes)


def main():
    operation, root = sys.argv[1], Path(sys.argv[2])
    fixture = json.loads((root / "fixture.json").read_bytes())
    path = Path("state.json")
    saved = json.loads((path if path.exists() else root / "starting-state.json").read_bytes())
    request = json.load(sys.stdin)
    if operation == "preflight":
        assert set(fixture["observations"]) == BOUNDARIES.keys()
        assert len(fixture["events"]) == 2 and saved["event"] == 0 and saved["next"] is None
        for event in fixture["events"]:
            payload = event["payload"]
            assert f"{payload['repository']['full_name']}#{payload['issue']['number']}" == fixture["issue"]
        assert all(find_spec(name) for name in ("langgraph", "jwt", "watchfiles", "pydantic"))
        assert all(not os.access(root / name, os.W_OK) for name in ("candidate", "replay.py", "starting-state.json", "fixture.json"))
        assert not (root / "candidate/.git").exists() and not os.access("/", os.W_OK) and os.access(".", os.W_OK)
        assert os.listdir("/sys/class/net") == ["lo"] and not any(key.startswith(("FOREMAN_APP_", "GH_TOKEN", "GITHUB_TOKEN")) for key in os.environ)
        for item in request["replacements"]:
            boundary = ".".join(item["row"][:2])
            fields, effects = BOUNDARIES[boundary]
            outcome = item["outcome"]
            assert fields >= outcome["saved_fields"].keys() and effects >= outcome["effects"].keys()
            assert item["next_step"] in ((None, WAVE) if boundary == INTAKE else (None,))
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
            saved["next"] = successor
        saved["result"] = outcome["result"]
        reply = {"next_step": saved["next"], "residual_effects": {
            key: saved["effects"][key] for key in effects - outcome["effects"].keys() if key in saved["effects"]}}
    else:
        sys.path.insert(0, str(root / "candidate/src"))
        reply = observe(fixture, saved)
    path.write_text(json.dumps(saved))
    print(json.dumps(reply))


if __name__ == "__main__":
    main()
