# Blueprint decisions

## Agreed direction

Agreed by the owner 2026-11-22. “i agree with all of your take aways from this book” and “if I didn't comment on any of those takeaways, then I'm good with them”.

- Roll out each version and its merge authority through synthetic replays, smoke repositories, about three real issues, then normal volume.
- Start a run when the Ready label is added to an issue. A webhook delivers the trigger and the issue's run label and status comment mirror the run's state (D6).
- Use GitHub, the CARR record layer (the team's record and doctrine store) and T3 Code (the app that hosts the coordinator or personal agent) as the shared context system. Git versions the blueprint.
- Keep worker configuration separate from stage procedures. Agreed by the owner 2026-11-22.
- Add scorers, benchmarks and fix PRs driven by observed failures. Agreed by the owner 2026-11-22.
- Complete delivery on an observed merge. Agreed by the owner 2026-11-22.
- Keep typed outputs, budgets and exact-head checks. Agreed by the owner 2026-11-22.
- Redesign Foreman from the owner's 2026-11-24 brief, items 1 to 24, as one drawing approved once before any build (tools #299). The merge waits on checks the builder cannot influence, and plain code is preferred over a model's opinion. Every item replaces or removes something. The redesign folds in tools #160 to #165, #248, #274 and #292.

[Notion’s book (archived)](https://web.archive.org/web/20261121015523/https://www.notion.com/a-new-shape-for-work)

## D1. What sends a pull request back?

Agreed by the owner 2026-11-22. The findings table in the blueprint weighs concrete path, likelihood and cost to decide which evidenced findings send the pull request back (#478). Other findings stay with the PR. Revised by the 2026-11-24 brief (#299, item 17): review asks three fixed questions, each in a fresh pass. A blocking finding about issue fit or breakage carries a failing demonstration that Foreman runs at the head. If it does not fail, the finding is advisory. A blocking fix-or-patch finding cites the file:line of the code it duplicates or works around. Another model family is a preference. If that family is unavailable, dispatch uses the next qualified model in the configured order, including the builder's family. When no qualified model is available, dispatch stops with worker_unavailable, and adding Ready resumes the run (#379). Warp workers advise and can suggest revisions. [Warp code review](https://docs.warp.dev/factories/use-cases/code-review/)

## D2. Who queues the pull request?

Agreed by the owner 2026-11-22. “I'm good with the trust ladder”. Foreman queues the exact reviewed revision after required checks pass, under the authority earned through synthetic replays, live smoke, a limited batch of about three real issues and normal volume. GitHub enforces approvals and queue rules. Revised by the 2026-11-24 brief (#299, item 19): merge_held is the default until a synthetic branch probe proves the App and outside writers cannot move the branch during an open merge request. The probe is part of doctor's full check, which admission runs whenever the contract file's digest has no green record, and merge needs a merge queue ruleset. Revised by D19 (2026-11-28): the probe is deleted and merge_held now comes only from FOREMAN_MERGE_HOLD. Release dependents through admission only after the production check confirms the merge (D12). A person decides when to merge in Warp. [Warp lifecycle](https://docs.warp.dev/factories/how-factories-work/)

## D3. Who approves a plan?

Agreed by the owner 2026-11-22. Revised by the 2026-11-24 brief (#299, item 8). The checking model can approve the plan once Foreman validates the repository, the file list and the assumption citations. The plan proceeds when the independent check clears it, without the human's review. The human may comment through their coordinator or personal agent. A `foreman stop` comment posted on the issue under the human's identity ends the run cancelled, at the next stage entry at the latest. Revised by Fable's T19 ruling Q5 (2026-11-24): a stop counts only when its comment was created after Ready was last added to the issue, so adding Ready again asks for the run again and an older stop no longer applies. The digest approval is deleted, because nobody was shown the digest and no step waited on it. Ask the human through the agent when an unresolved choice needs their judgment. Warp's default planning flow asks for human approval. [Warp gates](https://docs.warp.dev/factories/blueprints/gates/)

#479 scopes drawing approval to an expressly selected large plan. The existing checker question binds the answer to the drawing, admitted base and cleared candidate before filing.

## D4. Keep the 400-line cap?

Agreed by the owner 2026-11-22. Remove the 400-line gate and its override. Report the changed-line count for the checked tree. Split work at real dependencies while planning. Warp's default flow encourages scoped work without a universal threshold. [Warp lifecycle](https://docs.warp.dev/factories/how-factories-work/)

## D5. Which conversation continues?

Agreed by the owner 2026-11-22. Revised by the 2026-11-24 brief (#299, item 2). The builder keeps one conversation for the life of the PR. Dispatch saves its session on every accepted answer that reported its totals, not only on quota. A failed check, a failed criterion, a review finding, a merge repair or the call that Ready makes again after a halt resumes it when the checkout fingerprint matches the saved one and the chosen model is the one that holds the conversation. Otherwise the builder starts fresh. Each review pass and each Verify drive uses a fresh session. Warp continues a worker's conversation during revisions. [Warp workers](https://docs.warp.dev/factories/factory-agents/)

## D6. How does a run start and show its state?

Agreed by the owner 2026-11-22: A. A run starts when the Ready label is added to an issue in any repository where the App is installed, on an organization or a personal account. The issue shows the run's state as one run label (Ready, Doing, Needs answer, Stopped or Done) plus a status comment with the typed result and its links, so a halt stays distinct from a merge. Project boards are optional views. An organization board can collect labeled issues with GitHub's built-in auto-add workflow. GitHub sends `projects_v2_item` events only for organization-owned Projects, so a board column cannot be the trigger for personal repositories. Warp starts runs from filtered GitHub events, including issue labels. [Warp triggers](https://docs.warp.dev/factories/automation-triggers/) · [GitHub issues webhook](https://docs.github.com/en/webhooks/webhook-events-and-payloads#issues) · [GitHub Projects webhook](https://docs.github.com/en/webhooks/webhook-events-and-payloads#projects_v2_item)

## D7. Which worker methods belong in each step?

Agreed by the owner 2026-11-22: as recommended. Warp assigns reusable skills to workers. Keep the pinned how and why skills for research, architect for planning, statechart for stateful work, interrogate's evidence probe for the independent plan review, practical TDD for bug fixes, benchmark-checklist for performance work and review-quality's evidence rubric. Revised by the 2026-11-24 brief (#299, item 5): every skill loads whole at its pinned commit, as Warp loads a SKILL.md. No skill is cut to a line range. Add six methods:

- Research on bugs and regressions builds a feedback loop first with Matt Pocock's `diagnosing-bugs`.
- Spec applies the vertical-slice and blocking-edge rules from Matt Pocock's `to-tickets` when a parent splits into children.
- Verify drives the change with the target repository's own `verify-<app>` skill (D11). pstack `create-verification-skill` creates it and `maintain-verification-skill` keeps it current.
- Implement runs the target repository's own formal verification skill, `formal-<area>`, on changes that touch the verified code. pstack `create-formal-verification-skill` creates it and `maintain-formal-verification-skill` updates it when a change is intended. Formal verification is opt-in per repository: it runs only where the repository has its own skill. Agreed by the owner 2026-11-23 ("A").
- Review checks what the change could break beyond the diff with pstack `blast-radius`.
- Fix PRs driven by observed failures, outside the stages, use pstack `correct`.

Leave out `to-spec` and Matt Pocock's `triage` and `code-review`. `triage` decides with a maintainer whether an issue is ready for an agent. That work ends when Ready is added, so it belongs to the coordinator or personal agent before a run. `to-spec` writes a spec from a conversation with a person and lists the modules to build, which a slice never names (item 6). What both ask of a plan, stated behavior, testable criteria and what is out of scope, the slice schema and spec's validate step already require. Measure the selection using the synthetic benchmarks. [Warp skills](https://docs.warp.dev/factories/factory-skills/)

## D8. Where should checks and evidence live?

Agreed by the owner 2026-11-22. Delete the proof step and universal tool-fact veto. Run Foreman's exact-tree check inside the editing loop, keep evidence the issue asks for, and let GitHub run its required checks. Revised by the 2026-11-24 brief (#299, items 9, 10 and 15): before the build, a separate worker in the verifier role writes acceptance tests that plain code proves fail at the base. The builder cannot edit them or the protected files. After a passing check, plain code mutates a capped sample of changed lines and sends any mutation no test notices back to the builder. Warp's builder runs repository checks. [Warp issue-to-PR guide](https://docs.warp.dev/guides/agent-workflows/running-an-issue-to-pr-blueprint/)

## D9. Which paths can a slice name?

Agreed by the owner 2026-11-22: (a). Revised by the 2026-11-24 brief (#299, items 6 and 7). A slice states observable behavior, non-goals and how each criterion is proven, and never names a code edit. Builds and uses seams are removed. A slice keeps depends_on and an advisory list of files it expects to touch. Each listed existing path is a Git-tracked regular file in the pinned target checkout. Reject directories and symlinks. Each fact the plan relies on outside the target checkout cites a tracked file in a related repository at its pinned commit or becomes a gate question. Warp's spec states desired behavior, non-goals and validation criteria. Foreman validates exact paths and citations to bind the plan to pinned checkouts. [Warp gates](https://docs.warp.dev/factories/blueprints/gates/)

## D10. What happens after an interruption?

Agreed by the owner 2026-11-22: (a) with (ii). Resume at the interrupted step and reconcile before repeating a model call or remote write. If a model call's usage is ambiguous, charge the worst case to the budget, log usage unknown, and continue within the remaining allowance. Ruled by Fable on 2026-11-25 (#382): what begins that resume is Ready added again. A run whose process died is found when Foreman next takes its lock, and Ready resumes it at the interrupted step. Foreman runs no watchdog. Ruled by Fable on 2026-11-26 (#382, review of #415): the worst case of a call that was sent and left no result is the allowance saved on its reservation, which is the most that call was allowed. The resume is a start and reads the caps again, so the run goes on when each cap that charge reached has been raised, and otherwise stops with budget_exceeded. Foreman reconciles calls and writes at the saved step because its local CLIs and GitHub effects can outlive the process. Warp's platform retries a transient error itself. Foreman is a command with no supervisor, so a person asks again. [Warp lifecycle](https://docs.warp.dev/factories/how-factories-work/)

## D11. Where does end-to-end verification run?

Agreed by the owner 2026-11-23: "2. Warp does it that way for a reason. It's the better design choice", then "1-A, 2-yes, 3-yes". Warp runs user-level verification as its own stage with its own worker. The worker builds and starts the app from the pull request, uses it as a user would, and reports each criterion as passed, failed or unverified with evidence. It never edits, approves or merges, and the evidence complements code review rather than replacing it.

- A Verify stage runs between Implement and Review. It drives the published head with the target repository's own `verify-<app>` skill, found at the contract file's verify skill path. Doctor's readiness check requires that skill, so the `no_skill` route is removed.
- Foreman posts one evidence comment for the tested head. If the head moved, Foreman posts the evidence marked stale and returns to Implement, which reconciles the moved head as it does after Review. Warp's publication step ends instead. Foreman diverges because nothing may verify or review a head until Foreman has reconciled it.
- A known checked head that Merge returns for fresh review keeps the evidence already posted for it. Its code is unchanged, so Verify doesn't run again.
- The verifier prefers a qualified model from a different family from the builders, as the reviewer does.
- Revised by the owner 2026-11-24, verify A (decision 67c6553f): a failed criterion goes back to Implement and counts toward the failed-check cap. An unverified criterion blocks the merge unless the plan marked it not drivable with a reason. This reverses the earlier line "a failed criterion never routes straight to Implement".
- `verify-<app>` moves from Implement to the Verify worker, so the builder runs only the repository checks.
- The worker that reviews is called `reviewer`, and the new worker is called `verifier`, matching Warp's terms.

Warp's recipe starts on a maintainer's label. Foreman runs unattended, so Verify runs on every published head and gates Review. [Warp Computer Use verification](https://docs.warp.dev/factories/use-cases/computer-use-verification/)

## D12. What happens when a merge fails in production?

Agreed by the owner 2026-11-24, rollback A (decision 74a43493). After Foreman's merge, Foreman runs the target contract's read-only production check against the merge commit. If it fails, Foreman files a revert issue carrying Ready whose slice reverts the merge commit, so the revert runs through the normal path, and files a regression issue with the evidence. The run ends `reverted` and releases no dependents. This supersedes only the "a person decides on rollback" part of the 2026-11-23 ruling (tools #26). Warp's incident recipe investigates production read-only and leaves rollback to people. Foreman reverts its own merge because no person stands between review and production. [Warp production incidents](https://docs.warp.dev/factories/use-cases/production-incident-resolution/)

## D13. Can Foreman merge when the reviewer shares the builder's family?

Agreed by the owner 2026-11-24, merge B (decision 57aa3a15). Foreman merges even when the reviewer is the builder's model family. No change may add a human approval or merge step. The merge instead waits on checks the builder cannot influence: acceptance tests written before the build, the mutation check, Verify's verdict and review demonstrations that plain code runs. Warp's reviewer runs on a different model, and a human merges. [Warp code review](https://docs.warp.dev/factories/use-cases/code-review/)

#479 scopes exact-head human authorization to an expressly selected large plan. The existing merge gate carries the authorization and Foreman queues through the usual GitHub path.

## D14. What must a target repository supply?

From the owner's 2026-11-24 update to the brief (#299, items 22 to 24). Each target repository carries one contract file, `.foreman/contract.yaml`, holding the check command, its time limit and its JUnit XML test report, container image and setup commands, how to start the app and tell it is up, the related repositories, each pinned per run at admission, the names of the secrets the app needs, the verify skill path, the mutation command and the production check. Repository variables keep only the human login, the budget caps and the merge hold. `foreman doctor --repo OWNER/NAME` checks readiness in plain code. At every start of a run the runner runs doctor's GitHub requirements, and only a new run then runs its contract requirements, in triage.admit, all before any paid call. Doctor also requires that the human login can write to the repository (#357), so a mistyped login stops the start. A repository that fails any of doctor's requirements starts or resumes no run. `docs/target-repo-setup.md` is generated from doctor's list. Two choices are the auditor's, not audit findings, and stay open to pushback: moving the check command from a repository variable into the contract file, and not building an onboarding command until a third repository needs one. Warp keeps the image, setup commands, repositories and secrets in the factory definition. Ruled by Fable on 2026-11-27 (#318): the check's time limit is the contract's check_timeout_seconds, 1800 seconds when unset, because the time a check takes belongs to the repository's code and the contract is a protected file the builder cannot change. Setup's thirty minutes is one figure in Foreman, not a field. [Warp runners](https://docs.warp.dev/factories/runners/)

## D15. What did the owner rule on the v3 review's questions?

Agreed by the owner 2026-11-27: "I'll go with all your recommendations on those 18 questions". The whole-design review of the v3 build ended with 18 questions for the owner, each with options and a recommendation. Each ruling below is that recommendation. Question 2, the 15 redraws made after v3 was approved, is D17.

- Question 1, the branch probe. GitHub has no rule that refuses a push to a PR's branch only while its merge is armed, so no repository could pass the old probe. The probe now proves what GitHub does and Foreman already handles: a push while armed drops the PR from the merge queue and Foreman reads the moved head. This revises D2's 2026-11-24 wording. The probe also opens its PR again while GitHub answers that the branch it has just created is not readable yet. Revised by D19: the probe is deleted.
- Question 3, small issues and the assumptions check. Triage only classifies, and every plan is drafted in spec.draft, so the assumptions check (item 7) runs for a small issue as it does for a large one. Triage's answer has no slice. A drafted plan with one slice is built by the same run, and a child issue carries its parent plan's assumptions, which validate checks on the child's run. The cost is one more paid call for each small issue.
- Question 4, what makes production confirm wait. The repository's production check command waits for the deploy itself, within its time limit, and Foreman runs it once. This is what was built. A GitHub deployment event that wakes confirm may come later, if app and engine report deployments to GitHub.
- Question 5, a repository with no app. The contract's start is optional, and doctor skips the start requirement when the contract names none.
- Question 6, routing defects. The gate and the record for a valid result with no route are deleted from the drawing. CI already checks that every result has exactly one route, and nothing built them.
- Question 7, the review scorer's label for a good clean review. review_quality gains the label clean, for a review with no blocking finding and no later escape, so a correct review with nothing to block is no longer scored empty_or_noise.
- Question 8, where verify's evidence goes and what the final comment links. The evidence comment stays on the PR, and the issue's final status comment links it. The run saves the link, so SCHEMA_VERSION is 43.
- Question 9, related services have no health check. A related repository in the contract gains health and timeout_seconds, as the app's start has, and its service must answer its health command before any check or worker uses it.
- Question 10, two fields with no drawn meaning. The drawing now gives the values the code uses: work_kind is feature, bug_fix, refactoring or perf_issue, and spec_gate is ready or needs_human. No code changed.
- Question 11, saved proof records. Foreman saves the mutation sample's mutations with each result, and the production check's command, exit code and time, because nobody else sees those two checks. It saves no record of the new tests failing at the base. The saved shape changes with question 8's, under SCHEMA_VERSION 43.
- Question 12, a revert's test deletions. A revert that changes only files its merge commit changed may lose any base test. Foreman does not run the check at the merge commit's parent to list the exact tests that commit added. Reverts are rare and review reads the diff. This is what was built.
- Question 13, whether the issue closes after merge. The PR closes its issue with a closing keyword, so the merge closes the issue and the closed-issue recheck reaches a dependent whose prerequisite no Foreman run owns. The code already did this and did not change.
- Question 14, children and Ready. file_children adds Ready to every child except a CI workflow slice and hands each one straight to admission, because intake ignores Foreman's own label updates. This is what was built.
- Question 15, how a question reaches the human and comes back. The step pauses inside itself, so needs_human has no edge. The status comment shows the question with its reply marker, the line foreman answer and the question's ID, and an issue comment under the human's login that starts with that line wakes the run with the answer. This is what was built.
- Question 16, the parent issue after its children are filed. It gets Done and stays open, and nothing updates it when the children merge. GitHub's sub-issue progress bar already shows that. This is what was built.
- Question 17, the revert run's details. Its slice has one drive criterion, that the default branch no longer carries the merge commit's changes and the check passes. Mutate samples nothing and routes mutations_caught. The regression issue holds the failed check's output. This is what was built.
- Question 18, what the issue text is for a child. Review pass (a) on a child issue also gets the parent issue's text, because Foreman wrote the child's own text from the plan. Pass (a) is the one check meant to catch a plan that drifted from what was asked.

## D16. Where do worker shell commands run, and what network does the attempt container have?

Ruled by Fable, the design's author, on 2026-11-24 (T19 rulings Q1 to Q4, asked by tools coordinator seat an for S7, S9, S10 and S18). The rulings drew what item 3 already meant and closed three gaps the drawing left open.

- Q1. The worker CLI stays on the Foreman host with its model credentials. Every shell command a worker runs goes into the attempt container, which replaces the CLI's own host sandbox as the boundary for those commands. A call whose shell cannot be routed into the container fails closed and runs no command on the host (IM13).
- Q2. How an adapter routes its shell into the container is below the drawing. A model whose CLI cannot route its shell there is not qualified for implement.tests, implement.edit or verify.drive, and dispatch moves to the next qualified model. A reviewer without the route still qualifies; its shell commands, the check included, fail closed. Codex and Claude route their shell commands into the attempt container.
- Q3. One network per run, connected only while Foreman runs the contract's setup commands. After setup the container has loopback only, where the app and its related services listen. The contract's `network` field is `setup` by default, and `run` keeps the network for a repository whose app uses remote test services.
- Q4. `test_report` names one or more generated JUnit XML files inside the checkout. They need not be tracked, so the field is no longer under `rules.paths`, and Foreman removes them before each check run. A list covers a check that runs two test commands (#304). The field defines the test ID that the acceptance test proof and the weakened-check comparison use. `verify_skill` stays under `rules.paths`, because it is a tracked file.
- The T17 cold read of PR #345 at 8201f82b found wording gaps. Fable ruled on three of them on 2026-11-24. Ready added to an issue whose run ended cancelled admits a new run that starts at triage. The repository git-ignores the test reports, so the check leaves the tree unchanged, and doctor's full check requires that. IM13 covers a container that stops in the middle of a call. The coordinator worded the other gaps, including that a reviewer without the route keeps qualifying while its shell commands fail closed.

Warp runs Claude Code and Codex inside the task container, and they call their providers directly from it. Foreman keeps the CLI on the host because model credentials never enter the container where repository code runs. Warp's Docker backend gives each task its own container and removes it afterwards, as Foreman does. [Warp security and networking](https://docs.warp.dev/factories/self-hosting/security-and-networking/) · [Warp runners](https://docs.warp.dev/factories/runners/)

## D17. Which redraws made after v3 was approved does the drawing keep?

Agreed by the owner 2026-11-28: "Q2 keep all". The code was built on main, whose drawing gained 15 redraws after v3 was approved on 2026-11-24. The owner reviewed a table of the 15 and kept every one, so each is drawn here as built, in its own words. Where a redraw and a ruling in D15 overlap, the ruling wins. #389's small-issue route stays out, because question 3 removed it.

- #345, the container boundary. Worker shell commands run in the attempt container, the network is on only during setup, the test reports are generated files and a stop counts only when it is newer than the latest Ready. D16 holds its rulings. Its deletion of the routing-defect gate is question 6 in D15.
- #352, readiness at every start. Every start of a run, new or resumed, runs doctor's quick check on GitHub first, and a budget cap left unset uses its default.
- #355, one GitHub read per start. The runner runs doctor's GitHub requirements before the graph, and the run's login and caps come from that one read. This replaces #352's two reads.
- #359, the scratch root and the login's write access. A scratch root inside the checkout is refused, and doctor requires that the human login can write to the repository.
- #360, a start GitHub gives no usable answer to. The issue's status comment says the run did not start or resume (git_failed), and does not call that a halt.
- #372, worker inputs and the answer wake. A worker gets only the inputs its procedure names, and the builder's include the human's answer. The App's issue comment webhook wakes a run paused at a gate when the answer is posted. Its third ruling, that every halt resumes on Ready (#369), is not drawn, because #369 is open and nothing built it: the cap halts and merged_unreviewed do not resume, and review stops git_failed, not dirty_worktree, on a checkout that is not clean.
- #374, the base merge and a stop in every state. Foreman makes the merge with the base itself on a confirmed conflict, and stops with base_protected_changed when the base head changed the contract file. A stop comment reaches a run that is running, waiting, paused or halted. Its sentence in the builder's prompt about a conflict repair is not drawn, because the runtime prompt does not carry it. IM14, a scenario of #369, is not drawn either.
- #381, GitHub's deliveries wake a run that waits in merge. A pull_request, pull_request_review, check_suite or status delivery wakes a run that waits in arm or observe, and plain code receives every delivery. Its change to production confirmation is not drawn, because question 4 in D15 rules that the check command waits for the deploy and Foreman runs it once.
- #389, the run report and the smoke's real start. The issue's status comment holds the run report, the smoke's run starts from a real Ready delivery and moves on only from GitHub's deliveries, and D7 says why two outside skills stay out. Its small-issue route is not drawn, because question 3 in D15 removed it.
- #403, no capacity is a halt. When no qualified model has capacity the run stops with worker_unavailable and Ready makes the call again, so dispatch has no wait. A delivery wakes a run in merge by its stage, and the run report's wording is made exact.
- #406, an interrupted run and a branch per run. Adding Ready picks up a run whose process died in the middle of a step, each run builds on a branch of its own, and prepare recovers a crash inside its base merge.
- #412, a quiet wake and the builder's conversation. A wake that leaves a run in the same merge wait writes nothing to the issue, and after worker_unavailable only a builder call resumes a saved session.
- #417, a cut-off call's charge and the run's release. A worker call that was sent and left no result is charged the allowance saved on its reservation, and each run saves the release that started it.
- #429, five recovery sentences made exact. #426 draws and builds the saved skill_missing halt at the worker call. Admission checks both pins. After admission, only worker calls that use those pins need an export, and Ready continues at the blocked call.
- #450, time limits and a resumed call's charge. Each check run is allowed the contract's check_timeout_seconds and a container thirty minutes to be ready, and a resumed call is charged its conversation's total less the total saved with its session. Its other rulings are not drawn, because nothing built them: adopting the answer of a call that outlived Foreman's process (#420), the read of the issue's labels before a start (#433), the prerequisite_not_met outcome and the closed-issue recheck as redrawn (#324), no_change limited by work kind, removed tests named by file, and the halt for a base head with no verify skill.

## D18. Which changed lines does the mutation sample take?

Agreed by the owner 2026-11-28: "G14 a". The sample was drawn from the changed lines, test files included, and the mutation command flips no line of a test. On run-through 3 child A's sample fell on its changed test files and ran no mutation, and child B's ran 2 and missed 4 surviving mutants. The sample now takes only the changed lines outside test files. A test file is what review already leaves out of its finding for files outside the plan's list: a file in a test or tests directory, or one whose name starts with test_ or ends with _test, .test or .spec. No setting was added.

## D19. Does doctor still run the branch probe?

Agreed by the owner 2026-11-28: "Q1 b". No. The probe that question 1 in D15 redrew failed twice against real GitHub. Read right after the push, GitHub still showed the old head, and the probe's just-armed PR never entered the merge queue, so its queue reading proved nothing. The probe is deleted: doctor's requirement, the code, its tests and its section of the setup page. Admission relies on the merge queue ruleset and on the merged outcome, which counts a merge only when the PR head at merge equals the reviewed head. merge_held stays, because FOREMAN_MERGE_HOLD still feeds it.


## Build feature slices together

The parent is the work item from intake to merge. Its children track the scope and
dependency order. Foreman validates each slice and its proof obligations in plain
code before shipping a single tested and reviewed PR. Warp likewise keeps one
work item's context through the stages. Foreman adds a deterministic per-slice
check because GitHub sub-issues track parts of one delivery. [Warp Factories](https://docs.warp.dev/factories)

Plans containing a protected change keep separate child runs because a feature's
checks must come from its unchanged base. [Tools #462](https://github.com/bookout-labs/tools/issues/462)

#535 keeps one parent issue, approved drawing, branch and PR when a large plan needs several budgets. The coordinator adds Ready at an eligible `budget_exceeded` halt. Foreman resumes from the saved continuation and starts a fresh allowance while retaining earlier charges, accepted proof and review history. One checked, pushed commit per slice gives a dependent lane an exact SHA before the combined PR exists. The parent status comment reports those SHAs as the branch advances. The completed branch gets one whole-design review, at most one combined review fix, and merge only after the owner authorizes the exact checked head.

Warp keeps one work item's identity through stage handoffs and uses earlier stage outputs as later inputs. Foreman uses the parent issue for that identity and its checkpoint and Git branch for the handoff. Foreman adds a Ready-triggered budget restart because its local worker calls are metered against a per-run allowance. [Warp work-item lifecycle](https://docs.warp.dev/factories/how-factories-work/) · [Warp Blueprint stages](https://docs.warp.dev/factories/blueprints/stages/)

#546 makes the approved plan index the source of lane assignment. Existing slice file declarations become enforceable write sets for multi-lane builds. The coordinator runs independent lanes concurrently and settles each batch in index order under the parent issue lock. This gives the parent one charge ledger while preserving separate worktrees, checkpoints for each lane’s continuation, and exact prerequisite commits.

The parent integrates from confirmed Git trees. Each owned entry comes from its owner, including a deletion, and generated outputs have explicit ownership. Foreman preserves the heads and reports a conflict when those contributions cannot coexist. A successful integration reaches the same parent Verify, whole-design Review, combined fix and exact-head merge gate.

Warp Blueprints keep a single work item and let one coordinator own a group’s internal handoffs. Warp’s parallel coding guidance uses isolated worktrees, and its platform fan-out pattern joins independent workers under one parent. Foreman performs that join inside Implement because it must reconcile local CLI reservations and checked Git refs before advancing the work item. [Warp Blueprints](https://docs.warp.dev/factories/blueprints/) · [Warp parallel coding guidance](https://docs.warp.dev/guides/agent-workflows/how-to-run-multiple-ai-coding-agents/) · [Warp fan-out and fan-in](https://docs.warp.dev/platform/orchestration/#fan-out--fan-in)

#547 derives the expected trace during the build. The drawing and pinned
synthetic inputs are the authority for both workers. A fresh checker settles
drawing-backed corrections and binds the complete trace by digest. An undrawn
choice uses the existing Implement question gate.

#547 shows each drawing question on the parent issue as it arises. Foreman
gates each continuation on its own question and pauses at Implement when
the remaining work depends on answers. Warp Blueprints place gates beside
the work they govern. Foreman keeps independent lanes moving within the
same Implement stage. The owning worker applies clarifications within the
approved drawing and re-asks when a ruling requires a drawing change.
A different drawing requires approval at its new commit.
[Warp Blueprint gates](https://docs.warp.dev/factories/blueprints/gates/) · [Issue #547](https://github.com/bookout-labs/tools/issues/547)

#547 runs the pinned scenario in fresh disposable test state. Checked stand-ins
keep reachable diagnostic rows running. Foreman seals the report for its exact
replay inputs, including the head and mode.

Verify gives Review the sealed diagnostic report for one combined fix. The
fixed head needs an unaided replay before merge authorization. Independent
acceptance criteria keep their existing Verify routes. Warp posts stage
verification evidence on the PR. Foreman runs this scenario inline so Review
can use the report in the combined fix. [Warp verification](https://docs.warp.dev/factories/use-cases/computer-use-verification/)

## D20. When should Spec ask about an unmet environment prerequisite?

#529. Use the existing Spec gates for an unmet environment prerequisite. Triage checks linked blockers and the repository contract. Spec checks the environment required by the requested work against the issue, decisions and tracked configuration. Record slice-specific prerequisites in the issue or the target's tracked decisions, with the environment and the dependency or evidence that makes the work eligible. Keep shared test setup and test secret names in `.foreman/contract.yaml` using its existing fields.

[Warp Blueprint gates](https://docs.warp.dev/factories/blueprints/gates/)
