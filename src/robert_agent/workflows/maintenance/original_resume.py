"""Resume controller-failed work only under the verified repair and original authority."""

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import subprocess
import time

from robert_agent.adapters.github import client as github
from robert_agent.adapters.processes import deployment_bridge
from robert_agent.configuration import supervision as supervision_config
from robert_agent.delivery.application import review_publication
from robert_agent.execution import rounds as native_rounds
from robert_agent.foundation.commands import limit_command_deadline
from robert_agent.foundation.contracts.delivery import PublicationStatus, PublishStatus
from robert_agent.foundation.contracts.execution import CONTROLLER_FAILURE_STATUS
from robert_agent.foundation.contracts.supervision import IncidentStatus
from robert_agent.foundation.contracts.work import (
    SourceProvider,
    TaskKind,
    TaskLifecycle,
    WakeupStatus,
    WorkstreamLifecycle,
)
from robert_agent.persistence import errors as db_errors
from robert_agent.persistence import records
from robert_agent.persistence import transactions
from robert_agent.persistence.queries import attempts, original_resume as queries, supervision_retirement
from robert_agent.persistence.queries import tasks
from robert_agent.persistence.rounds import pre_pr_review
from robert_agent.persistence.stores import notifications, wakeups
from robert_agent.supervision import diagnosis, health, rules
from robert_agent.supervision.application.publication import fresh_config
from robert_agent.work import queries as work_queries, wakeup
from robert_agent.work.application import admission, commands, preparation
from robert_agent.work.errors import WorkItemConflictError, WorkItemNotFoundError
from robert_agent.workflows import routing
from robert_agent.workflows.maintenance import deployment as deployment_workflow, repair


_RECHECK = timedelta(minutes=1)
_OBSERVATION_LIMIT = timedelta(days=1)
_TERMINAL = {"verified", "stopped", "failed"}


class _ResumeConflict(WorkItemConflictError):
    def __init__(self, reason, status="stopped"):
        super().__init__(reason)
        self.reason = reason
        self.status = status


def status(conn, incident_id):
    """Return the original scope's persisted progress and decision evidence."""
    return repair._state(conn, ("repair", incident_id, "original_progress"))


def needs_poll(conn, canonical_id):
    """Include related incidents registered after the canonical work completed."""
    return bool(records.first(queries.due_incident(conn, canonical_id)))


def _retry_key(canonical_id, task_id):
    return "repair_retry", canonical_id, task_id


def _enabled(config):
    settings = (config or {}).get("supervision", {})
    return (
        supervision_config.self_repair_enabled(settings)
        and deployment_workflow.enabled(settings["repair"])
        and config.get("daemon", {}).get("enabled", True)
    )


def _proof(conn, config, canonical_id, expected, now):
    policy = repair._policy(config)
    link = repair._state(conn, repair._link_key(canonical_id))
    verification = repair._state(conn, ("repair", canonical_id, "verification"))
    if (
        not policy
        or not expected.get("deployment_id")
        or expected != verification.get("deployed_verified")
        or not link.get("controller_failure")
        or not link.get("task_id")
        or not repair.authorized_repair(conn, link["task_id"], config, link["repo_id"])
    ):
        return None
    delivered = repair._delivery(conn, link["work_item_id"])
    code = verification.get("code_verified", {})
    if (
        not delivered
        or delivered["task_id"] != link["task_id"]
        or any(delivered[key] != expected.get(key) for key in ("task_id", "result_id", "revision"))
        or code.get("status") != "verified"
        or code.get("revision") != delivered["revision"]
    ):
        return None
    state = deployment_workflow.load(conn, expected["deployment_id"])
    request = deployment_workflow.request_for(delivered, policy["repository"], link["base_branch"])
    if not request or state.get("request") != request:
        return None
    try:
        _, pin = deployment_bridge.pin(policy["deployment_command"])
    except (OSError, ValueError):
        return None
    if state.get("bridge_pin") != pin:
        return None
    running = deployment_workflow.exact_running_proof(conn, health.runtime_status(config), state, now)
    if not running or any(expected.get(key) != value for key, value in running.items()):
        return None
    return {**link, "pr_url": request["pr_url"]}


def _linked_attempt(conn, scope, canonical_id, link):
    incident = repair._incident(conn, scope)
    if (
        not incident
        or not incident["lineage_key"]
        or incident["scope_type"] != "task"
        or incident["rule_id"] != "execution_failed"
        or incident["reason_code"] != CONTROLLER_FAILURE_STATUS
    ):
        raise _ResumeConflict("original_incident_unavailable")
    evidence = json.loads(incident["evidence_json"])
    attempt_id = evidence.get("attempt_id")
    if not attempt_id or evidence.get("controller_failure") != link["controller_failure"]:
        raise _ResumeConflict("original_failure_identity_changed")
    if scope == canonical_id:
        if link.get("original_task_id") != incident["scope_id"] or link.get("original_attempt_id") != attempt_id:
            raise _ResumeConflict("original_failure_identity_changed")
    else:
        related = repair._state(conn, ("repair", scope, "related"))
        if any(
            related.get(key) != value
            for key, value in {
                "status": "related",
                "repair_incident_id": canonical_id,
                "root_key": link["root_key"],
                "work_item_id": link["work_item_id"],
                "task_id": link["task_id"],
                "original_attempt_id": attempt_id,
            }.items()
        ):
            raise _ResumeConflict("original_failure_identity_changed")
    return incident, attempt_id


def _task_source(conn, task_id, *, allow_completed=False):
    task = records.first(queries.task_source(conn, task_id))
    if not task or not task["repo_enabled"] or not task["source_state"]:
        raise _ResumeConflict("original_source_unavailable")
    if (
        task["item_canceled"]
        or task["workstream_lifecycle"] == WorkstreamLifecycle.CANCELED
        or (
            not allow_completed
            and (task["item_completed"] or task["workstream_lifecycle"] == WorkstreamLifecycle.COMPLETED)
        )
    ):
        raise _ResumeConflict("original_work_closed_or_canceled")
    if not allow_completed and task["source_state"].casefold() != "open":
        raise _ResumeConflict("original_source_closed")
    return task


def _source_observation(task, event):
    if task["provider"] == SourceProvider.TAPD:
        # TAPD authority and terminal state are owned by the existing tracked-source scanner.
        return
    kind = "pulls" if task["source_type"] == "pull_request" else "issues"
    path = f"repos/{task['repository']}/{kind}/{task['number']}"
    try:
        remote = github.try_read_json(["gh", "api", path])
    except (OSError, subprocess.SubprocessError):
        remote = None
    if (
        not isinstance(remote, dict)
        or remote.get("number") != task["number"]
        or remote.get("state") not in ("open", "closed")
    ):
        raise _ResumeConflict("original_source_unobservable", "pending")
    if remote["state"] != "open" or remote.get("merged"):
        raise _ResumeConflict("original_source_closed")
    if kind == "pulls" and isinstance(event, dict):
        if any(
            event.get(key) and event[key] != (remote.get(ref) or {}).get("sha")
            for key, ref in (("head_sha", "head"), ("base_sha", "base"))
        ):
            raise _ResumeConflict("original_source_revision_changed")


def _snapshot(conn, task, repo, config):
    task_id = task["task_id"]
    previous = pre_pr_review.session(conn, task_id=task_id)
    native = native_rounds.session(conn, task_id=task_id)
    if not previous and not native:
        raise _ResumeConflict("original_native_request_unavailable")
    if native and not routing.native_request_allowed(native, repo, config):
        raise _ResumeConflict("original_request_authority_rejected")
    if previous:
        if not admission.ordinary_dispatch_allowed(conn, task_id, repo, config):
            raise _ResumeConflict("original_request_authority_rejected")
        request = previous["request"]
        if (
            not config.get("routes")
            or not routing.effective_route(config, repo, request["event"], route_id=task["route_id"]).get(
                "pre_pr_review_plan"
            )
            or request["repo"]
            != {
                key: repo[key]
                for key in ("full_name", "repo_root", "worktree_root", "default_base_branch", "github_account")
            }
        ):
            raise _ResumeConflict("original_route_policy_changed")
        context = preparation.pre_pr_retrigger_context(
            conn, previous, work_queries.failed_parent_context_events(conn, task_id)
        )
        if request.get("review_publication") and not context:
            raise _ResumeConflict("original_frozen_review_input_changed")
    return previous, native


def _observe_original(task, previous, native, worktree_path):
    event = (previous or native)["request"]["event"]
    with limit_command_deadline(time.monotonic() + 15):
        _source_observation(task, event)
        if previous and not review_publication.reconcile_initial_retry(
            previous["request"].get("review_publication") or {}, worktree_path
        ):
            raise _ResumeConflict("original_publication_unreconciled", "pending")


def _settled_actions(conn, task_id):
    actions = supervision_retirement.publications(conn, task_id)
    if len(actions) > 100 or any(
        action["publish_status"] != PublishStatus.SKIPPED
        or action["intent_status"] not in (None, PublicationStatus.CONFIRMED_ABSENT)
        or action["intent_evidence_valid"] == 0
        or json.loads(action["metadata_json"]).get("publish", {}).get("reconcile_required")
        for action in actions
    ):
        raise _ResumeConflict("original_publication_unreconciled", "pending")


@dataclass
class _Recovery:
    config: dict
    canonical_id: str
    incident_id: str
    task_id: str
    deployment: dict
    now: datetime
    proof: dict | None = None

    def observe(self, conn):
        current = fresh_config(self.config, self.config["db_path"])
        if not _enabled(current):
            raise _ResumeConflict("original_resume_policy_changed")
        task = _task_source(conn, self.task_id)
        latest = records.first(tasks.find_task_id_by_workstream_id(conn, task["workstream_id"]))
        if not latest or latest[0] != self.task_id or task["active_task_id"] is not None:
            raise _ResumeConflict("original_task_superseded")
        repo = _original_repo(current, task)
        previous, native = _snapshot(conn, task, repo, current)
        attempt = records.first(attempts.find_for_latest_attempt(conn, self.task_id)) if previous else None
        _observe_original(task, previous, native, attempt["worktree_path"] if attempt else None)
        return task, previous, native

    def authorize(self, conn, _row, observed):
        current = fresh_config(self.config, self.config["db_path"])
        if not _enabled(current):
            raise _ResumeConflict("original_resume_policy_changed")
        link = _proof(conn, current, self.canonical_id, self.deployment, self.now)
        if not link:
            raise _ResumeConflict("original_deployment_unverified", "pending")
        incident, attempt_id = _linked_attempt(conn, self.incident_id, self.canonical_id, link)
        if incident["scope_id"] != self.task_id or incident["status"] not in repair._ACTIVE_INCIDENTS:
            raise _ResumeConflict("original_incident_closed")
        if status(conn, self.incident_id).get("wakeup_id"):
            raise _ResumeConflict("original_retry_already_recorded", "pending")
        task = _task_source(conn, self.task_id)
        repo = _original_repo(current, task)
        if task["task_kind"] != TaskKind.HUMAN_REQUEST or json.loads(task["metadata_json"]).get(
            "supervision_repair_resume"
        ):
            raise _ResumeConflict("original_task_not_eligible_for_automatic_retry")
        failure = diagnosis.current_self_repair_failure(conn, incident)
        if not failure or failure["attempt_id"] != attempt_id:
            raise _ResumeConflict("original_task_superseded")
        previous, native = _snapshot(conn, task, repo, current)
        if observed != (task, previous, native):
            raise _ResumeConflict("original_request_changed_during_reconciliation", "pending")
        _settled_actions(conn, self.task_id)
        if repair._state(conn, _retry_key(self.canonical_id, self.task_id)):
            raise _ResumeConflict("original_automatic_retry_already_requested")
        if prior := records.first(queries.previous_wakeup(conn, self.task_id)):
            metadata = json.loads(prior["metadata_json"])
            reason = (
                "original_automatic_retry_already_requested"
                if wakeup.self_repair_retrigger(metadata)
                else "original_operator_retry_already_requested"
            )
            raise _ResumeConflict(reason)
        self.proof = {
            "repair_incident_id": self.canonical_id,
            "original_incident_id": self.incident_id,
            "original_task_id": self.task_id,
            "requested_by": wakeup.SELF_REPAIR_ACTOR,
            "original_attempt_id": attempt_id,
            "lineage_key": incident["lineage_key"],
            "deployment_id": self.deployment["deployment_id"],
            "revision": self.deployment["revision"],
            "request_digest": repair._digest((previous or native)["request"]),
            "source_updated_at": task["source_updated_at"],
            "pre_pr_round_id": previous["round_id"] if previous else None,
            "preserve_review": bool(
                previous and (previous["request"].get("review_publication") or previous["manifest"].get("candidate"))
            ),
        }
        return self.proof

    def record(self, conn, requested):
        repair._store(
            conn,
            _retry_key(self.canonical_id, self.task_id),
            {
                "wakeup_id": requested["wakeup_id"],
                "incident_id": self.incident_id,
                "attempt_id": self.proof["original_attempt_id"],
            },
            self.now,
        )
        repair._store(
            conn,
            ("repair", self.incident_id, "original_progress"),
            {
                **self.proof,
                "status": "queued",
                "reason_code": "original_automatic_retry_queued",
                "wakeup_id": requested["wakeup_id"],
                "requested_at": self.now.isoformat(),
                "next_check_at": (self.now + _RECHECK).isoformat(),
            },
            self.now,
        )


def _original_repo(config, task):
    repo = next(
        (
            repo
            for repo in config.get("repos", [])
            if repo["full_name"] == task["repository"] and repo.get("enabled", True)
        ),
        None,
    )
    if repo is None:
        raise _ResumeConflict("original_repository_unavailable")
    return repo


@dataclass(frozen=True)
class _PreparationSnapshot:
    deployment: dict
    task: records.Record
    previous: dict | None
    native: dict | None
    worktree_path: str | None
    events: list


def _preparation_snapshot(conn, config, provenance, wakeup_id, now):
    config = fresh_config(config, config.get("db_path") if config else None)
    if not _enabled(config):
        raise _ResumeConflict("original_resume_policy_changed")
    canonical_id, incident_id = provenance["repair_incident_id"], provenance["original_incident_id"]
    saved = status(conn, incident_id)
    queued = records.first(queries.wakeup_state(conn, wakeup_id))
    if (
        saved.get("status") != "queued"
        or saved.get("wakeup_id") != wakeup_id
        or not queued
        or queued["status"] != WakeupStatus.PENDING
        or wakeup.self_repair_retrigger(json.loads(queued["metadata_json"])) != provenance
    ):
        raise _ResumeConflict("original_retry_request_changed")
    if any(
        saved.get(key) != provenance.get(key)
        for key in (
            "original_task_id",
            "original_attempt_id",
            "lineage_key",
            "request_digest",
            "revision",
            "deployment_id",
        )
    ):
        raise _ResumeConflict("original_retry_request_changed")
    deployment = repair._state(conn, ("repair", canonical_id, "verification")).get("deployed_verified", {})
    if any(provenance[key] != deployment.get(key) for key in ("revision", "deployment_id")):
        raise _ResumeConflict("original_deployment_unverified", "pending")
    link = _proof(conn, config, canonical_id, deployment, rules.timestamp(now))
    if not link:
        raise _ResumeConflict("original_deployment_unverified", "pending")
    incident, attempt_id = _linked_attempt(conn, incident_id, canonical_id, link)
    task = _task_source(conn, provenance["original_task_id"])
    failure = diagnosis.current_self_repair_failure(conn, incident)
    if (
        not failure
        or failure["attempt_id"] != attempt_id
        or incident["scope_id"] != task["task_id"]
        or incident["status"] not in repair._ACTIVE_INCIDENTS
        or task["source_updated_at"] != provenance["source_updated_at"]
    ):
        raise _ResumeConflict("original_retry_request_changed")
    previous, native = _snapshot(conn, task, _original_repo(config, task), config)
    if repair._digest((previous or native)["request"]) != provenance["request_digest"]:
        raise _ResumeConflict("original_retry_request_changed")
    _settled_actions(conn, task["task_id"])
    worktree = records.first(attempts.find_worktree_path_by_attempt_id(conn, attempt_id)) if previous else None
    return _PreparationSnapshot(
        deployment,
        task,
        previous,
        native,
        worktree[0] if worktree else None,
        work_queries.failed_parent_context_events(conn, task["task_id"]),
    )


def observe_preparation(conn, config, provenance, wakeup_id, now, related_events):
    """Re-observe the source and draft before touching the workspace."""
    if conn.in_transaction:
        raise ValueError("Original retry observation requires no active transaction")
    try:
        observed = _preparation_snapshot(conn, config, provenance, wakeup_id, now)
        if observed.events != related_events:
            return "pending", None
        _observe_original(observed.task, observed.previous, observed.native, observed.worktree_path)
    except _ResumeConflict as exc:
        return ("pending" if exc.status == "pending" else "rejected"), None
    return "authorized", observed


def preparation_authority(conn, config, provenance, wakeup_id, now, observed):
    """Fence the same deployment and original generation in the writer transaction."""
    try:
        current = _preparation_snapshot(conn, config, provenance, wakeup_id, now)
    except _ResumeConflict as exc:
        return "pending" if exc.status == "pending" else "rejected"
    return "authorized" if current == observed else "pending"


def _finish(conn, scope, incident, link, prior, outcome, reason, now, *, evidence=None):
    next_check = None if outcome in _TERMINAL else (now + _RECHECK).isoformat()
    value = {**prior, "status": outcome, "reason_code": reason, "next_check_at": next_check}
    if evidence:
        value["evidence"] = evidence
    if outcome in _TERMINAL:
        value["finished_at"] = now.isoformat()
    repair._store(conn, ("repair", scope, "original_progress"), value, now)
    if outcome in _TERMINAL and incident:
        if outcome != "verified" and prior.get("wakeup_id"):
            queued = records.first(queries.wakeup_state(conn, prior["wakeup_id"]))
            if queued and queued["status"] == WakeupStatus.PENDING:
                wakeups.update_for_prepare_github_retrigger_tasks_2(conn, now.isoformat(), prior["wakeup_id"])
        summary = {
            "verified": "Repair deployment was verified and the original request produced verified delivery.",
            "failed": "Repair deployment was verified. The automatic retry ended without verified delivery.",
            "stopped": "Repair deployment was verified. Automatic recovery of the original request stopped.",
        }[outcome]
        notifications.record_notification(
            conn,
            "supervision-" + scope + "-repair-closeout",
            incident["scope_id"],
            "supervision_repair_closeout",
            "local",
            "recorded",
            now.isoformat(),
            json.dumps(
                {
                    "summary": summary,
                    "incident_id": scope,
                    "reason_code": reason,
                    "retryable": False,
                    "result_url": link["pr_url"],
                    "repair_repo_id": link["repo_id"],
                    **(
                        {"summary": summary + " Verified task " + evidence["successor_task_id"] + "."}
                        if evidence
                        else {}
                    ),
                },
                sort_keys=True,
            ),
        )
    return outcome


def _prior_progress(incident, prior, deployment, now):
    if incident["status"] != IncidentStatus.RESOLVED or incident["resolved_by"] not in ("natural", "supervisor"):
        return None
    proof = json.loads(incident["resolution_evidence_json"])
    occurred = rules.timestamp(proof.get("occurred_at"))
    resolved = rules.timestamp(incident["resolved_at"])
    since = rules.timestamp(prior.get("requested_at") or deployment["started_at"])
    if (
        occurred is not None
        and resolved is not None
        and since is not None
        and since <= occurred <= resolved <= now
        and proof.get("successor_task_id")
        and proof.get("result_id")
        and (not prior.get("wakeup_id") or proof["successor_task_id"] == prior.get("successor_task_id"))
    ):
        return {
            key: proof[key] for key in ("successor_task_id", "result_id", "attempt_id", "occurred_at") if key in proof
        }
    return None


def _queued(conn, incident, prior):
    task = _task_source(conn, incident["scope_id"], allow_completed=True)
    descendants = queries.child(conn, task["task_id"], prior["wakeup_id"], incident["lineage_key"])
    if len(descendants) == 1:
        child = descendants[0]
        prior["successor_task_id"] = child["task_id"]
        if child["lifecycle"] in {TaskLifecycle.FAILED, TaskLifecycle.CANCELED, TaskLifecycle.IGNORED}:
            raise _ResumeConflict("original_retry_terminal_failure", "failed")
    else:
        row = records.first(queries.wakeup_state(conn, prior["wakeup_id"]))
        if len(descendants) > 1 or not row or row["status"] != WakeupStatus.PENDING:
            raise _ResumeConflict("original_retry_preparation_failed", "failed")
    if task["source_state"].casefold() != "open" and not prior.get("successor_task_id"):
        raise _ResumeConflict("original_source_closed")


def poll(config, incident_id, *, deployment, now=None):
    """Authorize new retries under live proof and observe already queued retries independently."""
    current = rules.timestamp(now) if now is not None else datetime.now(timezone.utc)
    if current is None or not isinstance(deployment, dict):
        return {"status": "unavailable"}
    if not _enabled(config):
        return {"status": "disabled"}
    try:
        with closing(repair._connect(config)) as conn, conn:
            transactions.begin(conn, immediate=True)
            link = _proof(conn, config, incident_id, deployment, current)
            retry_authorized = link is not None
            row = records.first(
                queries.due_incident(conn, incident_id, now=current.isoformat(), queued_only=not retry_authorized)
            )
            if not row:
                if not retry_authorized:
                    return {"status": "deployment_unverified"}
                return {"status": "pending" if needs_poll(conn, incident_id) else "complete"}
            target = row[0]
            prior = status(conn, target)
            if not retry_authorized:
                if not prior.get("wakeup_id"):
                    return {"status": "deployment_unverified"}
                request = deployment_workflow.load(conn, prior["deployment_id"]).get("request", {})
                engineering = repair._state(conn, repair._link_key(incident_id))
                if not request.get("pr_url") or request.get("revision") != prior["revision"]:
                    return {"status": "deployment_unverified"}
                link = {**engineering, "pr_url": request["pr_url"]}
            incident = repair._incident(conn, target)
            try:
                incident, original_attempt_id = _linked_attempt(conn, target, incident_id, link)
                prior.update(
                    original_incident_id=target,
                    original_task_id=incident["scope_id"],
                    original_attempt_id=original_attempt_id,
                    lineage_key=incident["lineage_key"],
                    repair_incident_id=incident_id,
                    deployment_id=deployment["deployment_id"] if retry_authorized else prior["deployment_id"],
                    revision=deployment["revision"] if retry_authorized else prior["revision"],
                )
                if prior.get("wakeup_id"):
                    _queued(conn, incident, prior)
                evidence = _prior_progress(incident, prior, deployment, current)
                if evidence:
                    outcome = _finish(
                        conn,
                        target,
                        incident,
                        link,
                        prior,
                        "verified",
                        "original_delivery_verified",
                        current,
                        evidence=evidence,
                    )
                    return {"status": "pending" if needs_poll(conn, incident_id) else "complete", "outcome": outcome}
                if incident["status"] in {IncidentStatus.DISMISSED, IncidentStatus.RESOLVED}:
                    raise _ResumeConflict("original_incident_closed")
                task = _task_source(conn, incident["scope_id"])
                if prior.get("wakeup_id"):
                    if current >= rules.timestamp(prior["requested_at"]) + _OBSERVATION_LIMIT:
                        raise _ResumeConflict("original_retry_progress_unverified", "failed")
                    _finish(conn, target, incident, link, prior, "queued", prior["reason_code"], current)
                    return {"status": "pending"}
            except _ResumeConflict as exc:
                outcome = _finish(conn, target, incident, link, prior, exc.status, exc.reason, current)
                return {"status": "pending" if needs_poll(conn, incident_id) else "complete", "outcome": outcome}

        try:
            command = commands.retrigger_failed_github_task(
                config["db_path"],
                task["task_id"],
                context=commands.CommandContext(
                    "system", wakeup.SELF_REPAIR_ACTOR, frozenset({task["repo_id"]}), frozenset()
                ),
                idempotency_key="self-repair:" + repair._digest([incident_id, task["task_id"]]),
                recovery=_Recovery(config, incident_id, target, task["task_id"], deployment, current),
            )
            return {"status": "queued", "wakeup_id": command["wakeup_id"]}
        except (WorkItemConflictError, WorkItemNotFoundError) as exc:
            reason = exc.reason if isinstance(exc, _ResumeConflict) else "original_native_retry_not_ready"
            outcome = exc.status if isinstance(exc, _ResumeConflict) else "pending"
            with closing(repair._connect(config)) as conn, conn:
                transactions.begin(conn, immediate=True)
                latest = status(conn, target)
                if latest.get("wakeup_id") or latest.get("status") in _TERMINAL:
                    return {"status": "pending"}
                latest = {**prior, **latest}
                if outcome == "pending":
                    first = rules.timestamp(latest.get("first_checked_at")) or current
                    latest["first_checked_at"] = first.isoformat()
                    if current >= first + _OBSERVATION_LIMIT:
                        outcome = "failed"
                _finish(conn, target, incident, link, latest, outcome, reason, current)
                return {"status": "pending" if needs_poll(conn, incident_id) else "complete", "outcome": outcome}
    except (OSError, ValueError, db_errors.Error):
        return {"status": "unavailable"}
