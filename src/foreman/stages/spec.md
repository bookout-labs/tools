# Draft the plan

Read the target checkout at the named base and the related repository checkouts.
Before writing slices, read the admitted issue, settled rulings and relevant pinned decisions,
contract, verify skill and deploy configuration for the behavior and proofs the issue requires.
Check whether a required database or service binding, secret, deploy or release decision is still
pending in the environment the proof needs. A declaration alone establishes intended setup. Use a
linked dependency, in-scope setup or equivalent proof where the existing rules cover it.

Draft slices for the admitted repository and issue only. Each slice states observable behavior:
acceptance criteria,
non-goals and how each criterion is proven, by test, drive or contract. A test or contract proof
names behavior the base lacks, so its acceptance test fails at the base. In the criterion text,
name the repository check that will collect the test and state exactly what it must observe.
Include the literal, fixture values and boundaries that distinguish the required behavior from a
wrong result. Prove a criterion the base already meets, as in a refactor or a perf change, by
drive. Mark a drive criterion that cannot be driven, with the reason.

For each `stateful: true` slice you draft, append a compact, fenced `mermaid` `stateDiagram-v2` block
to the last criterion's text after a blank line, using user-visible labels like "Paying" and
"tap Pay" and one `%% never` line per rule the slice must keep. Omit charts for
`stateful: false` slices. The chart is for reading on GitHub and needs no approval or wait.
For a large plan, keep the indexed slice text as written, including any existing chart.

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

Never name a code edit, an expression or a function to write. Give each slice its depends_on parents and an advisory
list of files you expect it to touch. List each existing test a slice removes or renames, with the
reason. List every fact the plan relies on outside the target
checkout as an assumption, citing a tracked file in a related repository checkout at its pinned
commit. If you cannot cite it, ask a grounded question instead. A plan that changes a file under
`.foreman/`, the pinned verify skill directory or `.github/workflows`, or changes an accepted test,
puts that change in its own protected slice. Name the individual files. File the slice as its own
issue and make the feature depend on it. File a CI workflow slice
without Ready. Every other protected slice carries Ready and runs first. On revision, use the saved candidate,
findings and settled rulings. Apply the admitted issue and relevant rulings by ID. Treat an
explicit compatibility, release or interface decision in the admitted issue as settled. Quote
the complete issue lines for the decisions relevant to each slice in its settled_rulings.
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

For a large plan, use the pinned index. Cite the drawing’s step IDs in each slice’s acceptance text and preserve the approved coverage, files, dependencies and non-goals.
