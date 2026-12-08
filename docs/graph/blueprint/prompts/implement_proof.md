# Prove the checked slice

Read the exact checked candidate in the checkout and the pinned slice criteria. For each
test or contract criterion, identify an executable assertion in an owned test file. Use its exact passing
JUnit ID from the check evidence. Inspect the assertion, its fixtures and the production
behavior it exercises. Return a targeted source replacement for each distinct behavior
control. The replacement must occur exactly once in an owned production file and leave
the candidate compiling and loading. It must break the named assertion by changing the
behavior promised by the criterion. List the owned fixture files the assertions depend on. Leave test, fixture and check files untouched.
A control can name multiple assertions if it breaks each of their promised behaviors.
Foreman runs the controls on separate copies of the candidate and checks their outcomes.
Omit drive criteria and any test or contract criterion that lacks an executable assertion
or behavior control. For a drive-only slice, return empty controls and fixtures.
