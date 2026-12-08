## Task
Implement the accepted request within its confirmed constraints and prepare the verified change for a new PR.

## Work
Inspect the current workspace and its applicable repository rules. Implement the requested behavior, verify it and describe the evidence in the handoff.

Keep the required verification commands repeatable on a refreshed candidate. Prefer repository-supported entry points. For a check that compares revisions, take the base and head as inputs so the check can use the next pinned revisions. Put writable caches and reports in scratch space for the invocation. Record one-off scripts and reports as supplemental implementation evidence unless the check is explicitly required by the request or repository. Preserve every required gate and its scope.

Edition symlinks created only for tests or verification are temporary environment setup. Before code delivery, remove those generated links using the repository's supported edition reset or cleanup procedure, preserving tracked source and unrelated user work. Do not use a broad Git clean/reset. Record cleanup separately from checks; unchanged tested tracked source retains its check evidence.
