"""Durable host deployment requests and independent running-build evidence."""

from datetime import timedelta
from hashlib import sha256
import re
import subprocess

from robert_agent.adapters.processes import identity as worker_identity
from robert_agent.foundation.timestamps import utc_timestamp
from robert_agent.persistence import records as db_records
from robert_agent.persistence.queries import daemon_runs as db_read_daemon_runs
from robert_agent.supervision import store as supervision_store


_TERMINAL = frozenset({"applied", "failed", "rolled_back"})


def enabled(policy):
    return policy.get("mode") == "auto" and bool(policy.get("deployment_command"))


def request_for(delivery, repository, branch):
    """Bind the two confirmed publication effects to one stable host request."""
    repository = repository.casefold()
    match = re.fullmatch(
        r"https://github\.com/" + re.escape(repository) + r"/pull/([1-9][0-9]*)/?",
        delivery.get("pr_url") or "",
        re.I,
    )
    if not match or delivery.get("published_pr_number") != match[1]:
        return None
    revision = delivery["revision"]
    return {
        "schema_version": 1,
        "deployment_id": sha256(f"robert-host-deployment-v1\n{repository}\n{revision}".encode()).hexdigest(),
        "repository": repository,
        "revision": revision,
        "base_branch": branch,
        "pr_url": f"https://github.com/{repository}/pull/{match[1]}",
    }


def live_pr(github, request, account, *, reconcile):
    """Reconcile a published PR before allowing the host effect or recovery."""
    if not account:
        return "deployment_pr_identity_mismatch"
    number = request["pr_url"].rsplit("/", 1)[-1]
    try:
        pull = github(
            f"repos/{request['repository']}/pulls/{number}",
            "{html_url,state,merged,head_sha:.head.sha,base_ref:.base.ref,"
            "repository:.base.repo.full_name,author:.user.login}",
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return "deployment_pr_unobservable"
    if (
        not isinstance(pull, dict)
        or str(pull.get("html_url")).casefold() != request["pr_url"]
        or str(pull.get("repository")).casefold() != request["repository"]
        or str(pull.get("author")).casefold() != account.casefold()
        or pull.get("head_sha") != request["revision"]
        or pull.get("base_ref") != request["base_branch"]
        or (pull.get("state") != "open" and pull.get("merged") is not True)
    ):
        return "deployment_pr_identity_mismatch"
    if not reconcile and (pull.get("state") != "open" or pull.get("merged") is True):
        return "deployment_pr_not_open"
    return None


def load(conn, deployment_id):
    record = supervision_store.get_checkpoint(conn, "repair", deployment_id, "host_deployment")
    return record["metadata"] if record else {}


def _save(conn, state, now):
    supervision_store.update_checkpoint(
        conn,
        "repair",
        state["request"]["deployment_id"],
        "host_deployment",
        metadata=state,
        now=now.isoformat(),
    )


def reserve(conn, request, bridge_pin, now):
    """Commit the same request identity before each permitted bridge exchange."""
    prior = load(conn, request["deployment_id"])
    if prior and (prior["request"] != request or prior["bridge_pin"] != bridge_pin):
        return None, "deployment_policy_changed"
    if prior.get("status") in _TERMINAL:
        return None, None
    due = utc_timestamp(prior.get("next_check_at"))
    if due and now < due:
        return None, None
    attempts = prior.get("attempts", 0)
    state = {
        "request": request,
        "bridge_pin": bridge_pin,
        "status": "requesting",
        "requested_at": prior.get("requested_at", now.isoformat()),
        "last_requested_at": now.isoformat(),
        "attempts": attempts + 1,
        "next_check_at": (now + timedelta(minutes=min(2 ** min(attempts, 4), 15))).isoformat(),
    }
    _save(conn, state, now)
    return state, None


def record(conn, reserved, outcome, now):
    """Keep a terminal host result or reconcile the same request on a later tick."""
    if load(conn, reserved["request"]["deployment_id"]) != reserved:
        return False
    status, reason = outcome
    state = {**reserved, "status": status, "checked_at": now.isoformat()}
    if status in _TERMINAL:
        state["next_check_at"] = None
    if reason:
        state["reason_code"] = reason
    _save(conn, state, now)
    return True


def running_build(conn, runtime, now, *, exact_lease=False):
    """Check the startup build marker, active daemon lease, and process identity."""
    if (
        not isinstance(runtime, dict)
        or runtime.get("build_status") != "verified"
        or any(
            not isinstance(runtime.get(key), str) or not runtime[key]
            for key in ("build_id", "run_id", "started_at", "source_revision")
        )
    ):
        return None
    identity = runtime.get("process_identity")
    lease_id = runtime.get("lease_id") if exact_lease else None
    if (
        (exact_lease and (runtime.get("status") != "running" or not isinstance(lease_id, str) or not lease_id))
        or not isinstance(identity, dict)
        or identity.get("pid") != runtime.get("pid")
        or not lease_active(conn, runtime, now, lease_id=lease_id)
        or worker_identity.inspect_recorded_identity(identity) != "alive_same"
    ):
        return None
    return {key: runtime[key] for key in ("build_id", "run_id", "started_at", "source_revision")}


def lease_active(conn, runtime, now, *, lease_id=None):
    return bool(
        db_records.first(
            db_read_daemon_runs.find_for_deployment(
                conn, runtime.get("run_id"), runtime.get("started_at"), now.isoformat(), lease_id=lease_id
            )
        )
    )


def exact_running_proof(conn, runtime, request_state, now):
    """Require the applied bridge result and a newer daemon on exactly that revision."""
    if request_state.get("status") != "applied" or not isinstance(runtime, dict):
        return None
    request = request_state["request"]
    requested = utc_timestamp(request_state["requested_at"])
    started = utc_timestamp(runtime.get("started_at"))
    observed = utc_timestamp(runtime.get("observed_at"))
    if (
        runtime.get("source_revision") != request["revision"]
        or requested is None
        or started is None
        or observed is None
        or not requested < started <= observed <= now
    ):
        return None
    build = running_build(conn, runtime, now, exact_lease=True)
    if build:
        return {**request_evidence(request_state), **build, "status": "verified", "lease_id": runtime["lease_id"]}
    return None


def request_evidence(state):
    return {
        "deployment_id": state["request"]["deployment_id"],
        "bridge_status": state["status"],
        "requested_at": state["requested_at"],
        "bridge_attempts": state["attempts"],
        "next_check_at": state.get("next_check_at"),
    }
