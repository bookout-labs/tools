Foreman halted with merged_unreviewed. GitHub merged the pull request without the required review or authorization.

Adding Ready rereads PR #13 without calling a worker. The merge is final and this run stays Stopped. A person must review the merged head cccccccccccccccccccccccccccccccccccccccc and decide whether to revert it.

GitHub merged PR #13 at cccccccccccccccccccccccccccccccccccccccc, not the reviewed head aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa. No delivery credit or dependent release.

Watch: bookout-labs/tools#101

Run report

Repository: Example/Engine
Issue: #8
Blueprint version: 3
Stage: merge
Step: report
Steps taken: triage.admit triage.route spec.validate spec.check implement.prepare implement.edit implement.mutate implement.commit implement.publish verify.drive verify.post review.inspect review.demonstrate review.post review.route merge.arm merge.observe merge.report
Skill pins: a local repository@<pin> pstack/skills; a local repository@<pin> skills
Plan revisions: 0
Failed checks: 0
Blocking rounds: 0
Tokens: 85086 of 20000000
Dollars: $0.189433499999999975 of $3
Pull request: #13
Verified head: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
Verify evidence: https://github.com/Example/Engine/pull/12#issuecomment-2

| Stage | Step | Model | Skills | Outcome | Tokens | Dollars |
| --- | --- | --- | --- | --- | --- | --- |
| triage | route | claude-opus-5-5-high | none | ran | 5814 | $0.037886699999999995 |
| spec | check | grok-4.7-high | none | cli_missing | 0 | $0 |
| spec | check | gpt-6.2-sol-high | none | ran | 28008 | unknown |
| implement | edit | gpt-6.2-sol-high | pstack/skills/no-comments/SKILL.md@<pin12> (a local repository), pstack/skills/unslop/SKILL.md@<pin12> (a local repository), pstack/skills/technical-writing/SKILL.md@<pin12> (a local repository) | ran | 28008 | unknown |
| verify | drive | claude-opus-5-5-high | .claude/skills/verify-web/SKILL.md (Example/Engine) | ran | 5814 | $0.037886699999999995 |
| review | inspect | claude-opus-5-5-high | src/foreman/skills/review-quality.md (Foreman 0.3.0), pstack/skills/blast-radius/SKILL.md@<pin12> (a local repository) | ran | 5814 | $0.037886699999999995 |
| review | inspect | claude-opus-5-5-high | src/foreman/skills/review-quality.md (Foreman 0.3.0), pstack/skills/blast-radius/SKILL.md@<pin12> (a local repository) | ran | 5814 | $0.037886699999999995 |
| review | inspect | claude-opus-5-5-high | src/foreman/skills/review-quality.md (Foreman 0.3.0), pstack/skills/blast-radius/SKILL.md@<pin12> (a local repository) | ran | 5814 | $0.037886699999999995 |

<!-- foreman status -->