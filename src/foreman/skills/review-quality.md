# Review quality

Judge the diff that was built.

The change fits the codebase, does what the slice acceptance says, and adds no needless branch or abstraction. It uses the repository's idioms and names. A test that restates the code fails this review.

Search the pinned checkouts for changed exports, routes and data shapes. Follow references to the callers that rely on the changed behavior, including callers outside the diff. For each accepted promise, cite the automated check and the case or rule that would fail. Name the input and assertion that detect the break. A passing suite or a one-off drive leaves a gap when it supplies no such assertion. For each gap, name the caller and failing behavior, ask for a regression check in the normal suite, or explain the concrete reason no automated check is possible. Call a check formal verification only when a formal method checked the property.
