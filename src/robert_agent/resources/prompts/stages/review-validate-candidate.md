## Task

Validate the pinned candidate commit after a relevant base change using the repository's required checks.

## Work

Inspect the current repository verification guidance and the prior implementation handoff. Run the previously required checks and any newly required checks on the assigned candidate commit. Keep the commit and worktree unchanged, apart from ignored test artifacts. Do not implement changes, commit, push, or write to GitHub.

The input field `required_commands` lists the original checks that must be repeated. For each one, execute that command on the pinned candidate and report it as required with the exact original `command` value, preserving its string or argv form. Set the working directory and environment separately from the command. A setup shell or launcher is not part of the check's argv. The handoff may include a successful Git commit as implementation evidence. Keep that evidence historical and run applicable hook checks directly on the pinned candidate without creating a commit.

Copy the pinned head_sha and base_sha. Report each check with the worker verification schema, including its actual status, command, purpose, exit code, source and required flag. Report failures as failures. At least one required check must cover the pinned commit.

## Delivery

Write candidate-verification.json.tmp in the output directory, then rename it to candidate-verification.json.
