"""Observe issue/PR state without scheduling or mutating local tasks."""

import time

from robert_agent.adapters.github import client as github_client
from robert_agent.foundation.commands import ScopedDeadlineExceeded, current_command_deadline, limit_command_deadline


def read_pr_signals(repo_full_name, numbers, runner, *, deadline):
    """Read optional PR change signals, retaining completed groups when the probe times out."""
    owner, name = repo_full_name.split("/", 1)
    identifiers = sorted(set(numbers))
    signals = {}
    parent_deadline = current_command_deadline()
    for start in range(0, len(identifiers), 40):
        chunk = identifiers[start : start + 40]
        fields = "state updatedAt headRefOid baseRefName baseRef { target { oid } }"
        selections = " ".join(f"pr{number}: pullRequest(number: {number}) {{ {fields} }}" for number in chunk)
        query = f"query($owner:String!,$name:String!){{repository(owner:$owner,name:$name){{{selections}}}}}"
        try:
            with limit_command_deadline(deadline):
                payload = github_client.try_read_json(
                    ["gh", "api", "graphql", "-f", f"query={query}", "-f", f"owner={owner}", "-f", f"name={name}"],
                    runner=runner,
                )
        except ScopedDeadlineExceeded:
            if parent_deadline is not None and time.monotonic() >= parent_deadline:
                raise
            break
        data = payload.get("data") if isinstance(payload, dict) else None
        repository = data.get("repository") if isinstance(data, dict) else None
        if isinstance(repository, dict):
            for number in chunk:
                signal = repository.get(f"pr{number}")
                if isinstance(signal, dict) and all(signal.get(key) for key in ("state", "updatedAt", "headRefOid")):
                    signals[number] = signal
    return signals


def read_source_state(repo_full_name, source_type, number, runner, *, require_explicit_state=False):
    issue_payload = github_client.try_read_json(
        ["gh", "api", f"repos/{repo_full_name}/issues/{number}"],
        runner=runner,
    )
    if not isinstance(issue_payload, dict):
        return None
    if require_explicit_state and issue_payload.get("state") not in ("open", "closed"):
        return None
    remote = {
        "state": issue_payload.get("state") or "open",
        "state_reason": issue_payload.get("state_reason"),
        "title": issue_payload.get("title") or "",
        "html_url": issue_payload.get("html_url"),
        "updated_at": issue_payload.get("updated_at"),
        "closed_at": issue_payload.get("closed_at"),
        "merged": False,
        "merged_at": None,
    }
    if source_type != "pull_request" or remote["state"].lower() != "closed":
        return remote
    pull_request = issue_payload.get("pull_request")
    if isinstance(pull_request, dict) and "merged_at" in pull_request:
        remote["merged_at"] = pull_request["merged_at"]
        remote["merged"] = bool(pull_request["merged_at"])
        return remote
    pr_payload = github_client.try_read_json(
        ["gh", "api", f"repos/{repo_full_name}/pulls/{number}"],
        runner=runner,
    )
    if not isinstance(pr_payload, dict):
        return None
    remote["html_url"] = pr_payload.get("html_url") or remote["html_url"]
    remote["merged"] = bool(pr_payload.get("merged") or pr_payload.get("merged_at"))
    remote["merged_at"] = pr_payload.get("merged_at")
    return remote
