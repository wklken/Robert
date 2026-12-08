"""Prepare an attempt with durable inputs, a workspace and a prompt."""

from robert_agent.foundation.contracts.delivery import OutputType, ReviewPublicationMode
from robert_agent.foundation.contracts.execution import AttemptStatus, ReviewReportMode, RoundStatus
from robert_agent.foundation.contracts.work import (
    REMEDIATION_TASK_KINDS,
    SourceProvider,
    TaskKind,
    TaskLifecycle,
    WorkstreamLifecycle,
)

from robert_agent.persistence import transactions as db_transactions
from robert_agent.persistence import execution_control
from robert_agent.work import review_identity

from robert_agent.persistence import records as db_records
from robert_agent.persistence.queries import attempts as db_read_attempts
from robert_agent.persistence.queries import artifacts as db_read_artifacts
from robert_agent.persistence.queries import repos as db_read_repos
from robert_agent.persistence.queries import route_decisions as db_read_route_decisions
from robert_agent.persistence.queries import task_events as db_read_task_events
from robert_agent.persistence.queries import tasks as db_read_tasks
from robert_agent.persistence.queries import wakeups as db_read_wakeups
from robert_agent.persistence.queries import workstreams as db_read_workstreams
from robert_agent.persistence.stores import artifacts as db_write_artifacts
from robert_agent.persistence.stores import attempts as db_write_attempts
from robert_agent.persistence.stores import route_decisions as db_write_route_decisions
from robert_agent.persistence.stores import task_events as db_write_task_events
from robert_agent.persistence.stores import tasks as db_write_tasks
from robert_agent.persistence.stores import work_items as db_write_work_items
from robert_agent.persistence.stores import workstream_sources as db_write_workstream_sources
from robert_agent.persistence.stores import workstreams as db_write_workstreams
from datetime import timedelta
from pathlib import Path
from robert_agent.execution import retry as retry_policy
from robert_agent.execution import workspace as assigned_workspace
from robert_agent.work.application import commands as work_items
from robert_agent.work.application import lifecycle as work_application_lifecycle
from robert_agent.work.application import participants
from robert_agent.work.application import source_events
from robert_agent.work import decision_owner
from robert_agent.context import attempt as attempt_context
from robert_agent.context import prompts as render_prompt
from robert_agent.context.worker_prompt import worker_prompt_input
from robert_agent.delivery import contract as result_contract
from robert_agent.delivery.lock import task_publication_lock
from robert_agent.execution import notifications as execution_notifications
from robert_agent.execution import ownership as execution_ownership
from robert_agent.execution import rounds as native_rounds
from robert_agent.foundation import tapd_identity, values
from robert_agent.supervision import lineage as supervision_lineage
from robert_agent.work import queries as work_queries
from robert_agent.work import source_policy, wakeup
from robert_agent.work import streams as workstream
from robert_agent.workflows import pr_remediation as remediation
from robert_agent.workflows.pre_pr_review.verification import unpublished_candidate_checks_rejected
from robert_agent.workflows import routes as route
from robert_agent.workflows import routing as workflow_routing
from robert_agent.persistence.rounds import review as review_store
from robert_agent.persistence.rounds import pre_pr_review
import hashlib
from robert_agent.persistence.rounds import vote as vote_store
import json


def insert_file_artifact(conn, task_id, attempt_id, artifact_type, path, run_now):
    path_obj = Path(path)
    bytes_size = path_obj.stat().st_size if path_obj.exists() else None
    db_write_artifacts.record_dispatch_artifacts(
        conn, values.new_id("artifact"), task_id, attempt_id, artifact_type, str(path_obj), bytes_size, run_now
    )


def _prompt_events(trigger, events):
    if trigger.get("provider") == SourceProvider.TAPD:
        return events
    events = [event for event in events if event.get("provider") != SourceProvider.TAPD]
    return [
        {
            **event,
            "origin_workstream_id": ((event.get("metadata") or {}).get("dd_workstream") or {}).get(
                "origin_workstream_id"
            ),
        }
        if tapd_identity.is_source_key(event.get("origin_workstream_id"))
        else event
        for event in events
    ]


def attach_tapd_discussions(conn, runtime_context, workstream_id, events):
    """Only a task driven by a TAPD request sees ticket content."""
    if work_queries.tapd_driven(events):
        runtime_context["origin_type"] = SourceProvider.TAPD.value
        runtime_context["tapd_discussions"] = work_queries.tapd_discussions(conn, workstream_id)
        runtime_context["tapd_pull_requests"] = work_queries.tapd_pull_requests(conn, events[0]["source_key"])
        if backport := events[0].get("backport"):
            runtime_context["backport"] = {
                **backport,
                "source_pr_url": f"https://github.com/{events[0]['repo']}/pull/{backport['source_pr']}",
            }


def upsert_route_decision(conn, task_id, route_result, run_now):
    required_skills = route_result.get("required_skills", [])
    recommended_skills = route_result.get("recommended_skills", [])
    row = db_records.first(db_read_route_decisions.find_route_decision_id_by_task_id(conn, task_id))
    if row:
        db_write_route_decisions.update_for_upsert_route_decision(
            conn,
            route_result["route_id"],
            route_result["expected_output"],
            json.dumps(route_result["allowed_github_actions"], sort_keys=True),
            json.dumps(required_skills, sort_keys=True),
            json.dumps(recommended_skills, sort_keys=True),
            route_result["confidence"],
            run_now,
            row[0],
        )
        return
    db_write_route_decisions.insert_for_upsert_route_decision(
        conn,
        values.new_id("route"),
        task_id,
        route_result["route_id"],
        route_result["expected_output"],
        json.dumps(route_result["allowed_github_actions"], sort_keys=True),
        json.dumps(required_skills, sort_keys=True),
        json.dumps(recommended_skills, sort_keys=True),
        route_result["confidence"],
        run_now,
    )


def refresh_prepared_task(conn, data_dir, db_path, repo, event, run_now, dry_run, config_result=None):
    state = source_events.active_task_state(conn, event["workstream_id"])
    if not state:
        return None
    # Persist event ingestion before contending with dispatch. No SQLite writer
    # lock may be retained while acquiring the process lock or preparing Git.
    conn.commit()
    with task_publication_lock(db_path, state["task_id"]) as acquired:
        if not acquired:
            return None
        current = source_events.active_task_state(conn, event["workstream_id"])
        owner = db_records.first(db_read_workstreams.find_active_task_id_by_workstream_id(conn, event["workstream_id"]))
        if (
            current != state
            or not owner
            or owner[0] != state["task_id"]
            or current["task_lifecycle"] != TaskLifecycle.QUEUED
            or current["attempt_status"] != AttemptStatus.PREPARED
        ):
            return None
        prompt_path = attempt_context.prompt_path_for_task(conn, data_dir, state["task_id"])
        paths = [
            prompt_path,
            *(
                Path(path)
                for path in attempt_context.github_context_paths(prompt_path.parent, state["attempt_id"]).values()
            ),
        ]
        previous = {path: path.read_bytes() if path.exists() else None for path in paths}
        try:
            result = _refresh_prepared_task_locked(
                conn, data_dir, db_path, repo, event, run_now, dry_run, config_result
            )
            conn.commit()  # Publish metadata before dispatch can acquire this lock.
            return result
        except BaseException:
            conn.rollback()
            attempt_context.atomic_replace_files(
                {path: content for path, content in previous.items() if content is not None}
            )
            for path, content in previous.items():
                if content is None:
                    path.unlink(missing_ok=True)
            raise


def _refresh_prepared_task_locked(
    conn,
    data_dir,
    db_path,
    repo,
    event,
    run_now,
    dry_run,
    config_result=None,
):
    state = source_events.active_task_state(conn, event["workstream_id"])
    if not state:
        return None
    if not execution_ownership.claim_task(conn, state["task_id"], run_now):
        return None
    if state["task_lifecycle"] != TaskLifecycle.QUEUED or state["attempt_status"] != AttemptStatus.PREPARED:
        return None
    if work_queries.tapd_driven(work_queries.task_events(conn, state["task_id"])):
        return None
    if event.get("source_type") != "pull_request" or not event.get("has_open_dd_pr"):
        return None
    if state["route_id"] not in {"new-pr", "update-existing-pr"}:
        return None

    route_result = workflow_routing.effective_route(config_result, repo, event)
    if route_result["route_id"] != "update-existing-pr":
        return None
    review = pre_pr_review.session(conn, task_id=state["task_id"])
    if review and (review["deadline_at"] or review["snapshot_id"] or pre_pr_review.runs(conn, review["round_id"])):
        # A retrigger can carry review evidence from an earlier attempt.
        return None
    input_policy = route.review_input_policy(route_result["expected_output"], event)
    if (
        state["expected_output"] in {OutputType.UPDATE_EXISTING_PR, OutputType.REVIEW_COMMENT}
        and source_events.task_review_input_policy(conn, state["task_id"]) == "required"
    ):
        input_policy = "required"
    prompt_path = attempt_context.prompt_path_for_task(conn, data_dir, state["task_id"])
    context_path = Path(attempt_context.github_context_paths(prompt_path.parent, state["attempt_id"])["json_path"])
    try:
        prepared_events = json.loads(context_path.read_text(encoding="utf-8"))["events"]
        event_known = any(item.get("event_fingerprint") == event["event_fingerprint"] for item in prepared_events)
    except (OSError, ValueError, KeyError, TypeError):
        event_known = False
    if (
        event_known
        and state["route_id"] == route_result["route_id"]
        and state["expected_output"] == route_result["expected_output"]
        and source_events.task_review_input_policy(conn, state["task_id"]) == input_policy
    ):
        return None

    conn.commit()  # External Git I/O must not retain the SQLite writer lock.
    worktree_result = assigned_workspace.prepare_worktree(repo, event, route_result, dry_run=dry_run)
    # Recheck after external preparation as well. Execution control can revoke
    # ownership while Git is running; no stale input may be installed afterward.
    current = source_events.active_task_state(conn, event["workstream_id"])
    owner = db_records.first(db_read_workstreams.find_active_task_id_by_workstream_id(conn, event["workstream_id"]))
    if (
        current != state
        or not owner
        or owner[0] != state["task_id"]
        or not execution_ownership.claim_task(conn, state["task_id"], run_now)
    ):
        return None
    conn.commit()
    related_events = _prompt_events(event, work_queries.task_related_events(conn, state["task_id"]))
    repo_id = values.repository_id(repo["full_name"])
    runtime_knowledge_items = attempt_context.load_runtime_knowledge(
        conn,
        repo_id,
        event["workstream_id"],
        route_result,
        related_events,
    )
    prompt_path = attempt_context.prompt_path_for_task(conn, data_dir, state["task_id"])
    prompt_path.parent.mkdir(parents=True, exist_ok=True)
    github_context = attempt_context.write_github_context_artifacts(
        prompt_path.parent, state["attempt_id"], related_events
    )
    github_context["current_event_fingerprint"] = event["event_fingerprint"]
    runtime_context = attempt_context.runtime_context(db_path, repo, worktree_result)
    runtime_context["github_context"] = github_context
    runtime_context["decision_owner"] = decision_owner.for_workstream(
        conn, event["workstream_id"], repo["github_account"]
    )
    attach_tapd_discussions(conn, runtime_context, event["workstream_id"], related_events)
    runtime_context["publication_targets"] = result_contract.target_urls(
        {
            "repo": repo["full_name"],
            "sources": work_queries.sources_for_task(conn, event["workstream_id"], related_events),
        }
    )
    prompt_input = worker_prompt_input(
        {
            "task_id": state["task_id"],
            "attempt_id": state["attempt_id"],
            "workstream_id": event["workstream_id"],
            "review_input_policy": input_policy,
        },
        route_result,
        related_events,
        runtime_context=runtime_context,
        runtime_knowledge=runtime_knowledge_items,
        project_memories=attempt_context.retrieve_project_memories(
            conn,
            repo_id,
            event["workstream_id"],
            route_result,
            related_events,
            runtime_knowledge_items,
        ),
    )
    rendered = render_prompt.render_prompt(prompt_input)
    attempt_context.atomic_replace_files({prompt_path: rendered.text.encode("utf-8")})
    for artifact_type, path in [
        ("prompt", str(prompt_path)),
        ("github_context_json", github_context["json_path"]),
        ("github_context_md", github_context["md_path"]),
    ]:
        updated = db_write_artifacts.update_for_refresh_prepared_task_locked(
            conn, Path(path).stat().st_size, run_now, state["attempt_id"], artifact_type, path
        )
        if not updated:
            insert_file_artifact(conn, state["task_id"], state["attempt_id"], artifact_type, path, run_now)
    db_write_tasks.update_for_refresh_prepared_task_locked(
        conn, route_result["route_id"], route_result["expected_output"], run_now, state["task_id"]
    )
    db_write_tasks.update_for_refresh_prepared_task_locked_2(
        conn, input_policy, state["task_id"], event["event_fingerprint"]
    )
    if review:
        pre_pr_review.delete_unstarted(conn, review["round_id"])
    upsert_route_decision(conn, state["task_id"], route_result, run_now)
    attempt_metadata_row = db_records.first(
        db_read_attempts.find_metadata_json_by_attempt_id(conn, state["attempt_id"])
    )
    attempt_metadata = values.json_object(attempt_metadata_row[0] if attempt_metadata_row else None)
    attempt_metadata["prompt_contract"] = rendered.metadata
    existing_pr_head_sha = source_events.event_existing_pr_head_sha(event)
    if existing_pr_head_sha:
        attempt_metadata["existing_pr_head_sha"] = existing_pr_head_sha
    db_write_attempts.update_for_refresh_prepared_task_locked(
        conn,
        (worktree_result or {}).get("worktree_path"),
        (worktree_result or {}).get("branch_name"),
        json.dumps(attempt_metadata, ensure_ascii=False, sort_keys=True),
        state["attempt_id"],
    )
    skill_status = route_result.get("skill_status") or {"runnable": True}
    workspace_blocked = bool(worktree_result and not worktree_result.get("ok", True))
    if not skill_status["runnable"] or workspace_blocked:
        reason = (
            worktree_result.get("status", "worktree_unavailable")
            if workspace_blocked
            else "required_route_skills_missing"
        )
        db_write_attempts.update_for_refresh_prepared_task_locked_2(conn, run_now, state["attempt_id"])
        work_application_lifecycle.finalize_failed_task(
            conn, state["task_id"], event["workstream_id"], run_now, {"status": reason}
        )
        execution_notifications.insert(
            conn, reason, "recorded", run_now, metadata={"task_id": state["task_id"], "safe_error": reason}
        )
    return prompt_path


def pre_pr_retrigger_context(conn, previous_review, related_events):
    """Recover the exact prepared inputs, allowing only derived event decoration."""
    if not previous_review or previous_review["final_result_id"] or not previous_review["manifest"].get("candidate"):
        return None
    previous = previous_review["request"]
    artifact = db_records.first(
        db_read_artifacts.load_artifact_preview(conn, previous_review["task_id"], "github_context_json", None, None)
    )
    if not artifact:
        return None
    try:
        frozen = json.loads(Path(artifact[1]).read_text(encoding="utf-8"))["events"]
        if hashlib.sha256(json.dumps(frozen, sort_keys=True).encode()).hexdigest() != previous["input_sha256"]:
            return None
        current = _prompt_events(previous["event"], related_events)
        by_fingerprint = {item["event_fingerprint"]: item for item in current}
        if len(by_fingerprint) != len(current) or len(current) != len(frozen):
            return None
        restored = []
        # These fields are preparation/authorization results, never source content.
        decoration = {"authorization_status", "creates_task", "drives_execution", "branch_slug"}
        for original in frozen:
            observed = by_fingerprint.pop(original["event_fingerprint"])
            if {key: value for key, value in observed.items() if key not in decoration} != {
                key: value for key, value in original.items() if key not in decoration
            }:
                return None
            restored.append(
                {
                    **{key: value for key, value in observed.items() if key not in decoration},
                    **{key: original[key] for key in decoration if key in original},
                }
            )
        if (
            by_fingerprint
            or hashlib.sha256(json.dumps(restored, sort_keys=True).encode()).hexdigest() != previous["input_sha256"]
        ):
            return None
        if not any(item == previous["event"] for item in restored):
            return None
        return previous["event"], restored
    except (OSError, ValueError, KeyError, TypeError):
        return None


def prepare_pre_pr_retrigger_worktree(repo, previous_review, event, route_result, dry_run):
    """Resolve the saved branch through the normal registered-worktree guards."""
    branch = previous_review["request"]["branch"]
    prefix = f"codex/dd-{assigned_workspace.source_reference(event)}-"
    if route_result.get("workspace_mode") != "new_branch" or not branch or not branch.startswith(prefix):
        return {"ok": False, "status": "blocked_changed_branch"}
    worktree_event = {**event, "branch_slug": branch.removeprefix(prefix)}
    planned = assigned_workspace.prepare_worktree(repo, worktree_event, route_result, True)
    if not planned or not planned.get("ok", True):
        return planned
    if planned.get("branch_name") != branch or planned.get("mode") != "reuse_existing_worktree":
        return {**planned, "ok": False, "status": "blocked_unregistered_worktree"}
    return planned if dry_run else assigned_workspace.prepare_worktree(repo, worktree_event, route_result, False)


def bind_pre_pr_review(
    conn,
    repo,
    event,
    related_events,
    plan,
    task_id,
    attempt_id,
    prompt_path,
    worktree_result,
    *,
    previous_review=None,
    refresh_candidate_handoff=False,
):
    review_plan = plan
    deployment_validation_disabled = False
    if previous_review:
        review_plan = previous_review["request"]["plan"]
        deployment_validation_disabled = (
            plan is not None
            and "deployment_validation" in review_plan
            and "deployment_validation" not in plan
            and not previous_review["request"].get("review_publication", {}).get("final_intent")
        )
        if deployment_validation_disabled:
            review_plan = {key: value for key, value in review_plan.items() if key != "deployment_validation"}
    if review_plan and not pre_pr_review.session(conn, task_id=task_id):
        request = {
            "plan": review_plan,
            "repo": {
                key: repo[key]
                for key in ("full_name", "repo_root", "worktree_root", "default_base_branch", "github_account")
            },
            "event": event,
            "input_sha256": hashlib.sha256(json.dumps(related_events, sort_keys=True).encode()).hexdigest(),
            "prompt_path": str(prompt_path),
            "prompt_sha256": pre_pr_review.digest(prompt_path),
            "branch": (worktree_result or {}).get("branch_name"),
        }
        previous = previous_review["request"] if previous_review else {}
        reply_continuation = bool(
            previous_review
            and previous_review["status"] == "waiting_for_user"
            and previous.get("operator_reply", {}).get("decision") == previous_review["proof"].get("decision")
            and previous_review["proof"].get("decision")
        )
        if reply_continuation and any(request[key] != previous.get(key) for key in ("repo", "branch")):
            raise ValueError("operator reply cannot change the original review scope")
        if (
            previous_review
            and not refresh_candidate_handoff
            and not (worktree_result and not worktree_result.get("ok", True))
            and (not previous_review["final_result_id"] or reply_continuation)
            and (previous_review["manifest"].get("candidate") or previous.get("implementation_question"))
            and all(request[key] == previous.get(key) for key in ("repo", "branch"))
            and (request["input_sha256"] == previous.get("input_sha256") or reply_continuation)
        ):
            pre_pr_review.rebind_for_retry(
                conn,
                previous_review,
                task_id,
                attempt_id,
                deployment_validation_disabled=deployment_validation_disabled,
            )
            if previous.get("implementation_question") and reply_continuation:
                updated = pre_pr_review.session(conn, task_id=task_id)["request"]
                updated.update({key: request[key] for key in ("prompt_path", "prompt_sha256", "event", "input_sha256")})
                pre_pr_review.update(
                    conn, previous_review["round_id"], request_json=json.dumps(updated, sort_keys=True)
                )
        else:
            # A newly bound round selects the current workflow contract. Rebinds
            # retain their registered plan, including absent historical policy.
            request["plan"] = {
                **review_plan,
                "review_policy": "single_review_single_repair",
                "review_report_mode": ReviewReportMode.DETERMINISTIC_V1.value,
                "review_publication": ReviewPublicationMode.PR_FIRST_V1.value,
            }
            pre_pr_review.create(conn, task_id, request)


def create_task_attempt_and_prompt(
    conn,
    data_dir,
    db_path,
    repo,
    repo_id,
    event,
    route_result,
    stream,
    run_now,
    worktree_result=None,
    parent_task_id=None,
    related_events=None,
    retrigger_wakeup_id=None,
    existing_task_id=None,
    new_request_event=None,
    native_round_id=None,
    recovery_key=None,
):
    if not conn.in_transaction:
        db_transactions.begin(conn, immediate=True)
    remediation_context = (event.get("metadata") or {}).get("remediation") or {}
    selected_round = None
    if native_round_id:
        round_store = vote_store if route_result.get("native_vote_workers") else review_store
        selected_round = round_store.session(conn, round_id=native_round_id)
        if (
            not selected_round
            or selected_round["task_id"]
            or selected_round["status"] != RoundStatus.QUEUED
            or selected_round["workstream_id"] != stream["workstream_id"]
            or selected_round["request"]["event"]["event_fingerprint"] != event["event_fingerprint"]
        ):
            return None
    existing = None
    if existing_task_id:
        existing = db_records.first(
            db_read_tasks.find_for_create_task_attempt_and_prompt(conn, existing_task_id, stream["workstream_id"])
        )
        if not existing or not execution_ownership.claim_task(conn, existing_task_id, run_now):
            return None
    if existing_task_id:
        lineage_key = supervision_lineage.get_task_lineage(conn, existing_task_id)
    elif selected_round:
        lineage_key = selected_round["request"]["event"].get(supervision_lineage.LINEAGE_FIELD)
    elif new_request_event is not None:
        lineage_key = supervision_lineage.github_key(new_request_event)
    elif parent_task_id:
        # A continuation of a legacy request stays unassigned; a parent link
        # alone is not evidence that an old request has a valid recovery chain.
        lineage_key = supervision_lineage.get_task_lineage(conn, parent_task_id)
    elif remediation_context.get("episode_id"):
        lineage_key = supervision_lineage.episode_key(remediation_context["episode_id"])
    else:
        lineage_key = supervision_lineage.github_key(event)
    if new_request_event is not None:
        # History linkage does not transfer ownership of the old execution.
        # Recheck after worktree I/O, which releases the SQLite writer lock.
        if not source_events.github_followup_allows_new_subject(conn, repo, new_request_event, parent_task_id):
            return None
    elif (
        not existing_task_id
        and parent_task_id
        and not execution_ownership.parent_allows_child(conn, parent_task_id, retrigger_wakeup_id=retrigger_wakeup_id)
    ):
        return None
    if not (route_result.get("native_review_workers") or route_result.get("native_vote_workers")):
        # Native rounds have a separate explicit-request admission contract;
        # canceling one round does not cancel later independent review requests.
        item = work_items.resolve_work_item_for_workstream(conn, stream["workstream_id"])
        if (
            item
            and item["canceled_at"]
            and (new_request_event is None or source_events.operator_canceled_item(conn, item))
        ):
            return None
        current_stream = db_records.first(
            db_read_workstreams.find_lifecycle_by_workstream_id(conn, stream["workstream_id"])
        )
        if current_stream and current_stream[0] == WorkstreamLifecycle.CANCELED.value and new_request_event is None:
            return None
    if remediation_context.get("episode_id") and not execution_ownership.claim_episode(
        conn,
        remediation_context["episode_id"],
        run_now,
    ):
        return None
    skill_status = route_result.get("skill_status") or {
        "runnable": True,
        "missing_required": [],
        "missing_recommended": [],
    }
    workspace_blocked = bool(worktree_result and not worktree_result.get("ok", True))
    blocked = not skill_status["runnable"] or workspace_blocked
    lifecycle = WorkstreamLifecycle.FAILED.value if blocked else WorkstreamLifecycle.ACTIVE.value
    task_lifecycle = TaskLifecycle.FAILED.value if blocked else TaskLifecycle.QUEUED.value
    attempt_status = AttemptStatus.FAILED.value if blocked else AttemptStatus.PREPARED.value
    related_events = list(related_events or [event])
    is_native = bool(route_result.get("native_review_workers") or route_result.get("native_vote_workers"))
    if is_native:
        related_events = [event]
    related_events = _prompt_events(event, related_events)
    refreshed_context = None
    operator_recovery_event_id = None
    automated_retrigger = None
    if retrigger_wakeup_id:
        saved = db_records.first(db_read_wakeups.find_metadata_json_by_wakeup_id(conn, retrigger_wakeup_id))
        metadata = values.json_object(saved[0]) if saved else {}
        refreshed_context = metadata.get("refreshed_context")
        operator_recovery_event_id = metadata.get("operator_recovery_event_id")
        automated_retrigger = wakeup.self_repair_retrigger(metadata)
    elif parent_task_id and new_request_event is None:
        saved = db_records.first(db_read_tasks.find_metadata_json_by_task_id(conn, parent_task_id))
        refreshed_context = json.loads(saved[0]).get("refreshed_context") if saved else None
    previous_review = pre_pr_review.session(conn, task_id=parent_task_id) if retrigger_wakeup_id else None
    refresh_candidate_handoff = (
        not blocked
        and not automated_retrigger
        and route_result["expected_output"] == OutputType.NEW_PR
        and worktree_result
        and worktree_result.get("mode") == "reuse_existing_worktree"
        and unpublished_candidate_checks_rejected(previous_review)
        and worktree_result["branch_name"] == previous_review["request"]["branch"]
    )
    workstream_id = stream["workstream_id"]
    source_id = values.github_source_id(event["source_key"])
    task_id = existing_task_id or values.new_id("task")
    attempt_id = values.new_id("attempt")
    prompt_dir = data_dir / "artifacts" / task_id
    prompt_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = prompt_dir / "prompt.md"
    task = {
        "task_id": task_id,
        "attempt_id": attempt_id,
        "workstream_id": workstream_id,
        "task_kind": event.get("task_kind", TaskKind.HUMAN_REQUEST.value),
        "review_input_policy": route.review_input_policy(route_result["expected_output"], event),
    }
    runtime_knowledge_items = attempt_context.load_runtime_knowledge(
        conn,
        repo_id,
        workstream_id,
        route_result,
        related_events,
    )
    project_memories = attempt_context.retrieve_project_memories(
        conn,
        repo_id,
        workstream_id,
        route_result,
        related_events,
        runtime_knowledge_items,
    )
    github_context = attempt_context.write_github_context_artifacts(prompt_dir, attempt_id, related_events)
    runtime_context = attempt_context.runtime_context(db_path, repo, worktree_result)
    runtime_context["github_context"] = github_context
    if refresh_candidate_handoff:
        runtime_context["refresh_candidate_handoff"] = True
    continuation = (worktree_result or {}).get("continuation")
    if continuation:
        runtime_context["recovery_context"] = continuation

    db_write_workstreams.insert_for_create_task_attempt_and_prompt(
        conn,
        workstream_id,
        repo_id,
        source_id,
        lifecycle,
        task_id,
        run_now,
        run_now,
        event.get("public_ref") if workstream_id == event["source_key"] else None,
    )
    origin_type = event.get("provider") or SourceProvider.GITHUB.value
    runtime_context["decision_owner"] = decision_owner.record(
        conn, workstream_id, event, repo["github_account"], run_now
    )
    item = work_items.ensure_github_work_item(
        conn,
        repo_id=repo_id,
        source_id=source_id,
        workstream_id=workstream_id,
        actor_identity=event.get("actor_login") or origin_type,
        route_confidence=route_result.get("confidence", "low"),
        route_id=route_result["route_id"],
        now=run_now,
        origin_type=origin_type,
    )
    source_origin = item["origin_type"] in set(SourceProvider)
    if source_origin and item["canceled_at"] and new_request_event is not None:
        db_write_work_items.update_for_create_task_attempt_and_prompt(conn, run_now, item["work_item_id"])
    if source_origin and item["completed_at"] and not item["canceled_at"]:
        db_write_work_items.update_for_create_task_attempt_and_prompt_2(conn, run_now, item["work_item_id"])
    participants.record_review_participant(conn, workstream_id, event, route_result, run_now)
    for related_event in related_events:
        related_source_id = values.github_source_id(related_event["source_key"])
        db_write_workstream_sources.insert_for_create_task_attempt_and_prompt(
            conn, workstream_id, related_source_id, workstream.source_relationship(related_event), run_now
        )
    attach_tapd_discussions(conn, runtime_context, workstream_id, related_events)
    runtime_context["publication_targets"] = result_contract.target_urls(
        {
            "repo": repo["full_name"],
            "sources": work_queries.sources_for_task(conn, workstream_id, related_events),
        }
    )
    rendered = None
    if not is_native:
        prompt_input = worker_prompt_input(
            task,
            route_result,
            related_events,
            runtime_context=runtime_context,
            runtime_knowledge=runtime_knowledge_items,
            project_memories=project_memories,
        )
        rendered = render_prompt.render_prompt(prompt_input)
    # Native coordinators require a launcher stdin file, but render model
    # prompts after preparing and freezing their own round inputs.
    prompt_path.write_text(rendered.text if rendered else "", encoding="utf-8")
    task_metadata = {
        **({"trigger_work_item_event_id": operator_recovery_event_id} if operator_recovery_event_id else {}),
        **(
            {"supervision_repair_resume": {**automated_retrigger, "wakeup_id": retrigger_wakeup_id}}
            if automated_retrigger
            else {}
        ),
        **(values.json_object(existing[0]) if existing else {}),
        **({supervision_lineage.LINEAGE_FIELD: lineage_key} if lineage_key else {}),
        "review_input_policy": task["review_input_policy"],
        "request_event_fingerprint": event["event_fingerprint"],
        **({"target_base_branch": event["base_branch"]} if event.get("base_branch") else {}),
        **({"target_base_branch": runtime_context["target_base_branch"]} if continuation else {}),
        **({"pre_pr_review_required": True} if route_result.get("pre_pr_review_plan") or previous_review else {}),
        **(
            {"refreshed_context": related_events}
            if existing
            else {"refreshed_context": refreshed_context}
            if refreshed_context
            else {}
        ),
        **(
            {"remediation_episode_id": remediation_context.get("episode_id")}
            if event.get("task_kind") in REMEDIATION_TASK_KINDS
            else {}
        ),
        **(
            {"new_request_event_id": values.github_event_id(new_request_event["event_fingerprint"])}
            if new_request_event is not None
            else {}
        ),
    }
    if existing:
        db_write_tasks.update_for_create_task_attempt_and_prompt(
            conn,
            task_lifecycle,
            route_result["route_id"],
            route_result["expected_output"],
            run_now,
            json.dumps(task_metadata, ensure_ascii=False),
            task_id,
        )
    else:
        db_write_tasks.insert_for_create_task_attempt_and_prompt(
            conn,
            task_id,
            workstream_id,
            event.get("task_kind", TaskKind.HUMAN_REQUEST.value),
            TaskLifecycle.QUEUED.value
            if blocked and event.get("task_kind", TaskKind.HUMAN_REQUEST) == TaskKind.HUMAN_REQUEST
            else task_lifecycle,
            parent_task_id,
            route_result["route_id"],
            route_result["expected_output"],
            run_now,
            run_now,
            json.dumps(task_metadata, ensure_ascii=False, sort_keys=True),
        )
    if not execution_ownership.claim_task(conn, task_id, run_now):
        if not existing:
            db_write_tasks.delete_for_create_task_attempt_and_prompt(conn, task_id)
        return None
    if route_result.get("native_review_workers") or route_result.get("native_vote_workers"):
        round_store = vote_store if route_result.get("native_vote_workers") else review_store
        workers = route_result.get("native_vote_workers") or route_result["native_review_workers"]
        reusable_round = None
        if retrigger_wakeup_id and parent_task_id:
            parent = db_records.first(db_read_tasks.find_metadata_json_by_task_id(conn, parent_task_id))
            previous_round = round_store.session(conn, task_id=parent_task_id)
            if (previous_round and previous_round["status"] == RoundStatus.SUPERSEDED.value) or (
                parent
                and values.json_object(parent[0]).get("recovered_execution_attention", {}).get("reason_code")
                == "result_contract_cutover"
            ):
                recovery_key = retrigger_wakeup_id
            else:
                reusable_round = previous_round
        entry = (
            round_store.session(conn, round_id=native_round_id)
            if native_round_id
            else reusable_round
            or round_store.enqueue(
                conn,
                repo,
                {**event, supervision_lineage.LINEAGE_FIELD: lineage_key},
                route_result,
                workers,
                recovery_key=recovery_key,
            )
        )
        round_store.update(conn, entry["round_id"], task_id=task_id, status=RoundStatus.QUEUED.value, error=None)
    if blocked and event.get("task_kind", TaskKind.HUMAN_REQUEST) == TaskKind.HUMAN_REQUEST:
        db_write_tasks.update_for_supervise_running_attempts(conn, run_now, task_id)
        execution_ownership.close_terminal_task(conn, task_id, run_now)
    for index, related_event in enumerate(related_events):
        relationship = "trigger" if index == 0 else "context"
        db_write_task_events.insert_for_create_task_attempt_and_prompt(
            conn, task_id, values.github_event_id(related_event["event_fingerprint"]), relationship, run_now
        )
    db_write_route_decisions.insert_for_upsert_route_decision(
        conn,
        values.new_id("route"),
        task_id,
        route_result["route_id"],
        route_result["expected_output"],
        json.dumps(route_result["allowed_github_actions"], sort_keys=True),
        json.dumps(route_result.get("required_skills", []), sort_keys=True),
        json.dumps(route_result.get("recommended_skills", []), sort_keys=True),
        route_result["confidence"],
        run_now,
    )
    existing_pr_head_sha = source_events.event_existing_pr_head_sha(event)
    attempt_metadata = {"existing_pr_head_sha": existing_pr_head_sha} if existing_pr_head_sha else {}
    attempt_metadata["result_contract"] = result_contract.CONTRACT_ID
    if (worktree_result or {}).get("observed_head_sha") and (worktree_result or {}).get("observed_base_sha"):
        attempt_metadata["pr_snapshot"] = {
            key: worktree_result[key] for key in ("observed_head_sha", "observed_base_sha", "base_ref")
        }
    if continuation:
        attempt_metadata["continuation"] = {
            key: continuation[key] for key in ("previous_task_id", "previous_attempt_id", "strategy")
        }
    if rendered:
        attempt_metadata["prompt_contract"] = rendered.metadata
    db_write_attempts.insert_for_create_task_attempt_and_prompt(
        conn,
        attempt_id,
        task_id,
        attempt_status,
        (worktree_result or {}).get("worktree_path"),
        (worktree_result or {}).get("branch_name"),
        run_now,
        run_now,
        json.dumps(attempt_metadata, ensure_ascii=False, sort_keys=True),
    )
    bind_pre_pr_review(
        conn,
        repo,
        event,
        related_events,
        route_result.get("pre_pr_review_plan"),
        task_id,
        attempt_id,
        prompt_path,
        worktree_result,
        previous_review=previous_review
        or (pre_pr_review.session(conn, task_id=parent_task_id) if task_metadata.get("pre_pr_review_retry") else None),
        refresh_candidate_handoff=refresh_candidate_handoff,
    )
    for artifact_type, path in [
        ("prompt", prompt_path),
        ("github_context_json", github_context["json_path"]),
        ("github_context_md", github_context["md_path"]),
    ]:
        insert_file_artifact(conn, task_id, attempt_id, artifact_type, path, run_now)
    if blocked:
        execution_notifications.insert(
            conn,
            "worktree_unavailable" if workspace_blocked else "required_route_skills_missing",
            "recorded",
            run_now,
            metadata={
                "task_id": task_id,
                "safe_error": (
                    worktree_result.get("status", "worktree_unavailable")
                    if workspace_blocked
                    else "missing required route skills: " + ", ".join(skill_status["missing_required"])
                ),
            },
        )
    if blocked and remediation_context.get("episode_id"):
        remediation.exhaust_episode(
            conn,
            episode_id=remediation_context["episode_id"],
            reason="required_route_skills_missing",
            now=run_now,
        )
    if not blocked and remediation_context.get("episode_id"):
        remediation.record_task_started(
            conn,
            episode_id=remediation_context["episode_id"],
            task_id=task_id,
            now=run_now,
        )
    return {
        "task_id": task_id,
        "attempt_id": attempt_id,
        "workstream_id": workstream_id,
        "prompt_path": prompt_path,
        "route_id": route_result["route_id"],
        "blocked": blocked,
    }


def _latest_route_result_for_task(conn, task_id):
    row = db_records.first(db_read_route_decisions.find_for_latest_route_result_for_task(conn, task_id))
    if not row:
        return None
    (
        route_id,
        expected_output,
        allowed_actions_json,
        required_skills_json,
        recommended_skills_json,
        confidence,
    ) = row
    return {
        "route_id": route_id,
        "expected_output": expected_output,
        "allowed_github_actions": values.json_list(allowed_actions_json),
        "required_skills": values.json_list(required_skills_json),
        "recommended_skills": values.json_list(recommended_skills_json),
        "verification_policy": route.verification_policy_for(route_id),
        "confidence": confidence,
        "needs_worktree": bool((route.ROUTES.get(route_id) or {}).get("needs_worktree")),
    }


def _events_for_task(conn, task_id):
    rows = db_read_task_events.find_for_events_for_task(conn, task_id)
    return [json.loads(payload) for _relationship, payload in rows]


def create_resume_attempt_and_prompt(
    conn,
    data_dir,
    db_path,
    repo,
    repo_id,
    task_id,
    workstream_id,
    previous_attempt_id,
    run_now,
    recovery_context,
    *,
    config_result=None,
):
    if recovery_context.get("reason_code") == "review_revision_changed":
        return _restart_changed_review(
            conn,
            data_dir,
            db_path,
            repo,
            repo_id,
            task_id,
            workstream_id,
            previous_attempt_id,
            run_now,
            recovery_context,
            config_result,
        )
    previous = db_records.first(
        db_read_attempts.find_attempt_no_and_worktree_path_and_branch_name_and_metadata_json_by_attempt_id(
            conn, previous_attempt_id
        )
    )
    if not previous:
        return None
    max_attempt_no = db_records.first(db_read_attempts.find_for_create_resume_attempt_and_prompt(conn, task_id))[0]
    attempt_id = values.new_id("attempt")
    attempt_no = max_attempt_no + 1
    _previous_attempt_no, worktree_path, branch_name, previous_metadata_json = previous
    route_result = _latest_route_result_for_task(conn, task_id)
    events = _events_for_task(conn, task_id)
    if not route_result or not events:
        return None
    deadline_round_id = None
    if recovery_context.get("reason_code") == "pre_pr_review_deadline":
        from robert_agent.adapters.processes import attempt as attempt_process
        from robert_agent.execution.application import evidence as recovery_evidence
        from robert_agent.persistence import execution_control

        # The monitor already consumed the one-shot grant in this writer.
        # An old grant or a caller-supplied reason is not renewal authority.
        binding = execution_control.get_binding(conn, "task", task_id)
        latest = db_records.first(db_read_attempts.find_for_latest_attempt_for_task(conn, task_id))
        owner = db_records.first(db_read_workstreams.find_active_task_id_by_workstream_id(conn, workstream_id))
        if (
            not conn.in_transaction
            or not binding
            or binding["binding_status"] != "active"
            or binding["recovery_attempts"] != 1
            or binding["updated_at"] != run_now
            or recovery_context.get("status") != "recoverable_progress"
            or recovery_context.get("task_id") != task_id
            or recovery_context.get("previous_attempt_id") != previous_attempt_id
            or not latest
            or latest["attempt_id"] != previous_attempt_id
            or latest["status"] not in {AttemptStatus.RUNNING, AttemptStatus.STALE, AttemptStatus.FAILED}
            or (owner and owner[0] not in {None, task_id})
        ):
            return None
        with task_publication_lock(db_path, f"pre-pr-coordinator:{task_id}") as locked:
            if not locked:
                return None
            # Read process/checkpoint evidence outside the caller's writer;
            # retain the consumed grant and recheck the complete native snapshot.
            with pre_pr_review.connect(db_path) as observed_conn:
                verified = recovery_evidence.inspect_attempt_recovery(
                    observed_conn, previous_attempt_id, task_id, worktree_path
                )
                observation = native_rounds.observe_exit(observed_conn, task_id)
            if (
                verified.get("status") != "recoverable_progress"
                or verified.get("reason_code") != "pre_pr_review_deadline"
                or verified.get("round_id") != recovery_context.get("round_id")
                or not observation["all_stopped"]
                or not native_rounds.exit_observation_current(conn, task_id, observation)
            ):
                return None
            for prior in db_read_attempts.find_record_by_task_id(conn, task_id):
                metadata = values.json_object(prior["metadata_json"])
                dispatch = metadata.get("dispatch")
                if dispatch or prior["status"] in {AttemptStatus.RUNNING, AttemptStatus.STALE}:
                    if not isinstance(dispatch, dict) or dispatch.get("cleanup_pending"):
                        return None
                    if attempt_process.dispatch_status(metadata)["status"] != "dead":
                        return None
            deadline_round_id = verified["round_id"]
    trigger = work_queries.task_events(conn, task_id)
    events = _prompt_events(trigger[0] if trigger else events[0], events)

    prompt_dir = data_dir / "artifacts" / task_id
    prompt_dir.mkdir(parents=True, exist_ok=True)
    recovery_path = prompt_dir / f"{attempt_id}.recovery.json"
    recovery_context = {
        **recovery_context,
        "strategy": "resume_from_worktree",
        "new_attempt_id": attempt_id,
        "recovery_artifact_path": str(recovery_path),
    }
    recovery_path.write_text(
        json.dumps(recovery_context, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )

    task_row = db_records.first(db_read_tasks.find_task_kind_and_metadata_json_by_task_id(conn, task_id))
    task = {
        "task_id": task_id,
        "attempt_id": attempt_id,
        "workstream_id": workstream_id,
        "task_kind": task_row[0] if task_row else TaskKind.HUMAN_REQUEST.value,
        "review_input_policy": source_events.task_review_input_policy(conn, task_id),
    }
    worktree_result = {
        "worktree_path": worktree_path or "",
        "branch_name": branch_name or "",
    }
    runtime_knowledge_items = attempt_context.load_runtime_knowledge(
        conn,
        repo_id,
        workstream_id,
        route_result,
        events,
    )
    project_memories = attempt_context.retrieve_project_memories(
        conn,
        repo_id,
        workstream_id,
        route_result,
        events,
        runtime_knowledge_items,
    )
    runtime_context = attempt_context.runtime_context(db_path, repo, worktree_result)
    runtime_context["recovery_context"] = recovery_context
    prompt_path = prompt_dir / f"{attempt_id}.prompt.md"
    github_context = attempt_context.write_github_context_artifacts(prompt_dir, attempt_id, events)
    runtime_context["github_context"] = github_context
    attach_tapd_discussions(conn, runtime_context, workstream_id, events)
    repo_full_name = db_records.first(db_read_repos.find_full_name_by_repo_id(conn, repo_id))[0]
    runtime_context["publication_targets"] = result_contract.target_urls(
        {
            "repo": repo_full_name,
            "sources": work_queries.sources_for_task(conn, workstream_id, events),
        }
    )
    rendered = None
    if not native_rounds.session(conn, task_id=task_id):
        prompt_input = worker_prompt_input(
            task,
            route_result,
            events,
            runtime_context=runtime_context,
            runtime_knowledge=runtime_knowledge_items,
            project_memories=project_memories,
        )
        rendered = render_prompt.render_prompt(prompt_input)
    prompt_path.write_text(rendered.text if rendered else "", encoding="utf-8")

    attempt_metadata = {
        "resume": {
            "previous_attempt_id": previous_attempt_id,
            "strategy": "resume_from_worktree",
            "recovery_artifact_path": str(recovery_path),
        }
    }
    if rendered:
        attempt_metadata["prompt_contract"] = rendered.metadata
    previous_resume = values.json_object(previous_metadata_json).get("resume") or {}
    model_fallback = recovery_context.get("model_fallback") or previous_resume.get("model_fallback")
    if model_fallback:
        attempt_metadata["resume"]["model_fallback"] = model_fallback
    if recovery_context.get("transport_failure"):
        failure_count = int(previous_resume.get("transport_failure_count", 0)) + 1
        delay_seconds = min(300, retry_policy.TRANSPORT_RESUME_DELAY_SECONDS * 2 ** (failure_count - 1))
        attempt_metadata["resume"].update(
            transport_failure_count=failure_count,
            not_before_at=(values.parse_time(run_now) + timedelta(seconds=delay_seconds)).isoformat(),
        )
    existing_pr_head_sha = values.json_object(previous_metadata_json).get("existing_pr_head_sha")
    if isinstance(existing_pr_head_sha, str) and existing_pr_head_sha:
        attempt_metadata["existing_pr_head_sha"] = existing_pr_head_sha
    attempt_metadata["result_contract"] = result_contract.CONTRACT_ID
    db_write_attempts.insert_for_create_resume_attempt_and_prompt(
        conn,
        attempt_id,
        task_id,
        attempt_no,
        worktree_path,
        branch_name,
        run_now,
        run_now,
        json.dumps(attempt_metadata, ensure_ascii=False, sort_keys=True),
    )
    if deadline_round_id:
        # Atomic with the new attempt's saved resume binding. Keep all stage,
        # repair and final-verification counters and sealed evidence unchanged.
        pre_pr_review.update(conn, deadline_round_id, deadline_at=None)
    for artifact_type, path in [
        ("recovery_context", recovery_path),
        ("prompt", prompt_path),
        ("github_context_json", github_context["json_path"]),
        ("github_context_md", github_context["md_path"]),
    ]:
        insert_file_artifact(conn, task_id, attempt_id, artifact_type, path, run_now)
    db_write_tasks.mark_task_waiting_for_publish(conn, run_now, task_id)
    db_write_workstreams.update_for_create_task(conn, task_id, run_now, workstream_id)
    return {
        "attempt_id": attempt_id,
        "attempt_no": attempt_no,
        "prompt_path": str(prompt_path),
        "recovery_artifact_path": str(recovery_path),
    }


def _restart_changed_review(
    conn,
    data_dir,
    db_path,
    repo,
    repo_id,
    task_id,
    workstream_id,
    previous_attempt_id,
    run_now,
    recovery_context,
    config_result,
):
    previous_round = review_store.session(conn, task_id=task_id)
    binding = execution_control.get_binding(conn, "task", task_id)
    latest = db_records.first(db_read_attempts.find_for_latest_attempt_for_task(conn, task_id))
    owner = db_records.first(db_read_workstreams.find_active_task_id_by_workstream_id(conn, workstream_id))
    source = recovery_context.get("review_source") or {}
    stop = previous_round.get("stop_reason") or {} if previous_round else {}
    anchor = values.json_object(binding["metadata_json"] if binding else None).get("review_revision_recovery")
    if (
        not previous_round
        or previous_round["round_id"] != recovery_context.get("round_id")
        or previous_round["status"] != RoundStatus.SUPERSEDED
        or recovery_context.get("status") != "recoverable_progress"
        or recovery_context.get("task_id") != task_id
        or recovery_context.get("previous_attempt_id") != previous_attempt_id
        or not conn.in_transaction
        or not binding
        or binding["binding_status"] != "active"
        or binding["recovery_attempts"] != 1
        or binding["updated_at"] != run_now
        or not latest
        or latest["attempt_id"] != previous_attempt_id
        or latest["status"] not in {AttemptStatus.RUNNING, AttemptStatus.STALE, AttemptStatus.FAILED}
        or (owner and owner[0] not in {None, task_id})
        or anchor
        != {
            "round_id": recovery_context.get("round_id"),
            "task_id": task_id,
            "attempt_id": previous_attempt_id,
            "review_source_sha256": hashlib.sha256(json.dumps(source, sort_keys=True).encode()).hexdigest(),
        }
        or source.get("stop_reason") != stop
        or source.get("original_request_sha256")
        != hashlib.sha256(json.dumps(previous_round["request"], sort_keys=True).encode()).hexdigest()
        or (
            stop.get("reason_code") != "review_revision_changed"
            and previous_round.get("error") != "PR head/base changed after context preparation"
        )
        or not execution_ownership.claim_task(conn, task_id, run_now)
        or config_result is None
    ):
        return None
    pr = source.get("pr")
    if (
        not review_identity.revision(pr)
        or pr.get("number") != previous_round["pr_number"]
        or source.get("pr_sha256") != hashlib.sha256(json.dumps(pr, sort_keys=True).encode()).hexdigest()
    ):
        return None
    canonical = previous_round["request"].get("canonical_identity")
    if canonical and (
        stop.get("canonical_sha256") != hashlib.sha256(review_identity.encoded(canonical).encode()).hexdigest()
        or stop.get("attempt_id") != previous_attempt_id
        or stop.get("round_id") != previous_round["round_id"]
        or stop.get("task_id") != task_id
    ):
        return None
    event = source_policy.reauthorize_saved_request(previous_round["request"]["event"], repo)
    expected_author = event.get("pr_author_login", "")
    if (pr.get("user") or {}).get("login", "").casefold() != expected_author.casefold():
        return None
    # Preserve the original trigger text/authority and refresh only observed PR
    # source facts. Review-request bodies can contain the old PR description.
    if event.get("event_type") == "review_request" and event.get("body") == event.get("source_body"):
        event["body"] = pr.get("body", "")
    event.update(
        title=pr.get("title", ""),
        source_body=pr.get("body", ""),
        state=pr["state"],
        **review_identity.revision(pr),
    )
    route_result = workflow_routing.effective_route(config_result, repo, event, route_id="review-pr")
    if not event.get("drives_execution") or not route_result.get("native_review_workers"):
        return None
    fresh_canonical = review_identity.canonical_request(
        repo, event, route_result, route_result["native_review_workers"], pr
    )
    if canonical and not fresh_canonical:
        return None
    # A fresh round preserves the old snapshot and accepted request. The unique
    # recovery key prevents enqueue from rebinding the superseded round.
    db_transactions.savepoint(conn, "restart_changed_review")
    try:
        # The workstream permits one live task. Release the parent's lifecycle
        # inside this transaction while retaining its binding for child admission.
        db_write_tasks.update_for_supervise_running_attempts(conn, run_now, task_id)
        successor = review_store.enqueue(
            conn,
            repo,
            event,
            route_result,
            route_result["native_review_workers"],
            recovery_key=previous_attempt_id,
            canonical_identity=fresh_canonical,
        )
        result = create_task_attempt_and_prompt(
            conn,
            data_dir,
            db_path,
            repo,
            repo_id,
            event,
            route_result,
            {"workstream_id": workstream_id},
            run_now,
            parent_task_id=task_id,
            recovery_key=previous_attempt_id,
            native_round_id=successor["round_id"],
        )
        if not result or result.get("blocked"):
            db_transactions.rollback_to(conn, "restart_changed_review")
            return None
        execution_ownership.inherit_recovery_budget(conn, task_id, result["task_id"], run_now)
        execution_ownership.close_terminal_task(conn, task_id, run_now)
        review_store.bind_triggers(conn, successor["round_id"])
    except BaseException:
        db_transactions.rollback_to(conn, "restart_changed_review")
        raise
    finally:
        db_transactions.release(conn, "restart_changed_review")
    recovery_path = data_dir / "artifacts" / result["task_id"] / f"{result['attempt_id']}.recovery.json"
    recovery_path.write_text(
        json.dumps(
            {**recovery_context, "strategy": "restart_changed_review", "new_task_id": result["task_id"]},
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    insert_file_artifact(conn, result["task_id"], result["attempt_id"], "recovery_context", recovery_path, run_now)
    return {
        **result,
        "prompt_path": str(result["prompt_path"]),
        "attempt_no": 1,
        "recovery_artifact_path": str(recovery_path),
    }
