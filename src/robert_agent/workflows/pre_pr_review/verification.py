"""Required final gates without rewriting historical worker evidence."""

import shlex

from robert_agent.foundation.contracts.delivery import VerificationStatus
from robert_agent.foundation.contracts.execution import RoundStatus


_REQUIRED_CHECKS_FAILED = "final verification requires every required check to pass"


def unpublished_candidate_checks_rejected(session):
    """Recognize an unresolved required check before any draft or review was reserved."""
    return bool(
        session
        and session["status"] == RoundStatus.ATTENTION.value
        and (session["error"] or "").startswith(f"validate_candidate: {_REQUIRED_CHECKS_FAILED}")
        and session["manifest"].get("candidate")
        and not session["request"].get("review_publication")
        and not session["report_path"]
        and not session["final_result_id"]
    )


def candidate_required_commands(checks, *, base, head):
    """Keep repeatable gates and bind the candidate diff to the refreshed snapshot."""
    commands = []
    pinned_diff = False
    for check in checks:
        if not check.get("required"):
            continue
        command = check["command"]
        argv = command
        if isinstance(command, str) and not any(char in command for char in ";&|<>()\n`$#\\"):
            try:
                argv = shlex.split(command)
            except ValueError:
                pass
        if (
            check["status"] == VerificationStatus.PASSED.value
            and isinstance(argv, list)
            and argv[:2] == ["git", "commit"]
        ):
            continue
        if argv == ["git", "diff", "--check", "HEAD^", "HEAD"]:
            argv = ["git", "diff", "--check", base, head]
            command = shlex.join(argv) if isinstance(command, str) else argv
            pinned_diff = True
        commands.append(command)
    return commands, pinned_diff


def final_verification_checks(checks, *, report=None):
    """Return all evidence unchanged after checking the final required gates.

    The original submission contract must still validate every entry, including
    optional failures. The caller pins final_sha to the clean writer HEAD; this
    policy does not infer a commit or obsolescence from a check's purpose.
    """
    if not isinstance(checks, list):
        raise ValueError("final verification requires a list of checks")
    required = {
        index: check
        for index, check in enumerate(checks, 1)
        if isinstance(check, dict) and check.get("required") is True
    }
    if not required:
        raise ValueError("final verification requires at least one required check")
    failed = [index for index, check in required.items() if check.get("status") != VerificationStatus.PASSED.value]
    if failed:
        message = _REQUIRED_CHECKS_FAILED
        if report:
            entries = ", ".join(map(str, failed[:10]))
            if len(failed) > 10:
                entries += f" and {len(failed) - 10} more"
            message += f". See required entries {entries} in {report}"
        raise ValueError(message)
    return checks
