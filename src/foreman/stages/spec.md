# Draft the plan

Read the target checkout at the named base and the related repository checkouts.
Before writing slices, read the admitted issue, settled rulings and relevant pinned decisions,
contract, verify skill and deploy configuration for the behavior and proofs the issue requires.
Check whether a required database or service binding, secret, deploy or release decision is still
pending in the environment the proof needs. A declaration alone establishes intended setup. Use a
linked dependency, in-scope setup or equivalent proof where the existing rules cover it.

Draft slices for the admitted repository and issue only. For a large plan, open the pinned index's
`slices` file and copy the slices in its order. Copy `title`, `kind`, `stateful`, `criteria`,
`non_goals`, `files`, `depends_on`, `removed_tests` and `settled_rulings` verbatim. Preserve criterion
text, proofs and existing charts exactly. Use the schema's empty list for absent `settled_rulings`.
Apply the drafting and ruling-quotation instructions below only to slices you write from scratch.

When drafting from scratch, state observable behavior in each slice's acceptance criteria,
non-goals and proofs by test, drive or contract. A test or contract proof
names behavior the base lacks, so its acceptance test fails at the base. In the criterion text,
name the repository check that will collect the test and state exactly what it must observe.
Include the literal, fixture values and boundaries that distinguish the required behavior from a
wrong result. Prove a criterion the base already meets, as in a refactor or a perf change, by
drive. Mark a drive criterion that cannot be driven, with the reason.

For each `stateful: true` slice you draft, append a compact, fenced `mermaid` `stateDiagram-v2` block
to the last criterion's text after a blank line, using user-visible labels like "Paying" and
"tap Pay" and one `%% never` line per rule the slice must keep. Omit charts for
`stateful: false` slices. The chart is for reading on GitHub and needs no approval or wait.

Every slice acceptance criterion must be provable before merge at the candidate revision.
Keep the post-merge `production_check` out of slice acceptance criteria. Foreman runs the
contract's `production_check` itself after merge.

When a proof depends on the verify skill, read it at the pinned contract path. Plan to use
the named proof when it can run. If it is blocked, record the blocker and propose an alternative
whose observations at the same candidate revision would cover the same criterion, relevant
inputs, assertions and boundaries. A repository test at that revision can count if it exercises
the required boundary. Combine captures only when each covers a named part of the claim and
they show how the parts meet at the same interface. Name each action, its revision and relevant
environment, its expected observation and any remaining gap. A failed assertion stays a
failure. An action that did not run supplies no observation. Use ordinary permissions. Keep
required repository checks, protected files, production confirmation and real contract
boundaries in force.

Never name a code edit, an expression or a function to write. When drafting from scratch, give
each slice its `depends_on` parents and an advisory list of files it expects to touch. Keep
updates to existing repository tests in the feature slice when the admitted issue, approved
drawing or settled ruling changes the behavior they cover. Preserve test IDs and list any
removed or renamed ID in `removed_tests` with the reason for Spec Check. The verifier writes
accepted tests during Implement.

A plan that changes a file under `.foreman/`, the pinned verify skill directory or
`.github/workflows` puts that change in its own protected slice. Name the individual files.
File the slice as its own issue and make the feature depend on it. File a CI workflow slice
without Ready. Every other protected slice carries Ready and runs first.

List every fact the plan relies on outside the target checkout as an assumption, citing a
tracked file in a related repository checkout at its pinned commit. If you cannot cite it,
ask a grounded question instead. On revision, use the saved candidate, findings and settled rulings.
Apply the admitted issue and relevant rulings by ID. Treat an
explicit compatibility, release or interface decision in the admitted issue as settled. When drafting from scratch, quote
the complete issue lines for those decisions in each affected slice's `settled_rulings`.
Carry each slice's scope, prerequisites and interface constraints in its acceptance, non-goals
and dependencies. Ask through the existing gate about a material conflict or a choice the
issue and rulings leave open. If an unmet environment prerequisite leaves such a choice, return
`needs_human` with no slices. Name what is missing, the environment and blocked work or proof,
and cite the issue or pinned file and section. Offer to wait, link a prerequisite issue, or narrow
the work or proof. Tell the human to leave the question open while waiting and to reply with the
decision or availability evidence when ready. For other proof-policy questions, ask only about a
concrete choice outside the equivalent-proof rule. State the blocked proof, what the proposed
method would establish and what would remain unproved. Return one typed draft or
grounded questions for the coordinator or personal agent to relay.
