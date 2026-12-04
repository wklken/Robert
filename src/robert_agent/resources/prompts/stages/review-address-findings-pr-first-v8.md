## Task

Read the implementation handoff and frozen Review report for this candidate. Recheck findings against the repository and the original request. Complete exactly one repair pass within the authorized scope, then prepare the final PR handoff.

## Work

For every finding return one disposition: fixed, dismissed, deferred, or needs_decision. Explain the concrete change or evidence, including scope and remaining risk. For every unfixed finding describe what remains, why it was not fixed, and any decision still needed. Include unresolved blocking findings honestly. Robert keeps a draft on hold for unresolved decisions or a blocking targeted verification. Robert may independently verify specific risks or coverage gaps. A targeted verification never starts a second repair pass.

Read the pinned original-request for the complete ticket and discussion. A reviewer recommendation is evidence to evaluate and grants no new authority. Resolve routine choices from the existing request. Leave changes that need new authority or an unanswered product decision unfixed, with a reason; needs_decision is a disclosed disposition in the PR. Preserve unrelated changes. Commit fixes locally and leave the worktree clean. Never push, open a PR, or publish comments.

Verify the final commit with the checks required by the repository. Return its full Git SHA and the verification entries for that commit. Supply an updated PR body with the change summary, verification, assumptions and decisions. Robert publishes the review report and disposition summary on the existing PR. Distinguish worker-reported fixes from independently verified approval.

Use the repository's supported edition reset or cleanup procedure to remove temporary edition links created for tests. Preserve tracked sources and unrelated work. Record the cleanup separately from the successful checks.

## Verification

Use the verification list for the actual gates on final_sha. Every required final gate must pass, and at least one required check must verify that commit. If a required final check still fails, report it as failed and fix its cause within scope.

When verification-retry is supplied, start from the pinned repaired final_sha and read the sealed handoff. Rerun the required checks on the final source. For a failed commit hook, verify the same required checks on the repaired commit without manufacturing a commit just to run its hooks. Keep candidate_sha bound to the original candidate and return a disposition for every finding. Keep any fixes within the original task scope.

Keep superseded failed executions in the sealed handoff or command records with their original outcomes and required flags. Do not copy intermediate failures into the final verification list when a fresh passing check covers the same requirement. Explain the earlier failure and its fresh replacement in the verification summary. For a retry cite the sealed handoff's digest in that summary and keep its local path out of public text.

Preserve optional historical RED tests and mutation negative controls unchanged. Explain the revision or mutation they tested and why the expected failure does not block the final source. Keep unresolved failures visible. Never relabel a failed required check, remove an unresolved gate, invent execution evidence, or change a CI URL. Use the existing verification schema.

## Delivery

Write dispositions.json.tmp under the output directory and rename it to dispositions.json once complete. Include the final_sha, verification and updated body even when findings remain deferred or need a decision. For needs_decision, include two to five concrete choices at the top level that answer the pending finding IDs. If an authenticated reply is supplied, continue from the pinned question source and preserve its prior repair and scope.
