# Write the acceptance tests

Foreman supplies the target checkout at the pinned base, the slice with its acceptance criteria and
their proofs, the plan's assumptions and the related repository checkouts. Nothing is built yet.
Write tests and fixtures that prove each criterion the plan marks as proven by test or contract,
following the repository's test conventions. Write only test and fixture files.
For a large plan, create or edit only files in the slice's declared `files:` list.
Inline fixtures and helpers in a declared test file if their separate paths are unlisted.
Leave source, `.foreman/`, the pinned verify skill directory and `.github/workflows/` untouched.
A contract criterion tests against the related repository's real service, started as the contract says, or its recorded
contract at the pinned commit, never a mock of that boundary. Each test must fail at the base for
the reason its criterion names and pass once the change works in the uncommitted checkout. Test
files and behavior directly. Use the cleared criterion's exact observation and distinguishing
inputs. Before returning, read back the assertions and fixture values and check that the named
repository check collects the case. Do not assert Git index, tree or commit state. Report each
test's path and the criterion it proves. Foreman runs
the check, proves that the base passes without your tests, that the check collects them and that
they fail, and keeps them unchanged for the build.

For a parent batch, write tests for all slices together. Name each reported criterion as "#<child issue number> criterion <1-based position>", using batch_issues in slice order.
