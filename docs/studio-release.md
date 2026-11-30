# Studio releases

The Studio LaunchAgent owns the signed webhook inbox on port 8787, where Tailscale Funnel already sends GitHub deliveries. It runs two private receivers: active on 8788 and candidate on 8789. Only the smoke repositories go to the candidate during the release smoke. The production receipt is local on port 8790.

## Bootstrap the LaunchAgent

1. Prepare a dedicated, clean checkout with the Studio controller installed in its `.venv` and a separate full-history tools Git clone for ancestry and smoke worktrees. Keep the controller checkout in place when the active release changes.
2. Prove an initial release that includes the managed receiver and daily smoke lock, then record that smoke-verified SHA, its annotated delivery tag and schema. The first controller needs an initial release that understands the private completion protocol.
3. Check the existing App's tag publisher with a scratch annotated ref and issue report. Verify that the tools installation has contents and issues write access and delivers both push and pull request webhooks to the existing Funnel URL.
4. Replace the fields in the [LaunchAgent template](../examples/studio-release/labs.bookout.foreman-receiver.plist) with absolute paths and the initial release values. Retain the Studio's existing Foreman environment, model profile and webhook secret. Install during a drained maintenance window because launchd will stop the legacy listener. Leave the Funnel URL and port unchanged.
5. Update the daily smoke to run from a clean checkout of the current smoke-verified pin with the same Foreman state directory. Both forms of smoke use the Studio smoke lock. A daily smoke that encounters a release smoke returns 78 before filing work.
6. Replay a real deploy and a forced smoke failure. Check that the failure leaves the prior SHA active and posts one report on #516. After both replays, activate the tools production check with `python3 .foreman/studio-production-check.py "$1"`, `not_deployed_exit: 3` and the contract's existing timeout.

## Recover an interrupted deploy

The journal and inbox are in `release.sqlite3` under `--state`. The controller writes `active-pin` atomically before starting the pinned private receiver. On startup it reads the journal, checks the receiver SHA and schema, and finishes a recorded switch. If GitHub already holds the exact intended annotated tag, the controller adopts it. A mismatched tag stays intact. A smoke interrupted before its verdict is recorded restores the prior release and posts on #516. A restore failure leaves intake held while the front service continues accepting deliveries to disk.

When the service reports recovery required, repair the worker startup and restart the controller. Leave the journal and inbox in place so it can complete recovery. The next eligible main SHA can deploy after recovery. Delivery completion, including admitted lock waiters and dependents, precedes a switch.

To retry a failed SHA still on main, drain and stop the service, run its launch command once with `--retry-sha SHA` appended, then start the normal service. The controller will recheck the queue and use the same failure report if the retry fails.
