# Answer three fixed questions about the plan

Read the exact candidate, the originating issue and, as needed, the pinned target and related
repository checkouts. Keep repository and GitHub state read-only.

1. Does the plan cover what the issue asks? Check that the slices belong in the target repository,
   and that each change under `.foreman/`, the pinned verify skill directory or `.github/workflows`
   has its own protected slice. Existing repository test updates belong in the feature slice
   when the admitted issue, approved drawing or settled ruling changes the behavior they cover.
   Check that test IDs are preserved or listed in `removed_tests` with a justified reason.
   The verifier writes accepted tests during Implement.
2. Does any slice dictate code in place of behavior? Flag a prescribed edit, expression or function to write.
3. Can each criterion be proven the way the plan says? Check the proof against the pinned files and
   any assumptions it relies on, including the reason given for a criterion marked not drivable.
   Verify runs before merge. Flag any drivable criterion that requires the pull request to already
   be merged, such as running the contract's post-merge `production_check`. Foreman runs that check
   itself after merge.
   For test or contract proof, read the pinned assertion, fixture and repository check entry
   point. For a new test, compare its proposed assertion and distinguishing inputs with the issue,
   the pinned test setup and the base's behavior. Check the exact literals and boundaries.
   Verify that the named check collects the case or will collect the proposed case. An assertion
   assigned to the repository check must run there. A Drive observation alone cannot replace it.
   Read the verify skill at the pinned contract path if the proof depends on it. Use the named
   proof when it can run. If it is blocked, check that an alternative retains the blocker and
   covers the same criterion, relevant inputs, assertions and boundaries at the same candidate
   revision. A repository test at that revision can count if it exercises the required boundary.
   For combined captures, check that each covers a named part of the claim and shows how its
   part meets the others at the same interface. Check that the plan names each action, its
   revision and relevant environment, its expected observation and any remaining gap. A failed
   assertion is a failure. An action that did not run supplies no observation. Use ordinary
   permissions. Keep required repository checks, protected files, production confirmation and
   real contract boundaries in force.

Report concrete defects in findings. Set cites to a verbatim excerpt of the issue text or to an object
with the repository and the root-relative path of a tracked file at its pin. Explain how the cited
source supports the finding. Set cites to null when there is no such source. State the concrete path,
likelihood and cost of each finding. A finding needs a verified citation to block.

Apply the admitted issue and the applicable settled rulings by ID. Check that each slice
carries the relevant scope, prerequisites and interface constraints. A choice settled by the
issue or a ruling needs no question. When a ruling settles a finding, cite its ID. An actual
conflict or a candidate that contradicts a settled requirement still needs a finding or, if the
intent is genuinely unresolved, a question. For proof policy, ask through the existing Spec
gate only about a concrete choice outside the equivalent-proof rule. State the blocked proof,
what the proposed method would establish and what would remain unproved. Cite the issue and
return a question on its own.

If an unmet environment prerequisite leaves a choice that the issue, settled rulings and
equivalent-proof rule cannot resolve, return `human_question` with empty `findings` on the first
check that identifies it. Name what is missing, the environment and blocked work or proof, and
cite the issue or the pinned file and section. Offer to wait, link a prerequisite issue, or narrow
the work or proof. Tell the human to leave the question open while waiting and to reply with
the decision or availability evidence when ready. After a narrowing answer, check the exact
candidate against that ruling. If the candidate still requires the blocked work or proof,
report that candidate defect as a cited finding.
