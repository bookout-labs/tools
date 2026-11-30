---
name: verify-foreman-tools
description: Verify a bookout-labs/tools change at its published head using offline unit tests, strict Pyright, and the graph drawing the change implements.
---

# Verify a tools change

1. Match `git rev-parse HEAD` to Foreman's published head. Read the acceptance criteria and changed paths. If the change implements a drawn step, read that step and the corresponding transition or invariant in `docs/graph/blueprint/`. If drawing text changed, read its diff and the surrounding rules before judging the behavior.
2. In the prepared Python 3.12 attempt container, run each named test by its file pattern as the `foreman-check` user, as the contract's check does. As root, SQLite's WAL events count as saves and the smoke tests fail falsely. For example:

   ```sh
   runuser -u foreman-check -- env \
     LANGGRAPH_STRICT_MSGPACK=true \
     FOREMAN_PINNED_SKILL_REPO=/opt/foreman-pstack \
     FOREMAN_PINNED_MATT_SKILLS=/opt/foreman-matt-skills \
     .venv/bin/python -m unittest discover -s tests -p test_doctor.py
   runuser -u foreman-check -- .venv/bin/python -m pyright --pythonpath .venv/bin/python
   ```

   Run the contract's check for the full suite and JUnit evidence. Pyright passes with zero errors. For each criterion, cite the test assertion or offline observation that proves it. Mark skipped tests and missing evidence explicitly.
3. Use the suite's local fixtures for GitHub, workers, containers, and saved runs. Never run `foreman start`, `foreman wake`, `foreman receive`, or `foreman smoke` against a real repository.
4. Record the head, each command and exit code, and the relevant output. Confirm the checkout's diff still matches the head under verification.

## Synthetic replay

For the pinned drawing-reply scenario, use `.foreman/replay-fixture.json` and
`.foreman/replay-starting-state.json`. Provision the local replay image from the
admitted base before preflight:

```sh
docker build -t foreman-tools-replay:1 -f .claude/skills/verify-foreman-tools/replay.Dockerfile .
```

The replay driver supplies the pinned input files and candidate as read-only
exports. The adapter keeps state and effect targets in the rig's tmpfs.
Trace keys are exact JSON values by default. Use `{"$type":"string"}` for
variable text and omit keys that must be absent.
