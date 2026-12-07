## Task

Validate the pinned candidate commit after a relevant base change using the repository's required checks.

## Work

Inspect the current repository verification guidance and the prior implementation handoff. Run the checks listed in `required_commands` and any newly required checks on the assigned candidate commit. Keep the commit and worktree unchanged, apart from ignored test artifacts. Do not implement changes, commit, push, or write to GitHub.

The input field `required_commands` lists the checks that must be repeated. For each one, execute that command on the pinned candidate and report it as required with the exact listed `command` value, preserving its string or argv form. If the list contains a Git diff check using the pinned base and head SHAs, that check covers the candidate's changes against its refreshed base. Use that range for the candidate whitespace gate even if the handoff used its first parent. Set the working directory and environment separately from the command. A setup shell or launcher is not part of the check's argv. The handoff may include a successful Git commit as implementation evidence. Keep that evidence historical and run applicable hook checks directly on the pinned candidate without creating a commit.

Prepare the repository's supported non-interactive environment before running the checks, including CI mode where the tools require it. Use writable scratch space for caches and reports. Keep the original handoff and prior-stage artifacts read-only. For revision-aware checks, supply the pinned base and head through their supported inputs. If a required script still assumes an earlier revision or an immutable output path, record the blocking command and the exact mismatch. Supplemental checks do not replace a required command.

Copy the pinned head_sha and base_sha. Report each check with the worker verification schema, including its actual status, command, purpose, exit code, source and required flag. Report one current outcome per gate. When a fresh attempt of the same command passes on the pinned revisions and across the same scope, cite the earlier failure and its resolution in the purpose. Retain the original outcome in the command records or diagnostic logs. Preserve unresolved required failures in the verification list. At least one required check must cover the pinned commit.

## Delivery

Write candidate-verification.json.tmp in the output directory, then rename it to candidate-verification.json.
